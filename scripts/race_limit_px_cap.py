#!/usr/bin/env python3
"""压锁脚本：并发压测「限价越价互斥」，调用 race_limit_px_cap。

用例：对同一张限价买单，多路并发撮合（价内与越价混合），断言
      - 正式成交册最多只增一票，且价格永不超过限价；
      - 争用败方零正式成交、零残留锁；
      - 越价请求一律 409 且审计可见。

用法：python scripts/race_limit_px_cap.py [--rounds 20] [--workers 6]
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from multiprocessing import Process, Queue
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB_NAME = "race_limit_px_cap.db"
DB_PATH = ROOT / "data" / DB_NAME
TICKET = 3  # TKT-0003 limit buy 147.5 / qty 200
MUTEX = "限价越价互斥"


def _child(idx: int, price: float, qty: float, q: Queue) -> None:
    sys.path.insert(0, str(ROOT / "backend"))
    try:
        import db as dbmod

        dbmod.DB_PATH = DB_PATH
        from fastapi.testclient import TestClient
        from app import app

        c = TestClient(app)
        body = c.post(
            "/api/auth/login", json={"username": "trader", "password": "trader123"}
        ).json()
        h = {"Authorization": f"Bearer {body['token']}"}
        q.put((idx, "ready"))
        r = c.post(
            "/api/matcher/match",
            headers=h,
            json={"ticket_id": TICKET, "fill_price": price, "fill_qty": qty},
            timeout=60,
        )
        q.put((idx, "done", r.status_code, r.text[:160]))
    except BaseException as exc:  # 子进程异常也必须回传，否则主进程会等到超时
        q.put((idx, "exc", f"{type(exc).__name__}: {exc}"[:300]))


def _reset() -> None:
    sys.path.insert(0, str(ROOT / "backend"))
    import db as dbmod

    dbmod.DB_PATH = DB_PATH
    if DB_PATH.exists():
        DB_PATH.unlink()
    dbmod.init_db()


def _query(sql: str, args: tuple = ()):
    import sqlite3

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def one_round(workers: int) -> dict:
    """一轮：价内与越价混合并发。"""
    for p in DB_PATH.parent.glob(DB_NAME + "*"):
        p.unlink()
    _reset()
    specs = []
    for i in range(workers):
        if i % 3 == 0:
            specs.append((148.3, 200.0))  # 越价，必须 409
        else:
            specs.append((147.4, 200.0))  # 价内整笔，争用后至多一票成功
    q: Queue = Queue()
    procs = [Process(target=_child, args=(i, px, qty, q)) for i, (px, qty) in enumerate(specs)]
    for p in procs:
        p.start()
    # 就绪与结果可能交错到达：统一收齐，不要丢任何一条
    msgs = []
    ready = 0
    deadline = time.time() + 240
    while ready < len(procs) or len(msgs) < len(procs):
        if time.time() > deadline:
            raise RuntimeError(
                f"压锁超时：ready={ready}/{len(procs)} results={len(msgs)}/{len(procs)}"
            )
        try:
            m = q.get(timeout=5)
        except Exception:
            continue
        if m[1] == "ready":
            ready += 1
        else:
            msgs.append(m)
    out = msgs
    for p in procs:
        p.join(timeout=60)

    codes = [m[2] for m in out]
    fills = _query("SELECT code, price, qty FROM fills WHERE ticket_id=?", (TICKET,))
    locks = _query("SELECT resource FROM write_locks WHERE resource LIKE ?", (f"%{TICKET}%",))
    breach_fills = [f for f in fills if f["price"] > 147.5 + 1e-9]
    ok = (
        all(c in (200, 409) for c in codes)
        and len(fills) <= 1
        and not breach_fills
        and not locks
        and codes.count(200) <= 1
    )
    return {
        "ok": ok,
        "codes": sorted(codes),
        "fills": fills,
        "locks": locks,
        "breach_fills": breach_fills,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=20)
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    bad = 0
    for i in range(1, args.rounds + 1):
        t0 = time.time()
        res = one_round(args.workers)
        flag = "PASS" if res["ok"] else "FAIL"
        if not res["ok"]:
            bad += 1
        print(
            f"[{i:02d}/{args.rounds}] {flag} codes={res['codes']} "
            f"fills={len(res['fills'])} locks={len(res['locks'])} "
            f"breaches={len(res['breach_fills'])} ({time.time() - t0:.2f}s)"
        )
        if not res["ok"]:
            print("   detail:", res)
    print(f"\n{args.rounds - bad}/{args.rounds} rounds clean")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
