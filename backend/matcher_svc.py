"""纸面撮合与成交回写。

basispad-13「限价买单成交价不得高于限价」的口径（甲路径）：

- 越价整笔拒写：越价请求不写任何正式成交，委托保持 open/partial；
- 拒成可见：审计册落 ``reject_fill``，同时记下限价点与越价点；
- 限价与成交价同册：成交行带 ``limit_price`` 快照与 ``limit_respected`` 标记；
- 写边互斥：``限价越价互斥`` 单条 UPSERT 抢占，争用败方不得成功落库；
- 成交册零增：任何被拒路径都不动 positions / margin / 钱包 / 正式成交册。
"""
from __future__ import annotations

import json
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import (
    SHADOW_SOURCES,
    audit,
    connect,
    effective_limit_sql,
    legal_fill_sql,
)
from locks import (
    acquire_lock,
    claim_guard,
    free_guard,
    mutex_resource,
    release_lock,
    session_handle,
)
from policies import (
    align_px,
    apply_fill_to_position,
    assert_writable_role,
    available_equity,
    is_finite,
    limit_breach,
    used_margin,
)

router = APIRouter(prefix="/api/matcher", tags=["matcher"])


class MatchBody(BaseModel):
    ticket_id: int
    fill_price: float | None = None
    fill_qty: float | None = None
    fee_bps: float = 2.0


class FateNoteBody(BaseModel):
    note: str


def _next_fill_code(conn) -> str:
    n = conn.execute("SELECT COUNT(*) c FROM fills").fetchone()["c"] + 1
    return f"FIL-{n:05d}"


def _refresh_margin(conn, sleeve_id: int, leverage: float = 1.0) -> None:
    sleeve = conn.execute("SELECT * FROM sleeves WHERE id=?", (sleeve_id,)).fetchone()
    positions = conn.execute("SELECT * FROM positions WHERE sleeve_id=?", (sleeve_id,)).fetchall()
    used = 0.0
    upnl = 0.0
    for p in positions:
        mark_row = conn.execute(
            "SELECT mark FROM mark_prices WHERE instrument_id=?", (p["instrument_id"],)
        ).fetchone()
        mark = mark_row["mark"] if mark_row else p["avg_entry"]
        used += used_margin(p["qty"], mark, leverage)
        upnl += p["qty"] * (mark - p["avg_entry"])
    realized = conn.execute(
        "SELECT COALESCE(SUM(realized_pnl),0) s FROM positions WHERE sleeve_id=?", (sleeve_id,)
    ).fetchone()["s"]
    equity = sleeve["base_equity"] + realized + upnl
    avail = available_equity(equity, used)
    status = "ok"
    if avail < equity * 0.2:
        status = "warn"
    if avail < 0:
        status = "call"
    conn.execute(
        "INSERT INTO margin_states(sleeve_id,equity,used_margin,available,status,liq_price_hint,updated_at)"
        " VALUES(?,?,?,?,?,?,?) ON CONFLICT(sleeve_id) DO UPDATE SET"
        " equity=excluded.equity, used_margin=excluded.used_margin, available=excluded.available,"
        " status=excluded.status, updated_at=excluded.updated_at",
        (sleeve_id, equity, used, avail, status, None, time.time()),
    )


def _audit_reject(
    conn,
    user,
    *,
    ticket,
    reason: str,
    limit_price: float | None,
    breach_price: float | None,
    requested_qty: float | None,
    extra: dict | None = None,
) -> None:
    """越价拒成必须可见：同时记下限价点与越价点，并记正式成交零增。"""
    before = conn.execute("SELECT COUNT(*) c FROM fills").fetchone()["c"]
    detail = {
        "ticket_id": ticket["id"],
        "ticket_code": ticket["code"],
        "side": ticket["side"],
        "order_type": ticket["order_type"],
        "limit_price": limit_price,
        "breach_price": breach_price,
        "requested_qty": requested_qty,
        "reason": reason,
        "official_fill_delta": 0,
        "official_fills_before": before,
        "mutex": mutex_resource(ticket["id"]),
    }
    if extra:
        detail.update(extra)
    audit(
        conn,
        user["username"],
        "reject_fill",
        "ticket",
        ticket["id"],
        json.dumps(detail, ensure_ascii=False),
    )
    conn.commit()


def _already_quarantined(conn, ticket_id: int, side: str, limit_price: float, px: float) -> bool:
    """同一越价请求重复提交时，不重复写审计（成交册本就零增）。"""
    row = conn.execute(
        "SELECT detail FROM audit_logs WHERE action='reject_fill' AND entity='ticket'"
        " AND entity_id=? ORDER BY id DESC LIMIT 1",
        (str(ticket_id),),
    ).fetchone()
    if not row:
        return False
    try:
        d = json.loads(row["detail"])
    except (TypeError, ValueError):
        return False
    return (
        d.get("side") == side
        and d.get("limit_price") == limit_price
        and d.get("breach_price") == px
    )


@router.post("/match")
def match_ticket(body: MatchBody, user=Depends(require_roles("admin", "trader"))):
    assert_writable_role(user["role"])
    if body.fill_price is not None and not is_finite(body.fill_price):
        raise HTTPException(400, "成交价非法")
    if body.fill_qty is not None and not is_finite(body.fill_qty):
        raise HTTPException(400, "成交数量非法")

    holder = session_handle(user)
    resource = mutex_resource(body.ticket_id)
    with connect() as conn:
        # 越价是纯函数判定的非法请求：先拒，绝不占用共享互斥，
        # 否则一个越价请求会把并发的价内合法撮合一起挡死。
        _precheck_breach(conn, body, user)
        # 第一道：协作锁。同用户第二个会话持不同 holder，抢「限价越价互斥」直接 409。
        try:
            acquire_lock(conn, resource, holder, "match")
        except HTTPException:
            conn.rollback()
            raise
        conn.commit()
        # 第二道：跨进程原子票。单条 UPSERT 抢占，败方零落库。
        nonce = claim_guard(conn, resource, holder, "match")
        conn.commit()
        if nonce is None:
            release_lock(conn, resource, holder)
            conn.commit()
            raise HTTPException(
                409,
                f"限价越价互斥占用中：ticket {body.ticket_id} 另一路正在撮合，本次不落库",
            )
        try:
            return _do_match(conn, body, user)
        finally:
            free_guard(conn, resource, holder, nonce)
            release_lock(conn, resource, holder)
            conn.commit()


def _precheck_breach(conn, body: MatchBody, user) -> None:
    """抢锁前先判越价：越价整笔拒写并留痕，且不触碰互斥资源。"""
    ticket = conn.execute("SELECT * FROM tickets WHERE id=?", (body.ticket_id,)).fetchone()
    if not ticket:
        return  # 交由 _do_match 统一报 404
    if ticket["order_type"] not in ("limit", "post_only") or ticket["price"] is None:
        return
    inst = conn.execute(
        "SELECT * FROM instruments WHERE id=?", (ticket["instrument_id"],)
    ).fetchone()
    if not inst:
        return
    if body.fill_price is not None:
        raw_px = body.fill_price
    else:
        raw_px = ticket["price"]
    if not is_finite(raw_px) or raw_px <= 0:
        return  # 非法价格由 _do_match 报 400
    px = align_px(raw_px, inst["tick_size"], ticket["side"])
    limit_price = ticket["price"]
    breach = limit_breach(ticket["side"], raw_px, limit_price) or limit_breach(
        ticket["side"], px, limit_price
    )
    if not breach:
        return
    if not _already_quarantined(conn, ticket["id"], ticket["side"], limit_price, raw_px):
        _audit_reject(
            conn,
            user,
            ticket=ticket,
            reason=breach,
            limit_price=limit_price,
            breach_price=raw_px,
            requested_qty=body.fill_qty,
            extra={"aligned_price": px, "stage": "precheck"},
        )
    raise HTTPException(
        409,
        f"{breach}：限价 {limit_price}，成交价 {raw_px}；整笔拒写，正式成交零增",
    )


def _do_match(conn, body: MatchBody, user):
    ticket = conn.execute("SELECT * FROM tickets WHERE id=?", (body.ticket_id,)).fetchone()
    if not ticket:
        raise HTTPException(404, "委托不存在")
    if ticket["status"] not in ("open", "partial"):
        raise HTTPException(409, "委托不可撮合")
    sleeve = conn.execute("SELECT * FROM sleeves WHERE id=?", (ticket["sleeve_id"],)).fetchone()
    if sleeve["status"] != "active":
        raise HTTPException(409, "策略簿已冻结")
    locked = conn.execute(
        "SELECT 1 FROM settle_batches WHERE status='locked' AND official=0"
    ).fetchone()
    if locked:
        raise HTTPException(409, "存在锁定中的结算批次，禁止撮合")

    inst = conn.execute(
        "SELECT * FROM instruments WHERE id=?", (ticket["instrument_id"],)
    ).fetchone()
    mark = conn.execute(
        "SELECT * FROM mark_prices WHERE instrument_id=?", (ticket["instrument_id"],)
    ).fetchone()
    remain = ticket["qty"] - ticket["filled_qty"]
    fill_qty = body.fill_qty if body.fill_qty is not None else remain
    if fill_qty <= 0 or fill_qty > remain + 1e-12:
        raise HTTPException(400, "成交数量非法")

    is_limit = ticket["order_type"] in ("limit", "post_only") and ticket["price"] is not None
    limit_price = ticket["price"] if is_limit else None

    if ticket["order_type"] == "market":
        raw_px = body.fill_price if body.fill_price is not None else (mark["mark"] if mark else None)
        if raw_px is None:
            raise HTTPException(409, "缺标记价，无法撮合市价单")
    else:
        raw_px = body.fill_price if body.fill_price is not None else ticket["price"]

    if not is_finite(raw_px):
        raise HTTPException(400, "成交价非法")
    if raw_px <= 0:
        raise HTTPException(400, "成交价须为正数")

    # 先做限价判定（用已对齐价格），越价整笔拒写；保护性取整只向价内
    px = align_px(raw_px, inst["tick_size"], ticket["side"])

    if is_limit:
        breach = limit_breach(ticket["side"], raw_px, limit_price) or limit_breach(
            ticket["side"], px, limit_price
        )
        if breach:
            if not _already_quarantined(conn, ticket["id"], ticket["side"], limit_price, raw_px):
                _audit_reject(
                    conn,
                    user,
                    ticket=ticket,
                    reason=breach,
                    limit_price=limit_price,
                    breach_price=raw_px,
                    requested_qty=fill_qty,
                    extra={"aligned_price": px},
                )
            raise HTTPException(
                409,
                f"{breach}：限价 {limit_price}，成交价 {raw_px}；整笔拒写，正式成交零增",
            )

    fee = abs(px * fill_qty) * body.fee_bps / 10000.0
    code = _next_fill_code(conn)
    now = time.time()
    note = json.dumps(
        {
            "limit_price": limit_price,
            "fill_price": px,
            "limit_breach_check": "passed" if is_limit else "n/a",
            "mutex": mutex_resource(ticket["id"]),
        },
        ensure_ascii=False,
    )
    cur = conn.execute(
        "INSERT INTO fills(code,ticket_id,sleeve_id,instrument_id,side,price,qty,fee,source,"
        "limit_price,limit_respected,quarantined,created_at,note)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            code,
            ticket["id"],
            ticket["sleeve_id"],
            ticket["instrument_id"],
            ticket["side"],
            px,
            fill_qty,
            fee,
            "matcher",
            limit_price,
            1 if is_limit else 1,
            0,
            now,
            note,
        ),
    )
    fill_id = cur.lastrowid
    new_filled = ticket["filled_qty"] + fill_qty
    status = "filled" if new_filled + 1e-12 >= ticket["qty"] else "partial"
    conn.execute(
        "UPDATE tickets SET filled_qty=?, status=? WHERE id=?",
        (new_filled, status, ticket["id"]),
    )
    pos = conn.execute(
        "SELECT * FROM positions WHERE sleeve_id=? AND instrument_id=?",
        (ticket["sleeve_id"], ticket["instrument_id"]),
    ).fetchone()
    old_qty = pos["qty"] if pos else 0.0
    old_avg = pos["avg_entry"] if pos else 0.0
    old_rpnl = pos["realized_pnl"] if pos else 0.0
    new_qty, new_avg, realized = apply_fill_to_position(
        old_qty, old_avg, ticket["side"], fill_qty, px
    )
    if pos:
        conn.execute(
            "UPDATE positions SET qty=?, avg_entry=?, realized_pnl=?, updated_at=? WHERE id=?",
            (new_qty, new_avg, old_rpnl + realized, now, pos["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO positions(sleeve_id,instrument_id,qty,avg_entry,realized_pnl,updated_at)"
            " VALUES(?,?,?,?,?,?)",
            (ticket["sleeve_id"], ticket["instrument_id"], new_qty, new_avg, realized, now),
        )
    _refresh_margin(conn, ticket["sleeve_id"], ticket["leverage"])
    audit(conn, user["username"], "match", "fill", fill_id, code)
    conn.commit()
    created = conn.execute(
        "SELECT f.*, " + effective_limit_sql("f.") + " AS effective_limit_price FROM fills f WHERE f.id=?",
        (fill_id,),
    ).fetchone()
    return {"fill": _fill_out(created), "ticket_status": status}


FILL_SELECT = (
    "SELECT f.*, " + effective_limit_sql("f.") + " AS effective_limit_price FROM fills f"
)

LEGAL_FILL_SQL_F = legal_fill_sql("f.")


def _fill_out(row) -> dict:
    """成交行出 API：合法性一律现算，不信任行内可能被写坏的标记位。"""
    d = dict(row)
    limit_price = d.get("effective_limit_price")
    d["limit_price"] = limit_price
    if limit_price is None:
        within_limit = True
    elif d["side"] == "buy":
        within_limit = d["price"] <= limit_price + 1e-9
    else:
        within_limit = d["price"] >= limit_price - 1e-9
    d["quarantined"] = bool(d.get("quarantined", 0))
    d["limit_respected"] = within_limit
    d["legal"] = within_limit and not d["quarantined"] and d.get("source") not in SHADOW_SOURCES
    return d


@router.get("/fills")
def list_fills(
    sleeve_id: int | None = None,
    include_illegal: bool = False,
    user=Depends(current_user),
):
    """正式成交回报：默认只出合法未隔离行；include_illegal=1 附带非法行但标红。"""
    sql = FILL_SELECT + " WHERE 1=1"
    args: list = []
    if not include_illegal:
        sql += f" AND {LEGAL_FILL_SQL_F}"
    if sleeve_id:
        sql += " AND f.sleeve_id=?"
        args.append(sleeve_id)
    sql += " ORDER BY f.id DESC LIMIT 200"
    with connect() as conn:
        return [_fill_out(r) for r in conn.execute(sql, args).fetchall()]


@router.get("/quarantine")
def list_quarantine(user=Depends(current_user)):
    """隔离册：越价影子/历史越价成交在此可见，不进正式成交回报。"""
    with connect() as conn:
        rows = conn.execute(
            FILL_SELECT + f" WHERE NOT {LEGAL_FILL_SQL_F} ORDER BY f.id DESC LIMIT 200"
        ).fetchall()
        out = []
        for r in rows:
            d = _fill_out(r)
            d["reason"] = (
                d.get("quarantine_reason")
                or "影子越价成交：来源为影子册或越过限价，未经限价核验"
            )
            d["fill_price"] = d["price"]
            out.append(d)
        return out


@router.get("/fate-note")
def get_fate_note(user=Depends(current_user)):
    with connect() as conn:
        row = conn.execute("SELECT * FROM daily_notes WHERE day=date('now')").fetchone()
        if not row:
            return {"day": None, "note": "", "locked": False}
        d = dict(row)
        d["locked"] = bool(d.get("locked", 0))
        return d


@router.post("/fate-note")
def set_fate_note(body: FateNoteBody, user=Depends(require_roles("admin"))):
    """当日命运说明：一次写入即锁死，当日再写一律拒绝。"""
    text = (body.note or "").strip()
    if not text:
        raise HTTPException(400, "命运说明不得为空")
    now = time.time()
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO daily_notes(day,note,actor,locked,created_at,locked_at)"
            " VALUES(date('now'),?,?,1,?,?) ON CONFLICT(day) DO NOTHING",
            (text, user["username"], now, now),
        )
        conn.commit()
        if cur.rowcount != 1:
            raise HTTPException(409, "当日命运说明已锁死，禁止改写")
        audit(conn, user["username"], "fate_note", "daily_note", 0, text)
        conn.commit()
        row = conn.execute("SELECT * FROM daily_notes WHERE day=date('now')").fetchone()
        d = dict(row)
        d["locked"] = bool(d.get("locked", 0))
        return d
