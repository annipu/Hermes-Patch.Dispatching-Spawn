"""Kanban persistent-session routing (Dispatching-Spawn patch) — dispatch gate.

Real-board integration of the admission gate: a ``Session:``-header card is
reserved before the claim and spawned when the route is free, skipped (staying
``ready``, unclaimed, unbilled) when the route is busy or the header is
malformed, and its reservation is released on every path where the attempt
fails before the worker runs. Cards without the header keep stock behaviour.
"""
from __future__ import annotations

from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_session_route import RouteReservations, route_key_for


def _isolated_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_ROUTES_DB", str(tmp_path / "kanban-routes.db"))
    kb.init_db()
    return home


def _profile_ok(monkeypatch, ok=True):
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: ok)


def _spawn_recorder(calls, *, pid=4242, fail=False):
    def spawn(task, workspace, board=None):
        calls.append((task.id, workspace))
        if fail:
            raise RuntimeError("spawn refused")
        return pid
    return spawn


def _create_routed(conn, body, assignee="alpha"):
    return kb.create_task(conn, title="demo", assignee=assignee, body=body)


def test_headerless_card_keeps_stock_spawn(tmp_path, monkeypatch):
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    with kbc.connect() as conn:
        tid = _create_routed(conn, "ordinary task body")
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        task = kb.get_task(conn, tid)
        events = [e.kind for e in kb.list_events(conn, tid)]
    assert res.spawned == [(tid, "alpha", calls[0][1])]
    assert task.status == "running"
    assert "skipped_session_route" not in events
    assert RouteReservations().path.exists() is False  # no routed card: no routes db at all


def test_routed_card_reserves_then_spawns(tmp_path, monkeypatch):
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    with kbc.connect() as conn:
        tid = _create_routed(conn, "Session: GW宣传设计\n\nmake the poster")
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        task = kb.get_task(conn, tid)
        holder = RouteReservations().find(profile="alpha", route_key=route_key_for("GW宣传设计"))
    assert res.spawned and res.skipped_session_route == []
    assert task.status == "running"
    assert holder is not None and holder["task_id"] == tid
    assert holder["run_id"] == task.current_run_id and holder["claim_lock"] == task.claim_lock
    assert holder["session_id"] is None  # bound at owner admission, not at spawn


def test_busy_route_card_stays_ready_unclaimed(tmp_path, monkeypatch):
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    with kbc.connect() as conn:
        first = _create_routed(conn, "Session: busy-route\n\nfirst")
        second = _create_routed(conn, "Session: busy-route\n\nsecond")
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        task = kb.get_task(conn, second)
        events = [(e.kind, e.payload) for e in kb.list_events(conn, second)]
    assert res.spawned and [t for t, _, _ in res.spawned] == [first]
    assert res.skipped_session_route == [(second, "busy")]
    assert task.status == "ready" and task.claim_lock is None
    assert [k for k, _ in events].count("skipped_session_route") == 1
    skip_payload = next(p for k, p in events if k == "skipped_session_route")
    assert skip_payload["skip"] == "busy" and skip_payload["holder"]["task_id"] == first
    assert [c[0] for c in calls] == [first]  # the second card never spawned


def test_busy_skip_event_is_deduplicated_per_holder(tmp_path, monkeypatch):
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    with kbc.connect() as conn:
        first = _create_routed(conn, "Session: busy-route\n\nfirst")
        card = _create_routed(conn, "Session: busy-route\n\ncard")
        kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))  # first takes the route
        for _ in range(3):
            kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        kinds = [e.kind for e in kb.list_events(conn, card)]
    assert kinds.count("skipped_session_route") == 1


def test_malformed_header_card_stays_ready(tmp_path, monkeypatch):
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    with kbc.connect() as conn:
        tid = _create_routed(conn, "Session:   \n\nno name given")
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        task = kb.get_task(conn, tid)
        events = [(e.kind, e.payload) for e in kb.list_events(conn, tid)]
    assert res.skipped_session_route == [(tid, "invalid_header")]
    assert task.status == "ready" and task.claim_lock is None
    assert calls == []
    skip = next(p for k, p in events if k == "skipped_session_route")
    assert skip["skip"] == "invalid_header" and skip["reason"] == "session_header_empty"


def test_claim_lost_releases_reservation(tmp_path, monkeypatch):
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    with kbc.connect() as conn:
        tid = _create_routed(conn, "Session: cas-route\n\nwork")
        real_claim = kb.claim_task
        monkeypatch.setattr(kb, "claim_task", lambda *a, **k: None)
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        monkeypatch.setattr(kb, "claim_task", real_claim)
        task = kb.get_task(conn, tid)
        holder = RouteReservations().find(profile="alpha", route_key=route_key_for("cas-route"))
    assert res.spawned == [] and task.status == "ready" and calls == []
    assert holder is None  # the CAS loss gave the reservation back


def test_spawn_failure_releases_reservation(tmp_path, monkeypatch):
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    with kbc.connect() as conn:
        tid = _create_routed(conn, "Session: fail-route\n\nwork")
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls, fail=True))
        holder = RouteReservations().find(profile="alpha", route_key=route_key_for("fail-route"))
    assert res.spawned == [] and res.skipped_session_route == []
    assert holder is None


def test_dry_run_reports_busy_but_writes_nothing(tmp_path, monkeypatch):
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    with kbc.connect() as conn:
        tid = _create_routed(conn, "Session: dry-route\n\nwork")
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls), dry_run=True)
        task = kb.get_task(conn, tid)
        events = [e.kind for e in kb.list_events(conn, tid)]
    assert res.spawned == [(tid, "alpha", "")]  # dry run consumes the slot
    assert res.skipped_session_route == []
    assert task.status == "ready" and calls == []
    assert "skipped_session_route" not in events
    assert RouteReservations().path.exists() is False


def test_dry_run_reports_busy_route_without_reserving(tmp_path, monkeypatch):
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    with kbc.connect() as conn:
        tid = _create_routed(conn, "Session: dry-busy\n\nwork")
        token, _ = RouteReservations().try_reserve(profile="alpha", route_key=route_key_for("dry-busy"),
                                                    board=None, task_id="foreign-card")
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls), dry_run=True)
        task = kb.get_task(conn, tid)
        RouteReservations().release(profile="alpha", route_key=route_key_for("dry-busy"), token=token)
    assert res.skipped_session_route == [(tid, "busy")]
    assert res.spawned == [] and task.status == "ready"


def test_sweep_frees_dead_reservation_on_tick(tmp_path, monkeypatch):
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    with kbc.connect() as conn:
        dead = _create_routed(conn, "Session: dead-route\n\nwork")
        kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        # the worker finished and the run closed while the reservation leaked
        kb.complete_task(conn, dead, summary="done", expected_run_id=None, force=True)
        assert RouteReservations().find(profile="alpha", route_key=route_key_for("dead-route")) is not None
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        holder = RouteReservations().find(profile="alpha", route_key=route_key_for("dead-route"))
    assert res.session_routes_swept == 1
    assert holder is None


def test_routed_and_headerless_cards_dispatch_together(tmp_path, monkeypatch):
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    with kbc.connect() as conn:
        routed = _create_routed(conn, "Session: mixed\n\nrouted")
        plain = _create_routed(conn, "plain body")
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        spawned_ids = {t for t, _, _ in res.spawned}
    assert spawned_ids == {routed, plain}
    assert res.skipped_session_route == []


# ---- Owner admission: routed-card target resolution (v0.1.2 regression) ----


def test_routed_card_target_is_none_for_headless_card(tmp_path, monkeypatch):
    """Owner admission must route only a card whose body opens with the
    Session: header. v0.1.1 passed the headless SessionHeader (name=None,
    error=None) through unchanged, so run_task took the routed branch for
    every card and crashed admission on route_key_for(None) — the headless
    card burned its failure budget on request_failed before any worker ran."""
    _isolated_home(tmp_path, monkeypatch)
    from gateway.session_kanban import _routed_card_target
    with kbc.connect() as conn:
        headless = _create_routed(conn, "ordinary task body, no header")
        routed = _create_routed(conn, "Session: Alpha\n\nrouted body")

    def params(tid):
        return {'board': 'default', 'task_id': tid, 'run_id': 1,
                'claim_lock': 'host:1', 'db': str(kb.kanban_db_path(board='default'))}

    assert _routed_card_target(params(headless)) is None, \
        "a headless card must keep stock admission"
    target = _routed_card_target(params(routed))
    assert target is not None and target.name == "Alpha"
