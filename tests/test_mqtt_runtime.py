"""Production diagnostics use real IPC, fake MQTT callbacks, and no broker."""

import signal
import threading
import time
from dataclasses import FrozenInstanceError, asdict
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import paho.mqtt.client as paho_client
import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from app import mqtt_runtime as wire
from app.mqtt_runtime import (
    MqttRuntimeDiagnostics,
    MqttRuntimeReader,
    MqttRuntimeSnapshot,
    MqttRuntimeWriter,
    get_mqtt_runtime_status,
)
from app.mqtt_settings import MqttSettings


class RuntimeHarness:
    """Drive a publication and relay synchronously around callback assertions."""

    def __init__(self):
        self.owner = MqttRuntimeDiagnostics()
        self.endpoint = self.owner.web_channel()
        self.endpoint.settimeout(1)
        self.reader = self
        self.source = self.writer = None
        self._accept()

    def _accept(self):
        self.latest = wire._receive(self.endpoint, relay=True)[2]

    def begin_worker(self):
        if self.source is not None:
            self.source.close()
        generation, self.source = self.owner.begin_worker()
        self.writer = MqttRuntimeWriter(generation)
        return self.writer

    def stop_worker(self):
        self.owner.stop_worker()
        self._accept()
        self.writer = None

    def read(self):
        if self.writer is not None:
            wire._send(self.source, [time.monotonic_ns(), asdict(self.writer.read())])
        self.owner.poll()
        self._accept()
        return self.latest

    def close(self):
        if self.source is not None:
            self.source.close()
        self.endpoint.close()
        self.owner.close()


@pytest.fixture
def runtime():
    harness = RuntimeHarness()
    try:
        yield harness
    finally:
        harness.close()


@pytest.fixture
def consumer(runtime, monkeypatch):
    import speciesid

    monkeypatch.setattr(speciesid, 'mqtt', paho_client)
    writer = runtime.begin_worker()
    writer.record('started')
    context = speciesid.MqttConsumerContext(
        MqttSettings(host='broker', topic_prefix='custom',
                     username='PRIVATE-USER', password='PRIVATE-PASSWORD'), writer,
    )
    client = MagicMock()
    client.subscribe.return_value = (0, 17)
    client.subscribe.side_effect = lambda topic: (
        client.subscribe.return_value[0],
        (client.subscribe.return_value[1] or 0) + (100 if topic.endswith('/reviews') else 0),
    )
    monkeypatch.setattr(speciesid.mqtt, 'MQTT_ERR_SUCCESS', 0)
    monkeypatch.setattr(speciesid, 'log_system_event', MagicMock())
    return client, context


def connect(client, context, reason='Success'):
    import speciesid

    speciesid.on_connect(client, context, speciesid.mqtt.ConnectFlags(False),
                         ReasonCode(PacketTypes.CONNACK, reason), None)


def subscribe(client, context, codes=(0,), mid=17):
    import speciesid

    speciesid.on_subscribe(
        client, context, mid,
        [ReasonCode(PacketTypes.SUBACK, identifier=code) for code in codes], None,
    )


def test_initial_and_started_state_are_safe_ordinary_data(runtime):
    initial = get_mqtt_runtime_status(runtime.reader)
    assert initial == MqttRuntimeSnapshot(updated_at=initial.updated_at)
    writer = runtime.begin_worker()
    starting = get_mqtt_runtime_status(runtime.reader)
    assert starting.worker_generation == writer.generation
    assert starting.worker_started_at is None  # Child has not actually started.
    assert starting.connection_state == 'starting'
    assert starting.is_current
    assert not starting.is_operational
    writer.record('started')
    started = get_mqtt_runtime_status(runtime.reader)
    assert isinstance(started, MqttRuntimeSnapshot)
    assert datetime.fromisoformat(started.worker_started_at).tzinfo is not None
    assert type(asdict(started)) is dict
    with pytest.raises(FrozenInstanceError):
        started.connection_state = 'connected'


def test_loaded_classifier_observation_crosses_both_diagnostic_hops(runtime):
    from app.classifier_runtime import ClassifierRuntimeSnapshot

    writer = runtime.begin_worker()
    identity = ClassifierRuntimeSnapshot(state='ready', model_id='bird', model_version='aiy-v1',
                                         path='/models/bird.tflite', sha256='a' * 64)
    writer.record_classifier(identity)
    assert get_mqtt_runtime_status(runtime.reader).classifier == identity
    runtime.stop_worker()
    assert get_mqtt_runtime_status(runtime.reader).classifier.state == 'stopped'


def test_connack_requires_matching_successful_suback(runtime, consumer):
    client, context = consumer
    connect(client, context)
    pending = get_mqtt_runtime_status(runtime.reader)
    assert pending.connection_state == 'subscribing'
    assert pending.subscription_state == 'pending'
    assert pending.last_connected_at is not None
    assert not pending.is_operational
    assert client.subscribe.call_args_list == [call('custom/events'), call('custom/reviews')]
    subscribe(client, context, mid=99)
    assert get_mqtt_runtime_status(runtime.reader) == pending
    subscribe(client, context)
    connected = get_mqtt_runtime_status(runtime.reader)
    assert connected.connection_state == 'connected'
    assert connected.subscription_state == 'subscribed'
    assert connected.is_operational


@pytest.mark.parametrize('codes', [(), (128,), (0, 128), (135,)])
def test_failed_subscription_is_never_operational(runtime, consumer, codes):
    client, context = consumer
    connect(client, context)
    subscribe(client, context, codes)
    state = get_mqtt_runtime_status(runtime.reader)
    assert state.connection_state == 'subscribing'
    assert state.subscription_state == 'failed'
    assert state.reason_code == 'subscription_rejected'
    assert not state.is_operational


def test_immediate_subscribe_failure_is_observed_without_changing_behaviour(runtime, consumer):
    client, context = consumer
    client.subscribe.return_value = (4, None)
    connect(client, context)
    assert get_mqtt_runtime_status(runtime.reader).subscription_state == 'failed'
    assert client.subscribe.call_args_list == [call('custom/events'), call('custom/reviews')]
    client.reconnect.assert_not_called()


@pytest.mark.parametrize('reason,code', [
    ('Bad user name or password', 'auth_rejected'), ('Not authorized', 'auth_rejected'),
    ('Server unavailable', 'connection_rejected'),
])
def test_connack_rejections(runtime, consumer, reason, code):
    client, context = consumer
    connect(client, context, reason)
    state = get_mqtt_runtime_status(runtime.reader)
    assert state.connection_state == 'disconnected'
    assert state.reason_code == code
    assert state.last_connected_at is None
    client.subscribe.assert_not_called()


@pytest.mark.parametrize('reason', ['Success', 'Unspecified error', 'Keep alive timeout'])
def test_disconnect_and_reconnect_require_new_ack(runtime, consumer, reason):
    import speciesid

    client, context = consumer
    connect(client, context)
    subscribe(client, context)
    before = get_mqtt_runtime_status(runtime.reader)
    rc = ReasonCode(PacketTypes.DISCONNECT, reason)
    speciesid.on_disconnect(client, context, speciesid.mqtt.DisconnectFlags(False), rc, None)
    disconnected = get_mqtt_runtime_status(runtime.reader)
    assert disconnected.connection_state == ('disconnected' if reason == 'Success' else 'reconnecting')
    assert disconnected.subscription_state == 'unknown'
    assert disconnected.last_disconnected_at is not None
    assert disconnected.last_disconnect_code == rc.value
    assert not disconnected.is_operational
    assert client.reconnect.call_count == (0 if reason == 'Success' else 1)
    subscribe(client, context)  # Late acknowledgement of the previous connection.
    assert get_mqtt_runtime_status(runtime.reader) == disconnected
    client.subscribe.return_value = (0, 18)
    connect(client, context)
    pending = get_mqtt_runtime_status(runtime.reader)
    assert pending.last_connected_at >= before.last_connected_at
    assert pending.last_disconnected_at == disconnected.last_disconnected_at
    assert not pending.is_operational
    subscribe(client, context, mid=17)
    assert get_mqtt_runtime_status(runtime.reader) == pending
    subscribe(client, context, mid=18)
    assert get_mqtt_runtime_status(runtime.reader).is_operational


def test_reconnect_retry_timing_and_safe_state(runtime, consumer):
    import speciesid

    client, context = consumer
    connect(client, context)
    subscribe(client, context)
    client.reconnect.side_effect = [OSError('offline'), RuntimeError('offline'), None]
    observed = []
    with patch.object(speciesid.time, 'sleep', side_effect=lambda seconds: observed.append(
        (seconds, get_mqtt_runtime_status(runtime.reader))
    )):
        speciesid.on_disconnect(client, context, speciesid.mqtt.DisconnectFlags(False),
                                ReasonCode(PacketTypes.DISCONNECT, 'Unspecified error'), None)
    assert client.reconnect.call_count == 3
    assert [seconds for seconds, state in observed] == [60, 60]
    assert all(state.connection_state == 'reconnecting' and not state.is_operational
               for seconds, state in observed)


@pytest.mark.parametrize('retained', [False, True])
def test_receipt_precedes_filtering_decoding_and_processing(runtime, consumer, retained, monkeypatch):
    import speciesid

    client, context = consumer
    process = MagicMock(side_effect=ValueError('malformed'))
    monkeypatch.setattr(speciesid, '_process_live_message', process)
    message = SimpleNamespace(topic='other/events', retain=retained, payload=b'PRIVATE-PAYLOAD')
    speciesid.on_message(client, context, message)
    assert get_mqtt_runtime_status(runtime.reader).last_event_message_at is None
    message.topic = 'custom/events'
    before = datetime.now(UTC)
    speciesid.on_message(client, context, message)
    state = get_mqtt_runtime_status(runtime.reader)
    assert datetime.fromisoformat(state.last_event_message_at) >= before
    assert process.call_count == 0  # Malformed input never reaches classification.
    assert 'PRIVATE' not in repr(state) + repr(asdict(state))


def test_quiet_consumer_stays_operational_without_events_or_heartbeat(runtime, consumer):
    client, context = consumer
    connect(client, context)
    subscribe(client, context)
    first = get_mqtt_runtime_status(runtime.reader)
    assert first.last_event_message_at is None
    assert first.is_operational
    assert get_mqtt_runtime_status(runtime.reader) == first


def test_generations_clear_history_and_reject_old_updates_and_invalidation(runtime, consumer):
    client, old = consumer
    connect(client, old)
    subscribe(client, old)
    old.runtime.record('event_received')
    runtime.stop_worker()
    stopped = get_mqtt_runtime_status(runtime.reader)
    assert stopped.connection_state == 'stopped'
    assert not stopped.is_current
    assert not stopped.is_operational
    new = runtime.begin_worker()
    starting = get_mqtt_runtime_status(runtime.reader)
    assert starting.worker_generation != old.runtime.generation
    for key in ('worker_started_at', 'last_connected_at', 'last_disconnected_at', 'last_event_message_at'):
        assert getattr(starting, key) is None
    old.runtime.record('connack_accepted')
    old.runtime.record('subscribed')
    # An obsolete report cannot renew or restore observations in Core.
    wire._send(runtime.source, [time.monotonic_ns(), asdict(old.runtime.read())])
    assert get_mqtt_runtime_status(runtime.reader) == starting
    new.record('started')
    assert get_mqtt_runtime_status(runtime.reader).worker_started_at is not None


def _eventually(predicate):
    deadline = time.monotonic() + 2
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(.01)


def test_receiver_keeps_quiet_valid_observations_then_withdraws_on_core_eof():
    owner = MqttRuntimeDiagnostics()
    reader = MqttRuntimeReader(owner.web_channel())
    generation, peer = owner.begin_worker()
    writer = MqttRuntimeWriter(generation)
    writer.record('started')
    writer.record('connack_accepted')
    writer.record('subscribed')
    stop = threading.Event()
    publisher = threading.Thread(target=wire.publish_mqtt, args=(peer, writer, stop))
    publisher.start()
    try:
        def operational():
            owner.poll()
            return reader.read().is_operational
        _eventually(operational)
        assert reader.read().last_event_message_at is None
        owner.stop_worker()
        _eventually(lambda: reader.read().connection_state == 'stopped')
        assert not reader.read().is_current
        owner.close()
        _eventually(lambda: reader.read().reason_code == 'diagnostics_unavailable')
    finally:
        stop.set()
        publisher.join(timeout=2)
        peer.close()
        owner.close()
        reader.close()
    assert not publisher.is_alive()


@pytest.mark.parametrize('malformed', [b'invalid', b'\xff', b'x' * (wire.FRAME_BYTES + 1),
                                      b'[1, {"same": 1, "same": 2}]'])
def test_bad_packets_do_not_renew_freshness(runtime, monkeypatch, malformed):
    writer = runtime.begin_worker()
    writer.record('connack_accepted')
    writer.record('subscribed')
    assert runtime.read().is_operational
    runtime.source.send(malformed)
    timestamp = runtime.owner.sample
    monkeypatch.setattr(wire, 'LEASE_NS', 0)
    runtime.owner.poll()
    runtime._accept()
    assert runtime.owner.sample == timestamp
    assert runtime.latest.reason_code == 'diagnostics_stale'
    assert not runtime.latest.is_operational


def test_first_observation_deadline_and_dead_source(runtime):
    runtime.begin_worker()
    assert runtime.owner.view.connection_state == 'starting'
    runtime.owner.first_deadline = 0
    runtime.owner.poll()
    runtime._accept()
    assert runtime.latest.reason_code == 'diagnostics_unavailable'
    runtime.source.close()
    runtime.owner.poll()
    runtime._accept()
    assert runtime.owner.source is None
    assert runtime.latest.reason_code == 'diagnostics_unavailable'


@pytest.mark.parametrize('field,value', [('is_current', 1), ('connection_state', 'invented'),
                                        ('review_issue_count', 2**40), ('updated_at', 'yesterday'),
                                        ('classifier', {}), ('reviews', {'worker_state': 'running'})])
def test_field_validation_rejects_malformed_observations(runtime, field, value):
    writer = runtime.begin_worker()
    payload = asdict(writer.read())
    payload[field] = value
    wire._send(runtime.source, [time.monotonic_ns(), payload])
    runtime.owner.poll()
    assert runtime.owner.sample is None


def test_safe_reasons_and_secret_non_leakage(runtime, consumer, caplog):
    _client, context = consumer
    context.runtime.record('PRIVATE-RAW-EXCEPTION', ValueError('PRIVATE-PASSWORD'))
    context.runtime.record('disconnect', SimpleNamespace(value='PRIVATE-PASSWORD'))
    state = get_mqtt_runtime_status(runtime.reader)
    assert state.last_disconnect_code is None
    assert state.last_disconnect_reason == 'unexpected_disconnect'
    assert 'PRIVATE' not in repr(state) + repr(context) + caplog.text


def test_classifier_failure_keeps_generation_start_visible_until_supervisor_withdraws(runtime, monkeypatch):
    import speciesid

    writer = runtime.begin_worker()
    monkeypatch.setattr(speciesid, 'initialize_worker', lambda *args: None)
    monkeypatch.setattr(speciesid, 'config', {'mqtt': {'host': 'broker'},
                                           'classification': {'model': 'missing.tflite'}})
    monkeypatch.setattr(speciesid, 'initialize_classifier', MagicMock(side_effect=ValueError('PRIVATE')))
    with patch.object(speciesid.mqtt, 'Client') as factory, pytest.raises(ValueError):
        speciesid.run_mqtt_client(writer)
    client = factory.return_value
    client.connect.assert_called_once_with('broker', 1883)
    client.socket.return_value.close.assert_called_once_with()
    client.loop_forever.assert_not_called()
    state = get_mqtt_runtime_status(runtime.reader)
    assert state.worker_started_at is not None
    assert state.connection_state == 'starting'
    assert state.classifier.state == 'failed'
    runtime.stop_worker()
    assert get_mqtt_runtime_status(runtime.reader).connection_state == 'stopped'


def test_worker_entry_wires_context_without_changing_client_setup(runtime, monkeypatch):
    import speciesid

    writer = runtime.begin_worker()
    monkeypatch.setattr(speciesid, 'initialize_worker', lambda *args: None)
    monkeypatch.setattr(speciesid, 'config', {
        'mqtt': {'host': 'broker', 'topic_prefix': 'expected'},
        'classification': {'model': 'model.tflite'},
    })
    initialize = MagicMock()
    monkeypatch.setattr(speciesid, 'initialize_classifier', initialize)
    with patch.object(speciesid.mqtt, 'Client') as factory, patch.object(speciesid, 'log_system_event'):
        client = factory.return_value
        client.subscribe.return_value = (0, 17)
        def connecting(*args):
            initialize.assert_not_called()
            context = client.user_data_set.call_args.args[0]
            assert context.settings.host == 'broker'
            assert context.runtime.generation == writer.generation

        def loop():
            initialize.assert_called_once()
            context = client.user_data_set.call_args.args[0]
            connect(client, context)
            assert not get_mqtt_runtime_status(runtime.reader).is_operational
            subscribe(client, context)

        client.connect.side_effect = connecting
        client.loop_forever.side_effect = loop
        speciesid.run_mqtt_client(writer)
        assert factory.call_args.kwargs['callback_api_version'] is speciesid.mqtt.CallbackAPIVersion.VERSION2
        client.connect.assert_called_once_with('broker', 1883)
        assert client.subscribe.call_args_list == [call('expected/events'), call('expected/reviews')]
        client.loop_forever.assert_called_once_with()
        assert get_mqtt_runtime_status(runtime.reader).is_operational


def test_review_suback_is_independent_and_not_capability_evidence(runtime, consumer):
    client, context = consumer
    connect(client, context)
    subscribe(client, context, mid=117)
    state = get_mqtt_runtime_status(runtime.reader)
    assert state.review_subscription_state == 'subscribed'
    assert state.subscription_state == 'pending'
    assert state.last_review_message_at is None
    subscribe(client, context)
    assert get_mqtt_runtime_status(runtime.reader).is_operational
    subscribe(client, context, (128,), mid=117)
    state = get_mqtt_runtime_status(runtime.reader)
    assert state.review_subscription_state == 'failed'
    assert state.is_operational  # Existing legacy event path remains operational.


def test_review_snapshot_uses_generation_authority_and_safe_issues(runtime):
    from app.review_runtime import ReviewRuntimeSnapshot

    old = runtime.begin_worker()
    old.record_reviews(ReviewRuntimeSnapshot(worker_state='running', api_state='available', active_reviews=2))
    old.review_issue('membership_conflict')
    assert get_mqtt_runtime_status(runtime.reader).reviews.active_reviews == 2
    assert get_mqtt_runtime_status(runtime.reader).review_issue_count == 1
    runtime.begin_worker()
    old.record_reviews(ReviewRuntimeSnapshot(worker_state='failed'))
    old.review_issue('PRIVATE-PAYLOAD')
    state = get_mqtt_runtime_status(runtime.reader)
    assert state.reviews.worker_state == 'unknown'
    assert state.review_issue_count == 0


@pytest.mark.usefixtures('standalone_startup_storage')
@pytest.mark.parametrize('signum', [signal.SIGTERM, signal.SIGUSR1])
def test_native_watchdog_backs_off_withdraws_generations_and_stops_on_request(monkeypatch, signum):
    import speciesid
    from tests.worker_subprocess import mock_worker_start

    monkeypatch.setattr(speciesid, 'config', {})
    for name in ('load_config', 'ensure_schema', 'log_system_event'):
        monkeypatch.setattr(speciesid, name, MagicMock())
    monkeypatch.setattr(speciesid, 'preflight', lambda config: [])
    owner = MqttRuntimeDiagnostics()
    monkeypatch.setattr(speciesid, 'MqttRuntimeDiagnostics', lambda: owner)
    flask = MagicMock(pid=101, returncode=0, poll=lambda: None, wait=lambda **_: 0)
    now = 0.0
    launches = []
    lifetimes = iter([0.5] * 7 + [61.0, 0.5])

    def launch(role, *args, **kwargs):
        if role == 'webui':
            return flask
        launches.append(now)
        exits_at = now + next(lifetimes)
        return MagicMock(poll=lambda: -9 if now >= exits_at else None)

    def tick(seconds):
        nonlocal now
        assert seconds == 0.5
        now += seconds
        assert now <= 157.5
        if now == 157.5:
            signal.getsignal(signum)(signum, None)

    monkeypatch.setattr(speciesid, 'time', SimpleNamespace(monotonic=lambda: now, sleep=tick))
    reexec = MagicMock()
    monkeypatch.setattr(speciesid, 'reexec_application', reexec)
    generations = []
    observed = []
    original = owner.begin_worker
    def begin():
        observed.append(owner.view)
        generation, peer = original()
        generations.append(generation)
        return generation, peer
    monkeypatch.setattr(owner, 'begin_worker', begin)
    with mock_worker_start(launch):
        speciesid.main()
    assert launches == [0, 1.5, 4, 8.5, 17, 33.5, 64, 94.5, 156.5]
    assert reexec.call_count == (signum == signal.SIGUSR1)
    assert len(set(generations)) == len(launches)
    for withdrawn, generation in zip(observed[1:], generations[:-1], strict=True):
        assert withdrawn.worker_generation == generation
        assert withdrawn.connection_state == 'stopped'
        assert not withdrawn.is_current
    assert owner.view.worker_generation == generations[-1]
    assert owner.view.connection_state == 'stopped'
    assert owner.source is None


def test_relay_backpressure_does_not_block_core_or_refresh_stale_input():
    owner = MqttRuntimeDiagnostics()
    peer = owner.web_channel()
    generation, source = owner.begin_worker()
    writer = MqttRuntimeWriter(generation)
    try:
        source.setblocking(False)
        frame = [time.monotonic_ns(), asdict(writer.read())]
        started = time.monotonic()
        for _ in range(100):
            wire._send(source, frame)
            owner.poll()  # Flask deliberately never drains its socket.
        assert time.monotonic() - started < 2
    finally:
        peer.close()
        source.close()
        owner.close()
