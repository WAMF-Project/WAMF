"""Synthetic networking scenarios run with the established subprocess deadline."""

import asyncio
import base64
import gc
import http.server
import os
import select
import signal
import socket
import ssl
import subprocess
import threading
import time
import warnings
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

import aiohttp
import pytest

from app import frigate_transport as transport
from app.frigate_client import FrigateClient, FrigateReviewError
from app.review_reconciliation import ReviewReconciler


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length', 0)))
        self.do_GET()

    def do_CONNECT(self):
        self.server.seen.append((self.command, self.path, dict(self.headers)))
        self.close_connection = True
        if not getattr(self.server, 'tunnel_target', None):
            self.send_error(403)
            return
        with socket.create_connection(self.server.tunnel_target, timeout=1) as peer:
            self.send_response(200)
            self.end_headers()
            end = time.monotonic() + 3
            while time.monotonic() < end:
                ready, _, _ = select.select([self.connection, peer], [], [], .1)
                for source in ready:
                    try:
                        data = source.recv(65536)
                        if not data:
                            return
                        (peer if source is self.connection else self.connection).sendall(data)
                    except (BrokenPipeError, ConnectionResetError):
                        return

    def do_GET(self):
        self.server.seen.append((self.command, self.path, dict(self.headers)))
        path = self.path.split('?')[0]
        try:
            if path == '/disconnect':
                self.close_connection = True
                return
            if path == '/headers':
                self.server.started.set()
                time.sleep(.8)
            raw = {
                '/truncated': b'Content-Length: 20\r\n\r\nshort',
                '/bad_length': b'Content-Length: banana\r\n\r\n',
                '/negative_length': b'Content-Length: -1\r\n\r\n',
                '/bad_chunk': b'Transfer-Encoding: chunked\r\n\r\nNOTHEX\r\n',
                '/double_encoding': b'Content-Encoding: identity\r\nContent-Encoding: gzip\r\nContent-Length: 0\r\n\r\n',
            }
            if path in raw:
                self.wfile.write(b'HTTP/1.1 200 OK\r\nConnection: close\r\n' + raw[path])
                self.close_connection = True
                return
            body = b'{"id":"e1"}' if '/events/e1' in path and path.endswith('e1') else b'hello'
            if path in ('/binary', '/large') or path.endswith('.mp4'):
                body = b'x' * 200000
            if path.endswith('/review/r1'):
                status = self.server.review_status
                body = b'{"id":"r1"}'
            elif path.endswith('/review_ids'):
                status, body = 200, b'[{"id":"r1"}]'
            else:
                status = 302 if path == '/redirect' else 200
            self.send_response(status)
            self.send_header('Connection', 'close')
            if path == '/redirect':
                self.send_header('Location', '/followed')
            if path == '/encoding':
                self.send_header('Content-Encoding', 'gzip')
            chunked = path in ('/drip', '/overflow')
            self.send_header('Transfer-Encoding', 'chunked') if chunked else self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.server.started.set()
            if path in ('/body', '/status'):
                time.sleep(.8)
            if chunked:
                for _ in range(40):
                    chunk = b'x' if path == '/drip' else b'x' * 8192
                    self.wfile.write(f'{len(chunk):x}\r\n'.encode() + chunk + b'\r\n')
                    self.wfile.flush()
                    if path == '/drip':
                        time.sleep(.04)
                self.wfile.write(b'0\r\n\r\n')
            else:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # Expected when rejection/cancellation closes the client socket.


@contextmanager
def server(context=None):
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    # Connection: close and finite handler delays bound every handler lifetime.
    httpd.daemon_threads = False
    httpd.seen, httpd.started, httpd.review_status = [], threading.Event(), 404
    if context is not None:
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': .02})
    thread.start()
    try:
        yield httpd, f'{"https" if context else "http"}://127.0.0.1:{httpd.server_port}'
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(2)
        assert not thread.is_alive()


def clean_environment(root):
    # No developer proxy credentials or home netrc enter these experiments.
    env = {key: value for key, value in os.environ.items()
           if not key.lower().endswith('_proxy') and key not in ('REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE')}
    env['NETRC'] = str(root / 'absent.netrc')
    return patch.dict(os.environ, env, clear=True)


def read(url, **kwargs):
    return transport.read_request('GET', url, max_bytes=300000, timeout=kwargs.pop('timeout', .35), **kwargs)


def deadline_scenario(mode, root):
    with clean_environment(Path(root)), server() as (_httpd, base):
        for _ in range(3):
            started = time.monotonic()
            with pytest.raises(transport.FrigateTransportError) as error:
                read(base + '/' + mode)
            elapsed = time.monotonic() - started
            assert error.value.code == 'timeout'
            assert .30 <= elapsed < .8, elapsed
            assert read(base + '/ok') == b'hello'


def dns_scenario(mode, root):
    with clean_environment(Path(root)), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sink:
        sink.bind(('127.0.0.1', 0))
        sink.settimeout(.5)
        real_resolver = aiohttp.AsyncResolver
        made = []

        def resolver():
            result = real_resolver(nameservers=['127.0.0.1'], udp_port=sink.getsockname()[1], timeout=5, tries=2)
            made.append(result)
            return result

        with patch.object(aiohttp, 'AsyncResolver', resolver):
            if mode == 'hosts':
                async def lookup():
                    resolver = aiohttp.AsyncResolver()
                    try:
                        result = await asyncio.wait_for(resolver.resolve('localhost', 80, socket.AF_INET), .35)
                        assert result[0]['host'] == '127.0.0.1'
                    finally:
                        await resolver.close()
                asyncio.run(lookup())
                with pytest.raises(socket.timeout):
                    sink.recv(4096)
                return
            stop = threading.Event()
            timer = threading.Timer(.10, stop.set)
            if mode == 'cancel':
                timer.start()
            try:
                started = time.monotonic()
                with transport.cancellation(stop), pytest.raises(transport.FrigateTransportError) as error:
                    read('http://synthetic.invalid:1234/', timeout=.35)
                elapsed = time.monotonic() - started
                assert error.value.code == ('cancelled' if mode == 'cancel' else 'timeout')
                assert elapsed < .7
                if mode != 'cancel':
                    assert elapsed >= .3
                assert sink.recv(4096)  # Actual c-ares DNS packet reached the silent endpoint.
                assert all(item._resolver is None for item in made)
            finally:
                if mode == 'cancel':
                    timer.cancel()
                    timer.join(1)


def cancellation_scenario(mode, root):
    with clean_environment(Path(root)), server() as (_httpd, base):
        stop = threading.Event()
        timer = threading.Timer(.1, stop.set)
        timer.start()
        try:
            started = time.monotonic()
            with transport.cancellation(stop), pytest.raises(transport.FrigateTransportError) as error:
                read(base + '/' + mode, timeout=2)
            assert error.value.code == 'cancelled'
            assert .08 <= time.monotonic() - started < .6
        finally:
            timer.cancel()
            timer.join(1)
        assert read(base + '/ok') == b'hello'  # Context binding was restored.
        async def task_cancel():
            task = asyncio.create_task(transport._read_request('GET', base + '/body', max_bytes=20, timeout=2))
            await asyncio.sleep(.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
        asyncio.run(task_cancel())


def policies_scenario(root):
    with clean_environment(Path(root)), server() as (httpd, base):
        assert FrigateClient(base + '/prefix/').get_tracked_event('e1') == {'id': 'e1'}
        assert httpd.seen[-1][1] == '/prefix/api/events/e1'
        for path, code in [('redirect', 'http_error'), ('encoding', 'content_encoding'),
                           ('double_encoding', 'content_encoding'), ('large', 'too_large'),
                           ('overflow', 'too_large'), ('truncated', 'invalid_length'),
                           ('bad_length', 'invalid_response'), ('negative_length', 'invalid_response'),
                           ('bad_chunk', 'invalid_response')]:
            with pytest.raises(transport.FrigateTransportError) as error:
                transport.read_request('GET', base + '/' + path, max_bytes=16384, timeout=1)
            assert error.value.code == code, (path, error.value.code)
            assert error.value.status_code == (302 if path == 'redirect' else None)
        assert not any(path == '/followed' for _, path, _ in httpd.seen)
        for _, _, headers in httpd.seen:
            assert headers['Accept-Encoding'] == 'identity'
        for code in (404, 405, 501):
            httpd.review_status = code
            assert FrigateClient(base).get_review('r1') == {'id': 'r1'}
        httpd.review_status = 500
        before = len(httpd.seen)
        with pytest.raises(FrigateReviewError) as error:
            FrigateClient(base).get_review('r1')
        assert error.value.status_code == 500 and len(httpd.seen) == before + 1
        started = time.monotonic()
        assert transport.read_request('POST', base + '/status', max_bytes=None, timeout=.35, data='{}') == 200
        assert time.monotonic() - started < .3
        before = len(httpd.seen)
        with pytest.raises(transport.FrigateTransportError, match='timeout'):
            transport.read_request('POST', base + '/headers', max_bytes=None, timeout=.35, data='{}')
        assert len(httpd.seen) == before + 1  # Ambiguous POST must never be retried.
        for method in ('GET', 'POST'):
            before = len(httpd.seen)
            with pytest.raises(transport.FrigateTransportError, match='connection_error'):
                transport.read_request(method, base + '/disconnect', max_bytes=None, timeout=1)
            assert len(httpd.seen) == before + 1  # No implicit aiohttp GET retry either.



def streaming_scenario(root):
    with clean_environment(Path(root)), server() as (_httpd, base):
        with FrigateClient(base).stream_event_media('e1', 'clip.mp4') as response:
            assert sum(map(len, response.iter_content(8192))) == 200000
        with transport.request('GET', base + '/binary', max_bytes=300000, timeout=.15) as response:
            chunks = response.iter_chunks(8192)
            assert next(chunks) == b'x' * 8192
            time.sleep(.2)
            with pytest.raises(transport.FrigateTransportError, match='timeout'):
                next(chunks)  # Buffered bytes cannot bypass the absolute deadline.
        with transport.request('GET', base + '/binary', max_bytes=300000, timeout=1) as response:
            chunks = response.iter_chunks(8192)
            assert next(chunks)
        with pytest.raises(transport.FrigateTransportError, match='closed'):
            next(chunks)
        with (pytest.raises(OSError, match='synthetic disk'),
              transport.request('GET', base + '/binary', max_bytes=300000, timeout=1) as response):
            assert next(response.iter_chunks())
            raise OSError('synthetic disk')
        stop = threading.Event()
        with transport.cancellation(stop), transport.request('GET', base + '/binary', max_bytes=300000, timeout=1) as response:
            chunks = response.iter_chunks(8192)
            assert next(chunks)
            stop.set()
            with pytest.raises(transport.FrigateTransportError, match='cancelled'):
                next(chunks)


def resources_scenario(root):
    with clean_environment(Path(root)), server() as (_httpd, base), warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always', ResourceWarning)
        sessions, connectors, resolvers = [], [], []
        real_session, real_connector, real_resolver = aiohttp.ClientSession, aiohttp.TCPConnector, aiohttp.AsyncResolver

        def session(*args, **kwargs):
            item = real_session(*args, **kwargs)
            sessions.append(item)
            return item

        def connector(*args, **kwargs):
            item = real_connector(*args, **kwargs)
            connectors.append(item)
            return item

        def resolver(*args, **kwargs):
            item = real_resolver(*args, **kwargs)
            resolvers.append(item)
            return item

        read(base + '/ok')  # Warm library-owned global shutdown infrastructure.
        time.sleep(.1)
        baseline = len(os.listdir('/proc/self/fd'))
        with patch.object(aiohttp, 'ClientSession', session), patch.object(aiohttp, 'TCPConnector', connector), patch.object(aiohttp, 'AsyncResolver', resolver):
            for _ in range(8):
                with pytest.raises(transport.FrigateTransportError, match='timeout'):
                    read(base + '/body', timeout=.05)
                assert read(base + '/ok') == b'hello'
                with transport.request('GET', base + '/binary', max_bytes=300000, timeout=1) as response:
                    assert next(response.iter_chunks())
        time.sleep(1)
        gc.collect()
        assert all(s.closed for s in sessions)
        assert all(c.closed for c in connectors)
        assert all(r._resolver is None for r in resolvers)
        assert len(os.listdir('/proc/self/fd')) == baseline
        assert not [w for w in caught if issubclass(w.category, ResourceWarning)]


def compatibility_scenario(root):
    root = Path(root)
    with clean_environment(root), server() as (httpd, base), server() as (proxy, proxy_url):
        auth_url = base.replace('://', '://us%65r:pa%3Ass@')
        assert read(auth_url + '/prefix') == b'hello'
        assert httpd.seen[-1][1] == '/prefix'
        assert httpd.seen[-1][2]['Authorization'] == 'Basic ' + base64.b64encode(b'user:pa:ss').decode()
        netrc = root / 'credentials.netrc'
        netrc.write_text('machine 127.0.0.1 login netrc-user password synthetic\n')
        with patch.dict(os.environ, {'NETRC': str(netrc)}):
            assert read(auth_url + '/netrc') == b'hello'
            assert httpd.seen[-1][2]['Authorization'] == 'Basic ' + base64.b64encode(b'netrc-user:synthetic').decode()
        with patch.dict(os.environ, {'http_proxy': proxy_url.replace('://', '://proxy:synthetic@')}):
            assert read(base + '/proxied') == b'hello'
            assert proxy.seen[-1][1] == base + '/proxied'
            assert proxy.seen[-1][2]['Proxy-Authorization'] == 'Basic ' + base64.b64encode(b'proxy:synthetic').decode()
            assert 'Proxy-Authorization' not in proxy.seen[-1][2].get('Authorization', '')
            before = len(proxy.seen)
            with patch.dict(os.environ, {'no_proxy': '127.0.0.1'}):
                assert read(base + '/excluded') == b'hello'
            assert httpd.seen[-1][1] == '/excluded' and len(proxy.seen) == before
        with patch.dict(os.environ, {'http_proxy': proxy_url.removeprefix('http://')}):
            assert read(base + '/schemeless-proxy') == b'hello'
            assert proxy.seen[-1][1] == base + '/schemeless-proxy'
        with patch.dict(os.environ, {'ALL_PROXY': proxy_url}):
            assert read(base + '/all-proxy') == b'hello'
            assert proxy.seen[-1][1] == base + '/all-proxy'
        with patch.dict(os.environ, {'REQUESTS_CA_BUNDLE': str(root / 'missing-ca')}):
            assert read(base + '/http-ignores-ca') == b'hello'


def tls_scenario(root):
    root = Path(root)
    cert, key = root / 'certificate.pem', root / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost',
                    '-keyout', str(key), '-out', str(cert)], check=True, capture_output=True, timeout=8)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with clean_environment(root), server(context) as (_httpd, base):
        local = base.replace('127.0.0.1', 'localhost')
        with pytest.raises(transport.FrigateTransportError, match='tls_error'):
            read(local + '/untrusted', timeout=2)
        for name in ('REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE'):
            with patch.dict(os.environ, {name: str(cert)}):
                assert read(local + '/trusted', timeout=2) == b'hello'
                with pytest.raises(transport.FrigateTransportError, match='tls_error'):
                    read(base + '/wrong-hostname', timeout=2)
        with (patch.dict(os.environ, {'REQUESTS_CA_BUNDLE': str(root / 'missing'), 'CURL_CA_BUNDLE': str(cert)}),
              pytest.raises(transport.FrigateTransportError, match='tls_error')):
            read(local + '/precedence', timeout=2)
        ca_dir = root / 'ca-directory'
        ca_dir.mkdir()
        (ca_dir / 'ca.pem').write_bytes(cert.read_bytes())
        subprocess.run(['openssl', 'rehash', str(ca_dir)], check=True, capture_output=True, timeout=5)
        with patch.dict(os.environ, {'REQUESTS_CA_BUNDLE': str(ca_dir)}):
            assert read(local + '/directory', timeout=2) == b'hello'
        with server() as (proxy, proxy_url):
            proxy.tunnel_target = ('127.0.0.1', _httpd.server_port)
            with patch.dict(os.environ, {'HTTPS_PROXY': proxy_url, 'REQUESTS_CA_BUNDLE': str(cert)}):
                assert read(local + '/through-connect', timeout=2) == b'hello'
            assert proxy.seen[-1][0] == 'CONNECT'
            assert proxy.seen[-1][1] == f'localhost:{_httpd.server_port}'



def tls_cn_only_scenario(root):
    root = Path(root)
    cert, key = root / 'cn-only.pem', root / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', '/CN=localhost', '-keyout', str(key), '-out', str(cert)],
                   check=True, capture_output=True, timeout=8)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    ca_dir = root / 'ca-directory'
    ca_dir.mkdir()
    (ca_dir / 'ca.pem').write_bytes(cert.read_bytes())
    subprocess.run(['openssl', 'rehash', str(ca_dir)], check=True, capture_output=True, timeout=5)
    with clean_environment(root), server(context) as (_httpd, base):
        local = base.replace('127.0.0.1', 'localhost')
        for name, bundle in (('REQUESTS_CA_BUNDLE', cert), ('CURL_CA_BUNDLE', cert),
                             ('REQUESTS_CA_BUNDLE', ca_dir)):
            with (patch.dict(os.environ, {name: str(bundle)}),
                  pytest.raises(transport.FrigateTransportError) as caught):
                read(local + '/cn-only', timeout=2)
            assert caught.value.code == 'tls_error'
            assert caught.value.status_code is None
            assert str(caught.value) == 'Frigate transport: tls_error'


def worker_shutdown_scenario(root):
    with clean_environment(Path(root)), server() as (httpd, base):
        worker = ReviewReconciler(str(Path(root) / 'unused.db'), ['camera'], FrigateClient(base))
        errors = []

        def scan():
            try:
                transport.read_request('GET', base + '/headers', max_bytes=10, timeout=5)
            except transport.FrigateTransportError as error:
                errors.append(error.code)

        worker.scan = scan
        with patch('app.review_reconciliation.database_consumer', lambda path: nullcontext()):
            with worker:
                assert httpd.started.wait(2)
                started = time.monotonic()
            assert time.monotonic() - started < .5
            assert not worker.thread.is_alive()
        assert errors == ['cancelled']
        assert worker.status.worker_state == 'stopped'


def handshake_scenario(root):
    with clean_environment(Path(root)), socket.socket() as sink:
        sink.bind(('127.0.0.1', 0))
        sink.listen(1)
        started = time.monotonic()
        with pytest.raises(transport.FrigateTransportError, match='timeout'):
            read(f'https://127.0.0.1:{sink.getsockname()[1]}/', timeout=.35)
        assert .3 <= time.monotonic() - started < .8


def signal_shutdown_scenario(root):
    with clean_environment(Path(root)), server() as (_httpd, base):
        errors = []
        loops = []
        real_new_loop = asyncio.events.new_event_loop

        def new_loop():
            loop = real_new_loop()
            loop.set_exception_handler(lambda loop, context: errors.append(context['message']))
            loops.append(loop)
            return loop

        def terminate(signum, frame):
            raise SystemExit(0)  # Same unwinding policy as the MQTT consumer.

        previous = signal.signal(signal.SIGTERM, terminate)
        try:
            with patch('asyncio.events.new_event_loop', new_loop):
                for streamed in (False, True):
                    timer = threading.Timer(.1, lambda: os.kill(os.getpid(), signal.SIGTERM))
                    timer.start()
                    try:
                        with pytest.raises(SystemExit):
                            if streamed:
                                with transport.request('GET', base + '/body', max_bytes=20, timeout=5) as response:
                                    response.read()
                            else:
                                read(base + '/body', timeout=5)
                    finally:
                        timer.cancel()
                        timer.join(1)
        finally:
            signal.signal(signal.SIGTERM, previous)
        assert loops and all(loop.is_closed() for loop in loops)
        assert errors == []  # No transformed cancellation errors during Runner shutdown.


def streaming_interrupt_ownership_scenario(kind, style, root):
    """Interrupt only after the actual body-read task reaches its await."""
    from contextlib import ExitStack

    tasks, loops, errors, order = [], [], [], []
    real_new_loop = asyncio.events.new_event_loop
    real_read = transport._AsyncResponse.read
    real_chunks = transport._AsyncResponse.iter_chunks
    real_close = transport.aiohttp.ClientResponse.close
    fired = False
    primary = SystemExit if kind in ('term', 'exit_callback') else KeyboardInterrupt
    signum = signal.SIGTERM if kind in ('term', 'exit_callback') else signal.SIGINT

    def interrupt():
        raise primary()

    def arm():
        nonlocal fired
        task = asyncio.current_task()
        if task not in tasks:
            tasks.append(task)
        if not fired:
            fired = True
            loop = asyncio.get_running_loop()
            if kind in ('callback', 'exit_callback'):
                loop.call_soon(interrupt)
            else:
                loop.call_soon(os.kill, os.getpid(), signum)

    async def observed_read(self):
        arm()
        try:
            return await real_read(self)
        finally:
            order.append('read-finished')

    async def observed_chunks(self, chunk_size=65536):
        arm()
        try:
            async for chunk in real_chunks(self, chunk_size):
                yield chunk
        finally:
            order.append('read-finished')

    def close(self):
        if fired:
            # Assert ordering while the resources are still test-owned.
            assert all(task.done() and task.cancelled() for task in tasks)
            order.append('response-closed')
        return real_close(self)

    def new_loop():
        loop = real_new_loop()
        loop.set_exception_handler(lambda loop, context: errors.append(context))
        loops.append(loop)
        return loop

    def terminate(*args):
        raise primary()

    previous = signal.signal(signum, signal.default_int_handler if kind == 'int' else terminate)
    try:
        with clean_environment(Path(root)), server() as (httpd, base), ExitStack() as stack:
            stack.enter_context(patch('asyncio.events.new_event_loop', new_loop))
            stack.enter_context(patch.object(transport.aiohttp.ClientResponse, 'close', close))
            if style == 'read':
                stack.enter_context(patch.object(transport._AsyncResponse, 'read', observed_read))
            else:
                stack.enter_context(patch.object(transport._AsyncResponse, 'iter_chunks', observed_chunks))
            started = time.monotonic()
            with (pytest.raises(primary),
                  transport.request('GET', base + '/body', max_bytes=20, timeout=5) as response):
                if style == 'read':
                    response.read()
                else:
                    next(response.iter_chunks())
            assert time.monotonic() - started < 2
        assert httpd.socket.fileno() == -1
    finally:
        signal.signal(signum, previous)
    assert tasks and all(task.done() and task.cancelled() for task in tasks)
    assert loops and all(loop.is_closed() for loop in loops)
    assert order.index('read-finished') < order.index('response-closed')
    assert errors == []
    assert not [thread for thread in threading.enumerate()
                if thread.name.startswith('Thread-') and not thread.daemon]
