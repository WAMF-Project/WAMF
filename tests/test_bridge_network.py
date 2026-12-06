"""Real loopback regressions bounded by the existing subprocess helper."""

import pytest

from tests.bridge_network_scenarios import bridge_scenario
from tests.worker_subprocess import run_worker_scenario


@pytest.mark.parametrize('mode', ['headers', 'drip_headers', 'dns', 'cancel',
                                 'body', 'gzip', 'statuses', 'redirect', 'disconnect'])
def test_bridge_network_bounds_and_cleanup(tmp_path, mode):
    run_worker_scenario(bridge_scenario, mode, tmp_path)
