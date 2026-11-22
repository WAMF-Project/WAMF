"""Private, bounded HTTP primitives for future Frigate client integration."""

from contextlib import contextmanager

import requests


class FrigateTransportError(Exception):
    """A fixed diagnostic that never includes a URL or remote response body."""

    def __init__(self, code, *, status_code=None):
        super().__init__(f'Frigate transport: {code}')
        self.code = code
        self.status_code = status_code


def _check_response(response, *args, **kwargs):
    # Requests invokes response hooks before its redirect resolution, including
    # the Response.next preparation done when allow_redirects is False.
    if response.status_code != 200:
        status = response.status_code
        response.close()
        raise FrigateTransportError('http_error', status_code=status)
    encoding = response.headers.get('Content-Encoding', '').strip().lower()
    if encoding not in ('', 'identity'):
        response.close()
        raise FrigateTransportError('content_encoding', status_code=response.status_code)
    return response


class BoundedResponse:
    """A response owned by the transport context; chunks must not escape it."""

    def __init__(self, response, max_bytes):
        self._response = response
        self._max_bytes = max_bytes
        self._consumed = False
        length = response.headers.get('Content-Length')
        self._length = None
        if length is not None:
            if not length.isascii() or not length.isdecimal() or len(length) > 20:
                raise FrigateTransportError('invalid_length', status_code=response.status_code)
            self._length = int(length)
            if self._length > max_bytes:
                raise FrigateTransportError('too_large', status_code=response.status_code)

    @property
    def status_code(self):
        return self._response.status_code

    def iter_chunks(self, chunk_size=65536):
        if self._consumed:
            raise FrigateTransportError('already_consumed', status_code=self.status_code)
        if type(chunk_size) is not int or chunk_size <= 0:
            raise ValueError('chunk_size must be a positive integer')
        self._consumed = True
        size = 0
        try:
            for chunk in self._response.iter_content(chunk_size=chunk_size):
                size += len(chunk)
                if size > self._max_bytes:
                    raise FrigateTransportError('too_large', status_code=self.status_code)
                if chunk:
                    yield chunk
            if self._length is not None and size != self._length:
                raise FrigateTransportError('invalid_length', status_code=self.status_code)
        except requests.exceptions.SSLError:
            raise FrigateTransportError('tls_error', status_code=self.status_code) from None
        except requests.exceptions.Timeout:
            raise FrigateTransportError('timeout', status_code=self.status_code) from None
        except requests.exceptions.RequestException:
            raise FrigateTransportError('connection_error', status_code=self.status_code) from None

    def read(self):
        return b''.join(self.iter_chunks())


@contextmanager
def request(method, url, *, max_bytes, timeout, params=None, data=None, headers=None):
    """Own one session and response; only bounded streaming escapes the boundary.

    The timeout is a Requests connect/read timeout, not a total deadline.
    Exiting without reading is supported for status-only POST operations.
    """
    if method not in ('GET', 'POST'):
        raise ValueError('unsupported method')
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError('max_bytes must be a nonnegative integer or None for status-only requests')
    request_headers = dict(headers or {})
    for key in request_headers:
        if key.lower() == 'accept-encoding':
            raise ValueError('Accept-Encoding is controlled by the transport')
    request_headers['Accept-Encoding'] = 'identity'
    response = None
    with requests.Session() as session:
        session.hooks['response'] = [_check_response]
        try:
            response = session.request(method, url, params=params, data=data,
                                       headers=request_headers, timeout=timeout,
                                       stream=True, allow_redirects=False)
            yield response.status_code if max_bytes is None else BoundedResponse(response, max_bytes)
        except requests.exceptions.SSLError:
            raise FrigateTransportError('tls_error') from None
        except requests.exceptions.Timeout:
            raise FrigateTransportError('timeout') from None
        except requests.exceptions.RequestException:
            raise FrigateTransportError('connection_error') from None
        finally:
            if response is not None:
                response.close()
