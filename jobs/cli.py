"""``machine_mgr job …`` and ``machine_mgr env …`` command wiring."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

from local_machines import ssh_tools
from . import catalog, launcher, preflight, tracker
from .contract import job_id_for
from .targets import Target, local_repo_path, target_for, with_resume


def say(msg: str) -> None:
    print(f"  {msg}", flush=True)


def fail(msg: str) -> int:
    print(f"  error: {msg}", file=sys.stderr)
    return 1


# ── job subcommands ────────────────────────────────────────────────────────

def cmd_repos(ctx, machine: str) -> int:
    try:
        target = target_for(ctx, machine)
        repos = catalog.find_repos(target.remote, target.project_root)
    except (RuntimeError, KeyError) as exc:
        return fail(str(exc).strip("'"))
    print(f"\n  {machine} ({target.ip}) — repos with a descriptor under {target.project_root}\n")
    for repo in repos:
        files = catalog.repo_files(target.remote, repo.path)
        from .contract import list_jobs
        jobs = list_jobs(repo.descriptor, files)
        print(f"  {repo.name:18s} {len(jobs):3d} jobs   {repo.path}")
        if repo.descriptor.groups:
            for group in repo.descriptor.groups:
                print(f"      └ {group.title}")
    return 0


def cmd_list(ctx, machine: str, repo_name: str | None, group: str | None) -> int:
    try:
        target = target_for(ctx, machine)
        if repo_name:
            repos = [catalog.resolve_repo(target.remote, target.project_root, repo_name)]
        else:
            repos = catalog.find_repos(target.remote, target.project_root)
    except (RuntimeError, KeyError) as exc:
        return fail(str(exc).strip("'"))

    for repo in repos:
        files = catalog.repo_files(target.remote, repo.path)
        jobs = catalog.list_jobs_for(repo, files) if hasattr(catalog, "list_jobs_for") else None
        from .contract import jobs_in_group, list_jobs
        jobs = list_jobs(repo.descriptor, files)
        if group:
            match = next((g for g in repo.descriptor.groups if group.lower() in g.title.lower()), None)
            if not match:
                continue
            jobs = jobs_in_group(repo.descriptor, match, files)
        print(f"\n  {repo.name} — {len(jobs)} job(s)\n")
        for path in jobs:
            print(f"    {job_id_for(path):58s} {path}")
    return 0


def cmd_submit(ctx, machine: str, repo_name: str, job: str, *, extra: str = "",
               dry_run: bool = False, allow_head_mismatch: bool = False,
               force: bool = False, resume_from: str = "",
               direct: bool = False, wait: bool = False,
               wait_timeout: float = 0.0) -> int:
    try:
        target = target_for(ctx, machine)
        repo = catalog.resolve_repo(target.remote, target.project_root, repo_name)
    except (RuntimeError, KeyError) as exc:
        return fail(str(exc).strip("'"))

    if job not in repo.jobs:
        matches = [j for j in repo.jobs if j.endswith(job) or job in j]
        if len(matches) == 1:
            job = matches[0]
        else:
            hint = "\n    ".join(matches[:10]) if matches else "\n    ".join(repo.jobs[:10])
            return fail(f"job '{job}' not found in {repo.name}. Candidates:\n    {hint}")

    # Handoff is the default for a remote host: its own machine_mgr owns the
    # queue, so the controller never writes another machine's queue file.
    use_handoff = not direct and not target.is_local
    if use_handoff:
        return _submit_handoff(ctx, target, repo, job, extra=extra,
                               resume_from=resume_from, dry_run=dry_run,
                               allow_head_mismatch=allow_head_mismatch,
                               force=force, wait=wait, wait_timeout=wait_timeout)

    if resume_from:
        try:
            extra = with_resume(ctx, machine, resume_from, extra)
        except RuntimeError as exc:
            return fail(str(exc))

    descriptor = repo.descriptor
    local_repo = local_repo_path(ctx, repo.name)
    issues = []
    if local_repo:
        issues += preflight.git_issues(local_repo, target.remote, repo.path, descriptor)
    else:
        issues.append(preflight.Issue("warn", f"local checkout of {repo.name} not found under {ctx.local_project_root}"))
    issues += preflight.gpu_issues(target.remote, descriptor)
    issues += preflight.busy_issues(target.remote, repo.path, descriptor)

    errors = [i for i in issues if i.level == preflight.ERROR]
    if allow_head_mismatch:
        errors = [i for i in errors if "HEAD mismatch" not in i.message]
    for issue in issues:
        print(f"  {issue}")
    if errors and not force:
        return fail("preflight failed (use --force to override, --allow-head-mismatch for git only)")

    if dry_run:
        from .launcher import build_script, build_run_id, run_dir_for
        run_id = build_run_id(repo.name, job)
        values = {"repo": repo.name, "job": f"{repo.path}/{job}", "job_id": job_id_for(job),
                  "project_root": target.project_root, "run_id": run_id,
                  "extra": extra, "env_name": descriptor.env.name}
        print(f"\n  --- dry run: {repo.path}/.machine_mgr/runs/{run_id}/command.sh ---\n")
        print(build_script(repo_path=repo.path, descriptor=descriptor, values=values,
                           run_dir=run_dir_for(repo.path, run_id), extra=extra))
        return 0

    from .preflight import local_git_state
    sha = (local_git_state(local_repo) or {}).get("head", "") if local_repo else ""
    record = launcher.submit(remote=target.remote, repo=repo, job=job, extra=extra,
                             project_root=target.project_root, submitter_sha=sha)
    record.update({"machine": target.machine.display, "machine_mac": target.machine.mac})
    run = ctx.runs.add(tracker.Run(**{k: v for k, v in record.items()
                                      if k in tracker.Run.__dataclass_fields__}))
    print(f"\n  submitted {run.id}")
    say(f"repo     {repo.name}:{job}")
    say(f"log      {run.run_dir}/log")
    say(f"follow   ./machine_mgr job logs {run.id} -n 50")
    return 0


def _submit_handoff(ctx, target, repo, job, *, extra, resume_from, dry_run,
                    allow_head_mismatch, force, wait, wait_timeout) -> int:
    from .handoff import _enqueue_args, machine_mgr_command

    local_repo = local_repo_path(ctx, repo.name)
    expect_head = ""
    if local_repo:
        from .preflight import local_git_state
        expect_head = (local_git_state(local_repo) or {}).get("head", "") or ""
        issues = preflight.git_issues(local_repo, target.remote, repo.path, repo.descriptor)
        errors = [i for i in issues if i.level == preflight.ERROR]
        if allow_head_mismatch:
            errors = [i for i in errors if "HEAD mismatch" not in i.message]
        for issue in issues:
            print(f"  {issue}")
        if errors and not force:
            return fail("preflight failed (use --force to override, --allow-head-mismatch for git only)")
    elif not allow_head_mismatch:
        return fail(f"no local checkout of {repo.name} to pin a commit; "
                    "pass --allow-head-mismatch to hand off without a pin")

    if dry_run:
        mgr = machine_mgr_command(target)
        args = _enqueue_args(mgr, repo.name, job, "h<client-id>",
                             expect_head=expect_head, extra=extra,
                             resume_from=resume_from)
        say(f"dry run on {target.machine.display}:")
        print("  " + " ".join(shlex.quote(a) for a in args))
        return 0

    from .handoff import handoff
    try:
        record = handoff(ctx, target.machine.display, repo.name, job, extra=extra,
                         resume_from=resume_from, expect_head=expect_head,
                         allow_head_mismatch=allow_head_mismatch, wait=wait,
                         wait_timeout=wait_timeout)
    except RuntimeError as exc:
        return fail(str(exc))

    print(f"\n  queued on {record.machine} as {record.entry_id}")
    say(f"repo     {record.repo}:{record.job}")
    if record.run_id:
        say(f"running  {record.machine}:{record.run_id}")
        say(f"follow   ./machine_mgr job logs {record.machine}:{record.run_id} -n 50")
    else:
        say("waiting  the target's scheduler will start it when the host is free")
        say("note     this is a queue entry id; the run id is created later, on the target")
        say("         find it: ./machine_mgr job status --all")
        say("         or wait: pass --wait to submit")
    say(f"ledger   {record.client_id}")
    return 0


def _route(ctx, ref: str) -> tuple[str, str]:
    """Resolve a run reference to (host, run id).

    Runs live in the registry of the host that executed them, so a bare id is
    looked up locally first and then through the handoff ledger. ``host:run``
    always works, including before the target has been polled.
    """
    if ":" in ref:
        machine, run_id = ref.split(":", 1)
        if machine and run_id:
            return machine, run_id
    try:
        ctx.runs.get(ref)
        return "", ref
    except KeyError:
        pass
    ledger = getattr(ctx, "submissions", None)
    if ledger is not None:
        record = ledger.by_run(ref)
        if record is not None:
            return record.machine, ref
        for sub in ledger.all():
            if sub.entry_id == ref and sub.run_id:
                return sub.machine, sub.run_id
    return "", ref


def _entry_hint(ctx, ref: str) -> str:
    """Explain a queue entry used where a run id is required."""
    ledger = getattr(ctx, "submissions", None)
    if ledger is None:
        return ""
    for sub in ledger.all():
        if sub.entry_id == ref and not sub.run_id:
            return (f"{ref} is a queue entry on {sub.machine} and has no run id yet; "
                    "run `machine_mgr job status --all` to find its host:run")
    return ""


def _remote_job_cli(target, *args: str, timeout: float = 120.0) -> tuple[int, str, str]:
    from .handoff import machine_mgr_command
    command = " ".join(shlex.quote(part) for part in (machine_mgr_command(target), *args))
    return target.remote.try_run(command, timeout=timeout)


# The three states a user cares about: queued entries, running runs, and
# everything that already ended (finished/failed/cancelled/lost all mean "done").
QUEUED, RUNNING, FINISHED = "queued", "running", "finished"


def _run_state(run) -> str:
    status = run.get("status") if isinstance(run, dict) else getattr(run, "status", "")
    return RUNNING if status == "running" else FINISHED


def _wanted(state: str, runs_only: bool) -> tuple[bool, bool]:
    """(include_runs, include_queued) for a --state selector."""
    include_runs = state in ("all", RUNNING, FINISHED)
    include_queued = not runs_only and state in ("all", QUEUED)
    return include_runs, include_queued


def cmd_status(ctx, run_id: str | None, machine: str | None, limit: int = 12,
               json_output: bool = False, all_machines: bool = False,
               runs_only: bool = False, state: str = "all") -> int:
    if all_machines:
        from . import aggregate
        include_runs, include_queued = _wanted(state, runs_only)
        # Queued work is part of "status"; it is fetched by default and only
        # --runs-only hides it (the pre-existing behaviour).
        results = aggregate.collect(ctx, include_pending=include_queued)
        for item in results:
            item["pending"] = item["pending"] if include_queued else []
            item["runs"] = ([run for run in item["runs"]
                             if state == "all" or _run_state(run) == state]
                            if include_runs else [])
        if json_output:
            print(json.dumps(results))
            return 0
        print(f"\n  {'machine':20s} {'run id / entry':34s} {'job':30s} {'status':9s} exit")
        print("  " + "-" * 100)
        for item in results:
            if item["error"]:
                print(f"  {item['machine'][:20]:20s} unreachable: {item['error'][:70]}")
                continue
            if not item["runs"] and not item["pending"]:
                print(f"  {item['machine'][:20]:20s} nothing matches")
                continue
            for entry in item["pending"]:
                print(f"  {item['machine'][:20]:20s} {entry.get('id', ''):34s} "
                      f"{job_id_for(entry.get('job', ''))[:30]:30s} {'queued':9s} -")
            for run in item["runs"][:limit]:
                exit_txt = "-" if run.get("exit_code") is None else str(run.get("exit_code"))
                print(f"  {item['machine'][:20]:20s} {run.get('id', ''):34s} "
                      f"{job_id_for(run.get('job', ''))[:30]:30s} {run.get('status', ''):9s} {exit_txt}")
        print("\n  pass host:run to job logs/cancel/fetch for a run on another machine")
        return 0

    include_runs, include_queued = _wanted(state, runs_only)
    queued: list = []
    if not run_id and include_queued:
        # Rows before a run exists live in this host's queue; show them here as
        # "queued" so the default view covers all three states.
        queued = sorted(ctx.queue.pending(), key=lambda e: e.order)
        if machine:
            queued = [e for e in queued if e.machine == machine]
    runs = []
    if run_id:
        host, rid = _route(ctx, run_id)
        if host:
            try:
                target = target_for(ctx, host)
            except (RuntimeError, KeyError) as exc:
                return fail(str(exc).strip("'"))
            code, out, err = _remote_job_cli(target, "job", "status", rid, "--json")
            if code != 0:
                return fail((err or out).strip()[:160])
            runs = [tracker.Run(**{k: v for k, v in row.items()
                                   if k in tracker.Run.__dataclass_fields__})
                    for row in json.loads(out or "[]")]
        else:
            try:
                runs = [ctx.runs.get(run_id)]
            except KeyError:
                hint = _entry_hint(ctx, run_id)
                return fail(hint or f"no run '{run_id}' on this host")
    elif include_runs:
        runs = [run for run in ctx.runs.recent(machine)
                if state == "all" or _run_state(run) == state][:limit]
        for run in runs:
            try:
                target = target_for(ctx, run.machine or (machine or ""))
                tracker.refresh(target.remote, run)
            except (RuntimeError, KeyError):
                pass
        ctx.runs.save()
    if not runs and not queued:
        if json_output:
            # Machine-readable callers (the aggregate fan-out) treat "no runs"
            # as an empty list, not a failure.
            print("[]")
            return 0
        return fail("nothing recorded yet")
    if json_output:
        # Per-host JSON stays a runs list: the aggregate fan-out consumes it and
        # combines it with each host's queue. Queued rows are a table feature
        # locally; --all --json carries them in pending[].
        print(json.dumps([run.to_dict() for run in runs]))
        return 0
    print(f"\n  {'run id / entry':34s} {'machine':16s} {'job':30s} {'status':9s} exit")
    print("  " + "-" * 96)
    for entry in queued:
        print(f"  {entry.id:34s} {entry.machine[:16]:16s} {job_id_for(entry.job)[:30]:30s} "
              f"{'queued':9s} -")
    for run in runs:
        exit_txt = "-" if run.exit_code is None else str(run.exit_code)
        print(f"  {run.id:34s} {run.machine[:16]:16s} {job_id_for(run.job)[:30]:30s} "
              f"{run.status:9s} {exit_txt}")
    return 0


def cmd_logs(ctx, run_id: str, lines: int = 40) -> int:
    host, rid = _route(ctx, run_id)
    if host:
        try:
            target = target_for(ctx, host)
        except (RuntimeError, KeyError) as exc:
            return fail(str(exc).strip("'"))
        code, out, err = _remote_job_cli(target, "job", "logs", rid, "-n", str(lines))
        print(out.rstrip() if out.strip() else err.strip())
        return code
    try:
        run = ctx.runs.get(rid)
        target = target_for(ctx, run.machine)
    except (RuntimeError, KeyError) as exc:
        return fail(_entry_hint(ctx, rid) or str(exc).strip("'"))
    print(tracker.logs(target.remote, run, lines))
    return 0


def cmd_cancel(ctx, run_id: str) -> int:
    host, rid = _route(ctx, run_id)
    if host:
        try:
            target = target_for(ctx, host)
        except (RuntimeError, KeyError) as exc:
            return fail(str(exc).strip("'"))
        code, out, err = _remote_job_cli(target, "job", "cancel", rid)
        print((out or err).strip())
        return code
    try:
        run = ctx.runs.get(rid)
        target = target_for(ctx, run.machine)
    except (RuntimeError, KeyError) as exc:
        return fail(_entry_hint(ctx, rid) or str(exc).strip("'"))
    say(tracker.cancel(target.remote, run))
    tracker.refresh(target.remote, run)
    ctx.runs.save()
    say(f"status: {run.status}")
    return 0


def cmd_fetch(ctx, run_id: str, artifact: str, dest: str | None,
              paths: list[str] | None = None) -> int:
    host, rid = _route(ctx, run_id)
    try:
        if host:
            target = target_for(ctx, host)
            code, out, err = _remote_job_cli(target, "job", "status", rid, "--json")
            if code != 0:
                return fail((err or out).strip()[:160])
            rows = json.loads(out or "[]")
            if not rows:
                return fail(f"run {rid} not found on {host}")
            run = tracker.Run(**{k: v for k, v in rows[0].items()
                                 if k in tracker.Run.__dataclass_fields__})
        else:
            run = ctx.runs.get(rid)
            target = target_for(ctx, run.machine)
        repo = catalog.resolve_repo(target.remote, target.project_root, run.repo)
    except (RuntimeError, KeyError) as exc:
        return fail(_entry_hint(ctx, rid) or str(exc).strip("'"))
    spec = repo.descriptor.artifacts.get(artifact)
    if not spec:
        have = ", ".join(repo.descriptor.artifacts) or "none declared"
        return fail(f"artifact '{artifact}' not declared in {run.repo}.machine_mgr.yaml (have: {have})")
    wanted = paths or spec.paths
    out_dir = Path(dest) if dest else Path(ctx.data_dir) / "artifacts" / run.id
    try:
        tracker.fetch(target.remote, run, wanted, out_dir)
    except RuntimeError as exc:
        return fail(str(exc))
    say(f"fetched {', '.join(wanted)} -> {out_dir}")
    return 0


def cmd_sync(ctx, machine: str, repo_name: str) -> int:
    """Fast-forward the target checkout (uses agent forwarding for private repos)."""
    try:
        target = target_for(ctx, machine, forward_agent=True)
        repo = catalog.resolve_repo(target.remote, target.project_root, repo_name)
    except (RuntimeError, KeyError) as exc:
        return fail(str(exc).strip("'"))
    code, out, err = target.remote.try_run(
        f"git -C {shlex.quote(repo.path)} pull --ff-only 2>&1", timeout=300
    )
    print((out or err).strip())
    if code != 0:
        return fail("git pull failed (push your commits first, or fix the remote)")
    say(f"{repo.name} at {target.remote.git_head(repo.path)[:8]}")
    return 0


# ── queue (thin wrappers; implementation lives in jobs/queue/) ─────────────

def cmd_queue_add(ctx, machine, repo_name, job, extra="", resume_from="",
                  allow_duplicate=False, self_machine=False, expect_head="",
                  client_id="", json_output=False) -> int:
    from .queue import commands as qcmd
    return qcmd.add(ctx, machine, repo_name, job, extra, resume_from,
                    allow_duplicate, self_machine, expect_head, client_id,
                    json_output)


def cmd_queue_list(ctx, refresh: bool = False, only_pending: bool = False,
                   json_output: bool = False) -> int:
    from .queue import commands as qcmd
    return qcmd.list_entries(ctx, refresh=refresh, only_pending=only_pending,
                             json_output=json_output)


def cmd_queue_retry(ctx, entry_id: str) -> int:
    from .queue import commands as qcmd
    return qcmd.retry(ctx, entry_id)


def cmd_queue_remove(ctx, selector: str = "", machine: str = "",
                     only_pending: bool = True, include_running: bool = False,
                     assume_yes: bool = False, dry_run: bool = False) -> int:
    from .queue import commands as qcmd
    return qcmd.remove(ctx, selector, machine, only_pending, include_running,
                       assume_yes, dry_run)


def cmd_queue_clear(ctx, everything: bool = False) -> int:
    from .queue import commands as qcmd
    return qcmd.clear(ctx, everything)


def cmd_queue_run(ctx, poll: float = 60.0, once: bool = False, dry_run: bool = False,
                  detach: bool = False) -> int:
    from .queue import commands as qcmd
    return qcmd.run(ctx, poll=poll, once=once, dry_run=dry_run, detach=detach)


def cmd_queue_service(ctx, action: str, poll: float = 60.0) -> int:
    from .queue import commands as qcmd
    return qcmd.service(ctx, action, poll)


def cmd_queue_status(ctx) -> int:
    from .queue import commands as qcmd
    return qcmd.status(ctx)


# ── env subcommands ────────────────────────────────────────────────────────

def cmd_env(ctx, machine: str, repo_name: str, action: str) -> int:
    try:
        target = target_for(ctx, machine, forward_agent=True)
        repo = catalog.resolve_repo(target.remote, target.project_root, repo_name)
    except (RuntimeError, KeyError) as exc:
        return fail(str(exc).strip("'"))

    script = repo.descriptor.env.verify if action == "verify" else repo.descriptor.env.bootstrap
    if not script:
        return fail(f"{repo.name}.machine_mgr.yaml declares no env.{'verify' if action == 'verify' else 'bootstrap'}")
    cmd = f"cd {shlex.quote(repo.path)} && {script}"
    print(f"  {target.user}@{target.ip}: {cmd}\n")
    proc = ssh_tools.ssh(target.ip, target.user, target.port, cmd,
                         password=target.password, timeout=3600 * 4,
                         forward_agent=True, stream=True)
    return proc.returncode
