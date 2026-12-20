"""Canonical configuration values and the direct-exec bootstrap boundary."""

import datetime
import json
import math
import os
import socket
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest
import yaml

from app.config_loader import load_runtime_config
from app.process_control import BOOTSTRAP_BYTES, WorkerSupervisor
from app.worker_config_snapshot import open_snapshot

ENTRY = Path(__file__).resolve().parents[1] / 'app/native_worker.py'


def test_canonical_snapshot_preserves_yaml_values(tmp_path, monkeypatch):
    config_path = tmp_path / 'config.yml'
    config_path.write_text(
        """config_version: 2
local_metadata:
  date: 2026-12-20
  timestamp: 2026-12-20T08:30:00+02:00
  binary: !!binary YQ==
  set: !!set {a: null}
  floats: [.nan, .inf, -.inf]
  mixed: {1: int, '1': string, null: nil, 'null': text, 2026-12-20: day, '2026-12-20': label}
  ordered: !!omap [{first: 1}, {second: 2}]
  pairs: !!pairs [{key: a}, {key: b}]
  first: &shared [shared]
  second: *shared
  cycle: &cycle [*cycle]
  pair_cycle: &pair_cycle !!pairs [{self: *pair_cycle}]
  large: 0x""" + 'f' * 4000 + '\n  padding: ' + 'x' * BOOTSTRAP_BYTES + '\n',
        encoding='utf-8',
    )
    config = load_runtime_config(config_path)
    original_popen = subprocess.Popen
    repo = ENTRY.parents[1]
    code = (
        f'import sys; sys.path.insert(0, {str(repo)!r}); '
        'from app import native_worker, retention_scheduler; '
        'from tests.test_worker_config_snapshot import _assert_snapshot_values; '
        'retention_scheduler.run_scheduler_child = _assert_snapshot_values; '
        'raise SystemExit(native_worker.main() or 0)'
    )

    def launch(command, **options):
        fd, size = map(int, command[-2:])
        assert size > BOOTSTRAP_BYTES
        assert not os.get_inheritable(fd)
        return original_popen([*command[:3], '-c', code, *command[4:]], **options)

    monkeypatch.setattr(subprocess, 'Popen', launch)
    with WorkerSupervisor() as owner:
        child = owner.start('retention', config, tmp_path / 'db')
        assert child.wait(timeout=12) == 0
        assert owner.reap(child) == 0


def _assert_snapshot_values(config):
    value = config['local_metadata']
    assert list(value) == [
        'date', 'timestamp', 'binary', 'set', 'floats', 'mixed', 'ordered', 'pairs',
        'first', 'second', 'cycle', 'pair_cycle', 'large', 'padding',
    ]
    assert value['date'] == datetime.date(2026, 12, 20)
    assert value['timestamp'].isoformat() == '2026-12-20T08:30:00+02:00'
    assert value['binary'] == b'a'
    assert value['set'] == {'a'}
    assert value['ordered'] == [('first', 1), ('second', 2)]
    assert value['pairs'] == [('key', 'a'), ('key', 'b')]
    assert value['large'] == int('f' * 4000, 16)
    assert value['padding'] == 'x' * BOOTSTRAP_BYTES
    assert math.isnan(value['floats'][0])
    assert value['floats'][1:] == [math.inf, -math.inf]
    assert list(value['mixed'].items()) == [
        (1, 'int'), ('1', 'string'), (None, 'nil'), ('null', 'text'),
        (datetime.date(2026, 12, 20), 'day'), ('2026-12-20', 'label'),
    ]
    assert value['first'] is value['second']
    assert value['cycle'][0] is value['cycle']
    assert value['pair_cycle'][0][1] is value['pair_cycle']
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load('!wamf-tuple [1, 2]')


@pytest.mark.parametrize('fault', ['file', 'size', 'permissions', 'unsafe', 'malformed', 'sequence',
                                       'invalid-integer', 'invalid-timestamp', 'control-extra', 'control-size'])
def test_real_bootstrap_rejects_invalid_input_without_printing_values(tmp_path, fault):
    with ExitStack() as resources:
        snapshot_fd, size = resources.enter_context(open_snapshot({}))
        if fault == 'file':
            regular = resources.enter_context((tmp_path / 'config.yml').open('w+b'))
            regular.write(b'{}\n')
            regular.flush()
            snapshot_fd = regular.fileno()
        elif fault == 'size':
            size += 1
        elif fault == 'permissions':
            os.fchmod(snapshot_fd, 0o644)
        elif fault in ('unsafe', 'malformed', 'sequence', 'invalid-integer', 'invalid-timestamp'):
            content = {
                'unsafe': b'key: !!python/name:os.getcwd',
                'malformed': b'key: [synthetic-private-value',
                'sequence': b'[synthetic-private-value]',
                'invalid-integer': b'key: !!int synthetic-private-value',
                'invalid-timestamp': b'key: !!timestamp synthetic-private-value',
            }[fault]
            os.ftruncate(snapshot_fd, len(content))
            assert os.pwrite(snapshot_fd, content, 0) == len(content)
            size = len(content)

        local, remote = socket.socketpair()
        resources.enter_context(local)
        resources.enter_context(remote)
        lifeline, keepalive = os.pipe()
        resources.callback(os.close, lifeline)
        resources.callback(os.close, keepalive)
        database = tmp_path / 'db'
        # Prevent a malformed bootstrap from touching any deployment storage.
        payload = {'database': str(database)}
        if fault == 'control-extra':
            payload['config'] = {'secret': 'synthetic-private-value'}
        control = json.dumps(payload).encode()
        if fault == 'control-size':
            control += b' ' * BOOTSTRAP_BYTES
        with subprocess.Popen(
            [sys.executable, '-I', '-B', str(ENTRY), 'retention', str(remote.fileno()),
             str(lifeline), '-1', str(snapshot_fd), str(size)],
            pass_fds=(remote.fileno(), lifeline, snapshot_fd),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as child:
            remote.close()
            try:
                local.settimeout(5)
                try:
                    local.sendall(control)
                    local.shutdown(socket.SHUT_WR)
                except BrokenPipeError:
                    assert fault == 'control-size'
                stdout, stderr = child.communicate(timeout=8)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=5)
        assert child.returncode == 2
        assert stdout == b''
        assert stderr == b'Invalid native worker bootstrap\n'
        assert not database.exists()
