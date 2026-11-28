"""〈钱包寅流〉轨道乙 —— 成交回报把影子越价单当成合法成交（假绿）。

红灯语义（实现前应全红）：
- 直接落入成交册的越价“影子”行，不得被成交回报、委托详情、总览计数洗成合法成交。
- 它必须被隔离并在隔离册可见（可审计），而不是被静默吞掉，也不是被升正。
- 撮合写边不得再产出任何越价影子/正式行。
"""
from __future__ import annotations

import time

import pytest

import db as dbmod
import limitpx_util as U

TICKET = 3  # limit buy 147.5
SHADOW_PRICE = 148.3


@pytest.fixture(autouse=True)
def _fresh_db():
    U.fresh_db("feat_limit_fill_fake")
    yield
    U.restore_default_db()


def _session():
    c = U.client()
    h, _ = U.login(c, "trader")
    return c, h


def _seed_shadow():
    with dbmod.connect() as conn:
        conn.execute(
            "INSERT INTO fills(code,ticket_id,sleeve_id,instrument_id,side,price,qty,fee,"
            "source,created_at,note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "FIL-SHADOW-1",
                TICKET,
                2,
                3,
                "buy",
                SHADOW_PRICE,
                50.0,
                0.0,
                "shadow",
                time.time(),
                '{"shadow": true}',
            ),
        )
        conn.commit()


def test_fills_report_does_not_launder_shadow_as_legal():
    c, h = _session()
    _seed_shadow()
    rows = U.list_fills(c, h)
    assert all(r["code"] != "FIL-SHADOW-1" for r in rows), "越价影子不得出现在正式成交回报"


def test_quarantine_book_is_visible():
    c, h = _session()
    _seed_shadow()
    r = c.get("/api/matcher/quarantine", headers=h)
    assert r.status_code == 200, r.text
    rows = r.json()
    hit = next((x for x in rows if x["code"] == "FIL-SHADOW-1"), None)
    assert hit is not None, "隔离册必须可见，不能静默吞掉"
    assert hit["limit_price"] == pytest.approx(147.5)
    assert hit["fill_price"] == pytest.approx(SHADOW_PRICE)
    assert hit["reason"]


def test_ticket_detail_fills_exclude_quarantine_but_list_it():
    c, h = _session()
    _seed_shadow()
    t = U.get_ticket(c, h, TICKET)
    assert all(f["code"] != "FIL-SHADOW-1" for f in t["fills"])
    assert any(f["code"] == "FIL-SHADOW-1" for f in t.get("quarantined_fills", []))


def test_dashboard_counts_only_legal_fills():
    c, h = _session()
    _seed_shadow()
    summary = c.get("/api/dashboard/summary", headers=h).json()
    # 种子只有 FIL-00001 / FIL-00002 两笔合法成交
    assert summary["fills"] == 2
    assert summary["quarantined_fills"] >= 1


def test_include_illegal_marks_row_not_legal():
    c, h = _session()
    _seed_shadow()
    r = c.get("/api/matcher/fills?include_illegal=1", headers=h)
    assert r.status_code == 200, r.text
    row = next(x for x in r.json() if x["code"] == "FIL-SHADOW-1")
    assert row["limit_respected"] is False


def test_write_edge_never_emits_shadow_or_official_over_price():
    c, h = _session()
    _iid, tid = U.make_legacy_limit_ticket(c, h, price=147.5, tick=1.0, qty=10, code="TKT-LEGACY-B")
    c.post("/api/matcher/match", headers=h, json={"ticket_id": tid})
    bad = U.db_rows(
        "SELECT f.code, f.price, f.source FROM fills f JOIN tickets t ON t.id=f.ticket_id "
        "WHERE t.order_type='limit' AND t.side='buy' AND f.price > t.price + 1e-9"
    )
    assert bad == []
    assert U.db_rows("SELECT code FROM fills WHERE source='shadow'") == []


def test_over_price_request_does_not_increment_wallet_or_fill_book():
    c, h = _session()
    wallet_before = U.db_rows("SELECT id, balance FROM wallets ORDER BY id")
    r = c.post(
        "/api/matcher/match",
        headers=h,
        json={"ticket_id": TICKET, "fill_price": SHADOW_PRICE, "fill_qty": 200},
    )
    assert r.status_code == 409, r.text
    assert U.db_rows("SELECT code FROM fills WHERE ticket_id=?", (TICKET,)) == []
    assert U.db_rows("SELECT id, balance FROM wallets ORDER BY id") == wallet_before


def test_legacy_breach_row_is_quarantined_on_migrate():
    """修复前写入的越价正式成交：迁移时隔离保留，不再算合法成交。"""
    with dbmod.connect() as conn:
        conn.execute(
            "INSERT INTO fills(code,ticket_id,sleeve_id,instrument_id,side,price,qty,fee,"
            "source,created_at,note) VALUES('FIL-LEGACY-BREACH',?,2,3,'buy',148.3,200,5.9,"
            "'matcher',?,'')",
            (TICKET, time.time()),
        )
        conn.commit()
        conn.execute("UPDATE fills SET limit_price=NULL, quarantined=0 WHERE code='FIL-LEGACY-BREACH'")

    dbmod.init_db()  # 迁移 + 隔离

    row = U.db_rows("SELECT * FROM fills WHERE code='FIL-LEGACY-BREACH'")[0]
    assert row["quarantined"] == 1
    assert row["limit_price"] == pytest.approx(147.5)
    assert row["quarantine_reason"]
    legal = U.db_rows(f"SELECT code FROM fills WHERE {dbmod.legal_fill_sql()}")
    assert "FIL-LEGACY-BREACH" not in {r["code"] for r in legal}
