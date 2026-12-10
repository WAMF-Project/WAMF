PYTHON := .venv312/bin/python
SERVICE := wamf.service
RUFF ?= ruff

.PHONY: help start stop restart status logs test check lint

help:
	@printf '%s\n' \
		'WAMF developer targets:' \
		'  make help     Show these targets.' \
		'  make start    Start the WAMF systemd service.' \
		'  make stop     Stop the WAMF systemd service.' \
		'  make restart  Restart the WAMF systemd service.' \
		'  make status   Show WAMF systemd service status.' \
		'  make logs     Follow the WAMF systemd journal.' \
		'  make test     Run the complete Python test suite.' \
		'  make check    Run tests, syntax checks, and diff checks.' \
		'  make lint     Run optional Ruff checks (override RUFF=/path/to/ruff).'

start:
	sudo systemctl start $(SERVICE)

stop:
	sudo systemctl stop $(SERVICE)

restart:
	sudo systemctl restart $(SERVICE)

status:
	systemctl status $(SERVICE) --no-pager

logs:
	journalctl --unit=$(SERVICE) --follow --full --no-pager --output=cat

test:
	$(PYTHON) -m pytest tests/ -v

lint:
	@set -eu; \
	expected=$$(sed -n 's/^ruff==//p' constraints-tooling.txt); \
	ruff=$$(command -v "$(RUFF)") || { \
		printf '%s\n' 'Ruff is unavailable. Install optional tooling as documented in README.md and set RUFF=/path/to/ruff.' >&2; \
		exit 2; \
	}; \
	version=$$("$$ruff" --version); \
	if [ -z "$$expected" ] || [ "$$version" != "ruff $$expected" ]; then \
		printf 'Ruff version mismatch: expected ruff %s, found %s at %s. Install using constraints-tooling.txt.\n' "$$expected" "$$version" "$$ruff" >&2; \
		exit 2; \
	fi; \
	printf 'Linting with %s (%s)\n' "$$ruff" "$$version"; \
	exec "$$ruff" check --no-cache --no-fix .

check: test
	$(PYTHON) -m compileall -q \
		app integrations routes tests \
		retention.py speciesid.py version.py wamf_paths.py webui.py
	git diff --check
