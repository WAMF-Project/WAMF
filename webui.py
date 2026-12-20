from flask import Flask, request, redirect, url_for, jsonify, session, flash, g, has_request_context
import logging
from contextlib import ExitStack
from app.database_lifecycle import maintenance_access
from app.database_restore_application import database_startup
from datetime import datetime
from app import security
from app.bootstrap import preflight
from app.config_loader import load_runtime_config
from app.config_normalization import normalize_config
# Blueprint modules intentionally consume these through the webui module.
from app.queries import (  # noqa: F401
    recent_detections,
    get_detection_count,
    get_daily_summary,
    get_common_name,
    get_records_for_date_hour,
)
from app.queries import (  # noqa: F401
    get_records_for_scientific_name,
    get_records_for_scientific_name_and_date,
    get_earliest_detection_date,
    get_adjacent_activity_dates,
)
from app.queries import get_activity_by_hour, get_top_species, get_latest_visitor, get_species_peak_hours, get_species_stats  # noqa: F401
from app.queries import (  # noqa: F401
    get_species_activity_by_hour,
    get_species_activity_by_hour_for_date,
    get_admin_stats,
    get_recent_system_events,
    get_retention_status,
)
from app.queries import get_species_info, get_all_species_info, get_detection_count_for_scientific_name_and_date  # noqa: F401
from app.queries import get_species_stats_for_date  # noqa: F401
from app.health import get_system_health as calculate_current_health
from version import VERSION
from app.metadata_tasks import (  # noqa: F401
    queue_metadata_refresh,
    refresh_species_metadata as refresh_species_metadata_task,
    species_needs_metadata,
)
from app.db import (
    ensure_schema,
    NAMES_DB_PATH as DEFAULT_NAMES_DB_PATH,
)
from app.config_editor import (  # noqa: F401
    get_config_path,
    update_admin_password_hash,
    update_api_token_hash,
    write_config_preserving_admin,
)
from wamf_paths import (
    delete_wamf_media_files,
    ensure_storage_paths,
    is_wamf_media_path,
    get_database_path,
)

app = Flask(__name__)
logger = logging.getLogger(__name__)
config = None
# Optional test/explicit override. None keeps config resolution dynamic.
DBPATH = None
NAMEDBPATH = DEFAULT_NAMES_DB_PATH
LOGIN_ATTEMPTS = security.LOGIN_ATTEMPTS
CSRF_PROTECTED_ENDPOINTS = {
    'admin.install_classifier_model',
    'admin.select_classifier_model',
    'admin.test_mqtt_connection',
    'admin.test_frigate_connection',
    'admin.discover_frigate_camera_options',
    'admin.save_config',
    'admin.restart_wamf',
    'admin.save_and_restart_wamf',
    'admin.change_password',
    'admin.admin_api_token',
    'admin.refresh_species',
    'admin.refresh_missing_species',
    'admin.refresh_all_species',
    'detections.delete_detection',
}


def get_system_health():
    # A request-local result avoids route/context-processor duplicate work.
    # Only the safe read callable is installed, never a snapshot/proxy in Flask.
    if has_request_context() and hasattr(g, 'system_health'):
        return g.system_health
    health = calculate_current_health(
        mqtt_runtime_status=app.extensions.get('mqtt_runtime_status'),
        refresh_frigate=has_request_context() and request.endpoint in {
            'admin.admin_dashboard', 'admin_api.admin_health',
        },
    )
    if has_request_context():
        g.system_health = health
    return health


def is_admin_auth_enabled():
    return security.is_admin_auth_enabled(config)


def get_admin_password_hash():
    return security.get_admin_password_hash(config)


def get_admin_session_secret():
    return security.get_admin_session_secret(config)


def get_api_config():
    return security.get_api_config(config)


def is_api_token_auth_enabled():
    return security.is_api_token_auth_enabled(config)


def get_api_token_hash():
    return security.get_api_token_hash(config)


def is_valid_api_token():
    return security.is_valid_api_token(config)


def admin_api_unauthorized_response():
    return jsonify({
        'success': False,
        'message': 'Authentication required.',
    }), 401


def get_admin_auth_config_error():
    return security.get_admin_auth_config_error(config)


def configure_session_secret():
    security.configure_session_secret(app, config)


def get_client_ip():
    return security.get_client_ip()


def is_login_rate_limited(client_ip):
    return security.is_login_rate_limited(client_ip)


def record_login_failure(client_ip):
    security.record_login_failure(client_ip)


def clear_login_failures(client_ip):
    security.clear_login_failures(client_ip)


def delay_login_failure():
    security.delay_login_failure()


def get_csrf_token():
    return security.get_csrf_token(app.secret_key)


def get_request_csrf_token():
    return security.get_request_csrf_token()


def is_valid_csrf_token(token):
    return security.is_valid_csrf_token(token, app.secret_key)


def csrf_failure_response():
    if request.path.startswith(('/admin/config/', '/admin/database', '/detections/')):
        return jsonify({
            'success': False,
            'message': 'Security token expired. Refresh the page and try again.',
        }), 400

    flash('Security token expired. Refresh the page and try again.')
    return redirect(url_for('admin.admin_dashboard'))


def is_safe_next_url(next_url):
    return security.is_safe_next_url(next_url)


def get_safe_next_url(default_endpoint='admin.admin_dashboard'):
    return security.get_safe_next_url(default_endpoint)


@app.before_request
def require_admin_auth():
    if request.path.startswith('/admin/database'):
        from app.database_admin import MAX_UPLOAD_REQUEST_BYTES

        request.max_content_length = MAX_UPLOAD_REQUEST_BYTES
        request.max_form_parts = 4
        if not is_admin_auth_enabled():
            return jsonify(success=False, code='admin_auth_required',
                           message='Database tools require Admin authentication to be enabled.'), 403, {'Cache-Control': 'no-store'}
        if not session.get('admin_authenticated'):
            return jsonify(success=False, code='login_required', message='Admin login required.'), 401, {'Cache-Control': 'no-store'}
    if request.path.startswith('/admin/api/'):
        if session.get('admin_authenticated') or is_valid_api_token():
            return None

        if is_admin_auth_enabled() or is_api_token_auth_enabled():
            return admin_api_unauthorized_response()

        return None

    if not is_admin_auth_enabled():
        return None

    if request.path != '/admin' and not request.path.startswith('/admin/'):
        return None

    if session.get('admin_authenticated'):
        return None

    login_url = url_for('auth.login', next=request.full_path.rstrip('?'))
    return redirect(login_url)


@app.before_request
def require_csrf_for_mutations():
    if not is_admin_auth_enabled():
        return None

    if request.method not in {'POST', 'PUT', 'PATCH', 'DELETE'}:
        return None

    if request.endpoint not in CSRF_PROTECTED_ENDPOINTS and not request.path.startswith('/admin/database'):
        return None

    if not session.get('admin_authenticated'):
        if request.endpoint == 'detections.delete_detection':
            return jsonify({
                'success': False,
                'message': 'Admin login required.',
            }), 401

        return redirect(url_for('auth.login', next=request.full_path.rstrip('?')))

    if not is_valid_csrf_token(get_request_csrf_token()):
        return csrf_failure_response()

    return None


def format_datetime(value, format='%B %d, %Y %H:%M:%S'):
    dt = datetime.strptime(value, '%Y-%m-%d %H:%M:%S.%f')
    return dt.strftime(format)


app.jinja_env.filters['datetime'] = format_datetime

@app.context_processor
def inject_admin_status():

    context = {
        "version": VERSION,
        "csrf_token": get_csrf_token() if app.secret_key else ""
    }

    endpoint = request.endpoint or ""

    admin_template_endpoints = {
        'admin.admin_dashboard',
        'admin.admin_logs',
        'admin.admin_species',
        'admin.admin_config',
        'admin.save_config',
        'admin.admin_api_token',
        'admin.change_password',
    }

    if endpoint in admin_template_endpoints:
        try:
            admin_bridge_enabled = (
                normalize_config(config or {}).config["perch"]["enabled"] is True
            )
        except ValueError:
            admin_bridge_enabled = False
        try:
            health = get_system_health()
        except ValueError:
            if endpoint not in {'admin.admin_config', 'admin.save_config'}:
                raise
            logger.warning(
                "System health summary is unavailable while Settings contains "
                "invalid configuration",
                exc_info=True,
            )
            health = {
                "configuration_issues": [
                    "Configuration contains invalid values. Review Settings."
                ],
                "restart_required": False,
                "setup_required": True,
                "frigate_online": None,
                "mqtt_online": None,
                "overall_state": "setup_required",
            }
        context.update({
            "health": health,
            "admin_bridge_enabled": admin_bridge_enabled,
        })

    return context

def load_config():
    global config
    config = load_runtime_config()
    configure_session_secret()


def configure_runtime(runtime_config, database_path):
    """Bind the runtime configuration and the database initialized by Core."""
    global config, DBPATH
    from app import health, queries, system_events

    config = runtime_config
    DBPATH = database_path
    queries.DBPATH = database_path
    health.DB_PATH = database_path
    system_events.DB_PATH = database_path
    configure_session_secret()


def initialize_app(runtime_config=None):
    """Explicit standalone/test startup; production initializes in its parent."""
    candidate = load_runtime_config() if runtime_config is None else runtime_config
    preflight(candidate)
    database_path = get_database_path(candidate).resolve()
    # The explicit standalone owner lives as long as this app/process. Native
    # workers already inherit their supervisor's lifetime lease.
    lifecycle = ExitStack()
    try:
        startup = lifecycle.enter_context(database_startup(database_path))
        with maintenance_access(startup.lease):
            ensure_schema(database_path)
        ensure_storage_paths(candidate)
        configure_runtime(candidate, database_path)
        startup.allow_consumers()
        startup.mark_succeeded()
    except BaseException:
        lifecycle.close()
        raise
    app.extensions.setdefault('database_lifecycles', []).append(lifecycle)
    return app


def register_blueprints(flask_app):
    from routes.admin import admin_bp
    from routes.admin_api import admin_api_bp
    from routes.api import api_bp
    from routes.auth import auth_bp
    from routes.database_admin import database_admin_bp
    from routes.detections import detections_bp
    from routes.media import media_bp
    from routes.public import public_bp

    flask_app.register_blueprint(auth_bp)
    flask_app.register_blueprint(public_bp)
    flask_app.register_blueprint(media_bp)
    flask_app.register_blueprint(api_bp)
    flask_app.register_blueprint(detections_bp)
    flask_app.register_blueprint(admin_bp)
    flask_app.register_blueprint(admin_api_bp)
    flask_app.register_blueprint(database_admin_bp)


register_blueprints(app)
