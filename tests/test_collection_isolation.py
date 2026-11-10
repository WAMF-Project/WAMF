"""Cold collection must preserve real dependencies and the caller's environment."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SUBLABEL = 'tests/test_frigate_sublabel.py::test_get_scientific_name_exact_match'
CLASSIFIER = 'tests/test_classifier.py::test_litert_initialization_and_category_compatibility'
CONFIGURATION = 'tests/test_new_species.py::test_load_config_uses_shared_config_path'

# Fresh interpreters are necessary: preloaded NumPy would hide setdefault-based
# poisoning. Each child runs only three small tests, never another full suite.
COLLECTION_CHECK = '''
import importlib
import os
import sys
from types import ModuleType

import pytest

keys = ('WHOSATMYFEEDER_CONFIG', 'WAMF_SECRET_KEY')
environment = {key: os.environ.get(key) for key in keys}
dependencies = ('numpy', 'ai_edge_litert', 'ai_edge_litert.interpreter',
                'PIL', 'PIL.Image', 'PIL.ImageOps', 'paho', 'paho.mqtt', 'paho.mqtt.client')
assert all(name not in sys.modules for name in dependencies)

class CollectionBoundary:
    def pytest_collection_finish(self, session):
        for key in keys:
            assert os.environ.get(key) == environment[key], key
        for name in dependencies:
            module = sys.modules.get(name)
            if module is None:
                # Collection need not import unused optional submodules.
                module = importlib.import_module(name)
            assert isinstance(module, ModuleType), name
            assert module.__spec__ is not None, name
            assert importlib.import_module(name) is module, name
        import speciesid
        assert speciesid.np is sys.modules['numpy']
        assert speciesid.Image is sys.modules['PIL.Image']
        assert speciesid.mqtt is sys.modules['paho.mqtt.client']
        assert speciesid.Interpreter is sys.modules['ai_edge_litert.interpreter'].Interpreter

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_teardown(self, item):
        yield
        for key in keys:
            assert os.environ.get(key) == environment[key], key

raise SystemExit(pytest.main(sys.argv[1:], plugins=[CollectionBoundary()]))
'''


@pytest.mark.parametrize('selection,configured', [
    ((SUBLABEL, CLASSIFIER, CONFIGURATION), False),
    ((CLASSIFIER, SUBLABEL, CONFIGURATION), True),
], ids=['sublabel-first-unset-environment', 'classifier-first-existing-environment'])
def test_cold_collection_preserves_dependencies_and_environment(tmp_path, selection, configured):
    environment = dict(os.environ)
    for key in ('WHOSATMYFEEDER_CONFIG', 'WAMF_SECRET_KEY', 'PYTHONPATH', 'PYTEST_ADDOPTS'):
        environment.pop(key, None)
    environment['PYTHONDONTWRITEBYTECODE'] = '1'
    if configured:
        # The fixture must restore this override without opening it.
        environment['WHOSATMYFEEDER_CONFIG'] = str(tmp_path / 'unused-existing-override.yml')
    result = subprocess.run(
        [sys.executable, '-B', '-c', COLLECTION_CHECK, '-p', 'no:cacheprovider',
         '--basetemp', str(tmp_path / 'pytest'), '-q', '--tb=short', *selection],
        cwd=ROOT, env=environment, capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '3 passed' in result.stdout
