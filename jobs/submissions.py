"""Controller-side ledger of queue handoffs.

The queue file belongs to the host that executes the jobs; this ledger only
remembers what *this controller* handed off. It exists so:
  * client_id retries are idempotent even if the controller restarts,
  * status/logs can find a run by bare id without scanning every host,
  * an unreachable host still shows what was handed to it.
It is not a second queue: nothing is launched from here, and deleting it loses
no scheduling state.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, asdict
from pathlib import Path

from .queue import atomic
from .queue.lock import mutation_lock

HEADER = "# machine_mgr handoff ledger — controller-side record; the compute host owns its queue\n"


def _now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass
class Submission:
    client_id: str
    machine: str
    repo: str
    job: str
    entry_id: str = ""
    run_id: str = ""
    expect_head: str = ""
    extra: str = ""
    resume_from: str = ""
    created: str = ""
    status: str = "queued"


class SubmissionStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.records: list[Submission] = []
        self.warnings: list[str] = []
        self.load()

    def load(self) -> None:
        self.records.clear()
        data, source, note = atomic.load_document(
            self.path, count_key="submissions_count",
            hash_key="submissions_sha256", list_key="submissions")
        if data is None:
            if self.path.exists():
                self.warnings.append(f"ledger unreadable ({note}); starting empty")
            return
        if source and source != self.path:
            self.warnings.append(f"recovered ledger from {source.name} ({note})")
        for raw in data.get("submissions", []):
            if isinstance(raw, dict) and raw.get("client_id") and raw.get("machine"):
                known = set(Submission.__dataclass_fields__)
                self.records.append(Submission(**{k: v for k, v in raw.items() if k in known}))

    def save(self) -> None:
        payload = [asdict(r) for r in self.records]
        atomic.write_document(self.path, {
            "version": 1,
            "updated": _now(),
            "submissions_count": len(payload),
            "submissions_sha256": atomic.checksum(payload),
            "submissions": payload,
        }, header=HEADER)

    def reload(self) -> None:
        self.load()

    def add(self, record: Submission) -> Submission:
        """Persist one handoff; serialised so two submit processes cannot drop writes."""
        with mutation_lock(self.path.with_name(self.path.name + ".lock")):
            self.reload()
            existing = self.get(record.client_id)
            if existing is not None:
                return existing
            if not record.created:
                record.created = _now()
            self.records.append(record)
            self.save()
            return record

    def update(self, client_id: str, **changes) -> Submission | None:
        with mutation_lock(self.path.with_name(self.path.name + ".lock")):
            self.reload()
            record = self.get(client_id)
            if record is None:
                return None
            for key, value in changes.items():
                if hasattr(record, key):
                    setattr(record, key, value)
            self.save()
            return record

    def get(self, client_id: str) -> Submission | None:
        return next((r for r in self.records if r.client_id == client_id), None)

    def by_run(self, run_id: str) -> Submission | None:
        return next((r for r in self.records if r.run_id == run_id), None)

    def all(self) -> list[Submission]:
        return list(self.records)
