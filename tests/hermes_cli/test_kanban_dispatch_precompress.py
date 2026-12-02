"""派卡前预压缩的派发门集成测试（RED 首轮）。

维护预留 held 的路由卡不 claim（无 task run/attempt，不烧任务失败预算）、不
spawn；预留释放（success）后下个 tick 正常派发（B4 形态）。维护行由 owner 侧
prescan 登记的真实链路在隔离验收轮验证（另行报批）；此处直接构造预留行驱动门
行为。无头卡不受影响（回归见 test_kanban_dispatch_session_route 既有套件）。
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_precompress import release_maintenance, try_acquire_maintenance
from hermes_cli.kanban_session_route import route_key_for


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


def test_maintenance_held_card_skips_claim(tmp_path, monkeypatch):
    """维护中的路由卡：不 claim、不 spawn、不烧预算，卡保持 ready（可见跳过事件）。"""
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    routes_db = str(tmp_path / "kanban-routes.db")
    with kbc.connect() as conn:
        tid = _create_routed(conn, "Session: big-route\n\ndo the work")
        token, row = try_acquire_maintenance(routes_db, "alpha",
                                             route_key_for("big-route"),
                                             session_id="s-1", task_id=tid)
        assert token and row["state"] == "running"
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        task = kb.get_task(conn, tid)
        events = [(e.kind, e.payload) for e in kb.list_events(conn, tid)]
    assert res.spawned == [] and calls == []
    assert res.skipped_session_route == [(tid, "maintenance")]
    assert task.status == "ready" and task.claim_lock is None
    skips = [p for k, p in events if k == "skipped_session_route"]
    assert len(skips) == 1
    assert skips[0]["skip"] == "maintenance"
    assert skips[0]["state"] == "running" and skips[0]["route_name"] == "big-route"


def test_maintenance_released_route_dispatches(tmp_path, monkeypatch):
    """维护释放（success）后：下个 tick 正常 claim+spawn（B4 正控制形态）。"""
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    routes_db = str(tmp_path / "kanban-routes.db")
    with kbc.connect() as conn:
        tid = _create_routed(conn, "Session: freed-route\n\ndo the work")
        key = route_key_for("freed-route")
        token, _ = try_acquire_maintenance(routes_db, "alpha", key,
                                           session_id="s-1", task_id=tid)
        assert token
        assert release_maintenance(routes_db, "alpha", key, token=token,
                                   outcome="success") is True
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        task = kb.get_task(conn, tid)
    assert res.skipped_session_route == []
    assert res.spawned and [t for t, _, _ in res.spawned] == [tid]
    assert task.status == "running" and calls


def test_maintenance_exhausted_blocks_with_reason(tmp_path, monkeypatch):
    """预算耗尽的 exhausted 行同样门控，事件携带 state/last_reason（可见终态原因）。"""
    _isolated_home(tmp_path, monkeypatch)
    _profile_ok(monkeypatch)
    calls = []
    routes_db = str(tmp_path / "kanban-routes.db")
    with kbc.connect() as conn:
        tid = _create_routed(conn, "Session: stuck-route\n\ndo the work")
        token, _ = try_acquire_maintenance(routes_db, "alpha",
                                           route_key_for("stuck-route"),
                                           session_id="s-1", task_id=tid)
        assert token
        # 直接置 exhausted（预算耗尽状态转移的单元形态已在模块测试覆盖）
        mconn = sqlite3.connect(routes_db)
        mconn.execute("UPDATE maintenance_reservations SET state='exhausted', "
                      "last_reason='still_over_limit', next_attempt_at=? "
                      "WHERE profile='alpha'", (time.time() + 86400.0,))
        mconn.commit()
        mconn.close()
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(calls))
        task = kb.get_task(conn, tid)
        events = [(e.kind, e.payload) for e in kb.list_events(conn, tid)]
    assert res.spawned == [] and calls == []
    assert res.skipped_session_route == [(tid, "maintenance")]
    assert task.status == "ready" and task.claim_lock is None
    skips = [p for k, p in events if k == "skipped_session_route"]
    assert len(skips) == 1
    assert skips[0]["state"] == "exhausted" and skips[0]["last_reason"] == "still_over_limit"
