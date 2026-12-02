"""Kanban persistent-session routing (Dispatching-Spawn patch) — unit layer.

Header parsing rules, the cross-board reservation domain's atomicity and CAS
release, and the board-side freeze helpers. The dispatcher admission gate and
the owner admission path are covered by test_kanban_dispatch_session_route.py.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_session_route import (
    RouteReservations,
    SessionHeader,
    card_route_header,
    frozen_execution_policy,
    load_frozen_route,
    parse_session_header,
    release_route_after_result,
    route_key_for,
    routes_db_path,
    write_frozen_route,
)


# ---- Session header --------------------------------------------------------


def test_no_header_is_not_specified():
    assert parse_session_header(None).specified is False
    assert parse_session_header("").specified is False
    assert parse_session_header("just a task body\nmore").specified is False


def test_plain_header_names_the_route():
    assert parse_session_header("Session: GW宣传设计\n\nbody") == SessionHeader("GW宣传设计", None)


def test_header_without_blank_line_still_parses():
    assert parse_session_header("Session: alpha\nsecond line of the header block").name == "alpha"


def test_header_line_after_blank_line_is_ordinary_text():
    assert parse_session_header("title\n\nSession: late").specified is False


def test_empty_header_value_is_an_error():
    assert parse_session_header("Session:   \nbody").error == "session_header_empty"
    assert parse_session_header("Session:\nbody").error == "session_header_empty"


def test_conflicting_headers_are_an_error():
    assert parse_session_header("Session: a\nSession: b").error == "session_header_conflict"


def test_consistent_duplicate_headers_take_the_first():
    assert parse_session_header("Session: a\nSession: a").name == "a"


def test_leading_whitespace_is_not_a_header():
    assert parse_session_header("  Session: a\nbody").specified is False


def test_prefix_is_case_sensitive():
    assert parse_session_header("session: a").specified is False


def test_value_is_trimmed_and_case_preserved():
    assert parse_session_header("Session:  Mixed Case  \n").name == "Mixed Case"


def test_non_text_body_is_reported_not_guessed():
    assert parse_session_header(12345).error == "session_header_not_text"


def test_route_key_is_prefixed_name_identity():
    assert route_key_for("A") == "name:A"


# ---- Reservation domain ----------------------------------------------------


@pytest.fixture
def routes_pin(tmp_path, monkeypatch):
    pin = tmp_path / "kanban-routes.db"
    monkeypatch.setenv("HERMES_KANBAN_ROUTES_DB", str(pin))
    return pin


def test_routes_db_path_env_pin_wins(routes_pin):
    assert routes_db_path() == routes_pin


def test_reserve_then_occupy(routes_pin):
    r = RouteReservations()
    token, holder = r.try_reserve(profile="alpha", route_key="name:A", board=None, task_id="t1")
    assert token is not None and holder is None
    again, holder = r.try_reserve(profile="alpha", route_key="name:A", board="b2", task_id="t2")
    assert again is None and holder is not None
    assert holder["task_id"] == "t1"


def test_profiles_do_not_share_names(routes_pin):
    r = RouteReservations()
    t1, _ = r.try_reserve(profile="alpha", route_key="name:A", board=None, task_id="t1")
    t2, _ = r.try_reserve(profile="beta", route_key="name:A", board=None, task_id="t2")
    assert t1 is not None and t2 is not None


def test_release_is_token_cas(routes_pin):
    r = RouteReservations()
    token, _ = r.try_reserve(profile="alpha", route_key="name:A", board=None, task_id="t1")
    assert r.release(profile="alpha", route_key="name:A", token="wrong-token") is False
    assert r.find(profile="alpha", route_key="name:A") is not None
    assert r.release(profile="alpha", route_key="name:A", token=token) is True
    assert r.find(profile="alpha", route_key="name:A") is None


def test_bind_attempt_then_release_by_attempt(routes_pin):
    r = RouteReservations()
    token, _ = r.try_reserve(profile="alpha", route_key="name:A", board=None, task_id="t1")
    assert r.bind_attempt(profile="alpha", route_key="name:A", task_id="t1", run_id=7,
                          claim_lock="lock-1", token=token) is True
    assert r.verify_attempt(profile="alpha", route_key="name:A", task_id="t1", run_id=7,
                            claim_lock="lock-1") is True
    assert r.verify_attempt(profile="alpha", route_key="name:A", task_id="t1", run_id=8,
                            claim_lock="lock-1") is False
    assert r.verify_attempt(profile="alpha", route_key="name:A", task_id="t2", run_id=7,
                            claim_lock="lock-1") is False
    assert r.release_attempt(profile="alpha", route_key="name:A", task_id="t1", run_id=7,
                              claim_lock="lock-1") == 1
    assert r.find(profile="alpha", route_key="name:A") is None


def test_release_attempt_of_other_attempt_does_not_clear(routes_pin):
    r = RouteReservations()
    token, _ = r.try_reserve(profile="alpha", route_key="name:A", board=None, task_id="t1")
    r.bind_attempt(profile="alpha", route_key="name:A", task_id="t1", run_id=7,
                   claim_lock="lock-1", token=token)
    assert r.release_attempt(profile="alpha", route_key="name:A", task_id="t1", run_id=8) == 0
    assert r.find(profile="alpha", route_key="name:A") is not None


def test_bind_session_normalises_identity(routes_pin):
    r = RouteReservations()
    token, _ = r.try_reserve(profile="alpha", route_key="name:A", board=None, task_id="t1")
    r.bind_attempt(profile="alpha", route_key="name:A", task_id="t1", run_id=7,
                   claim_lock="lock-1", token=token)
    assert r.bind_session(profile="alpha", route_key="name:A", session_id="s-1",
                          task_id="t1", run_id=7, claim_lock="lock-1") is True
    clash = r.find_by_session(profile="alpha", session_id="s-1")
    assert [row["task_id"] for row in clash] == ["t1"]
    assert r.find_by_session(profile="alpha", session_id="s-2") == []


def test_bind_session_of_other_attempt_fails(routes_pin):
    r = RouteReservations()
    token, _ = r.try_reserve(profile="alpha", route_key="name:A", board=None, task_id="t1")
    r.bind_attempt(profile="alpha", route_key="name:A", task_id="t1", run_id=7,
                   claim_lock="lock-1", token=token)
    assert r.bind_session(profile="alpha", route_key="name:A", session_id="s-1",
                          task_id="t9", run_id=9, claim_lock="lock-9") is False


def test_sweep_drops_terminal_runs_and_keeps_running(routes_pin, tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    r = RouteReservations()
    with kbc.connect() as conn:
        # one task whose run stays running, one whose run is already closed
        t_live = kb.create_task(conn, title="live", assignee="alpha")
        t_dead = kb.create_task(conn, title="dead", assignee="alpha")
        live = kb.claim_task(conn, t_live)
        dead = kb.claim_task(conn, t_dead)
        kb.complete_task(conn, t_dead, summary="done", expected_run_id=dead.current_run_id)
        for task, run in ((t_live, live.current_run_id), (t_dead, dead.current_run_id)):
            token, _ = r.try_reserve(profile="alpha", route_key=f"name:{task}", board=None, task_id=task)
            r.bind_attempt(profile="alpha", route_key=f"name:{task}", task_id=task, run_id=run,
                           claim_lock="lock", token=token)
        removed = r.sweep_board(None, conn)
    assert removed == 1
    assert r.find(profile="alpha", route_key=f"name:{t_live}") is not None
    assert r.find(profile="alpha", route_key=f"name:{t_dead}") is None


def test_sweep_drops_unbound_stale_reserve(routes_pin, tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    r = RouteReservations()
    r.try_reserve(profile="alpha", route_key="name:A", board=None, task_id="t1")
    # age it past the unbound TTL
    import sqlite3 as _s
    with _s.connect(routes_pin) as conn:
        conn.execute("UPDATE route_reservations SET created_at = created_at - 3600 WHERE profile='alpha'")
    with kbc.connect() as conn:
        removed = r.sweep_board(None, conn)
    assert removed == 1
    assert r.find(profile="alpha", route_key="name:A") is None


def test_sweep_without_file_writes_nothing(routes_pin):
    r = RouteReservations()
    with kbc.connect() as conn:
        assert r.sweep_board(None, conn) == 0
    assert routes_pin.exists() is False


def test_concurrent_reserves_exactly_one_wins(routes_pin):
    from concurrent.futures import ThreadPoolExecutor
    r = RouteReservations()
    def attempt(i):
        return r.try_reserve(profile="alpha", route_key="name:A", board=None, task_id=f"t{i}")
    with ThreadPoolExecutor(max_workers=8) as ex:
        outcomes = list(ex.map(attempt, range(16)))
    tokens = [token for token, _ in outcomes if token is not None]
    assert len(tokens) == 1
    assert all(holder is not None for token, holder in outcomes if token is None)


# ---- Default domain location (cross-context) -------------------------------
# The dispatcher resolves the domain from the process env; the owner's admission
# handler runs while a context-local home override names the assignee's profile
# (the same switch the live gateway makes per connection). The default must
# resolve through kanban_home() — the root the board itself shares across
# profiles BY DESIGN — never through the override-aware get_hermes_home(), or
# the owner forks a second empty domain file under the profile home and refuses
# every legitimate attempt with session_route_mismatch.


@pytest.fixture
def default_domain_env(tmp_path, monkeypatch):
    root = tmp_path / "home"
    (root / "profiles" / "talpha").mkdir(parents=True)
    (root / "config.yaml").write_text("model:\n  default: mock-model\n")
    monkeypatch.setenv("HERMES_HOME", str(root))
    for var in ("HERMES_KANBAN_ROUTES_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_DB",
                "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(var, raising=False)
    return root


def _owner_profile_context(root):
    from hermes_constants import set_hermes_home_override
    return set_hermes_home_override(str(root / "profiles" / "talpha"))


def test_default_domain_survives_owner_profile_context(default_domain_env):
    dispatcher_path = routes_db_path()
    r = RouteReservations()
    token, _ = r.try_reserve(profile="talpha", route_key="name:Alpha", board=None, task_id="t1")
    assert token is not None
    assert r.bind_attempt(profile="talpha", route_key="name:Alpha", task_id="t1", run_id=1,
                          claim_lock="host:1", token=token) is True
    reset = _owner_profile_context(default_domain_env)
    try:
        assert routes_db_path() == dispatcher_path
        assert RouteReservations().verify_attempt(
            profile="talpha", route_key="name:Alpha", task_id="t1", run_id=1,
            claim_lock="host:1") is True
    finally:
        from hermes_constants import reset_hermes_home_override
        reset_hermes_home_override(reset)
    assert not (default_domain_env / "profiles" / "talpha" / "kanban-routes.db").exists()


def test_default_domain_release_from_owner_context(default_domain_env):
    r = RouteReservations()
    token, _ = r.try_reserve(profile="talpha", route_key="name:Alpha", board=None, task_id="t1")
    assert token is not None
    assert r.bind_attempt(profile="talpha", route_key="name:Alpha", task_id="t1", run_id=2,
                          claim_lock="host:2", token=token) is True
    reset = _owner_profile_context(default_domain_env)
    try:
        assert RouteReservations().release_attempt(
            profile="talpha", route_key="name:Alpha", task_id="t1", run_id=2,
            claim_lock="host:2") == 1
    finally:
        from hermes_constants import reset_hermes_home_override
        reset_hermes_home_override(reset)
    assert r.find(profile="talpha", route_key="name:Alpha") is None


def test_kanban_home_env_pins_domain_for_both_contexts(default_domain_env, tmp_path, monkeypatch):
    override_root = tmp_path / "kanban-home"
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(override_root))
    dispatcher_path = routes_db_path()
    assert dispatcher_path == override_root / "kanban-routes.db"
    reset = _owner_profile_context(default_domain_env)
    try:
        assert routes_db_path() == dispatcher_path
    finally:
        from hermes_constants import reset_hermes_home_override
        reset_hermes_home_override(reset)


# ---- Board-side freeze helpers ---------------------------------------------


@pytest.fixture
def board(tmp_path, monkeypatch, routes_pin):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _claimed_routed_card(conn, body="Session: A\n\nwork"):
    tid = kb.create_task(conn, title="demo", assignee="alpha", body=body)
    claimed = kb.claim_task(conn, tid)
    assert claimed is not None
    return tid, claimed


def test_card_route_header_reads_the_board(board):
    with kbc.connect() as conn:
        tid, _ = _claimed_routed_card(conn, body="Session: 設計\n\nwork")
        db = str(kb.kanban_db_path())
    assert card_route_header(db, tid).name == "設計"
    assert card_route_header(db, "missing-task").specified is False


def test_frozen_route_roundtrip_and_metadata(board):
    with kbc.connect() as conn:
        tid, claimed = _claimed_routed_card(conn)
        run_id = claimed.current_run_id
        route = {"name": "A", "route_key": "name:A", "session_id": "s-1", "route_db": str(routes_pin),
                 "profile": "alpha", "task_id": tid, "run_id": run_id, "claim_lock": claimed.claim_lock,
                 "policy": {"cwd": "/tmp", "source": "kanban"}}
        with kb.write_txn(conn):
            write_frozen_route(conn, tid, run_id, route)
        frozen = load_frozen_route(conn, tid, run_id)
        assert frozen["session_id"] == "s-1" and frozen["policy"] == route["policy"]
        row = conn.execute("SELECT metadata FROM task_runs WHERE id=?", (run_id,)).fetchone()
        metadata = json.loads(row[0])
        assert metadata["session_route"]["session_id"] == "s-1"
        assert "policy" not in metadata["session_route"]


def test_load_frozen_route_missing_attempt_is_none(board):
    with kbc.connect() as conn:
        tid, claimed = _claimed_routed_card(conn)
        assert load_frozen_route(conn, tid, claimed.current_run_id) is None
        assert load_frozen_route(conn, tid, 999999) is None


def test_frozen_execution_policy_by_card(board):
    with kbc.connect() as conn:
        tid, claimed = _claimed_routed_card(conn)
        run_id = claimed.current_run_id
        route = {"name": "A", "route_key": "name:A", "policy": {"source": "kanban", "cwd": "/tmp"}}
        with kb.write_txn(conn):
            write_frozen_route(conn, tid, run_id, route)
        db = str(kb.kanban_db_path())
    policy = frozen_execution_policy({"db": db, "task_id": tid, "run_id": run_id, "board": "default"})
    assert policy == {"source": "kanban", "cwd": "/tmp"}
    with pytest.raises(ValueError):
        frozen_execution_policy({"db": db, "task_id": tid, "run_id": 999999})
    with pytest.raises(ValueError):
        frozen_execution_policy({"task_id": tid, "run_id": run_id})


def test_release_route_after_result_clears_the_reservation(board, routes_pin):
    with kbc.connect() as conn:
        tid, claimed = _claimed_routed_card(conn)
        run_id = claimed.current_run_id
        r = RouteReservations()
        token, _ = r.try_reserve(profile="alpha", route_key="name:A", board=None, task_id=tid)
        r.bind_attempt(profile="alpha", route_key="name:A", task_id=tid, run_id=run_id,
                       claim_lock=claimed.claim_lock, token=token)
        r.bind_session(profile="alpha", route_key="name:A", session_id="s-1",
                       task_id=tid, run_id=run_id, claim_lock=claimed.claim_lock)
        route = {"name": "A", "route_key": "name:A", "route_db": str(routes_pin), "profile": "alpha",
                 "task_id": tid, "run_id": run_id, "claim_lock": claimed.claim_lock, "session_id": "s-1"}
        with kb.write_txn(conn):
            write_frozen_route(conn, tid, run_id, route)
        context = {"db": str(kb.kanban_db_path()), "task_id": tid, "run_id": run_id,
                   "claim_lock": claimed.claim_lock}
        release_route_after_result(conn, context)
        assert r.find(profile="alpha", route_key="name:A") is None


def test_release_route_after_result_is_best_effort(board):
    with kbc.connect() as conn:
        tid, claimed = _claimed_routed_card(conn)
        context = {"db": str(kb.kanban_db_path()), "task_id": tid, "run_id": claimed.current_run_id,
                   "claim_lock": claimed.claim_lock}
        # no frozen route, no reservation: must not raise
        release_route_after_result(conn, context)


# ---- Execution-policy injection (§6.3: freeze roundtrip + fail-closed) -----


def _build_real_policy(cwd):
    """A real policy through build_policy so the freeze roundtrip is honest."""
    from gateway.session_policy import build_policy
    from dataclasses import asdict
    policy = build_policy({'source': 'cli', 'cwd': str(cwd)}, {}, private_secrets={})
    return asdict(policy)


def test_routed_kanban_policy_injects_frozen_policy(board, tmp_path):
    from hermes_cli.kanban_session_route import routed_kanban_policy
    from gateway.session_policy import restore_policy
    with kbc.connect() as conn:
        tid, claimed = _claimed_routed_card(conn)
        run_id = claimed.current_run_id
        policy_dict = _build_real_policy(tmp_path)
        policy_dict = dict(policy_dict, source='kanban', platform='cli', kanban_json='{"task_id": "%s"}' % tid)
        route = {"name": "A", "route_key": "name:A", "policy": policy_dict}
        with kb.write_txn(conn):
            write_frozen_route(conn, tid, run_id, route)
        db = str(kb.kanban_db_path())
    row = {'payload': {'kanban_card_v1': {'board': 'default', 'task_id': tid, 'run_id': run_id, 'db': db}}}
    injected = routed_kanban_policy(row)
    assert injected is not None and injected.source == 'kanban'
    restored = restore_policy(policy_dict)
    assert injected.kanban_json == restored.kanban_json  # the JSON roundtrip survives


def test_routed_kanban_policy_fail_closed_on_missing_freeze(board):
    from hermes_cli.kanban_session_route import routed_kanban_policy
    from persistence.core.errors import AuthorityRefusal
    with kbc.connect() as conn:
        tid, claimed = _claimed_routed_card(conn)
        db = str(kb.kanban_db_path())
    row = {'payload': {'kanban_card_v1': {'board': 'default', 'task_id': tid,
                                          'run_id': claimed.current_run_id, 'db': db}}}
    with pytest.raises(AuthorityRefusal):
        routed_kanban_policy(row)


def test_routed_kanban_policy_ordinary_turn_returns_none():
    from hermes_cli.kanban_session_route import routed_kanban_policy
    assert routed_kanban_policy({'payload': {'text': 'hello'}}) is None
    assert routed_kanban_policy(None) is None
