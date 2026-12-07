"""Hand a job to the machine that will run it.

The queue file belongs to the execution host, so the controller does not edit it.
Instead it asks the target's own ``machine_mgr job queue add --self`` — that
process is the only writer, and its write lock serialises concurrent controllers.
``client_id`` makes a retried handoff idempotent; ``expect_head`` refuses an
enqueue when the target checkout is not the commit the controller expects.
"""

from __future__ import annotations

import json
import shlex
import time
import uuid

from .backend import LocalBackend
from .submissions import Submission
from .targets import local_repo_path, target_for


def machine_mgr_command(target) -> str:
    return f"{target.project_root.rstrip('/')}/machine_mgr_repo/machine_mgr"


def _run(target, args: list[str], timeout: float) -> tuple[int, str, str]:
    command = " ".join(shlex.quote(part) for part in args)
    return target.remote.try_run(command, timeout=timeout)


def _last_json(text: str) -> dict:
    for line in reversed([ln.strip() for ln in (text or "").splitlines() if ln.strip()]):
        if line.startswith("{"):
            return json.loads(line)
    raise RuntimeError(f"remote machine_mgr returned no JSON: {(text or '').strip()[:160]}")


def _enqueue_args(mgr: str, repo: str, job: str, client_id: str, *,
                  expect_head: str, extra: str, resume_from: str) -> list[str]:
    # Positional "self" keeps argparse unambiguous: with `--self` the first
    # positional would otherwise be taken as the machine name.
    args = [mgr, "job", "queue", "add", "self", repo, job, "--json",
            "--client-id", client_id]
    if expect_head:
        args += ["--expect-head", expect_head]
    if extra:
        args += ["--extra", extra]
    if resume_from:
        args += ["--resume-from", resume_from]
    return args


def handoff(ctx, machine: str, repo: str, job: str, *, extra: str = "",
            resume_from: str = "", expect_head: str = "",
            allow_head_mismatch: bool = False, ensure_scheduler: bool = True,
            wait: bool = False, wait_timeout: float = 0.0,
            timeout: float = 300.0) -> Submission:
    """Enqueue on ``machine`` through its machine_mgr; return the ledger record."""
    target = target_for(ctx, machine)
    if not expect_head:
        local_repo = local_repo_path(ctx, repo)
        if local_repo:
            expect_head = LocalBackend().git_head(local_repo) or ""
    if not expect_head and not allow_head_mismatch:
        raise RuntimeError(
            f"cannot pin a commit for {repo}: no local checkout under "
            f"{ctx.local_project_root}; pass --allow-head-mismatch to skip the pin")

    client_id = f"h{uuid.uuid4().hex[:12]}"
    mgr = machine_mgr_command(target)
    code, out, err = _run(target, _enqueue_args(
        mgr, repo, job, client_id, expect_head=expect_head,
        extra=extra, resume_from=resume_from), timeout=timeout)
    if code != 0:
        detail = (err or out).strip().splitlines()
        raise RuntimeError(detail[-1] if detail else f"handoff failed ({code})")
    answer = _last_json(out)

    if ensure_scheduler:
        sched_code, sched_out, sched_err = _run(
            target, [mgr, "job", "queue", "run", "--detach", "--poll", "60"],
            timeout=120.0)
        if sched_code != 0:
            detail = (sched_err or sched_out).strip().splitlines()
            raise RuntimeError(
                "enqueued, but the scheduler on "
                f"{target.machine.display} could not start: "
                + (detail[-1] if detail else str(sched_code)))

    record = Submission(
        client_id=client_id,
        machine=target.machine.display,
        repo=answer.get("repo", repo),
        job=answer.get("job", job),
        entry_id=answer.get("id", ""),
        expect_head=answer.get("expect_head", expect_head),
        extra=extra,
        resume_from=resume_from,
        status=answer.get("status", "pending"),
        run_id="",
    )
    record = ctx.submissions.add(record)

    if wait:
        record = _wait_for_start(ctx, target, mgr, record, wait_timeout)
    return record


def _wait_for_start(ctx, target, mgr: str, record: Submission,
                    wait_timeout: float) -> Submission:
    """Poll the target's queue until the entry has a run id (or a deadline)."""
    deadline = time.monotonic() + wait_timeout if wait_timeout else None
    while True:
        code, out, _err = _run(target, [mgr, "job", "queue", "list", "--json"],
                               timeout=60.0)
        if code == 0:
            try:
                entries = json.loads(out or "[]")
            except json.JSONDecodeError:
                entries = []
            match = next((e for e in entries if e.get("client_id") == record.client_id), None)
            if match and match.get("run_id"):
                updated = ctx.submissions.update(record.client_id,
                                                 run_id=match["run_id"],
                                                 status=match.get("status", "running"))
                return updated or record
            if match and match.get("status") in {"failed", "cancelled", "skipped"}:
                updated = ctx.submissions.update(record.client_id,
                                                 status=match["status"])
                return updated or record
        if deadline is not None and time.monotonic() >= deadline:
            return record
        if deadline is None:
            time.sleep(5.0)
            continue
        time.sleep(min(5.0, max(0.5, deadline - time.monotonic())))
