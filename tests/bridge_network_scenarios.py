"""Bounded local Bridge regressions using the established network test support."""

import gc
import json
import os
import resource
import socket
import threading
import time
import tracemalloc
import warnings
import zlib
from pathlib import Path
from unittest.mock import patch

import aiohttp

from app import frigate_transport as transport
from integrations.bridge import post_event
from tests.frigate_transport_scenarios import Handler, clean_environment, server


def bridge_scenario(mode, root):
    resource.setrlimit(resource.RLIMIT_AS, (384 * 1024**2, 384 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    root = Path(root)
    size = 32 * 1024**2
    sessions, connectors, resolvers, responses = [], [], [], []
    real_session, real_connector, real_resolver = aiohttp.ClientSession, aiohttp.TCPConnector, aiohttp.AsyncResolver
    real_request = aiohttp.ClientSession.request

    def session(*args, **kwargs):
        assert kwargs['auto_decompress'] is False
        result = real_session(*args, **kwargs)
        sessions.append(result)
        return result

    def connector(*args, **kwargs):
        result = real_connector(*args, **kwargs)
        connectors.append(result)
        return result

    def resolver(*args, **kwargs):
        if mode == 'dns':
            kwargs.update(nameservers=['127.0.0.1'], udp_port=sink.getsockname()[1], timeout=5, tries=2)
        result = real_resolver(*args, **kwargs)
        resolvers.append(result)
        return result

    async def send(self, *args, **kwargs):
        assert kwargs['allow_redirects'] is False
        result = await real_request(self, *args, **kwargs)
        responses.append(result)
        return result

    def handle(self):
        self.server.seen.append((self.command, self.path, dict(self.headers)))
        self.close_connection = True
        self.server.started.set()
        try:
            if self.path == '/headers':
                time.sleep(.8)
            if self.path == '/drip_headers':
                for byte in b'HTTP/1.1 201 Created\r\nContent-Length: 0\r\n\r\n':
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(.04)
                return
            if self.path == '/disconnect':
                return
            status = int(self.path.rsplit('/', 1)[-1]) if self.path.startswith('/status/') else 201
            if self.path == '/redirect':
                status = 307
            self.send_response(status)
            self.send_header('Connection', 'close')
            if status == 307:
                self.send_header('Location', '/followed')
            if self.path == '/gzip':
                compressor = zlib.compressobj(wbits=31)
                encoded = b''.join(compressor.compress(b'x' * 65536)
                                   for _ in range(size // 65536)) + compressor.flush()
                self.send_header('Content-Encoding', 'gzip')
                self.send_header('Content-Length', str(len(encoded)))
            else:
                self.send_header('Content-Length', str(size if self.path == '/body' else 0))
            self.end_headers()
            if self.path == '/body':
                for _ in range(size // 65536):
                    self.wfile.write(b'x' * 65536)
            elif self.path == '/gzip':
                self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def no_body_read(*args, **kwargs):
        raise AssertionError('status-only Bridge must never read a response body')

    with (clean_environment(root), patch.object(Handler, 'do_GET', handle),
          warnings.catch_warnings(record=True) as caught,
          socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sink):
        sink.bind(('127.0.0.1', 0))
        warnings.simplefilter('always', ResourceWarning)
        with server() as (httpd, base):
            config = {'enabled': True, 'events_url': base + '/status/204', 'timeout_seconds': .25}

            def post(path):
                return post_event({**config, 'events_url': base + path}, 'system', 'info', 'synthetic')

            assert post('/status/204')  # Warm resolver/loop cleanup infrastructure.
            time.sleep(.1)
            httpd.seen.clear()
            started = time.monotonic()
            with (patch.object(aiohttp, 'ClientSession', session),
                  patch.object(aiohttp, 'TCPConnector', connector),
                  patch.object(aiohttp, 'AsyncResolver', resolver),
                  patch.object(real_session, 'request', send),
                  patch.object(aiohttp.StreamReader, 'read', no_body_read),
                  patch.object(aiohttp.StreamReader, 'readany', no_body_read),
                  patch.object(aiohttp.StreamReader, 'readchunk', no_body_read)):
                if mode in ('headers', 'drip_headers', 'dns'):
                    cfg = {**config, 'events_url': 'http://synthetic.invalid:1234/'}
                    success = post_event(cfg, '', '', '') if mode == 'dns' else post('/' + mode)
                    elapsed = time.monotonic() - started
                    assert not success and .20 <= elapsed < .7, elapsed
                elif mode == 'cancel':
                    stop = threading.Event()
                    timer = threading.Timer(.08, stop.set)
                    timer.start()
                    try:
                        with transport.cancellation(stop):
                            assert not post('/headers')
                        elapsed = time.monotonic() - started
                        assert elapsed < .24, elapsed
                    finally:
                        timer.join(1)
                elif mode in ('body', 'gzip'):
                    tracemalloc.start()
                    try:
                        assert post('/' + mode)
                        elapsed = time.monotonic() - started
                        _, peak = tracemalloc.get_traced_memory()
                    finally:
                        tracemalloc.stop()
                    assert elapsed < .7 and peak < 2 * 1024**2, (elapsed, peak)
                    (root / f'bridge-{mode}-resources.json').write_text(json.dumps({
                        'advertised_decoded_body_bytes': size, 'elapsed_seconds': elapsed,
                        'peak_tracemalloc_bytes': peak, 'body_reads': 0,
                    }, indent=2))
                elif mode == 'statuses':
                    for status in (200, 201, 202, 204, 299):
                        assert post('/status/' + str(status))
                    assert not post('/status/503')
                else:
                    assert not post('/' + mode)
                    assert len(httpd.seen) == 1, httpd.seen
                if mode != 'dns':
                    assert post('/status/204')  # Failure/cancellation never poisons the next call.
            assert all(item.closed for item in sessions)
            assert all(item.closed for item in connectors)
            assert all(item.closed for item in responses)
            assert all(item._resolver is None for item in resolvers)
        gc.collect()
        assert not [item for item in caught if issubclass(item.category, ResourceWarning)]
        assert not [thread for thread in threading.enumerate()
                    if thread.name.startswith('Thread-') and not thread.daemon]
        # A later interpreter owns no worker or networking resources from this case.
        assert len(os.listdir('/proc/self/fd')) < 16
