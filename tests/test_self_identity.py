"""Self identification must not depend on the overlay flag or SSH."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from local_machines import discovery
from local_machines.cli import Context
from local_machines.registry import Machine, Registry
from jobs.targets import target_for


def _context(tmp_path: Path) -> Context:
    return Context(manifest=tmp_path / "machines.yaml", subnet=None, timeout=1,
                   jobs=1, no_cache=True, data_dir=tmp_path,
                   local_project_root=str(tmp_path))


def test_self_resolves_from_mac_without_registration(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "self_machine_info",
                        lambda: {"mac": "aa:bb:cc:dd:ee:ff", "hostname": "fresh-host"})
    ctx = _context(tmp_path)
    machine = ctx.resolve("self")
    assert machine.mac == "aa:bb:cc:dd:ee:ff"
    # a transient record is local by construction; no overlay entry needed
    assert machine.is_local is True
    assert ctx.registry.get_by_mac("aa:bb:cc:dd:ee:ff") is None
    assert ctx.is_self(machine) is True


def test_target_for_self_never_resolves_ssh(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "self_machine_info",
                        lambda: {"mac": "aa:bb:cc:dd:ee:ff", "hostname": "fresh-host"})
    ctx = _context(tmp_path)
    monkeypatch.setattr(ctx, "ip_of", lambda m: pytest.fail("ip_of called for self"))
    monkeypatch.setattr(ctx, "auth_for", lambda m: pytest.fail("auth_for called for self"))
    target = target_for(ctx, "self")
    assert target.is_local
    assert target.user == ""


def test_registered_but_not_overlay_marked_is_still_local(tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "self_machine_info",
                        lambda: {"mac": "aa:bb:cc:dd:ee:ff", "hostname": "fresh-host"})
    ctx = _context(tmp_path)
    # Isolate the registry: never write the tracked inventory.yaml from a test.
    ctx.registry = Registry(tmp_path / "overlay.yaml", tmp_path / "shared.yaml")
    ctx.registry.upsert(Machine(mac="aa:bb:cc:dd:ee:ff", name="shared-me",
                                project_root=str(tmp_path)), shared=True)
    monkeypatch.setattr(ctx, "ip_of", lambda m: pytest.fail("ip_of called for self"))
    assert target_for(ctx, "shared-me").is_local
