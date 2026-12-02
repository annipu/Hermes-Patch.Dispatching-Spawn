"""gateway/kanban_maintenance 协调器单元测试（dev 红绿门槛内）。

诚实范围：结果处理逻辑（成功复检释放／失败退避／仍超限预算路径）、authority
注册表解析、expected_revision 栅栏重试。真实 mutate_session 链路（claim_gate/
收尾/授权）属隔离验收轮（另行报批）——该层契约经 fence 单测与 B 组 A/B 实验
实跑证据（Review/t_outbox-ab-实验-20261201/）共同覆盖。
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
import types

import pytest

from gateway import kanban_maintenance as km
from hermes_cli import kanban_precompress as kpc


class _FakeRegistry:
    def __init__(self, entries):
        self._entries = entries  # [(profile_name, authority)]

    def __iter__(self):
        return iter(a for _, a in self._entries)

    def profile_name(self, authority):
        for name, a in self._entries:
            if a is authority:
                return name
        return None


class _FakeAuthority:
    profile_id = 'fx-home'


class _FakeRunner:
    def __init__(self, registry):
        self.session_authorities = registry


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def maint_db(tmp_path):
    path = str(tmp_path / 'kanban-routes.db')
    conn = sqlite3.connect(path)
    conn.executescript(kpc.MAINTENANCE_SCHEMA)
    conn.commit()
    conn.close()
    return path


# ---------- authority 注册表解析 ----------

def test_authority_for_profile():
    fx, other = _FakeAuthority(), _FakeAuthority()
    runner = _FakeRunner(_FakeRegistry([('fx', fx), ('other', other)]))
    assert km._authority_for_profile(runner, 'fx') is fx
    assert km._authority_for_profile(runner, 'missing') is None
    assert km._authority_for_profile(_FakeRunner(None), 'fx') is None  # 裸 runner 无注册表


# ---------- 压缩任务结果处理 ----------

def _acquired(maint_db, route='route-1'):
    token, row = kpc.try_acquire_maintenance(
        maint_db, 'fx', route, session_id='s-1', task_id='t-1')
    assert token
    return token, row


def test_compress_task_success_releases(maint_db, monkeypatch):
    """成功 + 复检达标 → release('success')：行删除、路由自由（B4 形态）。"""
    fx = _FakeAuthority()
    runner = _FakeRunner(_FakeRegistry([('fx', fx)]))
    token, row = _acquired(maint_db)

    async def fake_compress(authority, actor, session_id, request_id):
        return {'ok': True}

    monkeypatch.setattr(km, '_compress_with_fence', fake_compress)
    monkeypatch.setattr(km, '_session_capacity',
                        lambda authority, sid: {'over_limit': False, 'reasons': []})
    _run(km._maintenance_compress(runner, maint_db, 'fx', 'route-1', 's-1',
                                  row['request_id'], token))
    assert kpc.maintenance_held(maint_db, 'fx', 'route-1') is None


def test_compress_task_failure_cooldowns(maint_db, monkeypatch):
    """压缩异常 → release('compress_failed')：cooldown 退避、attempt 保留。"""
    fx = _FakeAuthority()
    runner = _FakeRunner(_FakeRegistry([('fx', fx)]))
    token, row = _acquired(maint_db)

    async def fake_compress(authority, actor, session_id, request_id):
        raise RuntimeError('summary_failed')

    monkeypatch.setattr(km, '_compress_with_fence', fake_compress)
    _run(km._maintenance_compress(runner, maint_db, 'fx', 'route-1', 's-1',
                                  row['request_id'], token))
    held = kpc.maintenance_held(maint_db, 'fx', 'route-1')
    assert held is not None and held['state'] == 'cooldown'
    assert held['last_reason'] == 'compress_failed'
    assert held['attempt_count'] == 1  # 预算保留（下次到期重试 count+1）


def test_compress_task_still_over_limit_budgets(maint_db, monkeypatch):
    """成功但复检仍超限 → release('still_over_limit')（预算路径）。"""
    fx = _FakeAuthority()
    runner = _FakeRunner(_FakeRegistry([('fx', fx)]))
    token, row = _acquired(maint_db)

    async def fake_compress(authority, actor, session_id, request_id):
        return {'ok': True}

    monkeypatch.setattr(km, '_compress_with_fence', fake_compress)
    monkeypatch.setattr(km, '_session_capacity',
                        lambda authority, sid: {'over_limit': True,
                                                'reasons': ['journal_limit']})
    _run(km._maintenance_compress(runner, maint_db, 'fx', 'route-1', 's-1',
                                  row['request_id'], token))
    held = kpc.maintenance_held(maint_db, 'fx', 'route-1')
    assert held is not None and held['state'] == 'cooldown'
    assert held['last_reason'] == 'still_over_limit'


def test_compress_task_stale_token_release_fails_cleanly(maint_db, monkeypatch):
    """租约过期被回收后旧任务释放：token CAS 失败（新持有者归属正确）。"""
    fx = _FakeAuthority()
    runner = _FakeRunner(_FakeRegistry([('fx', fx)]))
    token, row = kpc.try_acquire_maintenance(
        maint_db, 'fx', 'route-1', session_id='s-1', task_id='t-1',
        ttl_seconds=0.01)
    assert token
    time.sleep(0.05)  # 租约过期 → 回收路径（count+1、request_id 稳定）
    token2, row2 = kpc.try_acquire_maintenance(
        maint_db, 'fx', 'route-1', session_id='s-1', task_id='t-2')
    assert token2 and token2 != token and row2['request_id'] == row['request_id']

    async def fake_compress(authority, actor, session_id, request_id):
        return {'ok': True}

    monkeypatch.setattr(km, '_compress_with_fence', fake_compress)
    monkeypatch.setattr(km, '_session_capacity',
                        lambda authority, sid: {'over_limit': False, 'reasons': []})
    _run(km._maintenance_compress(runner, maint_db, 'fx', 'route-1', 's-1',
                                  row['request_id'], token))  # 旧 token 收尾
    # 旧任务的 release CAS 失败 → 新持有者的行仍在
    held = kpc.maintenance_held(maint_db, 'fx', 'route-1')
    assert held is not None and held['state'] == 'running'


# ---------- expected_revision 栅栏 ----------

class _Row:
    runtime_revision = 7
    runtime_generation = 2


def test_compress_with_fence_retries_revision_conflict(monkeypatch):
    """revision_conflict → 重读重试（session_setting_commands fence 同款）。"""
    monkeypatch.setattr('gateway.session_persistence.authority_persistence',
                        lambda authority: types.SimpleNamespace(
                            sessions=types.SimpleNamespace(get=lambda sid: _Row())))
    calls = []

    async def fake_mutate(authority, actor, ref, params):
        calls.append(params)
        if len(calls) == 1:
            exc = Exception('fence')
            exc.reason = 'revision_conflict'
            raise exc
        return {'compressed': True}

    monkeypatch.setattr('gateway.session_mutations.mutate_session', fake_mutate)
    fx = _FakeAuthority()
    result = _run(km._compress_with_fence(fx, object(), 's-1', 'req-1'))
    assert result == {'compressed': True} and len(calls) == 2
    assert calls[0]['operation'] == 'compress'
    assert calls[0]['expected_revision'] == 7
    # payload 经原生 compress_payload('')：空参数=全压缩，focus 键缺省
    assert calls[0]['payload'] == {}


def test_compress_with_fence_gives_up_after_attempts(monkeypatch):
    """栅栏持续竞争 → 有限重试后抛出（不无限循环）。"""
    monkeypatch.setattr('gateway.session_persistence.authority_persistence',
                        lambda authority: types.SimpleNamespace(
                            sessions=types.SimpleNamespace(get=lambda sid: _Row())))

    async def fake_mutate(authority, actor, ref, params):
        exc = Exception('fence')
        exc.reason = 'revision_conflict'
        raise exc

    monkeypatch.setattr('gateway.session_mutations.mutate_session', fake_mutate)
    fx = _FakeAuthority()
    with pytest.raises(Exception):
        _run(km._compress_with_fence(fx, object(), 's-1', 'req-1'))


def test_actor_capabilities_include_read():
    """resolve_titled_session 只返回 actor 可读的会话——维护身份需含 session:read。"""
    actor = km._actor_for(_FakeAuthority(), 'route-1')
    assert 'session:control' in actor.capabilities
    assert 'session:read' in actor.capabilities


class _LaunchRegistry:
    def __init__(self, launch):
        self.launch = launch

    def __iter__(self):
        return iter(())

    def profile_name(self, authority):
        return None


def test_resolve_route_session_direct_persistence(monkeypatch):
    """prescan 的 title→id 走持久层只读解析（不触发授权/恢复链；无路由→None）。"""
    class _Row:
        def __init__(self, sid):
            self.session_id = sid

    class _Sessions:
        def resolve_by_title(self, name):
            return 'local-aaa' if name == 'fx:big-route' else None

        def get(self, sid):
            return _Row(sid) if sid == 'local-aaa' else None

    class _Lineage:
        def tip(self, sid):
            return sid

    class _Store:
        sessions = _Sessions()
        lineage = _Lineage()

    monkeypatch.setattr('gateway.session_persistence.authority_persistence',
                        lambda authority: _Store())
    fx = _FakeAuthority()
    ref = km._resolve_route_session(fx, 'fx:big-route')
    assert ref is not None and ref.session_id == 'local-aaa'
    assert ref.profile_id == fx.profile_id
    assert km._resolve_route_session(fx, 'missing-route') is None


def test_authorize_local_owner_operator_gate(monkeypatch):
    """authorize 尾部 LOCAL 会话 owner/operator 门（维护 actor 真实根因回归）。

    用真实 ``SessionAuthority.authorize`` 方法 + LIVE LOCAL 会话：非 owner
    subject（kanban-maintenance）无 operator → permission_denied；加
    session:operator → 放行。冷恢复后的授权门语义由隔离网关复验覆盖。
    """
    import types
    import pytest
    from gateway.session_authority import SessionAuthority
    from gateway.session_contract import SessionActor, SessionRef
    from gateway.config import Platform

    class _Source:
        platform = Platform.LOCAL
        user_id = 'uid:501'

    class _Live:
        source = _Source()

    fake = types.SimpleNamespace(profile_id='fx-home',
                                 sessions={'local-x': _Live()})
    monkeypatch.setattr('gateway.session_authorities.require_serving',
                        lambda self: None)
    ref = SessionRef('fx-home', 'local-x')

    base = {'session:control', 'session:read'}
    actor_no_op = SessionActor('kanban-maintenance', 'fx-home',
                               frozenset(base), 't-maint')
    with pytest.raises(Exception) as ei:
        SessionAuthority.authorize(fake, actor_no_op, ref, 'session:read')
    assert getattr(ei.value, 'reason', None) == 'permission_denied'

    actor_op = SessionActor('kanban-maintenance', 'fx-home',
                            frozenset(base | {'session:operator'}), 't-maint')
    assert SessionAuthority.authorize(fake, actor_op, ref, 'session:read') is None


def test_profile_home_for_by_key_reverse():
    """_by_key 键（规范化 home 路径）权威反查；无匹配/无 registry → None。"""
    import types
    fx = _FakeAuthority()

    class _Reg:
        def __init__(self):
            self._by_key = {'/root/profiles/fx': fx, '/root': _FakeAuthority()}

        def __iter__(self):
            return iter(self._by_key.values())

        def profile_name(self, authority):
            return 'fx' if authority is fx else 'default'

    runner = types.SimpleNamespace(session_authorities=_Reg())
    assert km._profile_home_for(runner, 'fx') == '/root/profiles/fx'
    assert km._profile_home_for(runner, 'nobody') is None
    assert km._profile_home_for(
        types.SimpleNamespace(session_authorities=None), 'fx') is None


def test_authority_for_profile_launch_fallback(monkeypatch):
    """launch authority（profile_name=None）：profile_matches_home 兜底（单 profile 自启网关不漏检）。"""
    launch = _FakeAuthority()
    launch.profile_id = '/fake/profiles/fx'
    monkeypatch.setattr('hermes_cli.profiles.profile_matches_home',
                        lambda name, home: name == 'fx')
    runner = _FakeRunner(_LaunchRegistry(launch))
    assert km._authority_for_profile(runner, 'fx') is launch
    assert km._authority_for_profile(runner, 'other') is None


def test_mark_maintenance_required_blocks_and_persists_event(tmp_path, monkeypatch):
    """exhausted 终态：卡置 blocked + maintenance_required 事件持久化（write_txn 提交）。"""
    from pathlib import Path as _P
    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(_P, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_KANBAN_ROUTES_DB', str(tmp_path / 'kanban-routes.db'))
    from hermes_cli import kanban_db as kb2
    from hermes_cli import kanban_db_connect as kbc2
    from hermes_cli import profiles as _profiles
    monkeypatch.setattr(_profiles, 'profile_exists', lambda name: True)
    kb2.init_db()
    with kbc2.connect() as conn:
        tid = kb2.create_task(conn, title='demo', assignee='ruby',
                              body='Session: stuck\n\nwork')
    row = {'state': 'exhausted', 'last_reason': 'still_over_limit', 'attempt_count': 3}
    km._mark_maintenance_required([tid], row)
    with kbc2.connect() as conn:
        task = kb2.get_task(conn, tid)
        events = [(e.kind, e.payload) for e in kb2.list_events(conn, tid)]
    assert task.status == 'blocked'
    payload = next(p for k, p in events if k == 'maintenance_required')
    assert payload['reason'] == 'still_over_limit' and payload['attempt_count'] == 3
    km._mark_maintenance_required([tid], row)  # 幂等：不重复
    with kbc2.connect() as conn:
        kinds = [e.kind for e in kb2.list_events(conn, tid)]
    assert kinds.count('maintenance_required') == 1
