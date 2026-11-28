"""basispad-13 三轨共用的测试夹具与直连工具（不参与 pytest 收集）。"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402

SMOKE_DB = ROOT / "data" / "test_app.db"


def fresh_db(name: str) -> Path:
    """切到本测试专用的临时库并重建种子。"""
    path = ROOT / "data" / f"{name}.db"
    if path.exists():
        path.unlink()
    dbmod.DB_PATH = path
    dbmod.init_db()
    return path


def restore_default_db() -> None:
    """模块收尾恢复冒烟测试的库路径，避免跨模块串库。"""
    dbmod.DB_PATH = SMOKE_DB


def client():
    from fastapi.testclient import TestClient
    from app import app

    return TestClient(app)


def login(c, username: str = "trader"):
    password = {"admin": "admin123", "trader": "trader123", "viewer": "viewer123"}[username]
    r = c.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    body = r.json()
    return {"Authorization": f"Bearer {body['token']}"}, body["token"]


def list_fills(c, h):
    r = c.get("/api/matcher/fills", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def get_ticket(c, h, tid: int):
    r = c.get(f"/api/tickets/{tid}", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def db_rows(sql: str, args: tuple = ()):
    with dbmod.connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def audit_rows(action: str | None = None):
    sql = "SELECT * FROM audit_logs WHERE 1=1"
    args: list = []
    if action:
        sql += " AND action=?"
        args.append(action)
    sql += " ORDER BY id"
    return db_rows(sql, tuple(args))


def rejection_details(action: str = "reject_fill"):
    out = []
    for row in audit_rows(action):
        try:
            out.append(json.loads(row["detail"]))
        except (TypeError, ValueError):
            out.append({"raw": row["detail"]})
    return out


def make_legacy_limit_ticket(
    c,
    h,
    *,
    price: float = 147.5,
    tick: float = 1.0,
    sleeve_id: int = 2,
    side: str = "buy",
    qty: float = 200.0,
    code: str = "TKT-LEGACY-UNALIGNED",
) -> tuple[int, int]:
    """造一个历史遗留的未对齐限价单：限价 147.5、tick 1.0（走接口建单会被拒）。"""
    symbol = f"LEGACY-TICK-{int(time.time() * 1000000) % 100000000}"
    inst = c.post(
        "/api/instruments",
        headers=h,
        json={
            "symbol": symbol,
            "title": "遗留粗跳标的",
            "kind": "perp",
            "quote_ccy": "USDT",
            "base_ccy": "SOL",
            "tick_size": tick,
            "lot_size": 0.1,
            "funding_interval_h": 8,
            "max_leverage": 20,
            "status": "active",
        },
    )
    assert inst.status_code == 200, inst.text
    iid = inst.json()["id"]
    with dbmod.connect() as conn:
        cur = conn.execute(
            "INSERT INTO tickets(code,sleeve_id,instrument_id,side,order_type,price,qty,"
            "filled_qty,status,leverage,created_by,created_at,note)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (code, sleeve_id, iid, side, "limit", price, qty, 0, "open", 4, "trader", time.time(), "legacy"),
        )
        conn.commit()
        return iid, cur.lastrowid


def race(fns, username: str = "trader"):
    """并发执行若干 (client, headers) -> value 调用，返回 (状态, 结果)。"""
    results: list = [None] * len(fns)
    barrier = threading.Barrier(len(fns))

    def run(i, fn):
        c = client()
        h, _ = login(c, username)
        barrier.wait()
        try:
            results[i] = ("ok", fn(c, h))
        except Exception as exc:  # pragma: no cover - 仅用于把异常显式带回
            results[i] = ("exc", repr(exc))

    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results
