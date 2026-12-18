"""
healthcheck.py — the image's Docker HEALTHCHECK probe (#953).

Exits 0 when GET /api/health answers 200 within the timeout, 1 otherwise. The
route is answered on the event loop with no I/O, so a failure means the loop
is wedged (or the process is gone), not that the controller is busy.

Stdlib only, and reads the same SERVER_HOST / API_PORT the controller binds
with, so a container started with a different port or a specific bind
address is probed where it actually listens. A wildcard bind is probed on
loopback. In the add-on these are not options (API_PORT is fixed there), so
the image defaults apply, matching what em_start leaves the controller with.
"""

from __future__ import annotations

import os
import sys
import urllib.request

# Under the HEALTHCHECK --timeout, so this process reports the failure itself
# rather than being killed by Docker.
TIMEOUT_S = 8.0

_WILDCARD = {"", "0.0.0.0", "::"}


def url(env=os.environ) -> str:
    host = env.get("SERVER_HOST", "0.0.0.0").strip()
    if host in _WILDCARD:
        host = "127.0.0.1"
    elif ":" in host:
        host = f"[{host}]"
    port = int(env.get("API_PORT", "8768"))
    return f"http://{host}:{port}/api/health"


def main(env=None) -> int:
    try:
        target = url(os.environ if env is None else env)
        with urllib.request.urlopen(target, timeout=TIMEOUT_S) as resp:
            return 0 if resp.status == 200 else 1
    except Exception as exc:  # any failure is "unhealthy"; say why
        print(f"healthcheck: {exc!r}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
