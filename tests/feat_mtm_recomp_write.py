# -*- coding: utf-8 -*-
"""basispad-11 写口红：改标记后保证金未重算。

正确性口径（甲路径，专项封死，禁止与乙路径混用）：
标记价 upsert 成功后必须在同事务触发关联策略簿保证金重算并回写；
缺重算则整笔回滚，正式标记与正式保证金零增零改，跨表留痕。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod

dbmod.DB_PATH = ROOT / "data" / "test_app.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402


@pytest.fixture()
def client():
    if dbmod.DB_PATH.exists():
        dbmod.DB_PATH.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _login(client, username="trader", password="trader123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _state(client, h, sleeve_id):
    rows = client.get("/api/margin/states", headers=h).json()
    return next(r for r in rows if r["sleeve_id"] == sleeve_id)


def _mark(client, h, instrument_id):
    rows = client.get("/api/marks", headers=h).json()
    return next(r for r in rows if r["instrument_id"] == instrument_id)


def test_mark_upsert_recomputes_related_sleeve_margin_same_tx(client):
    """改标记后保证金未重算：占用/可用必须随新标记同源回写。"""
    h = _login(client)
    # 仓位：sleeve 1 持 instrument 1 多仓 qty=0.5, avg=67000
    before = _state(client, h, 1)
    new_mark = 100000.0
    r = client.post(
        "/api/marks/upsert",
        headers=h,
        json={"instrument_id": 1, "mark": new_mark, "index_price": 99980.0},
    )
    assert r.status_code == 200, r.text
    assert _mark(client, h, 1)["mark"] == new_mark

    after = _state(client, h, 1)
    # sleeve 1 持两仓：inst1 qty=0.5@67000 与 inst2 qty=-4@3550；5x 杠杆
    # used = Σ|qty*mark|/5，inst1 用新 mark，inst2 用当前 mark 3520.5
    expected_used = (abs(0.5 * new_mark) + abs(-4 * 3520.5)) / 5.0
    expected_upnl = 0.5 * (new_mark - 67000.0) + (-4) * (3520.5 - 3550.0)
    expected_equity = 250000.0 + (-6.7 - 2.84) + expected_upnl
    assert after["used_margin"] == pytest.approx(expected_used)
    assert after["equity"] == pytest.approx(expected_equity)
    assert after["available"] == pytest.approx(expected_equity - expected_used)
    # 占用确实发生跳动，而不是停在旧值
    assert after["used_margin"] != pytest.approx(before["used_margin"])
    assert after["updated_at"] > before["updated_at"]


def test_unrelated_sleeve_without_position_not_recomputed(client):
    """只重算持有该标的仓位的关联簿；无仓簿不产生新回写。"""
    h = _login(client)
    before = _state(client, h, 3)  # sleeve 3 无仓位
    r = client.post(
        "/api/marks/upsert",
        headers=h,
        json={"instrument_id": 1, "mark": 70000.0, "index_price": 69990.0},
    )
    assert r.status_code == 200, r.text
    after = _state(client, h, 3)
    assert after["updated_at"] == before["updated_at"]
    assert after["used_margin"] == before["used_margin"]


def test_recompute_failure_rolls_back_mark_zero_growth(client, monkeypatch):
    """甲路径：缺重算（回写失败）则整笔回滚，正式标记零增，占用栏不得假绿。"""
    h = _login(client)
    mark_before = _mark(client, h, 1)
    state_before = _state(client, h, 1)
    audit_before = len(client.get("/api/audit", headers=h).json())

    import margin_svc

    def _boom(conn, sleeve_id, **kwargs):
        raise RuntimeError("margin recompute write failed")

    monkeypatch.setattr(margin_svc, "recompute_sleeve_margin", _boom)

    r = client.post(
        "/api/marks/upsert",
        headers=h,
        json={"instrument_id": 1, "mark": 123456.0, "index_price": 123400.0},
    )
    assert r.status_code == 500, r.text

    # 正式标记零增零改
    mark_after = _mark(client, h, 1)
    assert mark_after["mark"] == mark_before["mark"]
    assert mark_after["as_of"] == mark_before["as_of"]
    # 保证金正式区同样零改，禁止假绿
    state_after = _state(client, h, 1)
    assert state_after["used_margin"] == state_before["used_margin"]
    assert state_after["available"] == state_before["available"]
    assert state_after["status"] == state_before["status"]
    assert state_after["updated_at"] == state_before["updated_at"]
    # 失败不留正式审计行（回滚同事务留痕，而非半笔痕迹）
    audit_after = client.get("/api/audit", headers=h).json()
    assert len(audit_after) == audit_before


def test_mark_and_margin_share_one_audit_batch(client):
    """标记与保证金双写须同事务同滚并跨表留痕：重算批次可追溯。"""
    h = _login(client)
    r = client.post(
        "/api/marks/upsert",
        headers=h,
        json={"instrument_id": 1, "mark": 71000.0, "index_price": 70980.0},
    )
    assert r.status_code == 200, r.text
    logs = client.get("/api/audit", headers=h).json()
    actions = [(row["entity"], row["action"]) for row in logs]
    assert ("mark", "upsert") in actions
    margin_logs = [row for row in logs if row["entity"] == "margin_state"]
    assert margin_logs, "盯市重算必须跨表留下保证金回写审计痕"
    # 同批次：审计 detail 携带可关联的重算批次号
    detail = " ".join(row["detail"] for row in margin_logs)
    assert "MTM-" in detail


def test_same_mark_resubmit_still_recomputes(client):
    """同值重提也须走重算（盯市 as_of 推进、占用回写时间推进）。"""
    h = _login(client)
    before = _state(client, h, 1)
    r = client.post(
        "/api/marks/upsert",
        headers=h,
        json={"instrument_id": 1, "mark": 67500.0, "index_price": 67480.0},
    )
    assert r.status_code == 200, r.text
    after = _state(client, h, 1)
    assert after["updated_at"] > before["updated_at"]
