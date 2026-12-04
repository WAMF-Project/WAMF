# Archive persistence

Legacy event snapshots, legacy clips and representative review downloads share
`ArchiveDirectory.publish`. It uses a private, random, exclusive staging entry
in the destination directory, validates nonempty bounded completion, flushes and
fsyncs the file, then atomically replaces the final directory entry and fsyncs
the directory. Transport limits, deadlines, status handling and cancellation
remain in the Frigate transport. The writer also enforces its byte limit and
checks the supplied review stop event before publication.

A pre-publication failure removes only the staging inode created by that call;
it preserves previous final bytes. Failure of directory fsync after replacement
logs **durability uncertain** and returns the published path. Replacement has
already committed and is not reported as an unpublished failure or rolled back.
Filesystem calls are not subject to an artificial network deadline.

## Roots, containment and permissions

Configured archive roots, including mounted storage and root symlink aliases,
remain supported. They are resolved and pinned by directory descriptor. All
staging, replacement and unlink operations are relative to that descriptor.
Descendant directories use `O_DIRECTORY | O_NOFOLLOW`; leaf reuse uses no-follow,
nonblocking open plus fstat. Symlinks, nonregular files and multiply linked files
are not accepted as writable destinations or reusable archives. Historical
relative and absolute database path forms still use the canonical path helpers.

Root identity changes detected during an operation abort publication. The media
activity guard serializes cooperating writers, review finalization, retention
and deletion for one WAMF database. The archive directories and their parents
must remain trusted and permission-controlled: an uncooperative writer can
still modify names after validation or rename a pinned directory. Descriptor
pinning prevents redirecting the operation into an attacker-chosen descendant;
it is not a sandbox against another process with equivalent filesystem access.

Acquisition files are explicitly 0600. New final files use 0644 filtered by the
current process umask; the Linux `/proc/self/status` umask is read without changing
the process-global mask. If it cannot be read, publication conservatively uses
0600. Replacements preserve existing group/other read permissions and group
ownership, while keeping owner read/write and removing group/other write and
special permission bits. A failure to preserve an existing group aborts before
replacement. On Bird-Lab the observed service policy was user `ian`, umask 0022,
with existing archives mainly 0644 (some 0664); the resulting default is 0644.
No live file permissions were changed during implementation.

## Reuse and database ordering

A committed detection reference does not establish historical completion: the
previous non-atomic writer could leave a referenced, nonempty partial file.
Representative acquisition therefore reacquires historical snapshots and clips
through the same atomic writer, even when their basic filesystem checks pass.
Only successful publication results from the current operation are supplied as
completion evidence to `validated_archive_paths`, which additionally checks
containment, regular-file type, link count, nonempty size and current limits.
This does not prove JPEG or MP4 integrity. Results are retained for finalization;
the event-ID mapping acquires each representative once within that operation.
Failed reacquisition leaves existing bytes untouched and returns no newly
validated path. Review aggregation defers if an existing DB reference could not
be validated or reacquired, preserving the existing rows and references.
Without an acquisition callback it likewise defers rather than trusting historical
references. No persistent completion metadata is introduced: later retry operations
can download these media again, increasing Frigate traffic by up to one snapshot
and one clip per representative per attempt compared with historical reuse.

Files are published before database references commit, under the existing media
guard. The complete review plan is rechecked in the finalization transaction.
Review rollback/plan-change cleanup compares current committed references before
removing acquired files; existing referenced media is protected. Legacy commit
failure can leave complete unreferenced media for normal orphan retention.
There is no SQLite/filesystem joint transaction, schema change, archive migration
or persistent completeness catalogue.

Expired-media retention commits removal of each expired reference before checking
all remaining snapshot and clip references, including historical path aliases.
It unlinks only when none remain. Reference-query/unlink failure preserves the
file and attempts to restore the expired reference. A failed database clear does
not permit unlink. Existing report-only semantics and media guards remain active.

## Abandoned staging files

New staging names match exactly:

```
.wamf-archive-[32 lowercase hexadecimal characters].jpg.part
.wamf-archive-[32 lowercase hexadecimal characters].mp4.part
```

The existing orphan retention scan handles these under its media activity guard.
Deletion requires retention enabled, media deletion enabled, orphan scanning
enabled and orphan deletion enabled. Entries must be regular files with one link,
owned by the current effective UID, without group/other write permission, and
**at least 24 hours older than both mtime and ctime**. Recent, unsafe, differently
owned or malformed entries remain untouched. These entries use the existing
orphan counts; no new scheduler, worker or persistent state is introduced.
Historical `.pending` entries are always preserved for explicit operator review.
Other ordinary orphan-media rules remain unchanged; archive roots should be
WAMF-owned directories rather than general-purpose storage folders.

SIGKILL can leave a private staging file, or a complete published file without a
DB reference if interruption follows replacement. Normal exception/cancellation
cleanup is best effort; failed cleanup is reported and can age out through
retention. The bounded child-process regression kills an acquisition before
publication and verifies that the previous final file survives. This is process
termination testing, not power-loss testing. File fsync and directory fsync
improve durability but do not establish hardware or mount-specific power-loss
guarantees.
