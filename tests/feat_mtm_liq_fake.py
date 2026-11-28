# -*- coding: utf-8 -*-
"""basispad-11 旁路红：强平页把旧占用当成已按新标侧重算的假绿。

盯市重算后保证金占用必须回写；新标记把簿打入强平线时，强平队列须按
新 mark 入队，占用栏不得显示旧值假绿。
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


def _queued(client, h, sleeve_id, instrument_id):
    rows = client.get("/api/margin/liquidations", headers=h).json()
    return [
        r
        for r in rows
        if r["sleeve_id"] == sleeve_id
        and r["instrument_id"] == instrument_id
        and r["status"] == "queued"
    ]


def _push_sleeve_to_brink(sleeve_id=2):
    """把 sleeve 2 的基盘权益压到强平边缘（仓位 50 多 @145，标的 3）。"""
    with dbmod.connect() as conn:
        conn.execute("UPDATE sleeves SET base_equity=0 WHERE id=?", (sleeve_id,))
        conn.commit()


def test_mark_crash_enqueues_liquidation_with_new_mark(client):
    """标记跳穿强平线：队列必须按新 mark 入队，而非沿用旧标记。"""
    h = _login(client)
    _push_sleeve_to_brink()
    old_mark = next(r for r in client.get("/api/marks", headers=h).json() if r["instrument_id"] == 3)["mark"]
    assert old_mark == 148.25

    new_mark = 100.0
    r = client.post(
        "/api/marks/upsert",
        headers=h,
        json={"instrument_id": 3, "mark": new_mark, "index_price": 99.9},
    )
    assert r.status_code == 200, r.text

    queued = _queued(client, h, 2, 3)
    assert len(queued) == 1, "穿线后须自动入队一笔强平"
    row = queued[0]
    assert row["trigger_mark"] == new_mark, "触发标记必须是新 mark，禁止拿旧标记假触发"
    assert row["trigger_mark"] != old_mark
    assert row["qty"] == pytest.approx(50.0)


def test_margin_page_not_fake_green_after_crash(client):
    """占用栏不得假绿：状态/占用/可用必须来自新标记重算结果。"""
    h = _login(client)
    _push_sleeve_to_brink()
    before = _state(client, h, 2)
    assert before["status"] == "ok"

    r = client.post(
        "/api/marks/upsert",
        headers=h,
        json={"instrument_id": 3, "mark": 100.0, "index_price": 99.9},
    )
    assert r.status_code == 200, r.text

    after = _state(client, h, 2)
    # equity = 0 + 120 + 50*(100-145) = -2130；used = 50*100/5 = 1000
    assert after["equity"] == pytest.approx(-2130.0)
    assert after["used_margin"] == pytest.approx(1000.0)
    assert after["available"] == pytest.approx(-3130.0)
    assert after["status"] == "liquidating", "穿线后仍亮 ok 即假绿"
    assert after["updated_at"] > before["updated_at"]


def test_healthy_mark_move_does_not_enqueue(client):
    """未穿强平线的标记跳动不得产生强平单。"""
    h = _login(client)
    r = client.post(
        "/api/marks/upsert",
        headers=h,
        json={"instrument_id": 1, "mark": 90000.0, "index_price": 89980.0},
    )
    assert r.status_code == 200, r.text
    rows = client.get("/api/margin/liquidations", headers=h).json()
    assert not [q for q in rows if q["status"] == "queued" and q["instrument_id"] == 1]
    assert _state(client, h, 1)["status"] != "liquidating"


def test_repeated_upsert_underwater_no_duplicate_liq(client):
    """持续穿线下重复 upsert 不得重复入队（每簿每标的至多一笔 queued）。"""
    h = _login(client)
    _push_sleeve_to_brink()
    for mark in (100.0, 98.0, 96.0):
        r = client.post(
            "/api/marks/upsert",
            headers=h,
            json={"instrument_id": 3, "mark": mark, "index_price": mark - 0.1},
        )
        assert r.status_code == 200, r.text
    queued = _queued(client, h, 2, 3)
    assert len(queued) == 1
    # 触发标记跟随最新一笔新 mark
    assert queued[0]["trigger_mark"] == 96.0


def test_liq_and_margin_write_share_rollback(client, monkeypatch):
    """入队与回写同事务：入队失败时标记与占用一起回滚，不许半笔。"""
    h = _login(client)
    _push_sleeve_to_brink()

    import margin_svc

    def _boom(conn, *args, **kwargs):
        raise RuntimeError("enqueue failed")

    monkeypatch.setattr(margin_svc, "enqueue_liquidation_if_needed", _boom)

    mark_before = next(r for r in client.get("/api/marks", headers=h).json() if r["instrument_id"] == 3)
    state_before = _state(client, h, 2)
    r = client.post(
        "/api/marks/upsert",
        headers=h,
        json={"instrument_id": 3, "mark": 100.0, "index_price": 99.9},
    )
    assert r.status_code == 500, r.text

    mark_after = next(r for r in client.get("/api/marks", headers=h).json() if r["instrument_id"] == 3)
    assert mark_after["mark"] == mark_before["mark"]
    state_after = _state(client, h, 2)
    assert state_after["used_margin"] == state_before["used_margin"]
    assert state_after["status"] == state_before["status"]
    # 回滚不新增强平单：队列与失败前完全一致（种子自带 LIQ-0001 保持原样）
    queued_after = _queued(client, h, 2, 3)
    assert [q["code"] for q in queued_after] == ["LIQ-0001"]
    assert queued_after[0]["trigger_mark"] == 120
