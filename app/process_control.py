"""Process lifecycle helpers used by the admin interface."""

import json
import logging
import multiprocessing
import os
import secrets
import signal
import socket
import sys
import threading
import time

logger = logging.getLogger(__name__)
INSTANCE_ID = secrets.token_hex(16)
APPLICATION_CONTEXT = multiprocessing.get_context('spawn')
PARENT_DEATH_GRACE_SECONDS = 35
_restart_capability = None
_restart_scheduled = False
_restart_lock = threading.Lock()
_parent_monitor = None


def get_instance_id():
    return INSTANCE_ID


def _unique_message(pairs):
    message = {}
    for key, value in pairs:
        if key in message:
            raise ValueError('Duplicate restart field')
        message[key] = value
    return message


class RestartCapability:
    """Private datagram endpoint: a bounded message cannot leave a partial frame."""

    def __init__(self, endpoint, generation):
        self.endpoint = endpoint
        self.generation = generation
        self.pid = None
        self.parent = None

    def bind(self):
        self.pid = os.getpid()
        self.parent = multiprocessing.parent_process()
        self.endpoint.setblocking(False)

    def available(self):
        try:
            return (self.pid == os.getpid() and self.endpoint.fileno() >= 0
                    and self.parent is not None and self.parent.is_alive())
        except (OSError, ValueError):
            return False

    def request(self):
        if not self.available():
            return False
        payload = json.dumps({'version': 1, 'operation': 'restart',
                              'generation': self.generation}).encode()
        try:
            return self.endpoint.send(payload) == len(payload)
        except OSError:
            return False

    def close(self):
        self.endpoint.close()


def initialize_worker(role, restart_capability=None):
    global INSTANCE_ID, _restart_capability, _restart_scheduled, _parent_monitor
    if role != 'webui' and restart_capability is not None:
        raise RuntimeError('Restart capability is restricted to the web worker')
    configure_worker_signals()
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s [%(name)s] %(message)s')
    if role == 'webui':
        INSTANCE_ID = secrets.token_hex(16)
        _restart_scheduled = False
        if _restart_capability is not None:
            _restart_capability.close()
        _restart_capability = restart_capability
        if restart_capability is not None:
            restart_capability.bind()
    parent = multiprocessing.parent_process()
    if parent is not None and _parent_monitor is None:
        from multiprocessing.connection import wait

        def watch_parent():
            wait([parent.sentinel])
            # Only signal this process, never a stored numeric parent PID.
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(PARENT_DEATH_GRACE_SECONDS)
            # A parentless worker cannot retain resources indefinitely if its
            # cooperative TERM cleanup stalls. This exits only our own process.
            os._exit(1)

        _parent_monitor = threading.Thread(target=watch_parent, name='wamf-parent-monitor', daemon=True)
        _parent_monitor.start()


def native_restart_available():
    return _restart_capability is not None and _restart_capability.available()


def schedule_restart(delay=1.0):
    """Request one parent re-exec after the HTTP response can complete."""
    global _restart_scheduled
    if not native_restart_available():
        raise RuntimeError('Restart requires the native WAMF parent process.')
    def request_restart(capability):
        global _restart_scheduled
        time.sleep(max(0, min(delay, 5)))
        if not capability.request():
            logger.warning('Restart request channel is unavailable')
            with _restart_lock:
                if _restart_capability is capability:
                    _restart_scheduled = False

    # Keep publication and thread startup atomic to concurrent request callers.
    with _restart_lock:
        if _restart_scheduled:
            return
        capability = _restart_capability
        _restart_scheduled = True
        try:
            threading.Thread(
                target=lambda: request_restart(capability),
                name="wamf-restart",
                daemon=True,
            ).start()
        except Exception:
            if _restart_capability is capability:
                _restart_scheduled = False
            logger.exception('Could not schedule restart request')
            raise


def reexec_application():
    """Replace the parent, retaining its interpreter, invocation, PID and env."""
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])


class WorkerSupervisor:
    """Own worker lifetime, including startup failures and parent-only signals."""

    def __init__(self, process_factory, *, on_workers_stopped=None, restart_context=None):
        self.process_factory = process_factory
        self.children = []
        self.stopping = False
        self.received_signal = None
        self.restart_requested = False
        self.children_joined = False
        self.cleanup_errors = []
        self.owner_pid = os.getpid()
        self.previous_handlers = {}
        self.shutdown_grace_seconds = {}
        self.exit_callbacks = {}
        self.on_workers_stopped = on_workers_stopped
        self.restart_context = restart_context
        self.restart_receiver = None
        self.restart_sender = None
        self.restart_generation = None
        self.web_worker = None

    def create_restart_capability(self):
        self.invalidate_restart()
        receiver, sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        receiver.setblocking(False)
        sender.setblocking(False)
        self.restart_receiver, self.restart_sender = receiver, sender
        self.restart_generation = secrets.token_hex(32)
        return RestartCapability(sender, self.restart_generation)

    def register_web_worker(self, process):
        if self.web_worker is not None and self.web_worker is not process:
            self.invalidate_restart()
            raise RuntimeError('Replacing the web worker requires a fresh restart capability')
        self.web_worker = process
        # spawn has duplicated the capability. Parent must not retain its end.
        if self.restart_sender is not None:
            self.restart_sender.close()
            self.restart_sender = None

    def invalidate_restart(self):
        for endpoint in (self.restart_receiver, self.restart_sender):
            if endpoint is not None:
                endpoint.close()
        self.restart_receiver = self.restart_sender = None
        self.restart_generation = None
        self.web_worker = None

    def poll_restart(self):
        if self.stopping or self.restart_receiver is None or self.web_worker is None:
            return
        if self.web_worker.exitcode is not None:
            self.invalidate_restart()
            return
        for _ in range(8):
            try:
                payload = self.restart_receiver.recv(513)
            except BlockingIOError:
                return
            except OSError:
                self.invalidate_restart()
                return
            if len(payload) > 512:
                continue
            try:
                message = json.loads(payload, object_pairs_hook=_unique_message)
            except (ValueError, UnicodeError):
                continue
            if (type(message) is dict and set(message) == {'version', 'operation', 'generation'}
                    and type(message['version']) is int and message['version'] == 1
                    and message['operation'] == 'restart'
                    and message['generation'] == self.restart_generation):
                self._request_shutdown(signal.SIGUSR1, None)
                return

    def _request_shutdown(self, signum, frame):
        # Only the owning supervisor may change its lifecycle state. A copied
        # handler must never clean up sibling processes.
        if os.getpid() != self.owner_pid:
            if signum == signal.SIGTERM:
                # Before multiprocessing's child bootstrap, unwinding could
                # run the parent's inherited cleanup against sibling PIDs.
                os._exit(0)
            return
        if signum == signal.SIGUSR1:
            if self.stopping:
                return
            self.restart_requested = True
        else:
            # An operator stop always wins over a queued admin restart.
            self.restart_requested = False
        self.stopping = True
        self.received_signal = signum
        self.restart_generation = None
        if signum != signal.SIGUSR1 and self.children_joined:
            # Cancel even a stop arriving between the final restart check and
            # execv. At this point exiting cannot leave any owned child behind.
            raise SystemExit(0)

    def __enter__(self):
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1):
            self.previous_handlers[signum] = signal.signal(
                signum, self._request_shutdown
            )
        return self

    def start(self, target, *, args=(), shutdown_grace_seconds=None, on_exit=None):
        if self.stopping:
            return None
        process = self.process_factory(target=target, args=args)
        # Register before start: a signal during fork must not leave an
        # untracked child. The signal handler only sets a flag in the parent.
        self.children.append(process)
        if on_exit is not None:
            self.exit_callbacks[id(process)] = on_exit
        if shutdown_grace_seconds is not None:
            self.shutdown_grace_seconds[id(process)] = shutdown_grace_seconds
        process.start()
        return process

    def reap(self, process):
        process.join(timeout=5)
        if process.exitcode is None:
            raise RuntimeError('Exited worker could not be reaped')
        self._notify_exit(process)
        self.children.remove(process)
        self.shutdown_grace_seconds.pop(id(process), None)

    def _notify_exit(self, process):
        callback = self.exit_callbacks.pop(id(process), None)
        if callback is not None:
            callback()

    def _close_resources(self):
        callback = self.on_workers_stopped
        self.on_workers_stopped = None
        if callback is not None:
            callback()

    def __exit__(self, exc_type, exc_value, traceback):
        self.stopping = True

        def attempt(operation, action):
            try:
                action()
            except Exception as error:
                self.cleanup_errors.append((operation, error))
                logger.exception('Supervisor cleanup failed: %s', operation)

        try:
            attempt('restart invalidation', self.invalidate_restart)
            # Essential termination precedes observational callbacks. Failure
            # for one child must never skip another child's cleanup.
            for process in self.children:
                def terminate(process=process):
                    if process.pid is not None and process.is_alive():
                        process.terminate()
                attempt('worker termination', terminate)
            for process in self.children:
                attempt('worker exit callback', lambda process=process: self._notify_exit(process))
            for process in self.children:
                if process.pid is None:
                    continue
                grace = self.shutdown_grace_seconds.get(id(process), 10)
                attempt('worker join', lambda process=process, grace=grace: process.join(timeout=grace))
                if process.exitcode is None:
                    logger.error('Worker PID %s did not stop; killing it', process.pid)
                    attempt('worker kill', process.kill)
                    attempt('worker kill join', lambda process=process: process.join(timeout=5))
                    if process.exitcode is None:
                        error = RuntimeError('Worker did not terminate; restart refused')
                        self.cleanup_errors.append(('worker termination verification', error))
                        logger.error('%s (PID %s)', error, process.pid)
            attempt('owned resource close', self._close_resources)
            if self.cleanup_errors:
                detail = '; '.join(f'{name}: {error}' for name, error in self.cleanup_errors)
                raise RuntimeError(f'Supervisor cleanup failed; restart refused: {detail}') from ExceptionGroup(
                    'Individual cleanup failures', [error for _, error in self.cleanup_errors])
            # A repeated stop may only exit immediately once resources as well
            # as workers have been confirmed cleaned up.
            self.children_joined = True
            if exc_type is None and self.restart_requested:
                logger.info("All child processes joined; re-executing WAMF")
                if self.restart_context is None:
                    reexec_application()
                else:
                    with self.restart_context():
                        reexec_application()
        finally:
            try:
                attempt('restart invalidation', self.invalidate_restart)
            finally:
                for signum, handler in self.previous_handlers.items():
                    signal.signal(signum, handler)


def configure_worker_signals():
    """Let the parent coordinate Ctrl+C; accept its SIGTERM without delay."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
