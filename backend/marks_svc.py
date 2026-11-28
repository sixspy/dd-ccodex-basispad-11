"""标记价与基差。

basispad-11（甲路径，专项封死，禁止与乙路径混用）：
标记价 upsert 成功后必须在同事务触发关联策略簿保证金重算并回写；
重算/回写/入队任一失败则整笔回滚，正式标记与正式保证金零增零改。
同资源互斥「盯市重算互斥」资源名：mtm_recompute:instrument:{id}，后到者只许争用痕。
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict
from locks import acquire_lock, release_lock
import margin_svc
from policies import assert_writable_role, unrealized_pnl

router = APIRouter(prefix="/api/marks", tags=["marks"])

MTM_RESOURCE_TMPL = "mtm_recompute:instrument:{}"


class MarkBody(BaseModel):
    instrument_id: int
    mark: float
    index_price: float
    status: str = "live"


def _mtm_resource(instrument_id: int) -> str:
    return MTM_RESOURCE_TMPL.format(instrument_id)


def _resolve_actor(actor) -> str:
    """race 入口既可吃 token（内部解析会话），也可直接吃用户名。"""
    if isinstance(actor, dict):
        return actor["username"]
    if isinstance(actor, str) and actor.startswith(("admin", "trader", "viewer")) and len(actor) <= 32:
        # 直接传入用户名的场景（测试/内部调度）
        return actor
    # 视作会话 token
    with connect() as c:
        row = c.execute("SELECT username FROM sessions WHERE token=?", (actor,)).fetchone()
    if not row:
        raise HTTPException(401, "会话无效")
    return row["username"]


def _upsert_mark_locked(conn, instrument_id: int, mark: float, index_price: float,
                        status: str, actor: str) -> dict:
    """调用方已持有「盯市重算互斥」且已 BEGIN；本函数不自行 commit/rollback。"""
    basis = 0.0
    if index_price:
        basis = (mark - index_price) / index_price * 10000.0
    now = time.time()
    conn.execute(
        "INSERT INTO mark_prices(instrument_id,mark,index_price,basis_bps,status,as_of)"
        " VALUES(?,?,?,?,?,?) ON CONFLICT(instrument_id) DO UPDATE SET"
        " mark=excluded.mark, index_price=excluded.index_price, basis_bps=excluded.basis_bps,"
        " status=excluded.status, as_of=excluded.as_of",
        (instrument_id, mark, index_price, basis, status, now),
    )
    audit(conn, actor, "upsert", "mark", instrument_id, f"mark={mark}")

    # 同事务：关联策略簿（持有该标的仓位者）保证金重算并回写，一个 MTM 批次贯穿
    related = conn.execute(
        "SELECT DISTINCT sleeve_id FROM positions WHERE instrument_id=? AND qty != 0",
        (instrument_id,),
    ).fetchall()
    batch = margin_svc.next_mtm_batch(conn)
    for row in related:
        sid = row["sleeve_id"]
        margin_svc.recompute_sleeve_margin(conn, sid, actor=actor, batch=batch)
        # 重算穿线则按新 mark 同事务入队；失败随主事务整体回滚
        margin_svc.enqueue_liquidation_if_needed(
            conn, sid, instrument_id, actor=actor, note=f"batch={batch}"
        )
    return row_to_dict(
        conn.execute("SELECT * FROM mark_prices WHERE instrument_id=?", (instrument_id,)).fetchone()
    )


def race_mark_recompute(instrument_id: int, mark: float, index_price: float, actor,
                        status: str = "live") -> dict:
    """并发对打入口：盯市重算互斥下的标记 upsert + 保证金同事务重算。

    后到者拿锁失败只留争用痕（contend 审计行）并抛 409，不产生任何正式区改动。
    """
    username = _resolve_actor(actor)
    resource = _mtm_resource(instrument_id)
    # 锁连接与业务连接分离：锁行先提交，其它连接立即可见，真正实现跨线程互斥
    lock_conn = connect()
    try:
        try:
            acquire_lock(lock_conn, resource, username, "race_mark_recompute")
            lock_conn.commit()
        except HTTPException:
            # 败方只痕：正式标记/保证金零改
            audit(lock_conn, username, "contend", "mtm_recompute", instrument_id,
                  f"resource={resource} mark={mark} rejected=locked")
            lock_conn.commit()
            raise HTTPException(409, f"盯市重算互斥争用失败，仅留争用痕: {resource}")

        with connect() as conn:
            try:
                inst = conn.execute("SELECT * FROM instruments WHERE id=?", (instrument_id,)).fetchone()
                if not inst:
                    raise HTTPException(404, "标的不存在")
                if conn.execute("SELECT 1 FROM settle_batches WHERE status='locked'").fetchone():
                    raise HTTPException(409, "结算批次锁定中，禁止改标记价")
                # 甲路径：标记+保证金重算+强平入队同事务，任一失败整笔回滚零增
                out = _upsert_mark_locked(conn, instrument_id, mark, index_price, status, username)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return out
    finally:
        # 只删自己持有的锁；争用失败时此处删除零行
        release_lock(lock_conn, resource, username)
        lock_conn.commit()
        lock_conn.close()


@router.get("")
def list_marks(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute(
            "SELECT m.*, i.symbol FROM mark_prices m JOIN instruments i ON i.id=m.instrument_id ORDER BY m.instrument_id"
        ).fetchall()
        return [dict(r) for r in rows]


@router.post("/upsert")
def upsert_mark(body: MarkBody, user=Depends(require_roles("admin", "trader"))):
    assert_writable_role(user["role"])
    # 甲路径：同事务标记 + 保证金重算 + 强平入队，缺重算则整笔回滚零增
    try:
        return race_mark_recompute(
            body.instrument_id, body.mark, body.index_price, user, body.status
        )
    except HTTPException:
        raise
    except Exception as exc:  # 重算/回写/入队失败：主事务已 rollback，正式区零增
        raise HTTPException(500, f"盯市重算失败，标记整笔回滚: {exc}")


@router.get("/mtm")
def mtm_report(user=Depends(current_user)):
    with connect() as conn:
        out = []
        for p in conn.execute("SELECT * FROM positions WHERE qty != 0").fetchall():
            mark = conn.execute(
                "SELECT mark FROM mark_prices WHERE instrument_id=?", (p["instrument_id"],)
            ).fetchone()
            m = mark["mark"] if mark else p["avg_entry"]
            out.append(
                {
                    "sleeve_id": p["sleeve_id"],
                    "instrument_id": p["instrument_id"],
                    "qty": p["qty"],
                    "avg_entry": p["avg_entry"],
                    "mark": m,
                    "upnl": unrealized_pnl(p["qty"], p["avg_entry"], m),
                }
            )
        return out


@router.post("/{instrument_id}/freeze")
def freeze_mark(instrument_id: int, user=Depends(require_roles("admin"))):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM mark_prices WHERE instrument_id=?", (instrument_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "无标记价")
        conn.execute(
            "UPDATE mark_prices SET status='frozen' WHERE instrument_id=?", (instrument_id,)
        )
        audit(conn, user["username"], "freeze", "mark", instrument_id, "frozen")
        conn.commit()
        return {"ok": True, "status": "frozen"}
