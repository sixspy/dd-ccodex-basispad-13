"""〈钱包寅流〉轨道丙 —— 争用失败测：两路「限价越价互斥」无锁双成。

红灯语义（实现前应全红）：
- 两路同用户会话持同一补丁锁名时，败方不得成功落库（胜方一票正式成交，败方零正式）。
- 跨进程也须成立：用独立进程真并发，不靠 GIL 侥幸。
- 越价方向：一路越价被拒、一路价内，最终正式成交册只许价内一票。
"""
from __future__ import annotations

import json
import multiprocessing as mp
import time

import pytest

import db as dbmod
import limitpx_util as U

TICKET = 3       # limit buy 147.5 / qty 200
MUTEX = "限价越价互斥"


@pytest.fixture(autouse=True)
def _fresh_db():
    U.fresh_db("feat_limit_race")
    yield
    U.restore_default_db()


def _holds_mutex(c, h, tid: int) -> bool:
    rows = c.get("/api/locks", headers=h).json()
    return any(r["resource"].startswith(MUTEX) and str(tid) in r["resource"] for r in rows)


# ----------------------------- 进程内双会话 -----------------------------


def test_second_same_user_session_cannot_match_while_mutex_held():
    cA = U.client()
    hA, _ = U.login(cA, "trader")
    cB = U.client()
    hB, _ = U.login(cB, "trader")

    r = cA.post("/api/locks/acquire", headers=hA, json={"resource": f"{MUTEX}:ticket:{TICKET}", "ttl_sec": 60})
    assert r.status_code == 200, r.text

    # 同用户另一会话、价内价格：仍须因互斥被拦
    r2 = cB.post("/api/matcher/match", headers=hB, json={"ticket_id": TICKET, "fill_price": 147.4})
    assert r2.status_code == 409, r2.text
    assert U.db_rows("SELECT code FROM fills WHERE ticket_id=?", (TICKET,)) == []

    cA.post("/api/locks/release", headers=hA, json={"resource": f"{MUTEX}:ticket:{TICKET}"})
    r3 = cB.post("/api/matcher/match", headers=hB, json={"ticket_id": TICKET, "fill_price": 147.4})
    assert r3.status_code == 200, r3.text


def test_mutex_alone_does_not_grant_price_breach():
    cA = U.client()
    hA, _ = U.login(cA, "trader")
    cA.post("/api/locks/acquire", headers=hA, json={"resource": f"{MUTEX}:ticket:{TICKET}", "ttl_sec": 60})
    r = cA.post("/api/matcher/match", headers=hA, json={"ticket_id": TICKET, "fill_price": 148.3})
    assert r.status_code == 409, r.text
    assert U.db_rows("SELECT code FROM fills WHERE ticket_id=?", (TICKET,)) == []


# ----------------------------- 跨进程真并发 -----------------------------


def _proc_worker(name: str, idx: int, price: float, qty: float, q):
    import sys

    sys.path.insert(0, str(U.ROOT / "backend"))
    import db as child_db

    child_db.DB_PATH = U.ROOT / "data" / f"{name}.db"
    from fastapi.testclient import TestClient
    from app import app

    c = TestClient(app)
    body = c.post("/api/auth/login", json={"username": "trader", "password": "trader123"}).json()
    h = {"Authorization": f"Bearer {body['token']}"}
    q.put((idx, "ready"))
    try:
        r = c.post(
            "/api/matcher/match",
            headers=h,
            json={"ticket_id": TICKET, "fill_price": price, "fill_qty": qty},
            timeout=60,
        )
        q.put((idx, "done", r.status_code, r.text[:200]))
    except Exception as exc:  # pragma: no cover
        q.put((idx, "exc", repr(exc)[:200]))


def _run_procs(name: str, specs):
    q = mp.Queue()
    procs = [mp.Process(target=_proc_worker, args=(name, i, px, qty, q)) for i, (px, qty) in enumerate(specs)]
    for p in procs:
        p.start()
    # ready 与 done 可能交错到达：统一收齐，别丢任何一条
    msgs = []
    ready = 0
    deadline = time.time() + 120
    while ready < len(procs) or len(msgs) < len(procs):
        if time.time() > deadline:
            raise AssertionError(
                f"跨进程争用超时：ready={ready}/{len(procs)} results={len(msgs)}/{len(procs)}"
            )
        try:
            msg = q.get(timeout=2)
        except Exception:
            continue
        if msg[1] == "ready":
            ready += 1
        else:
            msgs.append(msg)
    for p in procs:
        p.join(timeout=30)
    return sorted(msgs, key=lambda x: x[0])


def test_cross_process_race_single_official_fill():
    specs = [(147.4, 200.0), (147.4, 200.0)]
    out = _run_procs("feat_limit_race", specs)
    codes = [m[2] for m in out]
    assert sorted(codes) == [200, 409], out
    assert U.db_rows("SELECT code FROM fills WHERE ticket_id=?", (TICKET,)) != []
    assert len(U.db_rows("SELECT code FROM fills WHERE ticket_id=?", (TICKET,))) == 1
    t = U.db_rows("SELECT qty, filled_qty, status FROM tickets WHERE id=?", (TICKET,))[0]
    assert t["filled_qty"] == pytest.approx(200)
    assert t["status"] == "filled"


def test_cross_process_mixed_breach_only_in_price_fills():
    specs = [(148.3, 100.0), (147.4, 100.0)]
    out = _run_procs("feat_limit_race", specs)
    codes = sorted(m[2] for m in out)
    assert codes == [200, 409], out
    rows = U.db_rows("SELECT price, qty FROM fills WHERE ticket_id=?", (TICKET,))
    assert len(rows) == 1
    assert rows[0]["price"] <= 147.5


def test_loser_leaves_no_official_row_and_no_lock():
    specs = [(147.4, 200.0), (148.3, 200.0)]
    out = _run_procs("feat_limit_race", specs)
    codes = sorted(m[2] for m in out)
    assert codes == [200, 409], out
    rows = U.db_rows("SELECT price FROM fills WHERE ticket_id=?", (TICKET,))
    assert all(r["price"] <= 147.5 for r in rows)
    assert U.db_rows("SELECT resource FROM write_locks WHERE resource LIKE ?", (f"%{TICKET}%",)) == []


def test_daily_fate_note_is_written_once():
    """当日命运说明落一次即锁死；当日再写必须被拒。"""
    c = U.client()
    h, _ = U.login(c, "admin")
    body = {"note": "basispad-13 限价越价拒成：越价正式零成，价内才可成。"}
    r1 = c.post("/api/matcher/fate-note", headers=h, json=body)
    assert r1.status_code == 200, r1.text
    r2 = c.post("/api/matcher/fate-note", headers=h, json=body)
    assert r2.status_code == 409, r2.text
    r3 = c.get("/api/matcher/fate-note", headers=h)
    assert r3.status_code == 200
    data = r3.json()
    assert data["note"] == body["note"]
    assert data["locked"] is True
