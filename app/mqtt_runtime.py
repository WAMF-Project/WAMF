"""MQTT observations and the immutable view relayed from Core to Flask."""

import json
import re
import socket
import time
import uuid
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime
from threading import Lock, Thread

from app.classifier_runtime import ClassifierRuntimeSnapshot
from app.model_catalogue import safe_identity
from app.review_runtime import ISSUE_CODES, MAX_COUNT, ReviewRuntimeSnapshot

SAMPLE_SECONDS = 0.5
LEASE_NS = 2_500_000_000
FRAME_BYTES = 32 * 1024
SUBSCRIPTIONS = {'unknown', 'pending', 'subscribed', 'failed'}
CONNECTIONS = {'unknown', 'starting', 'subscribing', 'connected', 'reconnecting', 'disconnected', 'stopped'}
DISCONNECTS = {'expected_disconnect', 'unexpected_disconnect'}
REASONS = DISCONNECTS | {
    'worker_not_started', 'worker_stopped', 'auth_rejected', 'connection_rejected',
    'subscription_rejected', 'diagnostics_unavailable', 'diagnostics_stale',
}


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


def _starting(generation):
    return MqttRuntimeSnapshot(
        worker_generation=generation, connection_state='starting', is_current=True,
        reason_code=None, updated_at=_now(), classifier=ClassifierRuntimeSnapshot(state='starting'),
    )


class MqttRuntimeWriter:
    """MQTT-local reducer. Replace the immutable observation under a short lock."""

    def __init__(self, generation):
        self.generation = generation
        self._lock = Lock()
        self._snapshot = _starting(generation)

    def read(self):
        with self._lock:
            return self._snapshot

    def record_classifier(self, classifier):
        with self._lock:
            if isinstance(classifier, ClassifierRuntimeSnapshot):
                self._snapshot = replace(self._snapshot, classifier=classifier, updated_at=_now())

    def record_reviews(self, snapshot):
        with self._lock:
            if isinstance(snapshot, ReviewRuntimeSnapshot) and snapshot.valid():
                self._snapshot = replace(self._snapshot, reviews=snapshot, updated_at=_now())

    def review_issue(self, code):
        with self._lock:
            if code in ISSUE_CODES:
                self._snapshot = replace(self._snapshot, review_last_issue=code,
                                         review_issue_count=min(self._snapshot.review_issue_count + 1, MAX_COUNT),
                                         updated_at=_now())

    def record(self, action, reason=None):
        wire_code = _wire_code(reason)
        with self._lock:
            state = self._snapshot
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


def get_mqtt_runtime_status(reader):
    return MqttRuntimeSnapshot() if reader is None else reader.read()


def _bounded_text(value, limit):
    return (type(value) is str and 0 < len(value) <= limit
            and not any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value))


def _utc_timestamp(value):
    return (_bounded_text(value, 40) and datetime.fromisoformat(value).tzinfo == UTC)


WIRE_FIELDS = {dto: {item.name for item in fields(dto)} for dto in (
    MqttRuntimeSnapshot, ClassifierRuntimeSnapshot, ReviewRuntimeSnapshot,
)}


def _snapshot(data):
    def shape(value, dto):
        if type(value) is not dict or value.keys() != WIRE_FIELDS[dto]:
            raise ValueError('Invalid diagnostics fields')
        return dto(**value)

    state = shape(data, MqttRuntimeSnapshot)
    classifier = shape(state.classifier, ClassifierRuntimeSnapshot)
    reviews = shape(state.reviews, ReviewRuntimeSnapshot)
    for name in ('model_id', 'model_version'):
        if (value := getattr(classifier, name)) is not None:
            safe_identity(value, name)
    if not (
        type(state.is_current) is bool
        and (state.worker_generation is None or re.fullmatch('[0-9a-f]{32}', state.worker_generation))
        and state.connection_state in CONNECTIONS
        and state.subscription_state in SUBSCRIPTIONS
        and state.review_subscription_state in SUBSCRIPTIONS
        and state.reason_code in REASONS | {None}
        and state.last_disconnect_reason in DISCONNECTS | {None}
        and (state.last_disconnect_code is None or
             type(state.last_disconnect_code) is int and 0 <= state.last_disconnect_code <= 255)
        and type(state.review_issue_count) is int and 0 <= state.review_issue_count <= MAX_COUNT
        and state.review_last_issue in ISSUE_CODES | {None}
        and classifier.state in {'unknown', 'starting', 'ready', 'failed', 'stopped'}
        and (classifier.path is None or
             _bounded_text(classifier.path, 4096) and classifier.path.startswith('/'))
        and (classifier.sha256 is None or re.fullmatch('[0-9a-f]{64}', classifier.sha256))
        and all(value is None or _utc_timestamp(value) for value in (
            state.worker_started_at, state.last_connected_at, state.last_disconnected_at,
            state.last_event_message_at, state.updated_at, state.last_review_message_at, classifier.loaded_at))
        and reviews.valid()
    ):
        raise ValueError('Invalid diagnostics value')
    return replace(state, classifier=classifier, reviews=reviews)


def _send(endpoint, frame):
    try:
        payload = json.dumps(frame, separators=(',', ':'), ensure_ascii=False).encode()
        if len(payload) <= FRAME_BYTES:
            endpoint.send(payload)
    except (OSError, UnicodeError, ValueError):
        pass


def _receive(endpoint, *, relay):
    packet = endpoint.recv(FRAME_BYTES + 1)
    if not packet:
        raise EOFError
    if len(packet) > FRAME_BYTES:
        return None
    try:
        # A list gives these two fixed packet shapes without optional fields.
        frame = json.loads(packet.decode('utf-8'), object_pairs_hook=_unique_fields)
        if type(frame) is not list or len(frame) != (3 if relay else 2):
            return None
        now = time.monotonic_ns()
        if relay:
            sample, sent, payload = frame
        else:
            sample, payload = frame
            sent = now
        if type(sent) is not int or not 0 < sent <= now:
            return None
        if not ((relay and sample is None) or type(sample) is int and 0 < sample <= sent):
            return None
        return sample, sent, _snapshot(payload)
    except (ValueError, TypeError, RecursionError):
        return None


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate diagnostics field')
    return result


def _withdraw(state, reason):
    stopped = reason == 'worker_stopped'
    return replace(state, is_current=False, reason_code=reason,
                   connection_state='stopped' if stopped else 'unknown',
                   subscription_state='unknown', review_subscription_state='unknown',
                   classifier=ClassifierRuntimeSnapshot(state='stopped' if stopped else 'unknown'),
                   reviews=replace(state.reviews, worker_state='stopped' if stopped else 'unknown'))


def publish_mqtt(endpoint, writer, stop):
    endpoint.setblocking(False)
    while not stop.is_set():
        sample = time.monotonic_ns()
        _send(endpoint, [sample, asdict(writer.read())])
        stop.wait(SAMPLE_SECONDS)


class MqttRuntimeReader:
    def __init__(self, endpoint):
        self.endpoint = endpoint
        self._lock = Lock()
        self._latest = None
        self._receiver = Thread(target=self._receive, name='wamf-mqtt-view', daemon=True)
        self._receiver.start()

    def _receive(self):
        try:
            while True:
                frame = _receive(self.endpoint, relay=True)
                if frame is not None and time.monotonic_ns() - frame[1] <= LEASE_NS:
                    with self._lock:
                        self._latest = frame
        except (EOFError, OSError):
            with self._lock:
                self._latest = None

    def read(self):
        with self._lock:
            frame = self._latest
        now = time.monotonic_ns()
        if frame is None or now - frame[1] > LEASE_NS:
            return MqttRuntimeSnapshot(reason_code='diagnostics_unavailable')
        sample, _, state = frame
        if state.is_current and sample is not None and now - sample > LEASE_NS:
            return _withdraw(state, 'diagnostics_stale')
        return state

    def close(self):
        try:
            self.endpoint.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._receiver.join(timeout=1)
        self.endpoint.close()
        if self._receiver.is_alive():
            raise RuntimeError('MQTT diagnostic reader did not stop')


class MqttRuntimeDiagnostics:
    """Core owns the source generation, latest observation and outgoing view."""

    def __init__(self):
        self.view = MqttRuntimeSnapshot()
        self.source = self.sink = self.sample = None
        self.generation = None
        self.first_deadline = None

    def web_channel(self):
        try:
            self.sink, peer = socket.socketpair(type=socket.SOCK_SEQPACKET)
        except OSError:
            return None
        self.sink.setblocking(False)
        self.publish()
        return peer

    def begin_worker(self):
        self.generation = uuid.uuid4().hex
        self.sample = None
        self.view = _starting(self.generation)
        self.first_deadline = time.monotonic_ns() + LEASE_NS
        try:
            self.source, peer = socket.socketpair(type=socket.SOCK_SEQPACKET)
        except OSError:
            return self.generation, None
        self.source.setblocking(False)
        return self.generation, peer

    def stop_worker(self):
        self._close_source()
        self.sample = None
        self.view = replace(_withdraw(self.view, 'worker_stopped'), updated_at=_now())
        self.publish()

    def _close_source(self):
        if self.source is not None:
            self.source.close()
            self.source = None

    def poll(self):
        if self.source is not None:
            for _ in range(8):
                try:
                    frame = _receive(self.source, relay=False)
                except BlockingIOError:
                    break
                except (EOFError, OSError):
                    self._close_source()
                    break
                if frame is not None:
                    sample, received, state = frame
                    if (received - sample <= LEASE_NS and state.worker_generation == self.generation
                            and state.is_current and state.connection_state not in {'unknown', 'stopped'}):
                        self.sample, self.view = sample, state
        self.publish()

    def publish(self):
        if self.sink is None:
            return
        now = time.monotonic_ns()
        state = self.view
        if state.is_current and self.source is None:
            state = _withdraw(state, 'diagnostics_unavailable')
        elif state.is_current:
            if self.sample is None and now > self.first_deadline:
                state = _withdraw(state, 'diagnostics_unavailable')
            elif self.sample is not None and now - self.sample > LEASE_NS:
                state = _withdraw(state, 'diagnostics_stale')
        _send(self.sink, [self.sample, now, asdict(state)])

    def close(self):
        self._close_source()
        if self.sink is not None:
            self.sink.close()
