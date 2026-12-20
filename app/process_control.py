"""Process lifecycle helpers used by the admin interface."""

import json
import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)
INSTANCE_ID = secrets.token_hex(16)
REPO_ROOT = Path(__file__).resolve().parent.parent
BOOTSTRAP_BYTES = 1024 * 1024
BOOTSTRAP_SECONDS = 5
WEB_READY_SECONDS = 20
WORKER_ENV = {
    'HOME', 'PATH', 'TMPDIR', 'LANG', 'LANGUAGE', 'TZ', 'TZDIR',
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
    'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
    'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'SSL_CERT_FILE', 'SSL_CERT_DIR',
    'WHOSATMYFEEDER_CONFIG',
}
_restart_capability = None
_restart_scheduled = False
_restart_lock = threading.Lock()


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

    def __init__(self, endpoint, generation, core_pid=None):
        self.endpoint = endpoint
        self.generation = generation
        self.pid = None
        self.core_pid = core_pid

    def bind(self):
        self.pid = os.getpid()
        self.endpoint.setblocking(False)

    def available(self):
        try:
            return (self.pid == os.getpid() and self.endpoint.fileno() >= 0
                    and self.core_pid == os.getppid())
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
    global INSTANCE_ID, _restart_capability, _restart_scheduled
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

    def __init__(self):
        self.children = {}
        self.stopping = False
        self.received_signal = None
        self.restart_requested = False
        self.reexec_ready = False
        self.previous_handlers = {}
        self.restart_receiver = self.restart_sender = None
        self.restart_generation = self.web_worker = None
        self.mqtt_worker = None
        self.lifeline = None

    def create_restart_capability(self):
        self.invalidate_restart()
        receiver, sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        receiver.setblocking(False)
        sender.setblocking(False)
        self.restart_receiver, self.restart_sender = receiver, sender
        self.restart_generation = secrets.token_hex(32)
        return RestartCapability(sender, self.restart_generation, os.getpid())

    def register_web_worker(self, process):
        if self.web_worker is not None and self.web_worker is not process:
            self.invalidate_restart()
            raise RuntimeError('Replacing the web worker requires a fresh restart capability')
        self.web_worker = process
        # Only the web worker retains its send endpoint.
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
        if self.web_worker.poll() is not None:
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
            except (ValueError, RecursionError):
                continue
            if (type(message) is dict and set(message) == {'version', 'operation', 'generation'}
                    and type(message['version']) is int and message['version'] == 1
                    and message['operation'] == 'restart'
                    and message['generation'] == self.restart_generation):
                self._request_shutdown(signal.SIGUSR1, None)
                return

    def _request_shutdown(self, signum, frame):
        if signum == signal.SIGUSR1 and self.stopping:
            return
        self.restart_requested = signum == signal.SIGUSR1
        self.stopping = True
        self.received_signal = signum
        # Only after workers, resources and the database lease are closed.
        if self.reexec_ready and not self.restart_requested:
            raise SystemExit(0)

    def __enter__(self):
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1):
            self.previous_handlers[signum] = signal.signal(signum, self._request_shutdown)
        try:
            self.lifeline = os.pipe()
        except OSError:
            self._restore_handlers()
            raise
        return self

    def start(self, role, config, database, *, diagnostics=None, generation=None, grace=10):
        from app.worker_config_snapshot import open_snapshot

        if self.stopping:
            return None
        web = role == 'webui'
        if role not in {'webui', 'mqtt', 'retention'}:
            raise ValueError('Unknown native worker role')
        payload = {'database': str(database)}
        if web:
            payload.update(restart=self.restart_generation, core_pid=os.getpid(),
                           signing_key=os.environ.get('WAMF_SECRET_KEY') or None)
        elif role == 'mqtt':
            payload['generation'] = generation
        try:
            encoded = json.dumps(payload, allow_nan=False).encode()
        except (TypeError, ValueError, RecursionError):
            raise RuntimeError('Invalid native worker bootstrap') from None
        if len(encoded) > BOOTSTRAP_BYTES:
            raise RuntimeError('Native worker bootstrap exceeds size limit')

        env = {key: value for key, value in os.environ.items()
               if key in WORKER_ENV or key.startswith('LC_')}
        if env.get('WHOSATMYFEEDER_CONFIG'):
            env['WHOSATMYFEEDER_CONFIG'] = os.path.abspath(env['WHOSATMYFEEDER_CONFIG'])
        if self.stopping:
            return None
        control, peer = socket.socketpair()
        with control, peer:
            endpoints = [peer.fileno(), self.lifeline[0],
                         diagnostics.fileno() if diagnostics is not None else -1]
            if web:
                endpoints.append(self.restart_sender.fileno())
            if self.stopping:
                return None
            with open_snapshot(config) as (snapshot_fd, snapshot_size):
                if self.stopping:
                    return None
                process = subprocess.Popen(
                    [os.path.abspath(sys.executable), '-I', '-B', str(REPO_ROOT / 'app/native_worker.py'),
                     role, *map(str, (*endpoints, snapshot_fd, snapshot_size))],
                    cwd=REPO_ROOT, stdin=subprocess.DEVNULL, env=env, close_fds=True,
                    pass_fds=tuple(fd for fd in (*endpoints, snapshot_fd) if fd >= 0),
                )
                self.children[process] = grace
            peer.close()
            if web:
                self.register_web_worker(process)
            elif role == 'mqtt':
                self.mqtt_worker = process
            if self.stopping:
                return process
            try:
                control.settimeout(BOOTSTRAP_SECONDS)
                control.sendall(encoded)
                control.shutdown(socket.SHUT_WR)
                if web:
                    self._wait_for_web(control)
            except OSError:
                raise RuntimeError(f'{role} worker bootstrap failed') from None
        return process

    def _wait_for_web(self, control):
        deadline = time.monotonic() + WEB_READY_SECONDS
        control.settimeout(0.1)
        while not self.stopping and time.monotonic() < deadline:
            try:
                if control.recv(1) == b'1':
                    return
                break
            except TimeoutError:
                continue
        if not self.stopping:
            raise RuntimeError('Web worker failed to bind its listener')

    def reap(self, process):
        if process not in self.children:
            raise RuntimeError('Cannot reap an unowned worker')
        exitcode = process.poll()
        if exitcode is None:
            raise RuntimeError('Cannot reap a running worker')
        del self.children[process]
        if process is self.mqtt_worker:
            self.mqtt_worker = None
        return exitcode

    def stop(self):
        self.stopping = True
        self.invalidate_restart()
        started = time.monotonic()
        unresolved = self.mqtt_worker is not None and self.mqtt_worker not in self.children
        clean = True
        for process in tuple(self.children):
            if process is self.mqtt_worker:
                try:
                    if process.poll() is not None:
                        # Account for a crash before shutdown under the same rules as the watchdog.
                        exitcode = self.reap(process)
                        logger.info('Reaped MQTT subprocess that exited before shutdown (code=%s)', exitcode)
                        continue
                except OSError:
                    clean = False
            try:
                process.terminate()
            except OSError:
                clean = False
        killed = []
        for process, grace in sorted(self.children.items(), key=lambda child: child[1]):
            try:
                clean = process.wait(timeout=max(0, started + grace - time.monotonic())) == 0 and clean
            except (subprocess.TimeoutExpired, OSError):
                clean = False
                logger.error('Worker PID %s did not stop; killing it', process.pid)
                try:
                    process.kill()
                except OSError:
                    pass
                killed.append(process)
        deadline = time.monotonic() + 5
        for process in killed:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except (subprocess.TimeoutExpired, OSError):
                unresolved = True
                logger.error('Worker PID %s could not be reaped', process.pid)
        self.children.clear()
        self.mqtt_worker = None
        if unresolved or (self.restart_requested and not clean):
            self.restart_requested = False
            raise RuntimeError('Worker shutdown could not be confirmed; restart refused')

    def _restore_handlers(self):
        for signum, handler in self.previous_handlers.items():
            signal.signal(signum, handler)

    def __exit__(self, *exc):
        try:
            if self.children or self.mqtt_worker is not None or self.restart_receiver is not None:
                self.stop()
        finally:
            for fd in self.lifeline:
                os.close(fd)
            self._restore_handlers()


def configure_worker_signals():
    """Let the parent coordinate Ctrl+C; accept its SIGTERM without delay."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
