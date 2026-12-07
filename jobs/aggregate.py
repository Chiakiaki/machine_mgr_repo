"""Cross-machine job status.

Runs are recorded by the host that executed them, so aggregate status is a
fan-out: ask each visible machine's own machine_mgr for its `job status --json`
(and, optionally, its pending queue). No shared registry, no daemon.
"""

from __future__ import annotations

import json
import shlex
from concurrent.futures import ThreadPoolExecutor

from .handoff import machine_mgr_command
from .targets import target_for

DEFAULT_TIMEOUT = 12.0


def visible_machines(ctx) -> list:
    """Registered machines, deduplicated by MAC (shared + overlay are merged)."""
    seen: set[str] = set()
    machines = []
    for machine in ctx.registry.machines:
        if machine.mac in seen:
            continue
        seen.add(machine.mac)
        machines.append(machine)
    return machines


def _one(ctx, machine, include_pending: bool, timeout: float) -> dict:
    name = machine.display or machine.mac
    result = {"machine": name, "runs": [], "pending": [], "error": ""}
    try:
        target = target_for(ctx, name)
        mgr = machine_mgr_command(target)
        code, out, err = target.remote.try_run(
            f"{shlex.quote(mgr)} job status --json", timeout=timeout)
        if code != 0:
            result["error"] = (err or out).strip().splitlines()[-1][:200] if (err or out).strip() else f"exit {code}"
            return result
        result["runs"] = json.loads(out or "[]")
        if include_pending:
            pcode, pout, _perr = target.remote.try_run(
                f"{shlex.quote(mgr)} job queue list --json", timeout=timeout)
            if pcode == 0:
                entries = json.loads(pout or "[]")
                result["pending"] = [e for e in entries if e.get("status") == "pending"]
    except Exception as exc:                     # reachability, JSON, missing tool
        result["error"] = str(exc).strip("'")[:200]
    return result


def collect(ctx, include_pending: bool = False,
            timeout: float = DEFAULT_TIMEOUT) -> list[dict]:
    machines = visible_machines(ctx)
    if not machines:
        return []
    workers = min(8, len(machines))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda m: _one(ctx, m, include_pending, timeout), machines))
