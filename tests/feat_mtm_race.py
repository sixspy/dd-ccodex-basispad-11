# -*- coding: utf-8 -*-
"""basispad-11 锁红：两路「盯市重算互斥」无锁双成。

同资源互斥资源名固定为 mtm_recompute:instrument:{id}。
后到者只许争用痕（409 + contention 审计行），不许双成。
并发对打入口：marks_svc.race_mark_recompute。
"""
from __future__ import annotations

import os
import sys
import threading
import time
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
from locks import acquire_lock, release_lock  # noqa: E402

RESOURCE_TMPL = "mtm_recompute:instrument:{}"


@pytest.fixture()
def client():
    if dbmod.DB_PATH.exists():
        dbmod.DB_PATH.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _token(client, username, password):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200
    return r.json()["token"]


def test_race_mark_recompute_entry_exists(client):
    """并发对打入口必须存在于标记服务。"""
    import marks_svc

    assert hasattr(marks_svc, "race_mark_recompute")


def test_concurrent_upserts_only_one_wins(client):
    """两路同标的盯市重算对打：一成一争，禁止无锁双成。"""
    import marks_svc

    t1 = _token(client, "trader", "trader123")
    t2 = _token(client, "admin", "admin123")
    results: list[dict] = []
    barrier = threading.Barrier(2)

    def runner(token, mark):
        barrier.wait()
        try:
            out = marks_svc.race_mark_recompute(
                instrument_id=1,
                mark=mark,
                index_price=mark - 20.0,
                actor=token,
            )
            results.append({"ok": True, "mark": out["mark"]})
        except Exception as exc:  # noqa: BLE001
            results.append({"ok": False, "err": str(exc), "type": type(exc).__name__})

    th1 = threading.Thread(target=runner, args=(t1, 70000.0))
    th2 = threading.Thread(target=runner, args=(t2, 72000.0))
    th1.start()
    th2.start()
    th1.join(timeout=10)
    th2.join(timeout=10)

    assert len(results) == 2
    winners = [r for r in results if r["ok"]]
    losers = [r for r in results if not r["ok"]]
    assert len(winners) == 1, f"互斥失效，出现双成: {results}"
    assert len(losers) == 1, f"后到者必须被拒，只留争用痕: {results}"
    assert "409" in losers[0]["err"] or "锁定" in losers[0]["err"] or "conflict" in losers[0]["err"].lower()

    # 正式标记只反映胜方一笔，无并发交错
    with dbmod.connect() as conn:
        row = conn.execute("SELECT * FROM mark_prices WHERE instrument_id=1").fetchone()
        assert row["mark"] == winners[0]["mark"]
        lock_rows = conn.execute(
            "SELECT * FROM write_locks WHERE resource=?", (RESOURCE_TMPL.format(1),)
        ).fetchall()
        assert len(lock_rows) <= 1

    # 后到者只许争用痕
    with dbmod.connect() as conn:
        contends = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='contend' AND entity='mtm_recompute'"
        ).fetchone()["c"]
        assert contends >= 1


def test_loser_leaves_no_mark_or_margin_mutation(client):
    """败方只痕：正式标记/保证金零改，只增 contention 审计。"""
    import marks_svc

    token = _token(client, "trader", "trader123")
    with dbmod.connect() as conn:
        mark_before = dict(conn.execute("SELECT * FROM mark_prices WHERE instrument_id=1").fetchone())
        state_before = dict(conn.execute("SELECT * FROM margin_states WHERE sleeve_id=1").fetchone())
        acquire_lock(conn, RESOURCE_TMPL.format(1), "other-holder", "race")
        conn.commit()

    with pytest.raises(Exception):
        marks_svc.race_mark_recompute(
            instrument_id=1, mark=88000.0, index_price=87980.0, actor=token
        )

    with dbmod.connect() as conn:
        mark_after = dict(conn.execute("SELECT * FROM mark_prices WHERE instrument_id=1").fetchone())
        state_after = dict(conn.execute("SELECT * FROM margin_states WHERE sleeve_id=1").fetchone())
        assert mark_after["mark"] == mark_before["mark"]
        assert mark_after["as_of"] == mark_before["as_of"]
        assert state_after["used_margin"] == state_before["used_margin"]
        assert state_after["updated_at"] == state_before["updated_at"]
        contends = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='contend' AND entity='mtm_recompute'"
        ).fetchone()["c"]
        assert contends == 1
        release_lock(conn, RESOURCE_TMPL.format(1), "other-holder")
        conn.commit()


def test_http_upsert_holds_named_mutex(client):
    """HTTP upsert 同样受「盯市重算互斥」保护：持锁中后到者 409 只痕。"""
    h = {
        "Authorization": "Bearer " + _token(client, "trader", "trader123"),
        "Content-Type": "application/json",
    }
    with dbmod.connect() as conn:
        acquire_lock(conn, RESOURCE_TMPL.format(2), "other-holder", "race")
        conn.commit()
    try:
        r = client.post(
            "/api/marks/upsert",
            headers=h,
            json={"instrument_id": 2, "mark": 4000.0, "index_price": 3999.0},
        )
        assert r.status_code == 409, r.text
    finally:
        with dbmod.connect() as conn:
            release_lock(conn, RESOURCE_TMPL.format(2), "other-holder")
            conn.commit()

    with dbmod.connect() as conn:
        row = conn.execute("SELECT * FROM mark_prices WHERE instrument_id=2").fetchone()
        assert row["mark"] == 3520.5  # 种子原值，零改
        contends = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='contend' AND entity='mtm_recompute'"
        ).fetchone()["c"]
        assert contends >= 1


def test_lock_released_after_success(client):
    """胜方事务结束必须释放互斥锁，后续请求可正常进入。"""
    import marks_svc

    token = _token(client, "trader", "trader123")
    out = marks_svc.race_mark_recompute(
        instrument_id=1, mark=70500.0, index_price=70480.0, actor=token
    )
    assert out["mark"] == 70500.0
    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT * FROM write_locks WHERE resource=?", (RESOURCE_TMPL.format(1),)
        ).fetchone()
        assert row is None
    # 再来一笔不被自己上一笔的残留锁挡住
    out2 = marks_svc.race_mark_recompute(
        instrument_id=1, mark=70600.0, index_price=70580.0, actor=token
    )
    assert out2["mark"] == 70600.0
