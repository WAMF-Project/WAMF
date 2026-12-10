import os
from pathlib import Path

import yaml

from app import config_editor
from app.config_migration import CURRENT_CONFIG_VERSION


def _write_backup(path, age_offset):
    path.write_text("backup\n")
    timestamp = 1_700_000_000 + age_offset
    os.utime(path, (timestamp, timestamp))


def test_write_config_preserving_admin_preserves_all_history(
    monkeypatch,
    tmp_path,
):
    config_path = tmp_path / "config.yml"
    config_path.write_text("""
frigate:
  mqtt_server: localhost
retention:
  config_backups_max_files: 2
admin:
  auth_enabled: true
  session_secret: keep-me
  password_hash: keep-hash
api:
  token_auth_enabled: true
  token_hash: keep-token
""".lstrip())
    monkeypatch.setenv("WHOSATMYFEEDER_CONFIG", str(config_path))

    oldest_backup = tmp_path / "config.yml.20260101-000000.bak"
    middle_backup = tmp_path / "config.yml.20260102-000000.bak"
    newest_backup = tmp_path / "config.yml.20260103-000000.bak"
    _write_backup(oldest_backup, 1)
    _write_backup(middle_backup, 2)
    _write_backup(newest_backup, 3)

    config_editor.write_config_preserving_admin("""
frigate:
  mqtt_server: mqtt.local
retention:
  config_backups_max_files: 2
""".lstrip())

    backup_names = {
        Path(path).name
        for path in tmp_path.glob("config.yml.*.bak")
    }
    updated = yaml.safe_load(config_path.read_text())

    assert len(backup_names) == 3
    assert oldest_backup.name in backup_names
    assert middle_backup.name in backup_names
    assert newest_backup.name in backup_names
    assert "config_backups_max_files" not in updated["retention"]
    assert updated["config_version"] == CURRENT_CONFIG_VERSION
    assert updated["mqtt"]["host"] == "mqtt.local"
    assert "mqtt_server" not in updated["frigate"]
    assert updated["admin"] == {"auth_enabled": True}
    assert updated["api"] == {"token_auth_enabled": True}
    secrets = yaml.safe_load((tmp_path / "secrets.yml").read_text())
    assert secrets["admin"]["session_secret"] == "keep-me"
    assert secrets["admin"]["password_hash"] == "keep-hash"
    assert secrets["api"]["token_hash"] == "keep-token"


def test_obsolete_zero_retention_never_prunes_history(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yml"
    config_path.write_text("config_version: 2\nretention: {config_backups_max_files: 0}\n")
    monkeypatch.setenv("WHOSATMYFEEDER_CONFIG", str(config_path))
    backup = tmp_path / "config.yml.20200101-000000.bak"
    backup.write_bytes(b"synthetic recovery material")
    for _ in range(2):
        config_editor.write_config_preserving_admin(config_path.read_text())
    assert backup.read_bytes() == b"synthetic recovery material"
    assert list(tmp_path.glob("config.yml.*.bak")) == [backup]
    assert not (tmp_path / "recovery").exists()


def test_raw_editor_blank_mqtt_secrets_preserve_and_new_values_replace(
    monkeypatch, tmp_path
):
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "config_version: 2\n"
        "mqtt:\n"
        "  host: broker\n"
        "  authentication:\n"
        "    enabled: true\n",
        encoding="utf-8",
    )
    secrets_path = tmp_path / "secrets.yml"
    secrets_path.write_text(
        "secrets_version: 1\n"
        "mqtt:\n"
        "  username: existing-user\n"
        "  password: existing-password\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WHOSATMYFEEDER_CONFIG", str(config_path))

    config_editor.write_config_preserving_admin(
        "config_version: 2\n"
        "mqtt:\n"
        "  host: broker\n"
        "  authentication:\n"
        "    enabled: true\n"
        "    username: ''\n"
        "    password: ''\n"
    )
    assert yaml.safe_load(secrets_path.read_text())["mqtt"] == {
        "username": "existing-user",
        "password": "existing-password",
    }

    config_editor.write_config_preserving_admin(
        "config_version: 2\n"
        "mqtt:\n"
        "  host: broker\n"
        "  authentication:\n"
        "    enabled: true\n"
        "    username: replacement-user\n"
        "    password: replacement-password\n"
    )
    stored = yaml.safe_load(secrets_path.read_text())
    assert stored["mqtt"] == {
        "username": "replacement-user",
        "password": "replacement-password",
    }
    persisted = yaml.safe_load(config_path.read_text())
    assert persisted["mqtt"]["authentication"] == {"enabled": True}
