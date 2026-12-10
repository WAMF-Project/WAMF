"""Native first-run configuration and credentials, before worker creation."""
import os
import secrets
import string
from pathlib import Path

import yaml
from werkzeug.security import generate_password_hash

from app.config_editor import get_config_path
from app.config_files import inspect_active
from app.config_migration import (
    ConfigMigrationError,
    migrate_config,
    require_structurally_valid_migration,
)
from app.config_persistence import (
    ConfigPersistenceError,
    ConfigPersistenceTransaction,
    ensure_private_file,
    harden_config_backups,
)
from app.config_recovery import capture_migration_recovery
from app.config_secrets import (
    apply_secrets,
    empty_secrets,
    get_secrets_path,
    merge_embedded_secrets,
    parse_secrets_content,
    validate_secrets,
)
from app.config_validation import is_placeholder, validate_config
from app.credentials import valid_credential_hash

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PORT = 7767


def valid_password_hash(value):
    return valid_credential_hash(value)


def _unconfigured(value, example):
    # Only missing/blank values and documented examples permit provisioning.
    # Arbitrary invalid credentials are never a request to reset a password.
    return value is None or isinstance(value, str) and (
        not value.strip() or value.strip() == example
    )


def bootstrap_config():
    path = Path(get_config_path())
    inspect_active(path, absent=True)
    inspect_active(get_secrets_path(path), absent=True)
    if not path.exists() and 'WHOSATMYFEEDER_CONFIG' in os.environ:
        raise ValueError(f'WHOSATMYFEEDER_CONFIG file does not exist: {path}')
    path.parent.mkdir(parents=True, exist_ok=True)
    with ConfigPersistenceTransaction(path) as transaction:
        harden_config_backups(path, get_secrets_path(path), transaction)
        return _bootstrap_locked(path, transaction)


def _bootstrap_locked(path, transaction):
    fresh_installation = not path.exists()
    if fresh_installation:
        example = REPO_ROOT / 'config/config.yml.example'
        example_content = example.read_text(encoding='utf-8')
        example_config = yaml.safe_load(example_content) or {}
        transaction.write(
            example_config,
            rendered_content=example_content,
        )
        print(f'Created {path} from the example. Review external settings before starting WAMF.', flush=True)

    # Never print credentials before durable persistence.
    content = transaction.read_text()
    config = yaml.safe_load(content) or {}
    if not isinstance(config, dict):
        raise ValueError('Configuration must be a YAML mapping')
    migration = migrate_config(config)
    validation = validate_config(migration.config)
    require_structurally_valid_migration(migration, validation)
    if validation.errors:
        fields = ", ".join(issue.field for issue in validation.errors)
        raise ValueError(f"Configuration is structurally invalid: {fields}")

    secrets_path = get_secrets_path(path)
    password = None
    with ConfigPersistenceTransaction(secrets_path) as secrets_transaction:
        secrets_existed = secrets_path.exists()
        secrets_text = secrets_transaction.read_text() if secrets_existed else None
        existing_secrets = parse_secrets_content(secrets_text) if secrets_existed else empty_secrets()

        extraction = merge_embedded_secrets(
            migration.config,
            existing_secrets,
        )
        secrets_candidate = extraction.secrets
        admin = extraction.config.get('admin') or {}
        if not isinstance(admin, dict):
            raise ValueError('admin must be a YAML mapping')
        runtime_admin = dict(admin)
        stored_admin = secrets_candidate.get('admin') or {}
        if isinstance(stored_admin, dict):
            for field in ('session_secret', 'password_hash'):
                if field in stored_admin:
                    runtime_admin[field] = stored_admin[field]
        password_missing = _unconfigured(
            runtime_admin.get('password_hash'), '<generated werkzeug password hash>',
        )
        api = secrets_candidate.get('api') or {}
        token_missing = _unconfigured(api.get('token_hash'), '<generated werkzeug token hash>')
        if not password_missing and not valid_password_hash(runtime_admin.get('password_hash')):
            raise ValueError('admin.password_hash has a malformed or unsupported credential format')
        if not token_missing and not valid_credential_hash(api.get('token_hash'), for_api=True):
            raise ValueError('api.token_hash has a malformed or unsupported credential format')
        if admin.get('auth_enabled', False):
            env_secret = os.environ.get('WAMF_SECRET_KEY')
            if env_secret and is_placeholder(env_secret):
                raise ValueError('WAMF_SECRET_KEY must not be blank or a placeholder')
            secret_admin = secrets_candidate.setdefault('admin', {})
            if not env_secret and is_placeholder(runtime_admin.get('session_secret')):
                secret_admin['session_secret'] = secrets.token_hex(32)
            if password_missing:
                alphabet = string.ascii_letters + string.digits
                password = '-'.join(
                    ''.join(secrets.choice(alphabet) for _ in range(6))
                    for _ in range(4)
                )
                # Preserve Kingfisher's hash format across Werkzeug upgrades.
                secret_admin['password_hash'] = generate_password_hash(
                    password, method='pbkdf2:sha256:600000'
                )

        secrets_candidate = validate_secrets(secrets_candidate)
        sanitized = extraction.config
        sanitized_validation = validate_config(sanitized)
        if sanitized_validation.errors:
            fields = ", ".join(issue.field for issue in sanitized_validation.errors)
            raise ValueError(f"Configuration is structurally invalid: {fields}")

        migration_needed = migration.migrated or bool(extraction.embedded_paths)
        if not fresh_installation and migration_needed:
            capture_migration_recovery(
                transaction, secrets_transaction, config_text=content,
                secrets_text=secrets_text, source_version=migration.source_version,
                target_version=migration.target_version,
            )
        transaction.verify_lock()
        secrets_transaction.verify_lock()
        ensure_private_file(path, directory=transaction._directory_descriptor)
        if secrets_existed:
            ensure_private_file(secrets_path, directory=secrets_transaction._directory_descriptor)
        # Credentials are always made durable before config sanitization.
        if not secrets_existed or secrets_candidate != existing_secrets:
            secrets_transaction.write(secrets_candidate)
        transaction.verify_lock()
        secrets_transaction.verify_lock()
        if migration_needed:
            transaction.write(sanitized)
        ensure_private_file(secrets_path, directory=secrets_transaction._directory_descriptor)

    config = apply_secrets(sanitized, secrets_candidate)
    if password:
        print(f'WAMF temporary admin password: {password}\nSign in and change this password. It will not be displayed again.', flush=True)
    return config


def preflight(config):
    """Return setup findings while preserving the historical preflight API."""

    result = validate_config(config)
    if result.errors:
        raise ValueError("; ".join(str(issue) for issue in result.errors))
    return [issue.field for issue in result.readiness_issues]


def prepare_native_startup():
    try:
        config = bootstrap_config()
        return preflight(config)
    except (
        ConfigMigrationError,
        ConfigPersistenceError,
        OSError,
        ValueError,
        yaml.YAMLError,
    ) as exc:
        raise SystemExit(f'WAMF startup configuration error: {exc}') from None
