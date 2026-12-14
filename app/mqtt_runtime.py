"""Ephemeral production-consumer diagnostics owned by the native supervisor.

One manager-hosted store serializes small snapshot replacements. A killed MQTT
worker cannot hold its lock: the lock belongs to the manager's server thread.
The supervisor owns generation changes and withdrawal; workers can update only
their current generation. Only loaded-classifier identity/path/hash is added;
no settings, payloads, exceptions or broker addresses cross this boundary.
Readers receive frozen ordinary data, never a proxy.

Freshness is lifecycle based, not an event/heartbeat timeout. A quiet topic is
healthy. The supervisor watchdog detects an exited worker on its normal 0.5-second
check cycle, including SIGKILL. Lifecycle diagnostic RPCs have separate bounded
control children; manager failure reads unknown and write failures never
interrupt MQTT processing. The manager is
closed after all workers are joined and before supervisor re-exec.

Create this parent-owned boundary before starting application workers/threads.
The native supervisor already does so: classifier initialization and its native
LiteRT/XNNPACK threads belong exclusively to the explicitly spawned MQTT child.
The native restart boundary hands the resource tracker's owned child identity
to the replacement interpreter for bounded reaping before new workers start.
"""

import logging
import os
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from multiprocessing import ProcessError
from multiprocessing.connection import Client
from multiprocessing.managers import BaseManager, State, dispatch
from tempfile import TemporaryDirectory
from threading import Lock

from app.classifier_runtime import ClassifierRuntimeSnapshot
from app.process_control import APPLICATION_CONTEXT, initialize_worker
from app.review_runtime import ISSUE_CODES, ReviewRuntimeSnapshot

logger = logging.getLogger(__name__)
CONTROL_RPC_TIMEOUT = 2.0
CONTROL_KILL_TIMEOUT = 1.0
MANAGER_TERM_TIMEOUT = 1.0


def _diagnostic_control(operation, address, authkey, store, generation):
    """Disposable spawn child owns every potentially blocking transport step."""
    initialize_worker('diagnostics-control')
    if operation == 'stop':
        store.stop(generation)
    elif operation == 'begin':
        store.begin(generation)
    else:
        # Match BaseManager's shutdown protocol, but never run its unbounded
        # Client/authentication/dispatch in the supervisor. dispatch is a
        # CPython implementation API tested on both supported interpreters.
        with Client(address, authkey=authkey) as connection:
            dispatch(connection, None, 'shutdown')


def _bounded_control(operation, manager, store=None, generation=None):
    process = APPLICATION_CONTEXT.Process(
        target=_diagnostic_control,
        args=(operation, manager.address, bytes(manager._authkey), store, generation))
    try:
        process.start()
        process.join(timeout=CONTROL_RPC_TIMEOUT)
        if process.exitcode is None:
            logger.warning('Diagnostics %s exceeded its %.1f-second RPC deadline',
                           operation, CONTROL_RPC_TIMEOUT)
            process.kill()
            process.join(timeout=CONTROL_KILL_TIMEOUT)
        if process.exitcode is None:
            raise RuntimeError('Diagnostics control child did not terminate; restart refused')
        return process.exitcode == 0
    finally:
        # Also own partial startup and exceptions during join/observation.
        if process.pid is not None:
            if process.exitcode is None:
                process.kill()
                process.join(timeout=CONTROL_KILL_TIMEOUT)
            if process.exitcode is None:
                raise RuntimeError('Diagnostics control child remains unresolved')
            process.close()


def _now():
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class MqttRuntimeSnapshot:
    """UTC receipt/transition times, with lifecycle authority over freshness.

    ``last_connected_at`` records accepted CONNACK (transport acceptance).
    ``connection_state=connected`` requires the matching successful SUBACK.
    A rejected SUBACK leaves transport accepted but state subscribing/failed.
    Reconnecting clears subscription readiness until a fresh CONNACK/SUBACK.
    Stopped snapshots preserve that generation's history for inspection, but
    are never current/operational. Beginning a generation clears all history.
    """

    worker_generation: str | None = None
    worker_started_at: str | None = None
    connection_state: str = "unknown"
    subscription_state: str = "unknown"
    last_connected_at: str | None = None
    last_disconnected_at: str | None = None
    last_disconnect_reason: str | None = None
    last_disconnect_code: int | None = None
    reason_code: str | None = "worker_not_started"
    last_event_message_at: str | None = None
    updated_at: str | None = None
    is_current: bool = False
    classifier: ClassifierRuntimeSnapshot = field(default_factory=ClassifierRuntimeSnapshot)
    review_subscription_state: str = 'unknown'
    last_review_message_at: str | None = None
    review_issue_count: int = 0
    review_last_issue: str | None = None
    reviews: ReviewRuntimeSnapshot = field(default_factory=ReviewRuntimeSnapshot)

    @property
    def is_operational(self):
        return (
            self.is_current and self.connection_state == "connected"
            and self.subscription_state == "subscribed"
        )


def _wire_code(reason):
    # Paho VERSION2 ReasonCode.value is a protocol byte. Never stringify input.
    value = getattr(reason, "value", None)
    return value if type(value) is int and 0 <= value <= 255 else None


class _RuntimeStore:
    """Lives only in the explicitly owned manager, not in Flask or the worker."""

    def __init__(self):
        self._lock = Lock()
        self._snapshot = MqttRuntimeSnapshot(updated_at=_now())

    def read(self):
        with self._lock:
            return self._snapshot

    def begin(self, generation=None):
        with self._lock:
            if generation is None:
                generation = uuid.uuid4().hex
            self._snapshot = MqttRuntimeSnapshot(
                worker_generation=generation, connection_state="starting",
                reason_code=None, updated_at=_now(), is_current=True,
                classifier=ClassifierRuntimeSnapshot(state="starting"),
            )
            return generation

    def stop(self, generation):
        with self._lock:
            if self._snapshot.worker_generation == generation:
                self._snapshot = replace(
                    self._snapshot, connection_state="stopped",
                    subscription_state="unknown", reason_code="worker_stopped",
                    is_current=False, updated_at=_now(),
                    classifier=ClassifierRuntimeSnapshot(state="stopped"),
                    review_subscription_state='unknown',
                    reviews=replace(self._snapshot.reviews, worker_state='stopped'),
                )

    def record_classifier(self, generation, classifier):
        with self._lock:
            if (self._snapshot.worker_generation == generation and self._snapshot.is_current
                    and isinstance(classifier, ClassifierRuntimeSnapshot)):
                self._snapshot = replace(self._snapshot, classifier=classifier, updated_at=_now())

    def record_reviews(self, generation, snapshot):
        with self._lock:
            if (self._snapshot.worker_generation == generation and self._snapshot.is_current
                    and isinstance(snapshot, ReviewRuntimeSnapshot) and snapshot.valid()):
                self._snapshot = replace(self._snapshot, reviews=snapshot, updated_at=_now())

    def review_issue(self, generation, code):
        with self._lock:
            if (self._snapshot.worker_generation == generation and self._snapshot.is_current
                    and code in ISSUE_CODES):
                self._snapshot = replace(self._snapshot, review_last_issue=code,
                                         review_issue_count=min(self._snapshot.review_issue_count + 1, 2147483647),
                                         updated_at=_now())

    def record(self, generation, action, wire_code):
        with self._lock:
            state = self._snapshot
            if state.worker_generation != generation or not state.is_current:
                return
            now = _now()
            changes = {"updated_at": now}
            if action == "started":
                changes["worker_started_at"] = now
            elif action == "connack_accepted":
                changes.update(
                    connection_state="subscribing", subscription_state="pending",
                    last_connected_at=now, reason_code=None,
                    review_subscription_state='pending',
                )
            elif action == "connack_rejected":
                changes.update(
                    connection_state="disconnected", subscription_state="unknown",
                    reason_code="auth_rejected" if wire_code in (134, 135) else "connection_rejected",
                    review_subscription_state='unknown',
                )
            elif action == "subscribed":
                changes.update(
                    connection_state="connected", subscription_state="subscribed", reason_code=None,
                )
            elif action == "subscription_failed":
                changes.update(
                    connection_state="subscribing", subscription_state="failed",
                    reason_code="subscription_rejected",
                )
            elif action == "disconnect":
                expected = wire_code == 0
                reason = "expected_disconnect" if expected else "unexpected_disconnect"
                changes.update(
                    connection_state="disconnected" if expected else "reconnecting",
                    subscription_state="unknown", last_disconnected_at=now,
                    last_disconnect_code=wire_code, last_disconnect_reason=reason,
                    reason_code=reason,
                    review_subscription_state='unknown',
                )
            elif action == 'reviews_subscribed':
                changes['review_subscription_state'] = 'subscribed'
            elif action == 'reviews_subscription_failed':
                changes['review_subscription_state'] = 'failed'
            elif action == 'review_received':
                changes['last_review_message_at'] = now
            elif action == "event_received":
                changes["last_event_message_at"] = now
            else:
                return
            self._snapshot = replace(state, **changes)


class _RuntimeManager(BaseManager):
    pass


_RuntimeManager.register("MqttRuntimeStore", _RuntimeStore)


class MqttRuntimeReader:
    def __init__(self, store):
        self._store = store


def get_mqtt_runtime_status(reader):
    """Return an immutable safe copy; no broker request or timestamp inference."""
    if reader is None:
        return MqttRuntimeSnapshot()
    try:
        return reader._store.read()
    except (EOFError, OSError, RuntimeError, AttributeError, TypeError, ValueError, ProcessError):
        return MqttRuntimeSnapshot(reason_code="diagnostics_unavailable")


class MqttRuntimeWriter(MqttRuntimeReader):
    def __init__(self, store, generation):
        super().__init__(store)
        self.generation = generation

    def record(self, action, reason=None):
        try:
            self._store.record(self.generation, action, _wire_code(reason))
        except (EOFError, OSError, RuntimeError, AttributeError, TypeError, ValueError, ProcessError):
            return  # Observations must never change production processing.

    def record_classifier(self, classifier):
        try:
            self._store.record_classifier(self.generation, classifier)
        except (EOFError, OSError, RuntimeError):
            return  # Diagnostic transport failure must not interrupt inference.

    def record_reviews(self, snapshot):
        try:
            self._store.record_reviews(self.generation, snapshot)
        except (EOFError, OSError, RuntimeError, AttributeError, TypeError, ValueError, ProcessError):
            return

    def review_issue(self, code):
        try:
            self._store.review_issue(self.generation, code)
        except (EOFError, OSError, RuntimeError, AttributeError, TypeError, ValueError, ProcessError):
            return


class MqttRuntimeDiagnostics:
    """Parent-only owner. Pass reader/writer handles explicitly to children."""

    def __init__(self):
        self._owner_pid = os.getpid()
        self._closed = False
        # Own the socket directory in the supervisor so forced termination
        # cannot strand the manager's listener pathname or temporary directory.
        self._directory = TemporaryDirectory(prefix='wamf-diagnostics-')
        self._manager = _RuntimeManager(
            address=os.path.join(self._directory.name, 'manager.sock'),
            ctx=APPLICATION_CONTEXT, shutdown_timeout=1.0)
        try:
            self._manager.start(initializer=initialize_worker, initargs=('diagnostics',))
            self._store = self._manager.MqttRuntimeStore()
        except Exception:
            self.close()
            raise
        self.reader = MqttRuntimeReader(self._store)

    def begin_worker(self):
        self._assert_owner()
        if self._closed:
            raise RuntimeError('Diagnostics manager is closed')
        # The supervisor chooses the observational generation; confirmation
        # still occurs in the store. A stalled watchdog replacement must reach
        # supervisor cleanup rather than blocking on a synchronous proxy RPC.
        generation = uuid.uuid4().hex
        if not _bounded_control('begin', self._manager, self._store, generation):
            raise RuntimeError('Could not initialise diagnostics worker generation')
        return MqttRuntimeWriter(self._store, generation)

    def _assert_owner(self):
        if os.getpid() != self._owner_pid:
            raise RuntimeError('Only the diagnostics owner may control its manager')

    def stop_worker(self, writer):
        self._assert_owner()
        if self._closed:
            return
        if not _bounded_control('stop', self._manager, self._store, writer.generation):
            logger.warning('Could not withdraw diagnostics worker generation')

    def close(self):
        self._assert_owner()
        if self._closed:
            return
        # BaseManager exposes no public Process handle or bounded shutdown RPC.
        # Isolate its stable CPython ownership/finalizer state here. Never use
        # numeric PIDs to signal or reap: Process enforces creator ownership.
        process = getattr(self._manager, '_process', None)
        shutdown = getattr(self._manager, 'shutdown', None)
        if shutdown is not None:
            shutdown.cancel()
        self._manager._state.value = State.SHUTDOWN
        if process is None or process.pid is None:
            self._directory.cleanup()
            self._closed = True
            return
        errors = []

        def attempt(operation, action):
            try:
                return action()
            except Exception as error:
                logger.exception('Diagnostics manager cleanup failed: %s', operation)
                errors.append(error)

        if process.exitcode is None:
            graceful = attempt('shutdown control', lambda: _bounded_control('shutdown', self._manager))
            if not graceful:
                logger.warning('Graceful diagnostics manager shutdown failed')
            attempt('graceful join', lambda: process.join(timeout=MANAGER_TERM_TIMEOUT))
            if process.exitcode is None:
                logger.warning('Terminating unresponsive owned diagnostics manager')
                attempt('terminate', process.terminate)
                attempt('terminate join', lambda: process.join(timeout=MANAGER_TERM_TIMEOUT))
            if process.exitcode is None:
                logger.warning('Killing unresponsive owned diagnostics manager')
                attempt('kill', process.kill)
                attempt('kill join', lambda: process.join(timeout=MANAGER_TERM_TIMEOUT))
        else:
            attempt('reap', lambda: process.join(timeout=0))
        if process.exitcode is None:
            errors.append(RuntimeError('Diagnostics manager did not terminate; restart refused'))
        else:
            attempt('socket directory removal', self._directory.cleanup)
            self._closed = not errors
        if errors:
            raise RuntimeError('Diagnostics manager cleanup failed; restart refused') from ExceptionGroup(
                'Diagnostics cleanup failures', errors)
