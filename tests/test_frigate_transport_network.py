"""Real local I/O, isolated from the main pytest process by parent deadlines."""

import pytest

from tests import frigate_transport_scenarios as scenarios
from tests.worker_subprocess import run_worker_scenario


@pytest.mark.parametrize('mode', ['headers', 'body', 'drip'])
def test_overall_deadlines_and_recovery(tmp_path, mode):
    run_worker_scenario(scenarios.deadline_scenario, mode, tmp_path)


@pytest.mark.parametrize('mode', ['timeout', 'cancel', 'hosts'])
def test_async_dns_and_hosts_file(tmp_path, mode):
    run_worker_scenario(scenarios.dns_scenario, mode, tmp_path)


@pytest.mark.parametrize('mode', ['headers', 'body', 'drip'])
def test_shutdown_and_task_cancellation(tmp_path, mode):
    run_worker_scenario(scenarios.cancellation_scenario, mode, tmp_path)


@pytest.mark.parametrize('scenario', [scenarios.policies_scenario, scenarios.streaming_scenario,
                                     scenarios.resources_scenario, scenarios.compatibility_scenario,
                                     scenarios.tls_scenario, scenarios.tls_cn_only_scenario,
                                     scenarios.worker_shutdown_scenario,
                                     scenarios.handshake_scenario, scenarios.signal_shutdown_scenario])
def test_local_transport_behaviour(tmp_path, scenario):
    run_worker_scenario(scenario, tmp_path, timeout=15)


@pytest.mark.parametrize('kind', ['term', 'int', 'callback', 'exit_callback'])
@pytest.mark.parametrize('style', ['read', 'chunks'])
def test_streaming_interrupt_owns_pending_task(tmp_path, kind, style):
    run_worker_scenario(scenarios.streaming_interrupt_ownership_scenario,
                        kind, style, tmp_path, timeout=15)
