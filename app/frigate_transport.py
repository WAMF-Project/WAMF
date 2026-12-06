"""Bounded aiohttp transport behind WAMF's synchronous Frigate interface."""

import asyncio
import math
import os
import ssl
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

import aiohttp
import requests
from requests.utils import (
    get_auth_from_url,
    get_environ_proxies,
    get_netrc_auth,
    prepend_scheme_if_needed,
    select_proxy,
)
from yarl import URL

_CANCEL_EVENT = ContextVar('frigate_cancel_event', default=None)


class FrigateTransportError(Exception):
    """A fixed diagnostic that never includes a URL or remote response body."""

    def __init__(self, code, *, status_code=None):
        super().__init__(f'Frigate transport: {code}')
        self.code = code
        self.status_code = status_code


@contextmanager
def cancellation(event):
    """Bind an existing worker stop event to calls in this execution context."""
    token = _CANCEL_EVENT.set(event)
    try:
        yield
    finally:
        _CANCEL_EVENT.reset(token)


def _check_deadline(deadline, event):
    if event is not None and event.is_set():
        raise FrigateTransportError('cancelled')
    if time.monotonic() >= deadline:
        raise FrigateTransportError('timeout')


async def _cancel_when_stopped(event, task):
    while not event.is_set():
        await asyncio.sleep(.05)
    task.cancel()


async def _io(operation, deadline, event):
    """Bound each resumed await, including time spent outside a streaming loop."""
    _check_deadline(deadline, event)
    watcher = (asyncio.create_task(_cancel_when_stopped(event, asyncio.current_task()))
               if event is not None else None)
    try:
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            return await operation()
    except TimeoutError:
        raise FrigateTransportError('timeout') from None
    except (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch, ssl.SSLError):
        raise FrigateTransportError('tls_error') from None
    except aiohttp.ClientPayloadError:
        raise FrigateTransportError('invalid_length') from None
    except aiohttp.ClientResponseError:
        raise FrigateTransportError('invalid_response') from None
    except (aiohttp.ClientError, OSError, ValueError):
        raise FrigateTransportError('connection_error') from None
    finally:
        if watcher is not None:
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass


def _timeouts(timeout, total_timeout):
    connect, read = timeout if isinstance(timeout, tuple) else (timeout, timeout)
    total = total_timeout if total_timeout is not None else (
        connect + read if isinstance(timeout, tuple) else timeout)
    if any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0
           for value in (connect, read, total)):
        raise ValueError('timeouts must be positive finite seconds')
    return aiohttp.ClientTimeout(total=total, connect=connect, sock_read=read), total


def _environment(url, headers):
    """Reuse Requests' supported CA, netrc, proxy and NO_PROXY semantics."""
    try:
        proxy = select_proxy(url, get_environ_proxies(url))
        if proxy:
            proxy = prepend_scheme_if_needed(proxy, 'http')
        context = True
        if URL(url).scheme == 'https' or (proxy and URL(proxy).scheme == 'https'):
            try:
                bundle = (os.environ.get('REQUESTS_CA_BUNDLE') or os.environ.get('CURL_CA_BUNDLE')
                          or requests.certs.where())
                context = ssl.create_default_context(
                    **({'capath': bundle} if os.path.isdir(bundle) else {'cafile': bundle}))
                context.hostname_checks_common_name = False
            except (OSError, ssl.SSLError):
                raise FrigateTransportError('tls_error') from None
        auth = get_netrc_auth(url) or get_auth_from_url(url)
        if auth != ('', ''):
            headers['Authorization'] = aiohttp.encode_basic_auth(*auth, encoding='latin1')
        # aiohttp must not independently reinterpret the same environment settings.
        return str(URL(url).with_user(None)), context, proxy
    except (ValueError, UnicodeError):
        raise FrigateTransportError('connection_error') from None


class _AsyncResponse:
    def __init__(self, response, max_bytes, deadline, event):
        self.response = response
        self.status_code = response.status
        self.max_bytes = max_bytes
        self.deadline, self.event = deadline, event
        self.consumed = False
        self.closed = False
        self.length = None
        length = response.headers.get('Content-Length')
        if length is not None:
            if not length.isascii() or not length.isdecimal() or len(length) > 20:
                raise FrigateTransportError('invalid_length')
            self.length = int(length)
            if self.length > max_bytes:
                raise FrigateTransportError('too_large')

    async def iter_chunks(self, chunk_size=65536):
        if self.consumed:
            raise FrigateTransportError('already_consumed')
        if type(chunk_size) is not int or chunk_size <= 0:
            raise ValueError('chunk_size must be a positive integer')
        self.consumed = True
        size = 0
        while True:
            if self.closed:
                raise FrigateTransportError('closed')
            chunk = await _io(lambda: self.response.content.read(chunk_size), self.deadline, self.event)
            if not chunk:
                break
            size += len(chunk)
            if size > self.max_bytes:
                raise FrigateTransportError('too_large')
            yield chunk
        if self.length is not None and size != self.length:
            raise FrigateTransportError('invalid_length')

    async def read(self):
        return b''.join([chunk async for chunk in self.iter_chunks()])


async def _single_attempt(request, handler):
    """Prevent aiohttp's implicit disconnect retry; callers own retry policy."""
    try:
        return await handler(request)
    except aiohttp.ClientConnectorError:
        raise  # Connector/TLS failures already bypass aiohttp's retry branch.
    except (aiohttp.ClientOSError, aiohttp.ServerDisconnectedError):
        raise FrigateTransportError('connection_error') from None


@asynccontextmanager
async def _response(method, url, *, max_bytes, timeout, params=None, data=None, headers=None,
                    total_timeout=None, accepted_statuses=(200,), allow_encoded_status=False):
    if method not in ('GET', 'POST'):
        raise ValueError('unsupported method')
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError('max_bytes must be a nonnegative integer or None for status-only requests')
    if allow_encoded_status and max_bytes is not None:
        raise ValueError('encoded responses are only allowed for status-only requests')
    request_headers = dict(headers or {})
    if any(key.lower() == 'accept-encoding' for key in request_headers):
        raise ValueError('Accept-Encoding is controlled by the transport')
    request_headers['Accept-Encoding'] = 'identity'
    client_timeout, total = _timeouts(timeout, total_timeout)
    deadline, event = time.monotonic() + total, _CANCEL_EVENT.get()
    _check_deadline(deadline, event)
    url, context, proxy = _environment(url, request_headers)
    resolver = aiohttp.AsyncResolver()
    connector = None
    bounded = None
    try:
        connector = aiohttp.TCPConnector(resolver=resolver, ssl=context)
        async with aiohttp.ClientSession(connector=connector, timeout=client_timeout,
                                         auto_decompress=False, trust_env=False,
                                         middlewares=(_single_attempt,)) as session:
            response = await _io(lambda: session.request(
                method, url, params=params, data=data, headers=request_headers,
                proxy=proxy, allow_redirects=False, timeout=client_timeout), deadline, event)
            try:
                if response.status not in accepted_statuses:
                    raise FrigateTransportError('http_error', status_code=response.status)
                encoding = ','.join(response.headers.getall('Content-Encoding', []))
                if not allow_encoded_status and encoding.strip().lower() not in ('', 'identity'):
                    raise FrigateTransportError('content_encoding')
                if max_bytes is not None:
                    bounded = _AsyncResponse(response, max_bytes, deadline, event)
                yield response.status if bounded is None else bounded
            finally:
                if bounded is not None:
                    bounded.closed = True
                response.close()
    finally:
        if connector is not None:
            await connector.close()
        await resolver.close()


async def _read_request(method, url, **kwargs):
    async with _response(method, url, **kwargs) as response:
        return response if isinstance(response, int) else await response.read()


def _check_sync_context():
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError('Synchronous Frigate calls require a thread without a running event loop')


def _run_sync(run, awaitable):
    # Keep native cancellation inside asyncio so Runner shutdown can unwind tasks
    # normally. Translate it only when returning to a synchronous caller.
    try:
        return run(awaitable)
    except asyncio.CancelledError:
        raise FrigateTransportError('cancelled') from None


def read_request(method, url, **kwargs):
    """Complete a bounded response (or status-only POST) on one temporary loop."""
    _check_sync_context()
    return _run_sync(asyncio.run, _read_request(method, url, **kwargs))


class BoundedResponse:
    """Synchronous streaming view valid only inside its owning context."""

    def __init__(self, response, runner):
        self._response, self._runner = response, runner
        self.status_code = response.status_code

    def iter_chunks(self, chunk_size=65536):
        chunks = self._response.iter_chunks(chunk_size)
        while True:
            if self._response.closed:
                raise FrigateTransportError('closed')
            try:
                yield _run_sync(self._runner.run, anext(chunks))
            except StopAsyncIteration:
                return

    def read(self):
        if self._response.closed:
            raise FrigateTransportError('closed')
        return _run_sync(self._runner.run, self._response.read())


@contextmanager
def request(method, url, **kwargs):
    """Own one loop for context entry, streaming reads and deterministic cleanup.

    Deadlines bound network awaits and resumed reads, not arbitrary blocking
    filesystem operations performed by callers or CA/netrc configuration reads.
    """
    _check_sync_context()
    with asyncio.Runner() as runner:
        owner = _response(method, url, **kwargs)
        response = _run_sync(runner.run, owner.__aenter__())
        try:
            yield response if isinstance(response, int) else BoundedResponse(response, runner)
        finally:
            _run_sync(runner.run, owner.__aexit__(None, None, None))
