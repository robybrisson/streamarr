"""Run all of Streamarr in one process tree: ``python -m streamarr.run``.

Starts the API/picker and the range server as child processes and
keeps them running together:

* when the API exits with firstrun.RESTART_EXIT_CODE (the setup page
  saved a new config), both children are restarted so they reload it;
* when either child exits for any other reason, the other is stopped
  and the launcher exits with that code, so Docker's or systemd's
  restart policy takes over.

In a container started as root, PUID/PGID (default 1000) choose the
account the services run as, and UMASK (default 002) their umask, the
same convention as the linuxserver.io images, so files written to the
shared /data folder belong to the same user as the rest of the stack.

The separate entry points (python -m streamarr.api and
python -m streamarr.range_server) keep working for existing systemd
installs.

Stdlib only.
"""

import os
import signal
import subprocess
import sys
import time

from .firstrun import RESTART_EXIT_CODE

CHILDREN = (("api", "streamarr.api"), ("range", "streamarr.range_server"))


def _drop_privileges():
    """As root with PUID set (containers): own /config, then become PUID."""
    if os.name != "posix" or os.geteuid() != 0:
        return
    puid = os.environ.get("PUID")
    if puid is None:
        return
    uid = int(puid)
    gid = int(os.environ.get("PGID", puid))
    for path in {os.path.dirname(os.environ.get("STREAMARR_CONFIG") or ""),
                 os.path.dirname(os.environ.get("STREAMARR_DB_PATH") or "")}:
        if not path:
            continue
        os.makedirs(path, exist_ok=True)
        for root, dirs, files in os.walk(path):
            for name in [root] + [os.path.join(root, f) for f in files]:
                try:
                    os.chown(name, uid, gid)
                except OSError:
                    pass
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    os.environ["HOME"] = os.environ.get("HOME") or "/config"


def _start():
    env = dict(os.environ, STREAMARR_SUPERVISED="1", PYTHONUNBUFFERED="1")
    return {name: subprocess.Popen([sys.executable, "-m", module], env=env)
            for name, module in CHILDREN}


def _stop(procs, timeout=10):
    for proc in procs.values():
        if proc.poll() is None:
            proc.terminate()
    deadline = time.monotonic() + timeout
    for proc in procs.values():
        try:
            proc.wait(max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()


def main():
    umask = os.environ.get("UMASK")
    if umask:
        os.umask(int(umask, 8))
    _drop_privileges()
    procs = _start()
    stopping = []

    def on_signal(signum, _frame):
        stopping.append(signum)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    while True:
        if stopping:
            _stop(procs)
            return 0
        for name, proc in procs.items():
            code = proc.poll()
            if code is None:
                continue
            if name == "api" and code == RESTART_EXIT_CODE:
                print("Streamarr: config saved, restarting services",
                      flush=True)
                _stop(procs)
                procs = _start()
                break
            print(f"Streamarr: {name} exited with code {code}; stopping",
                  flush=True)
            _stop(procs)
            return code or 1
        time.sleep(0.5)


if __name__ == "__main__":
    sys.exit(main())
