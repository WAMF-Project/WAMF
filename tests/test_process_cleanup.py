"""Bounded subprocess cleanup and atomic restart scheduling."""

import json
import logging
import os
import signal
import subprocess
import threading
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from app import process_control as control

logger = logging.getLogger(__name__)


def test_termination_failure_does_not_skip_other_workers():
    broken, peer = MagicMock(pid=1), MagicMock(pid=2)
    broken.terminate.side_effect = OSError('TERM failure')
    broken.wait.side_effect = [subprocess.TimeoutExpired('worker', 0), -9]
    peer.wait.return_value = 0
    with pytest.raises(RuntimeError, match='restart refused'), control.WorkerSupervisor() as owner:
        owner.children.update({broken: 0, peer: 10})
        owner._request_shutdown(signal.SIGUSR1, None)
    peer.terminate.assert_called_once()
    peer.wait.assert_called_once()
    broken.kill.assert_called_once()
    assert len(broken.wait.call_args_list) == 2


def test_wait_failure_still_reaps_other_workers():
    broken, peer = MagicMock(pid=1), MagicMock(pid=2)
    broken.wait.side_effect = [OSError('wait failed'), 0]
    peer.wait.return_value = 0
    with pytest.raises(RuntimeError, match='restart refused'), control.WorkerSupervisor() as owner:
        owner.children.update({broken: 10, peer: 10})
        owner._request_shutdown(signal.SIGUSR1, None)
    broken.kill.assert_called_once()
    peer.wait.assert_called_once()


def test_launcher_passes_only_role_descriptors_and_keeps_signing_key_out_of_environment(monkeypatch):
    owner = control.WorkerSupervisor()
    monkeypatch.setenv('WAMF_SECRET_KEY', 'synthetic-signing-key')
    monkeypatch.setenv('PYTHONPATH', '/untrusted')
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', 'synthetic.yml')
    monkeypatch.setattr(owner, '_wait_for_web', lambda channel: None)
    child = MagicMock(pid=1, wait=MagicMock(return_value=0))
    with ExitStack() as resources, owner:
        copies = []

        def popen(*args, **options):
            peer = resources.enter_context(os.fdopen(os.dup(options['pass_fds'][0]), 'rb'))
            copies.append(peer)
            return child

        launch = resources.enter_context(patch.object(control.subprocess, 'Popen', side_effect=popen))
        capability = owner.create_restart_capability()
        restart_fd = capability.endpoint.fileno()
        owner.start('webui', {'private': 'snapshot-only-value'}, '/synthetic.db')
        invocation = launch.call_args.args[0]
        options = launch.call_args.kwargs
        assert invocation[4] == 'webui'
        assert 'synthetic-signing-key' not in repr(invocation)
        assert 'snapshot-only-value' not in repr(invocation)
        assert 'WAMF_SECRET_KEY' not in options['env']
        assert 'PYTHONPATH' not in options['env']
        assert os.path.isabs(options['env']['WHOSATMYFEEDER_CONFIG'])
        assert options['close_fds'] is True
        assert len(options['pass_fds']) == 4
        assert restart_fd == options['pass_fds'][-2]
        assert int(invocation[-2]) == options['pass_fds'][-1]
        payload = json.load(copies[0])
        assert set(payload) == {'database', 'restart', 'core_pid', 'signing_key'}
        assert payload['signing_key'] == 'synthetic-signing-key'
        assert capability.endpoint.fileno() == -1
        for index in (0, 2, 3):
            with pytest.raises(OSError):
                os.fstat(options['pass_fds'][index])
    child.wait.assert_called_once()


@pytest.mark.parametrize('failure', ['prepare', 'stopping', 'creation', 'interruption',
                                    'readiness', 'readiness-interruption'])
def test_snapshot_is_closed_on_launch_failure(monkeypatch, failure):
    from app import worker_config_snapshot as snapshots

    owner = control.WorkerSupervisor()
    child = MagicMock(wait=MagicMock(return_value=0))
    descriptor = []
    create = os.memfd_create
    def create_snapshot(*args):
        fd = create(*args)
        descriptor.append(fd)
        return fd

    chmod = os.fchmod
    def prepare(fd, mode):
        if failure == 'prepare':
            raise OSError('snapshot preparation failed')
        chmod(fd, mode)
        if failure == 'stopping':
            owner._request_shutdown(signal.SIGTERM, None)

    def readiness(channel):
        with pytest.raises(OSError):
            os.fstat(descriptor[0])
        if failure == 'readiness-interruption':
            raise KeyboardInterrupt
        raise RuntimeError('listener failed')

    monkeypatch.setattr(snapshots.os, 'memfd_create', create_snapshot)
    monkeypatch.setattr(snapshots.os, 'fchmod', prepare)
    monkeypatch.setattr(owner, '_wait_for_web', readiness)
    with ExitStack() as resources, owner:
        def launch(*args, **kwargs):
            assert descriptor[0] in kwargs['pass_fds']
            if failure == 'creation':
                raise OSError('launch failure')
            if failure == 'interruption':
                raise KeyboardInterrupt
            resources.callback(os.close, os.dup(kwargs['pass_fds'][0]))
            return child

        popen = MagicMock(side_effect=launch)
        monkeypatch.setattr(control.subprocess, 'Popen', popen)
        owner.create_restart_capability()
        if failure == 'stopping':
            assert owner.start('webui', {}, '/synthetic.db') is None
        else:
            error = {'prepare': OSError, 'creation': OSError, 'interruption': KeyboardInterrupt,
                     'readiness': RuntimeError, 'readiness-interruption': KeyboardInterrupt}[failure]
            with pytest.raises(error):
                owner.start('webui', {}, '/synthetic.db')
        assert len(descriptor) == 1
        with pytest.raises(OSError):
            os.fstat(descriptor[0])
    assert popen.call_count == int(failure not in {'prepare', 'stopping'})
    assert child.wait.call_count == int(failure.startswith('readiness'))


@pytest.mark.parametrize('failure', ['construction', 'start'])
def test_failed_restart_start_can_be_retried(monkeypatch, failure):
    capability = MagicMock()
    monkeypatch.setattr(control, '_restart_capability', capability)
    monkeypatch.setattr(control, '_restart_scheduled', False)
    with patch.object(control.threading, 'Thread') as thread, patch.object(control.time, 'sleep'):
        if failure == 'construction':
            thread.side_effect = RuntimeError('construction fault')
        else:
            thread.return_value.start.side_effect = RuntimeError('start fault')
        with pytest.raises(RuntimeError, match='fault'):
            control.schedule_restart(0)
        assert not control._restart_scheduled
        thread.side_effect = None
        thread.return_value.start.side_effect = None
        control.schedule_restart(0)
        assert control._restart_scheduled
        thread.call_args.kwargs['target']()
        capability.request.assert_called_once()
        control.schedule_restart(0)
        assert thread.call_count == 2


def test_concurrent_restart_requests_start_one_thread(monkeypatch):
    capability = MagicMock()
    monkeypatch.setattr(control, '_restart_capability', capability)
    monkeypatch.setattr(control, '_restart_scheduled', False)
    barrier = threading.Barrier(9)
    errors = []

    def request():
        try:
            barrier.wait(timeout=3)
            control.schedule_restart(0)
        except Exception as error:
            errors.append(error)
            logger.exception('Concurrent restart request failed')

    # Construct real calling threads before replacing only the scheduled one.
    callers = [threading.Thread(target=request) for _ in range(8)]
    with patch.object(control.threading, 'Thread') as scheduled:
        for caller in callers:
            caller.start()
        barrier.wait(timeout=3)
        for caller in callers:
            caller.join(timeout=3)
            assert not caller.is_alive()
        assert not errors
        assert scheduled.call_count == 1
        scheduled.return_value.start.assert_called_once()
        scheduled.call_args.kwargs['target']()
    capability.request.assert_called_once()
