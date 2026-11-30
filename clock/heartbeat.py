"""Heartbeats for the supervisor.

A process calls beat(NAME) from its main loop. sv.sh's watcher restarts the process when the
heartbeat is older than the allowance the process itself wrote with it:

    /run/strawberry/hb.NAME  =  "<seconds since boot> <allowed silence in seconds>"

The time is the kernel's uptime, not the wall clock: this clock has no battery, starts every boot
in 2009 and is stepped to the real date by NTP, which would make every wall-clock stamp look
seventeen years stale. Before a step that may take long (an LLM answer with a drawing), call
beat(NAME, allow=300); the next ordinary beat sets the short allowance again.

Never raises: a full or missing /run must not take the process down with it.
"""
import os
import threading
import time

RUN_DIR = os.environ.get("SV_RUN", "/run/strawberry")
_lock = threading.Lock()
_last = {}  # name -> (monotonic time of the last write, allowance written)


def beat(name, allow=60, every=5.0):
    """Say "alive". Cheap: writes at most once per `every` seconds unless the allowance changes."""
    now = time.monotonic()
    last = _last.get(name)
    if last is not None and now - last[0] < every and last[1] == allow:
        return
    with _lock:
        _last[name] = (now, allow)
        try:
            with open("/proc/uptime") as f:
                up = f.read().split()[0]
            path = os.path.join(RUN_DIR, "hb." + name)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                f.write("%s %d\n" % (up, int(allow)))
            os.replace(tmp, path)
        except Exception:
            pass
