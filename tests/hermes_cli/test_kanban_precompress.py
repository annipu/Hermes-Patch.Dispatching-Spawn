"""派卡前预压缩（hermes_cli/kanban_precompress）单元测试——RED 首轮。

诚实范围：本文件钉住三层编码形态（UTF-8 / ensure_ascii / 默认 json.dumps）、verdict
翻转逻辑与维护预留生命周期（token CAS/TTL/预算/退避）。真实尺寸与网关行为验证属
隔离验收轮（另行报批）。证据链：Review/t_outbox-ab-实验-20261201/（A2 帧层 ×3、
A2b journal 层 ×6.1 实测）、agent/runtime_session_store.py（:185 请求序列化、:315
journal entry 组装、:159 max_size=8MB）。
"""
import json
import sqlite3
import time

import pytest

from hermes_cli.kanban_precompress import (
    FRAME_LIMIT_BYTES,
    FRAME_SAFETY,
    JOURNAL_LIMIT_BYTES,
    JOURNAL_SAFETY,
    MAINTENANCE_MAX_ATTEMPTS,
    MAINTENANCE_SCHEMA,
    RESPONSE_ENVELOPE_BYTES,
    archive_journal_bytes,
    archive_receipt_bytes,
    history_frame_bytes,
    maintenance_held,
    precheck_verdict,
    release_maintenance,
    try_acquire_maintenance,
)


ROUTE = 'name:fx:big-session'


def _rows(chars: int, char: str = '中') -> list:
    return [{'role': 'user', 'content': char * chars}]


def _payload(rows: list) -> dict:
    """与 runtime_session_compression._apply('compression.archive', …) 同形的载荷。"""
    return {'messages': rows, 'model_config_patch': None, 'watermark': None,
            'lock_holder': None, 'tail_count': 0, 'carried_messages': [],
            'covered_ids': None, 'unresolved_held': None, 'held_for_cas': None}


# ---------- 三层编码形态（与实测形态对齐） ----------

def test_frame_bytes_wire_form():
    """帧层：UTF-8 紧凑形态 + envelope 常量（A2 实证 ×3，非 ensure_ascii ×6）。"""
    messages = _rows(1000)
    body = json.dumps({'messages': messages}, ensure_ascii=False, allow_nan=False,
                      separators=(',', ':'))
    assert history_frame_bytes(messages) == len(body.encode('utf-8')) + RESPONSE_ENVELOPE_BYTES


def test_frame_bytes_chinese_physical_amplification():
    """中文 UTF-8 ×3 物理放大：同字符数中文帧字节 > ASCII 的两倍。"""
    assert history_frame_bytes(_rows(1000)) > history_frame_bytes(_rows(1000, 'a')) * 2


def test_journal_bytes_ensure_ascii_form():
    """journal 层：ensure_ascii 紧凑序列化，entry=sequence/operation/payload（_apply:315 同形）。"""
    rows = _rows(1000)
    journal = {'pending': [{'sequence': 1, 'operation': 'compression.archive',
                            'payload': _payload(rows)}],
               'next_sequence': 2, 'scope': {}}
    expected = len(json.dumps(journal, ensure_ascii=True, allow_nan=False,
                              separators=(',', ':')).encode('utf-8'))
    assert archive_journal_bytes(rows) == expected


def test_journal_bytes_chinese_six_bytes_per_char():
    """中文 ensure_ascii 6B/字符下限（\\uXXXX；A2b 14MB/2.3M chars≈×6.1 对齐）。"""
    assert archive_journal_bytes(_rows(1000)) >= 6 * 1000


def test_receipt_bytes_default_dumps_form():
    """receipt 层：worker.persist 请求默认 json.dumps（ensure_ascii+空格分隔，:185 实测形态）。"""
    rows = _rows(100)
    params = {'session_id': '', 'epoch': 0,
              **{'sequence': 1, 'operation': 'compression.archive', 'payload': _payload(rows)}}
    request = json.dumps({'jsonrpc': '2.0', 'id': 0, 'method': 'worker.persist',
                          'params': params})
    assert archive_receipt_bytes(rows) == len(request.encode('utf-8'))


# ---------- verdict 边界翻转 ----------

def _flip_chars(byte_fn, target: int) -> int:
    """使 byte_fn(中文×n) 首次达到 target 的最小 n（二分，确定性）。"""
    lo, hi = 1, 8_000_000
    while lo < hi:
        mid = (lo + hi) // 2
        if byte_fn(_rows(mid)) < target:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _verdict(rows):
    return precheck_verdict(history_frame_bytes(rows), archive_journal_bytes(rows),
                            archive_receipt_bytes(rows))


def test_verdict_under_limit_passthrough():
    v = _verdict(_rows(100))
    assert not v['over_limit'] and v['reasons'] == []


def test_verdict_flip_at_journal_margin():
    """journal 安全边界：est<阈值不触发；est≥阈值触发 journal_limit。"""
    target = int(JOURNAL_LIMIT_BYTES * JOURNAL_SAFETY)
    n = _flip_chars(archive_journal_bytes, target)
    v_under, v_over = _verdict(_rows(n - 1)), _verdict(_rows(n))
    assert 'journal_limit' not in v_under['reasons']
    assert 'journal_limit' in v_over['reasons'] and v_over['over_limit']


def test_verdict_flip_at_frame_margin():
    """帧层安全边界：est<阈值不触发；est≥阈值触发 frame_limit。"""
    target = int(FRAME_LIMIT_BYTES * FRAME_SAFETY)
    n = _flip_chars(history_frame_bytes, target)
    v_under, v_over = _verdict(_rows(n - 1)), _verdict(_rows(n))
    assert 'frame_limit' not in v_under['reasons']
    assert 'frame_limit' in v_over['reasons'] and v_over['over_limit']


# ---------- 维护预留生命周期 ----------

@pytest.fixture
def maint_db(tmp_path):
    path = str(tmp_path / 'kanban-routes.db')
    conn = sqlite3.connect(path)
    conn.executescript(MAINTENANCE_SCHEMA)
    conn.commit()
    conn.close()
    return path


def test_reservation_acquire_held_release(maint_db):
    token, row = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t1')
    assert token and row['attempt_count'] == 1 and row['state'] == 'running'
    # 单飞：并发同路由第二卡 → 拒绝（busy 同款语义，卡保持 ready 不烧预算）
    token2, _ = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t2')
    assert token2 is None
    held = maintenance_held(maint_db, 'fx', ROUTE)
    assert held is not None and held['state'] == 'running'
    # 错 token 的 CAS 释放 → 拒绝
    assert release_maintenance(maint_db, 'fx', ROUTE, token='wrong-token',
                               outcome='success') is False
    # 正确 token + success → 行删除 → 不再 held
    assert release_maintenance(maint_db, 'fx', ROUTE, token=token, outcome='success') is True
    assert maintenance_held(maint_db, 'fx', ROUTE) is None


def test_reservation_failure_cooldown_and_budget(maint_db):
    """失败→冷却（held 保持）→到期重试→预算耗尽→exhausted 终态。"""
    for _ in range(MAINTENANCE_MAX_ATTEMPTS):
        token, _row = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t1')
        assert token
        assert release_maintenance(maint_db, 'fx', ROUTE, token=token,
                                   outcome='compress_failed') is True
        held = maintenance_held(maint_db, 'fx', ROUTE)
        assert held is not None and held['state'] == 'cooldown'
        # 冷却期内重试拒绝
        token2, _ = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t1')
        assert token2 is None
        # 推进冷却时间（免等待）
        conn = sqlite3.connect(maint_db)
        conn.execute("UPDATE maintenance_reservations SET next_attempt_at = 0 "
                     "WHERE profile='fx' AND route_key=?", (ROUTE,))
        conn.commit()
        conn.close()
    token, row = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t1')
    assert token is None
    held = maintenance_held(maint_db, 'fx', ROUTE)
    assert held is not None and held['state'] == 'exhausted'


def test_reservation_expired_lease_reclaim(maint_db):
    """租约过期回收：attempt+1、新 token、request_id 稳定（exact-retry 幂等防重复压缩）。"""
    token, row = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t1',
                                         ttl_seconds=0.05)
    assert token and row['request_id']
    time.sleep(0.08)
    # 过期 running 不再 held（竞态 claim 由原生 claim_gate 在受理侧串行化）
    assert maintenance_held(maint_db, 'fx', ROUTE) is None
    token2, row2 = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t1')
    assert token2 and token2 != token and row2['attempt_count'] == 2
    assert row2['request_id'] == row['request_id']


def test_reservation_route_isolation(maint_db):
    """维护预留按 (profile, route_key) 隔离：不影响其他路由/其他 profile。"""
    token, _ = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t1')
    assert token
    assert maintenance_held(maint_db, 'fx', 'name:fx:other') is None
    assert maintenance_held(maint_db, 'ruby', ROUTE) is None


def test_maintenance_held_missing_db_is_not_held(tmp_path):
    """读路径不建库：routes 库文件不存在 → None（保持 dry-run 纯读语义）。"""
    import os
    missing = str(tmp_path / 'no-routes.db')
    assert maintenance_held(missing, 'fx', ROUTE) is None
    assert not os.path.exists(missing)


def test_clear_maintenance_recovery_path(maint_db):
    """预检达标后的恢复路径：clear 无条件删行（人工 /compress 后 prescan 清路用）。"""
    from hermes_cli.kanban_precompress import clear_maintenance
    token, _ = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t1')
    assert token
    assert release_maintenance(maint_db, 'fx', ROUTE, token=token,
                               outcome='compress_failed') is True
    assert maintenance_held(maint_db, 'fx', ROUTE) is not None  # cooldown 仍在
    assert clear_maintenance(maint_db, 'fx', ROUTE) is True
    assert maintenance_held(maint_db, 'fx', ROUTE) is None
    assert clear_maintenance(maint_db, 'fx', ROUTE) is False  # 无行 → False


def test_maintenance_held_missing_table_is_not_held(tmp_path):
    """旧版 routes 库（无 maintenance 表）：读路径零 schema 写入（mode=ro）。"""
    path = str(tmp_path / 'routes-legacy.db')
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE route_reservations (x TEXT)')  # 旧版 v0.1.3 形态
    conn.commit()
    conn.close()
    assert maintenance_held(path, 'fx', ROUTE) is None
    conn = sqlite3.connect(path)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert 'maintenance_reservations' not in tables


def test_release_failure_mints_new_request_id(maint_db):
    """request_id 契约：失败结束 → 下周期新 id 真正再压；租约过期（结果未知）→ 原 id exact-retry。"""
    token, row = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t1')
    assert token and row['request_id']
    assert release_maintenance(maint_db, 'fx', ROUTE, token=token,
                               outcome='compress_failed') is True
    conn = sqlite3.connect(maint_db)
    conn.execute("UPDATE maintenance_reservations SET next_attempt_at = 0 "
                 "WHERE profile='fx' AND route_key=?", (ROUTE,))
    conn.commit()
    conn.close()
    token2, row2 = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t1')
    assert token2 and row2['request_id'] != row['request_id']  # 确定结束 → 新周期
    # 过期回收（结果未知）：running 行置过期后重取 → request_id 保持（exact-retry）
    conn = sqlite3.connect(maint_db)
    conn.execute("UPDATE maintenance_reservations SET expires_at = 0 "
                 "WHERE profile='fx' AND route_key=?", (ROUTE,))
    conn.commit()
    conn.close()
    token4, row4 = try_acquire_maintenance(maint_db, 'fx', ROUTE, session_id='s1', task_id='t1')
    assert token4 and row4['request_id'] == row2['request_id']  # 过期回收 → 原 id
