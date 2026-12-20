# WAMF Development Instructions

## Development environment

- Use the approved `.venv314` environment (CPython 3.14.11) for WAMF application execution during development, focused tests, full regression testing and release qualification.
- Do not use `.venv311` or `.venv312` for WAMF work or introduce additional Python development environments without explicit authorisation.
- Do not maintain obsolete interpreter compatibility solely for historical reasons.
- Do not modify the development environment or dependencies unless the task requires it.
- Security auditing tools are maintained separately from the WAMF application environment. Verify their locations before use.
- Do not add development or security auditing tools to production dependencies unless explicitly required.

## Architectural principles

- Follow KISS (Keep It Simple, Stupid). Keep WAMF focused on wildlife monitoring. Own wildlife-specific application logic and delegate generic infrastructure to suitable established facilities where practical.
- Check what the standard library, dependencies and operating system already provide before adding code, abstractions or dependencies. Reuse suitable established solutions and prefer public, documented APIs.
- Optimise overall maintenance burden. Treat code size and dependency counts as factors in that judgement. Add abstractions only for demonstrated needs.
- If successive fixes add disproportionate complexity, reconsider the architecture before applying another patch. Assess maintainability independently of test results and reassess unsuitable designs on their merits regardless of past investment.
- Preserve security, reliability, data integrity, resource efficiency and supported deployment paths when simplifying an implementation. Preserve configuration and data migration paths when retiring obsolete runtime architectures.

## Change discipline

- Keep changes focused on the requested task.
- Do not perform unrelated refactors or cleanup.
- Preserve supported functionality, existing user data, configuration migrations, database migrations and valid upgrade paths.
- Preserve existing configuration and API compatibility unless a task explicitly changes it.
- For significant changes, investigate current behaviour before implementing.
- Separate investigation, implementation and validation into manageable stages.
- Do not commit, push, rebase, tag, or change branches unless explicitly requested.
- Never force-push.

## Independent review

Obtain independent review before finalising significant changes involving architecture, security-sensitive functionality, database concurrency or data integrity, process or worker lifecycle management, or deployment or runtime behaviour.

The review must assess correctness, security, reliability, maintainability and whether the implementation is proportionate to the actual requirements.

## Validation

For implementation work:

1. Run the most relevant focused tests first.
2. Run the complete Python test suite before declaring substantial work ready.
3. Run `git diff --check`.
4. Run Ruff when appropriate, using the separately maintained auditing environment and the repository's configuration.

The complete Python test suite is authoritative for regression testing. Run it with the approved environment.

```bash
.venv314/bin/python -m pytest -q
```

- Use existing Makefile targets where appropriate, after verifying their definitions.
- Do not claim tests passed unless they were executed and their results verified.
- Do not remove tests, weaken assertions, suppress failures or silence warnings merely to obtain a passing suite.
- When a test fails, investigate production behaviour, fixture ownership, execution order and leaked runtime state before changing the test.
- Preserve meaningful regression coverage when replacing implementations.
- Do not introduce parallel pytest execution without explicit authorisation and verified isolation.

Do not depend on live Frigate, MQTT, cameras, external APIs or Bird-Lab media in unit tests unless the task explicitly requires integration testing.

## Test isolation and fixture ownership

Reuse the existing test isolation infrastructure where it meets the test's needs.

Relevant files include:

- `tests/conftest.py` — shared fixtures and synthetic default configuration.
- `tests/storage_sandbox.py` — temporary storage containment.
- `tests/flask_startup.py` — Flask startup and lifecycle test support.
- `tests/worker_subprocess.py` — bounded subprocess execution for worker-related tests.

### Configuration and secrets

- Use synthetic, test-owned configuration and secrets. Preserve the function-scoped defaults established by `tests/conftest.py` and keep tests independent of checkout configuration, real credentials and the deployment environment.
- Use explicit synthetic configuration overrides when testing alternative, missing or malformed configurations.
- Preserve intentional environment-variable and signing-key precedence tests.
- Restore configuration and environment changes after each test, including exceptional exits.
- Avoid import-time configuration mutations or persistent global environment changes.
- Tests that intentionally bypass default fixtures must establish their own safe configuration and storage boundaries.

### Database and storage

- Use the existing private database workspace fixtures.
- Treat session-scoped migrated database seeds as read-only copy sources.
- Do not share writable database files between unrelated tests.
- Keep database, configuration, media, model, backup and restore operations within test-owned temporary storage.
- Validate storage targets before starting concurrent workers or operations.
- Ensure test failures cannot redirect writes into real WAMF data directories.
- Preserve external-storage sentinel regressions where they protect containment boundaries.

### Flask and application lifecycle

- Respect existing application, client and startup fixture ownership.
- Use function-scoped Flask clients where request or session isolation is required.
- Do not introduce application startup or background-service side effects during test collection.
- Ensure nested startup contexts restore their enclosing runtime state.
- Release lifecycle ownership and worker resources before restoring dependent configuration or storage bindings.
- Do not assume that passing tests in one execution order proves collection or lifecycle isolation.

### Background workers and subprocesses

- Tests starting threads or child processes must explicitly own their lifetime.
- Release and join workers before removing the patches, configuration or storage they depend on.
- Use bounded waits and propagate worker exceptions.
- Avoid unbounded blocking operations in the main pytest process.
- Use disposable child processes for scenarios that can become permanently blocked.
- Enforce parent-side deadlines and terminate and reap child processes on timeout.
- Account for descendant processes when a test can create them.
- Preserve meaningful signal-handling, concurrency and shutdown assertions.
- Ensure subprocesses receive synthetic configuration and secrets rather than inadvertently inheriting deployment values.
- Do not use global mocks or collection-time `sys.modules` replacement to bypass test dependencies.
- Avoid blanket network blocking or broad process-management frameworks without a demonstrated requirement.

### Fixture scope and teardown

- Respect pytest fixture dependencies and teardown ordering.
- Session-scoped resources must not depend on temporary function-scoped resources.
- Restore incoming global references and runtime bindings rather than assuming their original values were `None`.
- Do not remove temporary storage while dependent workers or processes remain active.
- Prefer reversible pytest fixtures and scoped monkeypatching over persistent global state changes.
- Add regression coverage for exceptional cleanup when a failure could escape the test's isolation boundary.

## Configuration

- Use the canonical WAMF configuration loading, migration, validation and persistence boundaries.
- Do not introduce independent configuration readers/writers when an existing boundary is available.
- Preserve partial Settings POST semantics.
- Keep configuration persistence atomic and protect credentials, including separated secrets. Never expose real credentials in logs, tests, reports or UI.

## Database changes

- Use the existing schema reconciliation/migration infrastructure.
- Schema migrations must be idempotent.
- Structural/data migrations must be transactional where appropriate.
- Do not record a migration as complete before the migration itself succeeds.
- Preserve valid existing data unless the task explicitly requires otherwise.
- Add meaningful migration and rollback regression coverage when changing persistent data structures.

## Retention architecture

Keep these responsibilities separate:

- Retention service: cleanup policy and execution.
- Retention state: durable observational state about completed/acquired executions.
- Retention scheduler: decides when automatic retention runs.
- Admin UI: configuration and presentation.

The A1 execution guard is authoritative for retention overlap.

Do not use retention operational state as configuration or scheduler state.

Automatic retention scheduling is owned by the WAMF supervisor and must not be started by Flask imports or routes.

One running WAMF Core supervisor per WAMF database is the supported deployment model.

## Process lifecycle

- `speciesid.py` is the production supervisor/lifecycle authority.
- Background services should have explicit supervisor ownership.
- Avoid import-time side effects.
- Child processes must participate correctly in shutdown and restart/re-exec.
- Do not make local maintenance services unnecessarily dependent on MQTT or Frigate availability.
- Ensure workers and subprocesses have defined startup, shutdown and failure behaviour.

## Security

- Prefer fail-closed authentication and validated configuration.
- Preserve safe filesystem operations and explicit media containment.
- Use bounded network requests and appropriate timeouts.
- Avoid unnecessary production dependencies.
- Consider Docker image size, dependency vulnerabilities and runtime privileges when changing deployment behaviour.
- Distinguish confirmed vulnerabilities from potential findings and false positives.
- Add regression coverage for security-sensitive fixes.

## Code quality

- Follow the existing code style and project conventions.
- Do not silence warnings or lint findings merely to make checks pass.

## Reporting

At the end of implementation work, report:

- Files changed.
- Important implementation decisions.
- Tests and checks run, with their actual results.
- Known limitations, risks or concerns.
- Any unverified assumptions or untested execution paths.
- Whether any commit or push was performed.

Distinguish verified results from source-reviewed conclusions.

Do not describe proposed functionality as implemented until it has been completed and verified.
