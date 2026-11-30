"""Dispatching-Spawn patch: routed named-session cwd lifecycle (t_f747453d).

A durable named session created by owner admission must not inherit the
card's short-lived scratch workspace as its persistent cwd: the session
outlives the card, the scratch dir is removed on card completion, and
manual-continuation turns are then refused at policy_scope
(workspace_unavailable). The stable cwd comes from the assignee profile's
configured ``terminal.cwd`` via the framework's named-profile workspace
resolver (``_profile_workspace_cwd``); an unresolvable profile is
fail-closed — no directory is guessed.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db_connect as kbc
from persistence.core.errors import AuthorityRefusal


def _isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_ROUTES_DB", str(tmp_path / "kanban-routes.db"))
    # _resolve_or_create_routed_session imports gateway.session_managed_worker, whose
    # chain (agent.managed_worker -> hermes_bootstrap) runs the full worker-process
    # bootstrap (PM environment activation, payload manifest probing beside the tree)
    # — wrong inside a unit test and refused by the home_io_guard. Stub the module:
    # this test exercises cwd resolution only, and title_holder()=None never reaches
    # _compression_ancestors.
    import types as _types
    fake = _types.ModuleType("gateway.session_managed_worker")
    fake._compression_ancestors = lambda store, sid: [sid]
    monkeypatch.setitem(sys.modules, "gateway.session_managed_worker", fake)


class _Sessions:
    @staticmethod
    def title_holder(name, excluding=""):
        return None


class _Store:
    sessions = _Sessions()


_TASK_WORKSPACE = "/short-lived/kanban/workspaces/t_red"
_TASK = SimpleNamespace(workspace_path=_TASK_WORKSPACE)
_ROUTE = SimpleNamespace(name="cwd-route")
_CONNECTION = SimpleNamespace(authority=object(), actor=SimpleNamespace(subject="t-red"))


def test_routed_new_session_cwd_is_profile_workspace(tmp_path, monkeypatch):
    """The named session is created with the assignee profile's stable workspace
    cwd (terminal.cwd via _profile_workspace_cwd), never the card's scratch
    workspace — the session outlives the card and manual turns need the folder
    to exist after the scratch cleanup."""
    _isolated_home(tmp_path, monkeypatch)
    from gateway import session_local, session_local_title, session_policy, session_kanban

    captured = {}

    def fake_create_local_session(authority, actor, params):
        captured.update(params)
        return SimpleNamespace(session_id="local-fake")

    monkeypatch.setattr(session_local_title, "resolve_titled_session",
                        lambda *a, **k: None)
    monkeypatch.setattr(session_local_title, "title_new_session",
                        lambda *a, **k: None)
    monkeypatch.setattr(session_local, "create_local_session",
                        fake_create_local_session)
    monkeypatch.setattr(session_policy, "_profile_workspace_cwd",
                        lambda home: "/stable/profile/workspace")

    ref = session_kanban._resolve_or_create_routed_session(
        _CONNECTION, _ROUTE, _Store(), _TASK)

    assert ref is not None
    assert captured.get("cwd") == "/stable/profile/workspace", (
        "the durable named session's cwd must be the assignee profile's stable "
        "workspace, not the card's short-lived scratch")
    assert captured.get("cwd") != _TASK_WORKSPACE


def test_routed_new_session_fails_closed_without_profile_workspace(tmp_path, monkeypatch):
    """No stable workspace resolvable (profile without terminal.cwd, a default
    profile, or a configured dir that vanished) is a fail-closed admission
    refusal: no fallback to the scratch cwd, the gateway dir, or the profile
    home — guessing a durable folder would plant a future dangling cwd."""
    _isolated_home(tmp_path, monkeypatch)
    from gateway import session_local, session_local_title, session_policy, session_kanban

    monkeypatch.setattr(session_local_title, "resolve_titled_session",
                        lambda *a, **k: None)
    monkeypatch.setattr(session_local, "create_local_session",
                        lambda *a, **k: pytest.fail("must not create a session"))
    monkeypatch.setattr(session_policy, "_profile_workspace_cwd",
                        lambda home: None)

    with pytest.raises(AuthorityRefusal):
        session_kanban._resolve_or_create_routed_session(
            _CONNECTION, _ROUTE, _Store(), _TASK)
