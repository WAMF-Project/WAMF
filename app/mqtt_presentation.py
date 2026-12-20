"""Safe, read-only presentation of the production MQTT consumer snapshot."""

import re
from datetime import UTC, datetime

from app.config_normalization import normalize_config
from app.config_validation import validate_config
from app.mqtt_runtime import CONNECTIONS, SUBSCRIPTIONS, MqttRuntimeSnapshot
from app.mqtt_settings import mqtt_settings_from_config
from app.retention_schedule import parse_retention_schedule
from app.review_runtime import ISSUE_CODES, ReviewRuntimeSnapshot


def build_mqtt_presentation(snapshot, config):
    zone = UTC
    timezone_note = 'Times shown in UTC (fallback)'
    try:
        schedule = parse_retention_schedule(config)
        zone = schedule.timezone
        timezone_note = f'Times shown in {schedule.timezone_name}'
    except (AttributeError, TypeError, ValueError, OSError):
        pass

    def timestamp(value, missing='Unknown'):
        if value is None:
            return missing
        if not isinstance(value, str):
            return 'Unknown'
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                return 'Unknown'
            return parsed.astimezone(zone).strftime('%d %b %Y · %H:%M %Z')
        except (ValueError, OverflowError):
            return 'Unknown'

    broker = topic = 'Unavailable'
    ready = None
    if config is not None:
        try:
            mqtt_config = {'mqtt': config.get('mqtt', {})}
            validation = validate_config(mqtt_config)
            ready = not any(issue.field == 'mqtt' or issue.field.startswith('mqtt.')
                            for issue in (*validation.errors, *validation.readiness_issues))
            settings = mqtt_settings_from_config(normalize_config(mqtt_config).config)
            host = settings.host
            secrets = [value for value in (settings.username, settings.password)
                       if isinstance(value, str) and value]

            def safe_value(value):
                return (isinstance(value, str) and len(value) <= 512
                        and not any(ord(c) < 32 for c in value)
                        and not any(secret in value for secret in secrets)
                        and '://' not in value and '@' not in value)

            if (safe_value(host) and re.fullmatch(r'[A-Za-z0-9_.:\[\]-]+', host)
                    and type(settings.port) is int and 1 <= settings.port <= 65535):
                broker = f'{host if ":" not in host or host.startswith("[") else "[" + host + "]"}:{settings.port}'
            else:
                ready = False
            if safe_value(settings.topic_prefix):
                topic = f'{settings.topic_prefix}/events'
        except (AttributeError, TypeError, ValueError, OSError):
            ready = False

    valid = (
        isinstance(snapshot, MqttRuntimeSnapshot)
        and type(snapshot.is_current) is bool
        and (snapshot.worker_generation is None or isinstance(snapshot.worker_generation, str))
        and isinstance(snapshot.connection_state, str)
        and isinstance(snapshot.subscription_state, str)
        and snapshot.connection_state in CONNECTIONS
        and snapshot.subscription_state in SUBSCRIPTIONS
    )
    state = snapshot if valid else MqttRuntimeSnapshot()
    status, tone, online = 'Unknown', 'neutral', None
    freshness = 'No trustworthy current runtime status'
    if ready is False:
        status, tone = 'Setup required', 'warning'
        freshness = 'Saved MQTT connection settings require attention'
    elif ready is None:
        freshness = 'Saved configuration is unavailable'
    elif state.reason_code == 'diagnostics_unavailable':
        freshness = 'Runtime diagnostics are unavailable'
    elif state.reason_code == 'diagnostics_stale':
        status, tone = 'Stale', 'warning'
        freshness = 'MQTT worker observations have expired'
    elif state.worker_generation and (state.connection_state == 'stopped' or not state.is_current):
        status, tone = 'Stale', 'warning'
        freshness = 'Worker stopped; previous observations are historical'
    elif state.is_current and state.worker_generation:
        freshness = 'Current worker generation; quiet topics are normal'
        if state.subscription_state == 'failed' and state.connection_state == 'subscribing':
            status, tone, online = 'Subscription failed', 'danger', False
        elif state.connection_state == 'connected' and state.subscription_state == 'subscribed':
            status, tone, online = 'Connected', 'success', True
        elif state.connection_state in ('starting', 'subscribing', 'reconnecting', 'disconnected'):
            status = state.connection_state.capitalize()
            tone = 'warning' if state.connection_state in ('reconnecting', 'disconnected') else 'neutral'
            online = False

    reasons = {
        'expected_disconnect': 'Expected disconnection',
        'unexpected_disconnect': 'Unexpected disconnection',
    }
    details = [
        ('Runtime status', status), ('Configured broker', broker), ('Configured event topic', topic),
        ('Worker started', timestamp(state.worker_started_at)),
        ('Last connected', timestamp(state.last_connected_at)),
        ('Last disconnected', timestamp(state.last_disconnected_at)),
        ('Disconnect reason', reasons.get(state.last_disconnect_reason, 'Not recorded')
         if isinstance(state.last_disconnect_reason, str) else 'Not recorded'),
        ('Last event message received', timestamp(state.last_event_message_at, 'No events received yet')),
        ('Runtime freshness', freshness), ('Last runtime update', timestamp(state.updated_at)),
    ]
    reviews = state.reviews
    if not isinstance(reviews, ReviewRuntimeSnapshot) or not reviews.valid():
        reviews = ReviewRuntimeSnapshot()
    capability = 'Unknown'
    if state.is_current and reviews.worker_state == 'running':
        if reviews.api_state == 'unsupported' and not state.last_review_message_at:
            capability = 'Unavailable'
        elif reviews.api_state in ('degraded', 'unsupported') or reviews.deferred_reviews:
            capability = 'Degraded'
        elif reviews.api_state == 'available' or state.last_review_message_at:
            capability = 'Available'
        if state.review_subscription_state == 'failed' and capability == 'Available':
            capability = 'Degraded'
    issue = reviews.error_code or state.review_last_issue
    details.extend([
        ('Configured review topic', topic[:-len('/events')] + '/reviews' if topic.endswith('/events') else 'Unavailable'),
        ('Review subscription', state.review_subscription_state
         if state.review_subscription_state in ('unknown', 'pending', 'subscribed', 'failed') else 'unknown'),
        ('Last review message received', timestamp(state.last_review_message_at, 'No reviews received yet')),
        ('Review capability', capability), ('Review API', reviews.api_state),
        ('Review reconciliation worker', reviews.worker_state),
        ('Active reviews', reviews.active_reviews), ('Closing reviews', reviews.closing_reviews),
        ('Deferred / incomplete reviews', reviews.deferred_reviews),
        ('Unmatched tracked events', reviews.unmatched_events), ('Review reconciliation backlog', reviews.backlog),
        ('Terminal classification pending / retrying', f'{reviews.terminal_pending} / {reviews.terminal_retrying}'),
        ('Reviews ready / finalized / aggregation failures',
         f'{reviews.aggregation_ready} / {reviews.finalized_reviews} / {reviews.aggregation_failed}'),
        ('Grouped species observations', str(reviews.grouped_observations)),
        ('Terminal classified / rejected / failed',
         f'{reviews.terminal_classified} / {reviews.terminal_rejected} / {reviews.terminal_failed}'),
        ('Review diagnostic', issue.replace('_', ' ') if isinstance(issue, str) and issue in ISSUE_CODES else 'None'),
    ])
    return {'status': status, 'tone': tone, 'online': online, 'details': details,
            'timezone_note': timezone_note}
