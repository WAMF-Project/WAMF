"""Linux helper ownership across exec with read-only CPython identity checks.

The resource tracker exits when exec closes its control FD. Its PID remains our
child across exec, so the replacement must reap it before starting new workers.
Only children created in this runtime generation are eligible for the handoff.
"""

import json
import os
import re
import stat
import sys
import time
from contextlib import contextmanager
from multiprocessing import resource_tracker, util
from pathlib import Path

HANDOFF_ENV = '_WAMF_REEXEC_HELPER_FD'


def child_pids():
    return set(map(int, Path(f'/proc/{os.getpid()}/task/{os.getpid()}/children').read_text().split()))


def _identity(pid):
    fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    return int(fields[1]), int(fields[19])


def _owned_tracker(pid):
    """Recognise only CPython's registered tracker and its actual control pipe.

    No public API exposes tracker identity. The read-only singleton fields and
    interpreter flag helper below mirror CPython 3.12/3.14 ensure_running(). A
    changed invocation fails closed. We never call the private tracker _stop().
    """
    tracker = resource_tracker._resource_tracker
    if tracker._pid != pid or tracker._fd is None:
        return False
    command = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
    if command[-1:] == [b'']:
        command.pop()
    prefix = [os.fsencode(sys.executable), *map(os.fsencode, util._args_from_interpreter_flags()), b'-c']
    if len(command) != len(prefix) + 1 or command[:-1] != prefix:
        return False
    match = re.fullmatch(rb'from multiprocessing\.resource_tracker import main;main\(([0-9]+)\)', command[-1])
    if match is None:
        return False
    pipe = os.readlink(f'/proc/self/fd/{tracker._fd}')
    return (pipe.startswith('pipe:[')
            and os.readlink(f'/proc/{pid}/fd/{int(match[1])}') == pipe
            and Path(f'/proc/{pid}/exe').resolve() == Path(sys.executable).resolve())


@contextmanager
def helper_handoff(previous_children):
    helpers = []
    for pid in child_pids() - previous_children:
        try:
            parent, started = _identity(pid)
            if parent != os.getpid() or not _owned_tracker(pid):
                raise RuntimeError('Unresolved child prevents safe WAMF restart')
            # Recheck identity after reading role/descriptor metadata. A child
            # exit, concurrent reap or PID reuse must never grant authority.
            if _identity(pid) != (parent, started):
                raise RuntimeError('Restart helper identity changed')
        except OSError as error:
            raise RuntimeError('Unresolved child prevents safe WAMF restart') from error
        helpers.append([pid, started])
    descriptor = os.memfd_create('wamf-reexec-helpers', os.MFD_CLOEXEC)
    previous = os.environ.get(HANDOFF_ENV)
    try:
        payload = json.dumps({'owner': os.getpid(), 'helpers': helpers}).encode()
        if len(payload) > 4096:
            raise RuntimeError('Too many restart helpers')
        os.write(descriptor, payload)
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.set_inheritable(descriptor, True)
        os.environ[HANDOFF_ENV] = str(descriptor)
        yield
    finally:
        os.close(descriptor)
        if previous is None:
            os.environ.pop(HANDOFF_ENV, None)
        else:
            os.environ[HANDOFF_ENV] = previous


def reap_reexec_helpers(timeout=5):
    value = os.environ.pop(HANDOFF_ENV, None)
    if value is None:
        return
    descriptor = int(value)
    if (not stat.S_ISREG(os.fstat(descriptor).st_mode)
            or not os.readlink(f'/proc/self/fd/{descriptor}').startswith('/memfd:wamf-reexec-helpers')):
        raise RuntimeError('Invalid restart helper handoff')
    try:
        payload = json.loads(os.read(descriptor, 4097))
    finally:
        os.close(descriptor)
    if payload['owner'] != os.getpid() or not isinstance(payload['helpers'], list):
        raise RuntimeError('Restart helper owner mismatch')
    deadline = time.monotonic() + timeout
    for pid, started in payload['helpers']:
        while True:
            try:
                parent, current = _identity(pid)
            except FileNotFoundError as exc:
                raise RuntimeError('Restart helper ownership lost') from exc
            if parent != os.getpid() or current != started:
                raise RuntimeError('Restart helper identity mismatch')
            found, _ = os.waitpid(pid, os.WNOHANG)
            if found:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('Restart helper did not terminate')
            time.sleep(.01)
