# -*- coding: utf-8 -*-
"""basispad-11 端到端巡查：走真实 HTTP，验证完成态三要件。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod

dbmod.DB_PATH = ROOT / "data" / "test_app.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()
dbmod.init_db()

from fastapi.testclient import TestClient  # noqa: E402

from app import app  # noqa: E402

c = TestClient(app)


def login(u, p):
    r = c.post("/api/auth/login", json={"username": u, "password": p})
    r.raise_for_status()
    return {"Authorization": "Bearer " + r.json()["token"]}


h = login("trader", "trader123")

print("== 1. 改标记后占用与可用同步 ==")
before = next(s for s in c.get("/api/margin/states", headers=h).json() if s["sleeve_id"] == 1)
r = c.post("/api/marks/upsert", headers=h,
           json={"instrument_id": 1, "mark": 100000.0, "index_price": 99980.0})
assert r.status_code == 200, r.text
after = next(s for s in c.get("/api/margin/states", headers=h).json() if s["sleeve_id"] == 1)
print(f"  占用 {before['used_margin']} -> {after['used_margin']:.2f}")
print(f"  可用 {before['available']} -> {after['available']:.2f}")
assert after["used_margin"] != before["used_margin"]
assert after["updated_at"] > before["updated_at"]

print("== 2. 穿线可触发强平入队（新 mark）==")
with dbmod.connect() as conn:
    conn.execute("UPDATE sleeves SET base_equity=0 WHERE id=2")
    conn.commit()
r = c.post("/api/marks/upsert", headers=h,
           json={"instrument_id": 3, "mark": 100.0, "index_price": 99.9})
assert r.status_code == 200, r.text
liqs = [q for q in c.get("/api/margin/liquidations", headers=h).json()
        if q["sleeve_id"] == 2 and q["instrument_id"] == 3 and q["status"] == "queued"]
st2 = next(s for s in c.get("/api/margin/states", headers=h).json() if s["sleeve_id"] == 2)
print(f"  queued={[(q['code'], q['trigger_mark']) for q in liqs]} state={st2['status']}")
assert any(q["trigger_mark"] == 100.0 for q in liqs)
assert st2["status"] == "liquidating"

print("== 3. 互斥争用：持锁中后到者 409 只痕 ==")
from locks import acquire_lock, release_lock  # noqa: E402

res = "mtm_recompute:instrument:2"
with dbmod.connect() as conn:
    acquire_lock(conn, res, "holder-x", "e2e")
    conn.commit()
r = c.post("/api/marks/upsert", headers=h,
           json={"instrument_id": 2, "mark": 4000.0, "index_price": 3999.0})
print(f"  争用响应 status={r.status_code} detail={r.json().get('detail')}")
assert r.status_code == 409
with dbmod.connect() as conn:
    release_lock(conn, res, "holder-x")
    conn.commit()
    mark2 = conn.execute("SELECT mark FROM mark_prices WHERE instrument_id=2").fetchone()["mark"]
    contends = conn.execute(
        "SELECT COUNT(*) c FROM audit_logs WHERE action='contend' AND entity='mtm_recompute'"
    ).fetchone()["c"]
assert mark2 == 3520.5, mark2
assert contends >= 1
print(f"  标记零改 mark={mark2}，争用痕={contends}")

print("== 4. 五页数据接口与审计批次 ==")
for path in ("/api/marks", "/api/margin/states", "/api/margin/liquidations",
             "/api/sleeves", "/api/matcher/fills", "/api/dashboard/summary",
             "/api/audit", "/api/locks", "/api/marks/mtm"):
    rr = c.get(path, headers=h)
    assert rr.status_code == 200, (path, rr.text)
logs = c.get("/api/audit", headers=h).json()
mtm = [x for x in logs if x["entity"] == "margin_state" and x["detail"].startswith("MTM-")]
auto = [x for x in logs if x["action"] in ("auto_enqueue", "refresh_trigger")]
print(f"  MTM 回写审计行={len(mtm)} 强平自动入队审计行={len(auto)}")
assert mtm and auto

print("\n全部端到端断言通过 ✅")
