# Secret scanning

Gitleaks is an external audit tool, separate from WAMF's Python environments.
`scripts/gitleaks-release.env` is the canonical release and Linux x86_64 archive
checksum declaration. Both local and CI installation consume it; updating the
scanner requires reviewing that declaration against the official release and
rerunning the coverage checks. Other platforms need a separately verified
distribution declaration before using the installer.

## Local installation and executable selection

From a trusted checkout on Linux x86_64, choose a new, user-owned directory:

```bash
sh scripts/install-gitleaks.sh "$HOME/tools/wamf-gitleaks"
export GITLEAKS="$HOME/tools/wamf-gitleaks/gitleaks"
```

The installer downloads the official GitHub release over HTTPS, checks the
declared SHA-256 before extraction/execution, verifies the version and installs
only Gitleaks. It requires standard shell, curl, tar, sha256sum and install tools.
It refuses an existing destination executable; choose a fresh tool directory for
an upgrade. No sudo, Python package installation or replacement of
`/usr/bin/gitleaks` is needed. The scan commands use `GITLEAKS` explicitly, or
`gitleaks` on PATH, and reject a different version. Installing from an untrusted
checkout could change the trusted checksum; review changes to the release
declaration, scanning scripts, configuration and workflows.

## Current tracked content

Run from the repository root:

```bash
GITLEAKS="$HOME/tools/wamf-gitleaks/gitleaks" bash scripts/scan-secrets.sh tracked
```

This copies the current working-tree contents of paths listed by `git ls-files`
into a private disposable snapshot, scans that snapshot, and removes it on exit.
Tracked edits and examples are included; deleted working-tree files have no
current content to scan. The snapshot is not restricted to index contents.
Untracked and ignored files are excluded. Newly created files must be reviewed
and added to Git before this command includes them. Symlinks in any tracked path
component and non-regular entries are rejected for explicit review, preventing
the snapshot from following external storage. Submodule contents require separate
scope and review.

## Reachable repository history

```bash
GITLEAKS="$HOME/tools/wamf-gitleaks/gitleaks" bash scripts/scan-secrets.sh history
```

The command requires a non-shallow repository and explicitly uses
`--log-opts='--all --full-history -m'`. It scans the fetched commits reachable from
local branches, tags and remote-tracking refs. It does not fetch remote refs,
inspect reflogs/dangling objects or cover history absent from the checkout.
`-m` includes merge-parent diffs, covering merge resolutions and potentially
reporting the same historical content again at a merge commit.
It complements the current-content scan, which catches uncommitted tracked edits.

## Configuration and reviewed exceptions

`.gitleaks.toml` extends the default scanner protections without project-wide
path exclusions. All example configuration files are eligible for detection.
The shared commands also ignore inline `gitleaks:allow` comments so a source
comment alone cannot bypass detection. Exceptions must be reviewed separately;
unknown findings remain failures pending administrator review.

`.gitleaksignore` contains six exact historical fingerprints, all
`generic-api-key` matches in the following two files at three commits:
`6cbe6d1e9824e88068070f2b497c239042be8c30`,
`1545a2ab0d33a394d4cf40195a473625d5dde00d` and
`e218ed35bd954cb34cf2edb612e65cf188717f83`.

| Historical file | Line | Review rationale |
| --- | ---: | --- |
| `static/vendor/monaco-editor/0.52.2/min/vs/language/typescript/tsWorker.js` | 320 | Minified TypeScript token/kind member-expression comparison; no credential string literal. |
| `static/vendor/monaco-editor/0.52.2/min/vs/editor/editor.main.js` | 631 | Minified KeybindingResolver export/member-expression initialization; no credential string literal. |

S3C.2b verified both historical files byte-for-byte against the official published
Monaco editor package after checking its npm SHA-512 integrity, including matching
blob hashes at the two merge commits. Each exception is
bound to commit, file, rule and line. It does not exempt a vendor directory, later
commits, current files, other rules or examples. Preserve that scope when reviewing
future findings.

The nine older accepted S3 findings (PIL embedded font data, OpenCV API symbols
and NumPy deterministic test vectors) remain false positives. They are no longer
reported by the canonical scanner with its default rules. They need no project
exceptions and are not added to `.gitleaksignore`. Comparing scanner versions
against the same project configuration without merge-parent diffs yielded nine
matches on the Ubuntu scanner and two Monaco matches on the canonical scanner.
Including merge-parent diffs adds four instances of those same Monaco expressions
at the two merge commits, for six exact historical fingerprints. Counts across
versions are not interchangeable coverage guarantees.

## CI coverage and permissions

`secrets.yml` scans every push and pull request, including fork pull requests,
with read-only repository permissions, no deployment secrets and no persisted
checkout credentials. It uses `pull_request`, not `pull_request_target`. Checkout
uses `fetch-depth: 0`; the shared scripts scan current tracked content and all
reachable fetched history. For a pull request, current content is the checked-out
merge revision; reachable history is limited to the refs GitHub fetched.

The release publication workflow retains its secret gate before building or
publishing images, with the same installer, version, checksum, configuration,
redaction and both scan scopes. Existing image vulnerability scanning and
publication safeguards remain in place. Release package-write permissions remain
confined to the existing tag-publication workflow, not the PR scan job. Full
history availability does not mean that every remote or deleted ref was fetched.
Hosted CI execution must be verified from actual workflow results; local syntax
checks and running the same commands do not establish that CI has passed.

## Findings, errors and evidence

The shared scanner returns 0 for a clean scan, 10 for findings, and propagates
other nonzero configuration/execution failures. It prints an explicit failure
message; CI never uses `continue-on-error` or ignores a scanner status. Both
scan steps must pass. No paid service or license token is required.

Scans use complete redaction and a metadata-only report template. Retained report
fields are rule, file, line, commit and fingerprint. They exclude Match, Secret,
source lines, author/email and commit messages. Do not add verbose raw findings
or upload credential-bearing files/reports as CI artifacts. Retain audit evidence
in a restricted directory (0700; files 0600), using explicit file modes or a scoped
subshell so application tests keep their normal umask. Pattern scanning cannot
prove the absence of arbitrary passwords or credentials.

## Separately authorised local configuration scanning

CI and repository scans cannot inspect ignored configuration stored on individual
hosts. A genuine credential in an intentionally protected runtime secrets file
is different from a repository leak or an insecure backup. Do not copy live
configuration to CI, commit it, rotate credentials or broaden host scan scope as
part of repository scanning.

Only after separate explicit authorisation, select individual approved regular
files. Check their containment and permissions first; do not scan an entire host
directory or follow symlinks. For each approved file, the equivalent command is:

```bash
"$GITLEAKS" dir --config "$PWD/.gitleaks.toml" \
  --gitleaks-ignore-path "$PWD/.gitleaksignore" \
  --redact=100 --no-banner --no-color --ignore-gitleaks-allow \
  --timeout 300 --exit-code 10 \
  --report-format template --report-template "$PWD/scripts/gitleaks-metadata.tmpl" \
  --report-path - /explicitly/approved/regular-file
```

Use the verified selected executable and the repository root as the working
directory. Authorisation and credential handling remain host-specific; review
findings in that protected context and retain only sanitised metadata. This
procedure was documented, but no live ignored configuration was scanned in S3C.2b.
