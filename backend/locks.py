"""写路径资源锁与限价越价互斥。

两套机制，职责不同，互不替代：

1. ``acquire_lock`` / ``release_lock``（write_locks）：给人看的协作锁，
   按「会话」判持有者；同一用户开第二个会话不再能绕过别的会话的锁。
2. ``claim_guard`` / ``free_guard``（write_guards）：撮合写边的原子互斥票。
   单条 UPSERT 抢占，持有者带随机 nonce；争用败方拿到 0 行更新即判负，
   失败不落任何正式成交。这是「限价越价互斥」的唯一权威判定。
"""
from __future__ import annotations

import secrets
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user
from db import connect

router = APIRouter(prefix="/api/locks", tags=["locks"])

MUTEX_NAME = "限价越价互斥"


def session_handle(user: dict) -> str:
    """会话级持有者标识：用户名 + 会话 token 前缀，杜绝同用户多会话重入。"""
    token = user.get("token") or ""
    if not token:
        return user["username"]
    return f"{user['username']}#{token[:8]}"


def mutex_resource(ticket_id: int) -> str:
    return f"{MUTEX_NAME}:ticket:{ticket_id}"


class LockBody(BaseModel):
    resource: str
    reason: str = ""
    ttl_sec: int = 120


def acquire_lock(conn, resource: str, holder: str, reason: str = "", ttl_sec: int = 120) -> None:
    now = time.time()
    conn.execute("DELETE FROM write_locks WHERE expires_at < ?", (now,))
    row = conn.execute("SELECT * FROM write_locks WHERE resource=?", (resource,)).fetchone()
    if row and row["holder"] != holder and row["expires_at"] > now:
        raise HTTPException(409, f"资源锁定中: {resource} by {row['holder']}")
    conn.execute("DELETE FROM write_locks WHERE resource=?", (resource,))
    conn.execute(
        "INSERT INTO write_locks(resource,holder,reason,expires_at) VALUES(?,?,?,?)",
        (resource, holder, reason, now + ttl_sec),
    )


def release_lock(conn, resource: str, holder: str) -> None:
    conn.execute("DELETE FROM write_locks WHERE resource=? AND holder=?", (resource, holder))


def claim_guard(conn, resource: str, holder: str, reason: str = "") -> str | None:
    """原子抢占写边互斥票。成返回 nonce，败返回 None（调用方不得落正式成交）。"""
    nonce = secrets.token_hex(8)
    cur = conn.execute(
        "INSERT INTO write_guards(resource,holder,reason,state,created_at,released_at)"
        " VALUES(?,?,?,'held',?,NULL)"
        " ON CONFLICT(resource) DO UPDATE SET holder=excluded.holder, reason=excluded.reason,"
        " state='held', created_at=excluded.created_at, released_at=NULL"
        " WHERE write_guards.state!='held'",
        (resource, f"{holder}:{nonce}", reason, time.time()),
    )
    return nonce if cur.rowcount == 1 else None


def free_guard(conn, resource: str, holder: str, nonce: str) -> None:
    conn.execute(
        "UPDATE write_guards SET state='released', released_at=?"
        " WHERE resource=? AND holder=? AND state='held'",
        (time.time(), resource, f"{holder}:{nonce}"),
    )


@router.get("")
def list_locks(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute("SELECT * FROM write_locks ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


@router.get("/guards")
def list_guards(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute("SELECT * FROM write_guards ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]


@router.post("/acquire")
def api_acquire(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        acquire_lock(conn, body.resource, session_handle(user), body.reason, body.ttl_sec)
        conn.commit()
    return {"ok": True, "resource": body.resource, "holder": session_handle(user)}


@router.post("/release")
def api_release(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        release_lock(conn, body.resource, session_handle(user))
        conn.commit()
    return {"ok": True}
