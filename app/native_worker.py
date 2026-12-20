"""Private direct-exec entry point for the three resident worker roles."""

import json
import os
import signal
import socket
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path


def _watch_core(fd):
    with os.fdopen(fd, 'rb') as lifeline:
        lifeline.read(1)
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(35)
    os._exit(1)


def _receive(control, limit, timeout):
    buffer = bytearray()
    deadline = time.monotonic() + timeout
    while len(buffer) <= limit:
        control.settimeout(max(0.001, deadline - time.monotonic()))
        chunk = control.recv(min(65536, limit + 1 - len(buffer)))
        if not chunk:
            return json.loads(buffer.decode('utf-8'))
        buffer.extend(chunk)
        if time.monotonic() >= deadline:
            break
    raise ValueError('Invalid worker bootstrap size or deadline')


def main():
    role, *args = sys.argv[1:]
    fields = {
        'webui': {'restart', 'core_pid', 'signing_key'},
        'mqtt': {'generation'},
        'retention': set(),
    }
    web = role == 'webui'
    if role not in fields or len(args) != (6 if web else 5):
        return 2
    try:
        *endpoints, snapshot_fd, snapshot_size = map(int, args)
        control_fd, lifeline_fd, diagnostic_fd, *restart_fd = endpoints
        for fd in (*endpoints, snapshot_fd):
            if fd >= 0:
                os.set_inheritable(fd, False)
    except (OSError, ValueError):
        print('Invalid native worker bootstrap', file=sys.stderr)
        return 2

    from app.process_control import (
        BOOTSTRAP_BYTES,
        BOOTSTRAP_SECONDS,
        RestartCapability,
        configure_worker_signals,
    )
    from app.worker_config_snapshot import read_snapshot

    configure_worker_signals()
    threading.Thread(target=_watch_core, args=(lifeline_fd,), daemon=True).start()

    with ExitStack() as resources:
        control = resources.enter_context(socket.socket(fileno=control_fd))
        diagnostic = (resources.enter_context(socket.socket(fileno=diagnostic_fd))
                      if diagnostic_fd >= 0 else None)
        try:
            snapshot = resources.enter_context(os.fdopen(snapshot_fd, 'rb'))
            data = _receive(control, BOOTSTRAP_BYTES, BOOTSTRAP_SECONDS)
            if (type(data) is not dict or data.keys() != {'database'} | fields[role]
                    or type(data['database']) is not str
                    or not Path(data['database']).is_absolute()):
                raise ValueError('Invalid worker bootstrap')
            if web and (type(data['core_pid']) is not int or data['core_pid'] != os.getppid()
                        or type(data['restart']) is not str
                        or data['signing_key'] is not None and type(data['signing_key']) is not str):
                raise ValueError('Invalid web bootstrap')
            if role == 'mqtt' and (type(data['generation']) is not str or len(data['generation']) != 32):
                raise ValueError('Invalid MQTT bootstrap')
            config = read_snapshot(snapshot, snapshot_size)
            snapshot.close()
        except (OSError, ValueError, TypeError, RecursionError, OverflowError):
            print('Invalid native worker bootstrap', file=sys.stderr)
            return 2

        from app.database_lifecycle import database_consumer

        database = Path(data['database'])
        with database_consumer(database):
            if role == 'retention':
                from app.retention_scheduler import run_scheduler_child

                control.close()
                return run_scheduler_child(config)

            from speciesid import run_mqtt_client, run_webui
            if web:
                from app.mqtt_runtime import MqttRuntimeReader
                from app.security import set_native_signing_key

                set_native_signing_key(data['signing_key'])
                restart = resources.enter_context(socket.socket(fileno=restart_fd[0]))
                capability = RestartCapability(restart, data['restart'], data['core_pid'])
                reader = MqttRuntimeReader(diagnostic) if diagnostic is not None else None
                if reader is not None:
                    resources.callback(reader.close)

                def ready():
                    control.sendall(b'1')
                    control.close()

                return run_webui(reader, config, database, capability, ready=ready)

            from app.mqtt_runtime import MqttRuntimeWriter

            control.close()
            writer = MqttRuntimeWriter(data['generation'])
            return run_mqtt_client(writer, config, database, diagnostic=diagnostic)


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    raise SystemExit(main() or 0)
