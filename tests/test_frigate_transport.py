"""Offline bounded-response tests through real aiohttp session lifetimes."""

import pytest

from app.frigate_transport import FrigateTransportError, read_request, request
from tests.frigate_http_mock import make_wire


@pytest.fixture
def offline(monkeypatch):
    return make_wire(monkeypatch)


@pytest.mark.parametrize('method', ['GET', 'POST'])
@pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
@pytest.mark.parametrize('location', ['/relative', 'https://other.invalid/',
                                      'http://127.0.0.1/', 'http://10.0.0.1/', None])
def test_redirect_is_rejected_before_body_read(offline, method, status, location):
    headers = {} if location is None else {'Location': location}
    mocked, body, sent = offline(status, b'x' * (1024 * 1024), headers)
    with (mocked, pytest.raises(FrigateTransportError) as caught,
          request(method, 'https://user:password@fixture.invalid/prefix', max_bytes=8, timeout=2)):
        pytest.fail('redirect must not be returned')
    assert caught.value.status_code == status
    assert 'password' not in str(caught.value)
    assert body.reads == 0 and body.was_closed
    assert len(sent) == 1
    assert sent[0].headers['Accept-Encoding'] == 'identity'


@pytest.mark.parametrize('headers', [{}, {'Content-Length': '4'},
                                     {'Transfer-Encoding': 'chunked'}])
def test_success_at_limit(offline, headers):
    mocked, body, sent = offline(content=b'abcd', headers=headers)
    with mocked, request('GET', 'http://fixture.invalid/', max_bytes=4, timeout=2) as response:
        assert response.read() == b'abcd'
    assert body.was_closed and len(sent) == 1


@pytest.mark.parametrize('headers', [{}, {'Content-Length': '5'},
                                     {'Content-Length': '3'}, {'Transfer-Encoding': 'chunked'}])
def test_oversized_never_forwards_overflow_chunk(offline, headers):
    mocked, body, _ = offline(content=b'abcde', headers=headers)
    chunks = []
    with (mocked, pytest.raises(FrigateTransportError),
          request('GET', 'http://fixture.invalid/', max_bytes=4, timeout=2) as response):
        chunks.extend(response.iter_chunks(chunk_size=2))
    assert b''.join(chunks) in (b'', b'abcd')
    assert body.was_closed


def test_short_response_is_rejected(offline):
    mocked, body, _ = offline(content=b'ab', headers={'Content-Length': '3'})
    with (mocked, pytest.raises(FrigateTransportError),
          request('GET', 'http://fixture.invalid/', max_bytes=4, timeout=2) as response):
        response.read()
    assert body.was_closed


def test_encoding_rejected_without_read(offline):
    mocked, body, _ = offline(content=b'compressed', headers={'Content-Encoding': 'gzip'})
    with (mocked, pytest.raises(FrigateTransportError, match='content_encoding'),
          request('GET', 'http://fixture.invalid/', max_bytes=4, timeout=2)):
        pass
    assert body.reads == 0 and body.was_closed


def test_read_error_is_safe_and_closes(offline):
    mocked, body, _ = offline(content=b'abc', fail=True)
    with (mocked, pytest.raises(FrigateTransportError) as caught,
          request('GET', 'http://fixture.invalid/', max_bytes=4, timeout=2) as response):
        response.read()
    assert 'PRIVATE' not in str(caught.value)
    assert body.was_closed


def test_post_status_only_does_not_read_body(offline):
    mocked, body, _ = offline(content=b'ignored response')
    with mocked, request('POST', 'http://fixture.invalid/', max_bytes=100, timeout=2) as response:
        assert response.status_code == 200
    assert body.reads == 0 and body.was_closed


@pytest.mark.parametrize('status', [201, 202, 204, 299])
def test_frigate_status_only_keeps_exact_200_default(offline, status):
    mocked, body, _ = offline(status=status, content=b'ignored')
    with mocked, pytest.raises(FrigateTransportError) as caught:
        read_request('POST', 'http://fixture.invalid/', max_bytes=None, timeout=1)
    assert caught.value.status_code == status
    assert body.reads == 0 and body.was_closed


@pytest.mark.parametrize('max_bytes', [None, 4])
def test_frigate_encoding_default_unchanged(offline, max_bytes):
    mocked, body, _ = offline(content=b'gzip', headers={'Content-Encoding': 'gzip'})
    with mocked, pytest.raises(FrigateTransportError, match='content_encoding'):
        read_request('POST', 'http://fixture.invalid/', max_bytes=max_bytes, timeout=1)
    assert body.reads == 0 and body.was_closed


def test_encoding_opt_in_cannot_enable_encoded_body_reads():
    with pytest.raises(ValueError, match='only allowed for status-only'):
        read_request('POST', 'http://unused.invalid/', max_bytes=4, timeout=1,
                     allow_encoded_status=True)


def test_running_caller_loop_rejected_without_unawaited_coroutines():
    import asyncio

    from app.frigate_transport import read_request

    async def caller():
        with pytest.raises(RuntimeError, match='running event loop'):
            read_request('GET', 'http://unused.invalid', max_bytes=1, timeout=1)
        with (pytest.raises(RuntimeError, match='running event loop'),
              request('GET', 'http://unused.invalid', max_bytes=1, timeout=1)):
            pytest.fail('cannot enter a nested loop')

    asyncio.run(caller())


@pytest.fixture
def operation_loop():
    import asyncio

    from app.frigate_transport import _StreamingOperations

    errors = []
    with asyncio.Runner() as runner:
        loop = runner.get_loop()
        loop.set_exception_handler(lambda loop, context: errors.append(context))
        operations = _StreamingOperations(runner)
        try:
            yield operations, loop
        finally:
            operations.restore()
        assert not asyncio.all_tasks(loop)
    assert errors == []


def test_operation_owner_retains_runner_context_without_retaining_results(operation_loop):
    from contextvars import ContextVar

    operations, _ = operation_loop
    marker = ContextVar('transport_operation_marker', default='original')

    async def change():
        marker.set('request-local')
        return b'first'

    async def inspect():
        return marker.get()

    assert operations.run(change()) == b'first'
    token = marker.set('caller-local')
    try:
        assert operations.run(inspect()) == 'request-local'
        assert operations.task is None
        assert operations.operation is None
    finally:
        marker.reset(token)


@pytest.mark.parametrize('outcome', ['success', 'connection_error', 'cancelled'])
def test_interrupt_after_operation_completion_retrieves_outcome(operation_loop, caplog, outcome):
    import asyncio

    operations, loop = operation_loop
    primary = SystemExit(23)
    tasks = []

    def interrupt():
        raise primary

    async def operation():
        tasks.append(asyncio.current_task())
        loop.call_soon(interrupt)
        if outcome == 'connection_error':
            raise FrigateTransportError('connection_error')
        if outcome == 'cancelled':
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        return b'completed'

    with pytest.raises(SystemExit) as caught:
        operations.run(operation())
    assert caught.value is primary
    assert tasks[0].done()
    if outcome == 'connection_error':
        assert 'code=connection_error' in caplog.text
        assert any('operation failed' in note for note in primary.__notes__)
    else:
        assert 'operation failed' not in caplog.text


def test_interrupt_before_first_step_closes_unstarted_awaitable(operation_loop):
    operations, loop = operation_loop
    entered = []
    primary = KeyboardInterrupt()

    def interrupt():
        raise primary

    async def operation():
        entered.append(True)

    awaitable = operation()
    loop.call_soon(interrupt)
    with pytest.raises(KeyboardInterrupt) as caught:
        operations.run(awaitable)
    assert caught.value is primary
    assert entered == []
    assert awaitable.cr_frame is None


def test_interrupt_during_cancellation_cleanup_preserves_first_interrupt(operation_loop, caplog):
    import asyncio

    operations, loop = operation_loop
    primary, second = SystemExit(7), KeyboardInterrupt()
    finished, tasks = [], []

    def interrupt(error):
        raise error

    async def operation():
        tasks.append(asyncio.current_task())
        loop.call_soon(interrupt, primary)
        try:
            await loop.create_future()
        finally:
            loop.call_soon(interrupt, second)
            try:
                await asyncio.sleep(0)
            finally:
                finished.append(True)

    with pytest.raises(SystemExit) as caught:
        operations.run(operation())
    assert caught.value is primary
    assert finished == [True]
    assert tasks[0].done() and tasks[0].cancelled()
    assert 'repeated interrupt' in caplog.text


def test_cancelled_operation_reports_a_racing_connection_failure(operation_loop, caplog):
    import asyncio

    operations, loop = operation_loop
    primary = SystemExit(0)
    tasks = []

    def interrupt():
        raise primary

    async def operation():
        tasks.append(asyncio.current_task())
        loop.call_soon(interrupt)
        try:
            await loop.create_future()
        except asyncio.CancelledError:
            raise FrigateTransportError('connection_error') from None

    with pytest.raises(SystemExit) as caught:
        operations.run(operation())
    assert caught.value is primary
    assert tasks[0].done() and not tasks[0].cancelled()
    assert 'code=connection_error' in caplog.text


def test_repeated_cancellation_keeps_native_cancellation_classification(operation_loop):
    import asyncio

    from app.frigate_transport import _run_sync

    operations, loop = operation_loop
    tasks, finished = [], []

    async def operation():
        task = asyncio.current_task()
        tasks.append(task)
        loop.call_soon(task.cancel)
        loop.call_soon(task.cancel)
        try:
            await loop.create_future()
        finally:
            finished.append(True)

    with pytest.raises(FrigateTransportError) as caught:
        _run_sync(operations.run, operation())
    assert caught.value.code == 'cancelled'
    assert tasks[0].cancelled() and finished == [True]


def test_delayed_cancellation_gets_a_bounded_final_delivery(operation_loop, monkeypatch, caplog):
    import asyncio
    import time

    from app import frigate_transport as transport

    operations, loop = operation_loop
    monkeypatch.setattr(transport, '_STREAM_CLEANUP_SECONDS', .02)
    tasks = []
    primary = SystemExit(0)

    def interrupt():
        raise primary

    async def operation():
        tasks.append(asyncio.current_task())
        loop.call_soon(interrupt)
        try:
            await loop.create_future()
        except asyncio.CancelledError:
            await loop.create_future()  # The final delivery must end this wait.

    started = time.monotonic()
    with pytest.raises(SystemExit) as caught:
        operations.run(operation())
    assert caught.value is primary
    assert .015 <= time.monotonic() - started < .5
    assert tasks[0].cancelled()
    assert 'exceeded cancellation grace' in caplog.text


def test_response_cleanup_has_its_own_bound(operation_loop, monkeypatch):
    import time

    from app import frigate_transport as transport

    operations, loop = operation_loop
    monkeypatch.setattr(transport, '_STREAM_CLEANUP_SECONDS', .02)
    finished = []

    async def cleanup():
        try:
            await loop.create_future()
        finally:
            finished.append(True)

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        operations.run(cleanup(), cleanup=True)
    assert time.monotonic() - started < .5
    assert finished == [True]


@pytest.mark.parametrize('primary_kind', ['interrupt', 'caller_error', 'none'])
def test_independent_resource_cleanup_preserves_primary_and_reports_secondary(offline, monkeypatch, caplog, primary_kind):
    from app import frigate_transport as transport

    mocked, body, _ = offline(content=b'body')
    real_close = body.close
    resolver = transport.aiohttp.AsyncResolver()
    resolver.close.side_effect = RuntimeError('PRIVATE resolver detail')

    def broken_close():
        real_close()
        raise OSError('PRIVATE response detail')

    monkeypatch.setattr(body, 'close', broken_close)
    primary = SystemExit(9) if primary_kind == 'interrupt' else ValueError('caller problem')
    expected = OSError if primary_kind == 'none' else type(primary)
    with (mocked, pytest.raises(expected) as caught,
          request('GET', 'http://fixture.invalid/', max_bytes=20, timeout=1)):
        if primary_kind != 'none':
            raise primary
    if primary_kind != 'none':
        assert caught.value is primary
    assert body.was_closed
    resolver.close.assert_awaited_once()
    assert all(session.closed for session in offline.sessions)
    assert 'PRIVATE' not in caplog.text
    assert 'RuntimeError' in caplog.text
    if primary_kind != 'none':
        assert 'OSError' in caplog.text


def test_entry_validation_failure_is_not_replaced_by_close_error(offline, monkeypatch, caplog):
    mocked, body, _ = offline(content=b'too large', headers={'Content-Length': '9'})
    real_close = body.close

    def broken_close():
        real_close()
        raise OSError('PRIVATE')

    monkeypatch.setattr(body, 'close', broken_close)
    with (mocked, pytest.raises(FrigateTransportError) as caught,
          request('GET', 'http://fixture.invalid/', max_bytes=4, timeout=1)):
        pytest.fail('oversized response entered')
    assert caught.value.code == 'too_large'
    assert body.was_closed and all(session.closed for session in offline.sessions)
    assert 'OSError' in caplog.text and 'PRIVATE' not in caplog.text


def test_operation_factory_delegates_and_restores_existing_factory():
    import asyncio

    from app.frigate_transport import _StreamingOperations

    made = []
    with asyncio.Runner() as runner:
        loop = runner.get_loop()

        def factory(loop, coro, **kwargs):
            task = asyncio.Task(coro, loop=loop, **kwargs)
            made.append(task)
            return task

        loop.set_task_factory(factory)
        owner = _StreamingOperations(runner)
        try:
            async def operation():
                return 'ok'
            assert owner.run(operation()) == 'ok'
        finally:
            owner.restore()
        assert loop.get_task_factory() is factory
        assert made and all(task.done() for task in made)


@pytest.mark.parametrize('interrupt_type', [SystemExit, KeyboardInterrupt])
def test_new_termination_during_cleanup_is_not_swallowed_by_caller_error(offline, monkeypatch, caplog, interrupt_type):
    mocked, body, _ = offline(content=b'body')
    real_close = body.close
    interrupt = interrupt_type()

    def interrupted_close():
        real_close()
        raise interrupt

    monkeypatch.setattr(body, 'close', interrupted_close)
    with (mocked, pytest.raises(interrupt_type) as caught,
          request('GET', 'http://fixture.invalid/', max_bytes=20, timeout=1)):
        raise FrigateTransportError('connection_error')
    assert caught.value is interrupt
    assert body.was_closed and all(session.closed for session in offline.sessions)
    assert 'code=connection_error' in caplog.text


def test_secondary_interrupt_cannot_replace_original_termination(offline, monkeypatch, caplog):
    mocked, body, _ = offline(content=b'body')
    real_close = body.close
    primary = SystemExit(17)

    def interrupted_close():
        real_close()
        raise KeyboardInterrupt()

    monkeypatch.setattr(body, 'close', interrupted_close)
    with (mocked, pytest.raises(SystemExit) as caught,
          request('GET', 'http://fixture.invalid/', max_bytes=20, timeout=1)):
        raise primary
    assert caught.value is primary
    assert body.was_closed and all(session.closed for session in offline.sessions)
    assert 'KeyboardInterrupt' in caplog.text


def test_interrupt_in_response_cleanup_is_settled_before_runner_exit(operation_loop):
    import asyncio

    operations, loop = operation_loop
    finished, tasks = [], []
    primary = SystemExit(3)

    def interrupt():
        raise primary

    async def cleanup():
        tasks.append(asyncio.current_task())
        loop.call_soon(interrupt)
        try:
            await loop.create_future()
        finally:
            finished.append(True)

    with pytest.raises(SystemExit) as caught:
        operations.run(cleanup(), cleanup=True)
    assert caught.value is primary
    assert finished == [True] and tasks[0].cancelled()


def test_cancellation_during_async_resource_close_is_not_swallowed():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.frigate_transport import _close_async_resource

    primary = FrigateTransportError('connection_error')
    resource = SimpleNamespace(close=AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_close_async_resource(resource, 'test cleanup', type(primary), primary, None))
    resource.close.assert_awaited_once()


def test_factory_failure_closes_unstarted_operation():
    import asyncio

    from app.frigate_transport import _StreamingOperations

    with asyncio.Runner() as runner:
        loop = runner.get_loop()

        def failed_factory(*args, **kwargs):
            raise RuntimeError('factory fault')

        loop.set_task_factory(failed_factory)
        operations = _StreamingOperations(runner)
        try:
            async def operation():
                pytest.fail('unstarted operation ran')
            awaitable = operation()
            with pytest.raises(RuntimeError, match='factory fault'):
                operations.run(awaitable)
            assert awaitable.cr_frame is None
            assert not asyncio.all_tasks(loop)
        finally:
            operations.restore()
            loop.set_task_factory(None)  # Permit standard Runner shutdown tasks.


def test_loop_cleanup_error_is_reported_without_replacing_primary(offline, monkeypatch, caplog):
    import asyncio

    mocked, body, _ = offline(content=b'body')
    real_close = asyncio.Runner.close
    primary = SystemExit(13)

    def broken_close(self):
        real_close(self)
        raise OSError('PRIVATE loop cleanup detail')

    monkeypatch.setattr(asyncio.Runner, 'close', broken_close)
    with (mocked, pytest.raises(SystemExit) as caught,
          request('GET', 'http://fixture.invalid/', max_bytes=20, timeout=1)):
        raise primary
    assert caught.value is primary
    assert body.was_closed and all(session.closed for session in offline.sessions)
    assert 'loop cleanup failed: OSError' in caplog.text
    assert 'PRIVATE' not in caplog.text
