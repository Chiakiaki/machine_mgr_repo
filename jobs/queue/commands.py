"""`machine_mgr job queue …` implementations (thin: state lives in the package)."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .. import catalog
from ..targets import target_for
from . import lock, model, scheduler
from .model import QueueEntry

REPO_ROOT = Path(__file__).resolve().parents[2]
UNIT = "machine-mgr-queue"


def _say(msg: str) -> None:
    print(f"  {msg}", flush=True)


def _short(text: str, width: int) -> str:
    return text if len(text) <= width else "…" + text[-(width - 1):]


def _same_commit(expected: str, actual: str) -> bool:
    if not expected or not actual:
        return False
    return (actual.startswith(expected[:7]) or expected.startswith(actual[:7]))


def add(ctx, machine: str, repo: str, job: str, extra: str = "",
        resume_from: str = "", allow_duplicate: bool = False,
        self_machine: bool = False, expect_head: str = "",
        client_id: str = "", json_output: bool = False) -> int:
    """Enqueue a job for the host that will run it.

    This is the only writer of the local queue file: a controller reaches it over
    SSH with ``--self``, so the queue is owned by the execution host and no remote
    file is edited directly. ``client_id`` makes a repeated handoff idempotent and
    ``expect_head`` pins the git commit the controller expects here.
    """
    def emit(msg: str) -> None:
        print(f"  {msg}", file=sys.stderr if json_output else sys.stdout, flush=True)

    if self_machine or machine.strip().lower() in ("self", "me"):
        machine = ctx.self_machine().display
    # Validate first (this can hit the network); the window is taken only for
    # the write. Enqueuing a typo would otherwise fail hours later.
    try:
        target = target_for(ctx, machine)
        repo_ref = catalog.resolve_repo(target.remote, target.project_root, repo)
    except (KeyError, RuntimeError) as exc:
        emit(f"error: {str(exc).strip(chr(39))}")
        return 1
    if job not in repo_ref.jobs:
        matches = [j for j in repo_ref.jobs if j.endswith(job) or job in j]
        if len(matches) == 1:
            job = matches[0]
        else:
            hint = "\n      ".join(matches[:8] or repo_ref.jobs[:8])
            emit(f"error: '{job}' is not a job in {repo_ref.name}. Candidates:\n      {hint}")
            return 1

    if expect_head:
        actual = target.remote.git_head(repo_ref.path)
        if not _same_commit(expect_head, actual):
            emit(f"error: expected commit {expect_head[:12]} but this host has "
                 f"{actual or 'no git checkout'} in {repo_ref.path}")
            emit("hint: sync the repo here first, or hand off with the host's commit")
            return 2

    target_machine = getattr(target, "machine", None)
    if not (target_machine is not None
            and getattr(ctx, "is_self", lambda m: False)(target_machine)):
        # Soft migration: old controller-owned entries still work, but a queue
        # entry belongs to the host that executes it; new submissions are handed
        # off to that host's own machine_mgr instead.
        emit("warning: this entry targets another machine; the queue belongs to the "
             "execution host (new submits use handoff)")

    # Enqueue must work while the host is draining, so it does not take the
    # scheduler lock; the scheduler's merge_save() adopts this entry.
    with _mutation(ctx, "queue another job", allow_scheduler=True) as store:
        if store is None:
            return 1
        cached = store.find_active_client(client_id)
        if cached is not None:
            entry, duplicate = cached, True
        else:
            entry = QueueEntry(machine=machine, repo=repo_ref.name, job=job,
                               extra=extra, resume_from=resume_from,
                               client_id=client_id, expect_head=expect_head)
            stored = store.add(entry, allow_duplicate=allow_duplicate)
            duplicate = stored.id != entry.id
            entry = stored
        if json_output:
            print(json.dumps({"id": entry.id, "order": entry.order,
                              "machine": entry.machine, "repo": repo_ref.name,
                              "job": job, "status": entry.status,
                              "client_id": entry.client_id,
                              "expect_head": entry.expect_head}), flush=True)
        elif duplicate:
            emit(f"already queued as {entry.id} ({entry.status}); skipped")
        else:
            emit(f"queued {entry.id} [#{entry.order}] {repo}:{job}")
            if extra:
                emit(f"extra: {extra}")
            if resume_from:
                emit(f"resume from run {resume_from}")
    return 0


def list_entries(ctx, refresh: bool = False, only_pending: bool = False,
                 json_output: bool = False) -> int:
    store = ctx.queue
    if refresh:
        from .reconcile import reconcile
        for entry_id, status in reconcile(ctx, store, target_for, verbose=True):
            _say(f"[{status}] {entry_id}")
    entries = sorted(store.entries, key=lambda e: e.order)
    if json_output:
        from dataclasses import asdict
        if only_pending:
            entries = [e for e in entries if e.status == model.PENDING]
        print(json.dumps([asdict(e) for e in entries]), flush=True)
        return 0
    if only_pending:
        entries = [e for e in entries if e.status == model.PENDING]
    if not entries:
        _say("queue has no pending entries" if only_pending else "queue is empty")
        return 0
    if only_pending:
        # Numbered so the numbers can be handed straight to `queue remove`.
        print(f"\n  {'#':>2s} {'id':12s} {'machine':16s} {'repo':14s} {'job':42s} added")
        print("  " + "-" * 112)
        for e in entries:
            print(f"  {e.order:2d} {e.id:12s} {e.machine[:16]:16s} {e.repo[:14]:14s} "
                  f"{_short(e.job, 42):42s} {e.added or '-'}")
        _say(f"{len(entries)} pending")
        for warning in store.warnings:
            _say(f"warning: {warning}")
        return 0
    print(f"\n  {'id':12s} {'#':>2s} {'machine':16s} {'repo':14s} {'job':42s} "
          f"{'status':9s} {'checked':20s} run")
    print("  " + "-" * 122)
    for e in entries:
        print(f"  {e.id:12s} {e.order:2d} {e.machine[:16]:16s} {e.repo[:14]:14s} "
              f"{_short(e.job, 42):42s} {e.status:9s} {e.checked or '-':20s} {e.run_id or '-'}")
    pending = len([e for e in entries if e.status == model.PENDING])
    running = len([e for e in entries if e.status == model.RUNNING])
    stale = len([e for e in entries if e.status == model.STALE])
    _say(f"{pending} pending, {running} running, {stale} stale")
    for warning in store.warnings:
        _say(f"warning: {warning}")
    return 0


def retry(ctx, entry_id: str) -> int:
    """Put a cancelled/failed/stale entry back into the pending queue."""
    with _mutation(ctx, "requeue an entry") as store:
        if store is None:
            return 1
        try:
            entry = store.get(entry_id)
        except KeyError as exc:
            _say(f"error: {exc}")
            return 1
        if entry.status == model.RUNNING:
            _say(f"error: {entry.id} is still running; cancel it first")
            return 1
        previous = entry.status
        entry.status = model.PENDING
        entry.run_id = ""
        entry.note = f"retried from {previous}"
        entry.started = ""
        entry.finished = ""
        store.save()
        _say(f"requeued {entry.id} (#{entry.order}) {entry.repo}:{entry.job}")
    return 0


def _scheduler_alive(ctx) -> tuple[bool, str]:
    """Is a queue scheduler draining right now?

    The authoritative signal is the flock the scheduler holds for its lifetime,
    not the pid text in the lock file: the pid can be recycled by an unrelated
    process, which is the same trap the design documents for run liveness. Fall
    back to pid + /proc cmdline only when the lock file cannot be probed.
    """
    lock_path = Path(ctx.data_dir) / "queue.yaml.lock"
    holder = ""
    if not lock_path.exists():
        return False, ""
    try:
        holder = lock_path.read_text().strip()
    except OSError:
        holder = ""
    probed = False
    try:
        with open(lock_path, "a+") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.seek(0)
                holder = handle.read().strip() or holder or "another process"
                return True, holder
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                probed = True
    except OSError:
        probed = False
    if probed:
        # The flock was free: whatever the stale pid label says, no scheduler owns
        # the queue, so the label must not block anything.
        return False, holder
    # Probe unavailable: fall back to pid + cmdline rather than guessing either way.
    if holder.startswith("pid "):
        try:
            pid = int(holder.split()[1])
            os.kill(pid, 0)
        except (IndexError, ValueError, ProcessLookupError, PermissionError):
            return False, holder
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return False, holder
        if b"machine_mgr" in cmdline or b"queue" in cmdline:
            return True, holder
    return False, holder


def _lock_holder(ctx) -> str:
    try:
        return (Path(ctx.data_dir) / "queue.yaml.lock").read_text().strip() or "another process"
    except OSError:
        return "another process"


@contextmanager
def _mutation(ctx, action: str, *, allow_scheduler: bool = False):
    """Exclusive window for a queue write.

    Sibling writers serialize on a dedicated mutex. Unless ``allow_scheduler`` is
    set, the scheduler lock is also held, so a draining scheduler refuses the
    edit: the scheduler keeps its own view and cannot merge arbitrary edits.
    Enqueue is different — it is the one mutation that must work while a host is
    busy — so it skips the scheduler lock and relies on QueueStore.merge_save()
    on the scheduler side.
    """
    store = ctx.queue
    mutex_path = store.path.with_name(store.path.name + ".write.lock")
    sched_path = store.path.with_name(store.path.name + ".lock")
    with ExitStack() as stack:
        stack.enter_context(lock.mutation_lock(mutex_path))
        if not allow_scheduler:
            try:
                stack.enter_context(lock.scheduler_lock(sched_path, label=False))
            except lock.QueueLocked:
                _say(f"a queue scheduler is running ({_lock_holder(ctx)}); refusing to {action}")
                _say("it holds the queue in memory and rewrites the whole file on every change,")
                _say("so an edit made now can be silently undone by its next save.")
                _say("stop it first: systemctl --user stop machine-mgr-queue")
                _say("the job it is running is detached and keeps running; pending entries stay pending")
                yield None
                return
        store.reload()
        yield store


def _resolve_selector(store, selector: str) -> list[QueueEntry]:
    """Resolve an id, id-prefix or display number to entries."""
    text = selector.strip().lstrip("#")
    if not text:
        return []
    if text.isdigit():
        order = int(text)
        matches = [e for e in store.entries if e.order == order]
        if matches:
            return matches
    try:
        return [store.get(text)]
    except KeyError:
        return []


def remove(ctx, selector: str = "", machine: str = "", only_pending: bool = True,
           include_running: bool = False, assume_yes: bool = False,
           dry_run: bool = False) -> int:
    """Delete queue entries: one selector, or every entry for a machine.

    Uses the same single atomic write as `queue add`, so readers see either the
    whole old document or the whole new one.
    """
    store = ctx.queue
    if machine:
        selected = [e for e in store.entries if e.machine == machine]
        if only_pending:
            selected = [e for e in selected if e.status == model.PENDING]
    elif selector:
        selected = _resolve_selector(store, selector)
        if not selected:
            _say(f"error: no queue entry matches '{selector}'")
            _say("hint: `machine_mgr job queue list --pending` shows removable entries with numbers")
            return 1
    else:
        _say("error: give an entry id, a #number, or --machine NAME")
        return 1

    if not selected:
        _say(f"no matching entries for machine '{machine}'")
        return 0

    blocked = [e for e in selected if e.status == model.RUNNING]
    if blocked and not include_running:
        keep = [e for e in selected if e.status != model.RUNNING]
        for e in blocked:
            _say(f"skipping {e.id} (#{e.order}) {e.repo}:{e.job}: status is running")
        _say("running entries are left alone; removing their record would not stop the job")
        _say("use --include-running only when the process is already gone")
        selected = keep
        if not selected:
            return 1

    for e in selected:
        print(f"  {e.id:12s} #{e.order:<3d} {e.machine[:16]:16s} {e.repo[:14]:14s} "
              f"{_short(e.job, 42):42s} {e.status}", flush=True)
    if dry_run:
        _say(f"dry run: {len(selected)} entr{'y' if len(selected)==1 else 'ies'} would be removed")
        return 0
    if not assume_yes:
        if not sys.stdin.isatty():
            _say("refusing to prompt without a terminal; pass --yes to remove")
            return 1
        try:
            answer = input(
                f"  remove {len(selected)} entr{'y' if len(selected)==1 else 'ies'}? (y/N) "
            ).strip().lower()
        except EOFError:
            _say("cancelled")
            return 0
        if not answer.startswith("y"):
            _say("cancelled")
            return 0

    ids = {e.id for e in selected}
    with _mutation(ctx, "remove entries") as current:
        if current is None:
            return 1
        fresh = [e for e in current.entries if e.id in ids]
        still_running = [e for e in fresh if e.status == model.RUNNING]
        if still_running and not include_running:
            for entry in still_running:
                _say(f"skipping {entry.id} (#{entry.order}): status changed to running")
            fresh = [e for e in fresh if e.status != model.RUNNING]
        removed = current.remove_many(fresh)
    _say(f"removed {removed} entr{'y' if removed == 1 else 'ies'}")
    return 0


def clear(ctx, everything: bool = False) -> int:
    with _mutation(ctx, "clear entries") as store:
        if store is None:
            return 1
        removed = store.clear(only_finished=not everything)
    _say(f"removed {removed} entr{'y' if removed == 1 else 'ies'}")
    return 0


def run(ctx, poll: float = 60.0, once: bool = False, dry_run: bool = False,
        detach: bool = False) -> int:
    if dry_run:
        return scheduler.plan(ctx, ctx.queue)
    if detach:
        return detach_scheduler(ctx, poll)
    return scheduler.drain(ctx, ctx.queue, poll=poll, once=once)


def detach_scheduler(ctx, poll: float) -> int:
    """Run the scheduler outside this ssh/shell session, idempotently.

    Handoff calls this on every submit; an already-running scheduler is the
    normal case, not an error.
    """
    alive, holder = _scheduler_alive(ctx)
    if alive:
        _say(f"scheduler already running ({holder})")
        return 0

    # A plain `setsid nohup` still dies when the launching session's cgroup is
    # torn down (observed: systemd stopped the dsh subprocess scope and took the
    # scheduler with it, while the remote job kept training). A transient user
    # unit is independent of that scope.
    unit_file = Path.home() / ".config" / "systemd" / "user" / f"{UNIT}.service"
    if unit_file.exists():
        proc = subprocess.run(["systemctl", "--user", "start", f"{UNIT}.service"],
                              capture_output=True, text=True)
        if proc.returncode == 0:
            _say(f"scheduler started via persistent unit {UNIT}.service")
            return 0
        _say(f"warning: could not start {UNIT}.service: "
             f"{(proc.stderr or proc.stdout).strip()[:120]}")

    log = Path.home() / ".cache" / "machine_mgr-queue.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    inner = (f"exec ./machine_mgr job queue run --poll {poll:g} "
             f"> {log} 2>&1")
    if _have_systemd_run():
        subprocess.run(["systemctl", "--user", "reset-failed", UNIT],
                       capture_output=True, text=True)
        proc = subprocess.run([
            "systemd-run", "--user", "--unit", UNIT, "--collect",
            # A local job is a child of this unit's cgroup: with the default
            # KillMode=control-group, stopping the scheduler would kill the
            # training process. Only the scheduler itself should die.
            "--property=KillMode=process",
            "--working-directory", str(REPO_ROOT),
            "--", "bash", "-c", inner,
        ], capture_output=True, text=True)
        if proc.returncode == 0:
            _say(f"scheduler started as user unit {UNIT}")
            _say(f"log      {log}")
            _say(f"status   systemctl --user status {UNIT}")
            _say(f"stop     systemctl --user stop {UNIT}")
            return 0
        _say(f"systemd-run failed ({proc.stderr.strip()[:160]}) — falling back to nohup")
    subprocess.Popen(["setsid", "bash", "-c", inner], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _say(f"scheduler started with setsid (log {log})")
    _say("warning: setsid survives the shell but NOT a session-scope teardown; "
         "prefer systemd-run where available")
    return 0


def _have_systemd_run() -> bool:
    from shutil import which
    if not which("systemd-run") or not which("systemctl"):
        return False
    try:
        proc = subprocess.run(["systemctl", "--user", "is-system-running"],
                              capture_output=True, text=True, timeout=5)
        return proc.stdout.strip() in ("running", "degraded")
    except (OSError, subprocess.TimeoutExpired):
        return False


def status(ctx) -> int:
    """Report scheduler liveness + queue counts."""
    store = ctx.queue
    lock_path = store.path.with_name(store.path.name + ".lock")
    alive, holder = _scheduler_alive(ctx)
    unit_state = ""
    try:
        proc = subprocess.run(["systemctl", "--user", "is-active", UNIT],
                              capture_output=True, text=True, timeout=5)
        unit_state = proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    pending = len(store.pending())
    running = len(store.running())
    _say(f"queue     {len(store.entries)} entries: {pending} pending, {running} running")
    if alive:
        _say(f"scheduler running ({holder}, lock {lock_path.name})")
    else:
        _say(f"scheduler NOT running (stale lock: {holder or 'none'})")
        if pending:
            _say("resume with: ./machine_mgr job queue run --detach")
    if unit_state:
        _say(f"systemd unit {UNIT}: {unit_state}")
    for warning in store.warnings:
        _say(f"warning: {warning}")
    return 0 if alive or not pending else 1


def service_unit_text(poll: float, mgr: str, workdir: str) -> str:
    """A boot-persistent user unit; KillMode=process so stopping it keeps the job."""
    return (
        "[Unit]\n"
        "Description=machine_mgr job queue scheduler\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={workdir}\n"
        f"ExecStart={mgr} job queue run --poll {poll:g}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "KillMode=process\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def service(ctx, action: str, poll: float = 60.0) -> int:
    """Install/remove/status a persistent user unit for this host's queue.

    The transient `queue run --detach` unit dies with a reboot; compute hosts
    that must resume their queue unattended want a real unit instead.
    """
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_file = unit_dir / f"{UNIT}.service"
    mgr = str(REPO_ROOT / "machine_mgr")
    if action == "install":
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit_file.write_text(service_unit_text(poll, mgr, str(REPO_ROOT)))
        # A transient unit with the same name would collide; with KillMode=process
        # stopping it leaves a running job alone.
        subprocess.run(["systemctl", "--user", "stop", UNIT],
                       capture_output=True, text=True)
        for args in (["systemctl", "--user", "daemon-reload"],
                     ["systemctl", "--user", "enable", "--now", f"{UNIT}.service"]):
            proc = subprocess.run(args, capture_output=True, text=True)
            if proc.returncode != 0:
                _say(f"error: {' '.join(args)}: {(proc.stderr or proc.stdout).strip()[:160]}")
                return 1
        _say(f"installed {unit_file}")
        _say(f"status: systemctl --user status {UNIT}")
        return 0
    if action == "uninstall":
        subprocess.run(["systemctl", "--user", "disable", "--now", f"{UNIT}.service"],
                       capture_output=True, text=True)
        if unit_file.exists():
            unit_file.unlink()
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, text=True)
        _say("removed the persistent queue unit")
        return 0
    if action == "status":
        proc = subprocess.run(["systemctl", "--user", "is-active", UNIT],
                              capture_output=True, text=True)
        _say(f"unit {UNIT}: {proc.stdout.strip() or 'unknown'}")
        alive, holder = _scheduler_alive(ctx)
        _say(f"scheduler: {'running (' + holder + ')' if alive else 'not running'}")
        return 0
    _say("error: action must be install, uninstall or status")
    return 1
