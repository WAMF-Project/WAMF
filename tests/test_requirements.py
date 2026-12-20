"""Keep Python runtime/dev installation paths on the canonical manifests."""
from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _entries(name):
    return [line.strip() for line in (ROOT / name).read_text().splitlines()
            if line.strip() and not line.lstrip().startswith('#')]


def _pinned_names(entries):
    names = []
    for entry in entries:
        match = re.fullmatch(r'([A-Za-z0-9_.-]+)==([0-9][A-Za-z0-9_.+]*)', entry)
        assert match, f'Expected an exact package pin: {entry}'
        names.append(re.sub(r'[-_.]+', '-', match[1]).lower())
    assert len(names) == len(set(names)), 'Duplicate normalized package name'
    return set(names)


def test_canonical_manifests_separate_pinned_runtime_and_dev_dependencies():
    runtime = _pinned_names(_entries('requirements.txt'))
    dev_entries = _entries('requirements-dev.txt')
    assert dev_entries[0] == '-r requirements.txt'
    dev = _pinned_names(dev_entries[1:])
    assert {'pytest', 'pytest-cov'} <= dev
    assert not runtime & dev
    assert not runtime & {'pytest', 'pytest-cov', 'coverage', 'ruff', 'playwright'}
    assert 'playwright' not in dev
    assert {'flask', 'werkzeug', 'numpy', 'ai-edge-litert',
            'paho-mqtt', 'pillow', 'pyyaml', 'requests', 'apscheduler', 'tzdata'} <= runtime
    assert not (ROOT / 'requirements').exists()
    assert {p.name for p in ROOT.glob('requirements*.txt')} == {
        'requirements.txt', 'requirements-dev.txt',
    }


def test_tooling_constraints_keep_pip_pin_for_bootstrap():
    entries = _entries('constraints-tooling.txt')
    assert _pinned_names(entries) == {'pip', 'ruff'}
    assert 'pip==26.3' in entries


def test_docker_and_ci_install_canonical_manifests():
    dockerfile = (ROOT / 'Dockerfile').read_text()
    assert 'COPY requirements.txt constraints-tooling.txt ./' in dockerfile
    assert 'COPY scripts/bootstrap-pip.sh ./scripts/bootstrap-pip.sh' in dockerfile
    pip_install = 'python -m pip --disable-pip-version-check install --no-cache-dir --only-binary=:all: -r requirements.txt'
    pip_absent = "python -c \"import importlib.util, sys; sys.exit(importlib.util.find_spec('pip') is not None)\""
    assert (
        'RUN sh scripts/bootstrap-pip.sh python \\\n'
        f'    && {pip_install} \\\n'
        '    && python -m pip check \\\n'
        '    && python -m pip --disable-pip-version-check uninstall --yes pip \\\n'
        f'    && {pip_absent}\n'
    ) in dockerfile
    assert 'requirements-dev.txt' not in dockerfile
    workflow = yaml.safe_load((ROOT / '.github/workflows/test.yml').read_text())
    steps = workflow['jobs']['test']['steps']
    setup = next(step['with'] for step in steps if step.get('uses', '').startswith('actions/setup-python@'))
    assert setup['python-version'] == '3.14.11'
    assert setup['cache'] == 'pip'
    assert set(setup['cache-dependency-path'].splitlines()) == {'requirements.txt', 'requirements-dev.txt'}
    install = next(step['run'] for step in steps if '-r requirements-dev.txt' in step.get('run', ''))
    assert 'sh scripts/bootstrap-pip.sh python &&' in install
    assert 'python -m pip install -r requirements-dev.txt --only-binary=:all:' in install


def test_release_validates_and_scans_the_same_image_before_publishing():
    workflow = yaml.safe_load((ROOT / '.github/workflows/publish.yml').read_text())
    steps = workflow['jobs']['publish']['steps']
    build = next(i for i, step in enumerate(steps) if 'docker build ' in step.get('run', ''))
    validate = next(i for i, step in enumerate(steps) if 'docker run ' in step.get('run', ''))
    scan = next(i for i, step in enumerate(steps) if step.get('uses', '').startswith('aquasecurity/trivy-action@'))
    publish = next(i for i, step in enumerate(steps) if 'docker push ' in step.get('run', ''))
    assert build < validate < scan < publish
    assert '--platform linux/amd64 -t wamf:release-candidate' in steps[build]['run']
    assert '--network none wamf:release-candidate' in steps[validate]['run']
    assert steps[scan]['with']['image-ref'] == 'wamf:release-candidate'
    assert steps[scan]['with']['exit-code'] == '1'
    assert 'docker tag wamf:release-candidate "$tag"' in steps[publish]['run']

    registry = next(step['with'] for step in steps if step.get('id') == 'meta')
    compose = yaml.safe_load((ROOT / 'docker-compose.yml').read_text())
    repository, tag = compose['services']['wamf']['image'].rsplit(':', 1)
    assert repository == registry['images']
    assert 'type=semver,pattern={{version}}' in registry['tags'].splitlines()
    assert re.fullmatch(r'\d+\.\d+\.\d+', tag)


def test_supported_install_paths_do_not_reference_removed_manifests():
    paths = [ROOT / name for name in ('Dockerfile', 'README.md', 'Makefile')]
    for directory in ('.github/workflows', 'docs', 'scripts'):
        paths.extend(path for path in (ROOT / directory).rglob('*')
                     if path.is_file() and path.suffix in {'.md', '.yml', '.yaml', '.sh'})
    for path in paths:
        assert 'requirements/' not in path.read_text(), str(path.relative_to(ROOT))
