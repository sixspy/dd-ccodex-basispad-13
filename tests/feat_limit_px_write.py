"""〈钱包寅流〉轨道甲 —— basispad-13 越价仍插入正式成交。

红灯语义（实现前应全红）：
- 限价买 147.5 传入 148.3，撮合必须整笔拒写；正式成交册零增，委托保持 open。
- 跳价对齐不得把 147.5 的买单成交价四舍五入推到限价之上。
- 拒成必须在审计册可见，且同时记下限价点与越价点。
"""
from __future__ import annotations

import json

import pytest

import db as dbmod
import limitpx_util as U

TICKET = 3  # TKT-0003 limit buy 147.5 / SOL tick 0.001


@pytest.fixture(autouse=True)
def _fresh_db():
    U.fresh_db("feat_limit_px_write")
    yield
    U.restore_default_db()


def _session(username: str = "trader"):
    c = U.client()
    h, _ = U.login(c, username)
    return c, h


def _ticket_fills(c, h, tid: int):
    return [f for f in U.list_fills(c, h) if f["ticket_id"] == tid]


def test_over_limit_buy_rejects_whole_ticket():
    c, h = _session()
    before = U.get_ticket(c, h, TICKET)
    pos_before = U.db_rows(
        "SELECT qty, avg_entry, realized_pnl FROM positions WHERE sleeve_id=? AND instrument_id=?",
        (2, 3),
    )
    assert before["filled_qty"] == 0 and before["status"] == "open"

    r = c.post(
        "/api/matcher/match",
        headers=h,
        json={"ticket_id": TICKET, "fill_price": 148.3, "fill_qty": 50},
    )
    assert r.status_code == 409, r.text
    detail = str(r.json().get("detail", ""))
    assert "147.5" in detail and "148.3" in detail

    after = U.get_ticket(c, h, TICKET)
    assert after["filled_qty"] == 0
    assert after["status"] == "open"
    assert _ticket_fills(c, h, TICKET) == []

    pos_after = U.db_rows(
        "SELECT qty, avg_entry, realized_pnl FROM positions WHERE sleeve_id=? AND instrument_id=?",
        (2, 3),
    )
    assert pos_after == pos_before

    rejections = U.rejection_details()
    assert rejections, "越价拒成必须在审计册留痕"
    last = rejections[-1]
    assert last["ticket_id"] == TICKET
    assert last["limit_price"] == pytest.approx(147.5)
    assert last["breach_price"] == pytest.approx(148.3)
    assert last["official_fill_delta"] == 0


def test_tick_rounding_cannot_push_fill_above_limit():
    c, h = _session()
    _iid, tid = U.make_legacy_limit_ticket(c, h, price=147.5, tick=1.0, qty=10)

    r = c.post("/api/matcher/match", headers=h, json={"ticket_id": tid})
    assert r.status_code == 200, r.text
    fill = r.json()["fill"]
    # 保护性取整只能向价内取；绝不允许 147.5 -> 148.0 的越价
    assert fill["price"] <= 147.5
    assert fill["price"] > 0

    stored = U.db_rows("SELECT price FROM fills WHERE ticket_id=?", (tid,))
    assert stored and all(row["price"] <= 147.5 for row in stored)
    assert U.get_ticket(c, h, tid)["status"] == "filled"


def test_within_limit_fill_succeeds_and_writes_limit_and_fill_together():
    c, h = _session()
    r = c.post(
        "/api/matcher/match",
        headers=h,
        json={"ticket_id": TICKET, "fill_price": 147.4, "fill_qty": 10},
    )
    assert r.status_code == 200, r.text
    fill = r.json()["fill"]
    assert fill["price"] == pytest.approx(147.4)

    # 限价与成交价同票联查：成交行必须带出限价快照与合规标记
    row = next(f for f in U.list_fills(c, h) if f["code"] == fill["code"])
    assert row["limit_price"] == pytest.approx(147.5)
    assert row["limit_respected"] is True
    note = json.loads(row["note"]) if row["note"] else {}
    assert note.get("limit_price") == pytest.approx(147.5)
    assert note.get("fill_price") == pytest.approx(147.4)

    t = U.get_ticket(c, h, TICKET)
    assert t["filled_qty"] == pytest.approx(10)
    assert t["status"] == "partial"


def test_sell_below_limit_also_rejected():
    c, h = _session()
    # TKT-0002 sell limit 3550 / partial 4
    r = c.post(
        "/api/matcher/match",
        headers=h,
        json={"ticket_id": 2, "fill_price": 3549.0, "fill_qty": 1},
    )
    assert r.status_code == 409, r.text
    t = U.get_ticket(c, h, 2)
    assert t["filled_qty"] == pytest.approx(4)
    assert t["status"] == "partial"
    assert [f for f in U.list_fills(c, h) if f["ticket_id"] == 2] == [
        f for f in U.list_fills(c, h) if f["ticket_id"] == 2
    ]
    rejections = U.rejection_details()
    assert rejections and rejections[-1]["side"] == "sell"


@pytest.mark.parametrize("raw_price", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_fill_price_is_rejected_not_500(raw_price):
    c, h = _session()
    headers = dict(h)
    headers["Content-Type"] = "application/json"
    body = '{"ticket_id": %d, "fill_price": %s, "fill_qty": 1}' % (TICKET, raw_price)
    r = c.post("/api/matcher/match", headers=headers, content=body)
    assert r.status_code == 400, r.text
    t = U.get_ticket(c, h, TICKET)
    assert t["filled_qty"] == 0 and t["status"] == "open"
    assert _ticket_fills(c, h, TICKET) == []


def test_market_order_still_matches():
    c, h = _session("admin")
    r = c.post("/api/matcher/match", headers=h, json={"ticket_id": 4})
    assert r.status_code == 200, r.text
    assert r.json()["fill"]["price"] == pytest.approx(67500.0)


def test_limit_price_must_align_to_tick_on_create():
    c, h = _session()
    r = c.post(
        "/api/tickets",
        headers=h,
        json={
            "code": "TKT-UNALIGNED-NEW",
            "sleeve_id": 2,
            "instrument_id": 3,
            "side": "buy",
            "order_type": "limit",
            "price": 147.5005,
            "qty": 10,
            "leverage": 4,
        },
    )
    assert r.status_code == 400, r.text
    assert U.db_rows("SELECT 1 FROM tickets WHERE code='TKT-UNALIGNED-NEW'") == []
