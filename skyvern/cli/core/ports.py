from __future__ import annotations

import psutil


def get_pids_on_port(port: int) -> list[int]:
    """Return a list of PIDs listening on the given port."""
    pids = []
    try:
        for conn in psutil.net_connections(kind="inet"):
            if conn.laddr and conn.laddr.port == port and conn.pid and conn.status == psutil.CONN_LISTEN:
                pids.append(conn.pid)
    except Exception:
        pass
    return list(set(pids))
