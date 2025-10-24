# bot/services/logs_repo.py
from __future__ import annotations
from typing import List, Optional, Tuple

from sqlalchemy import select, delete
from core.database import async_session
from core.models import SessionLogs

async def add_log(session_id: int, run_id: str, message: str, level: str = "info") -> None:
    async with async_session() as s:
        row = SessionLogs(session_id=session_id, run_id=run_id, message=message, level=level)
        s.add(row)
        await s.commit()

async def latest_run_id(session_id: int) -> Optional[str]:
    async with async_session() as s:
        q = select(SessionLogs.run_id).where(SessionLogs.session_id == session_id).order_by(SessionLogs.id.desc()).limit(1)
        res = await s.execute(q)
        return res.scalar_one_or_none()

async def fetch_logs(
    session_id: int,
    limit: int = 50,
    before_id: Optional[int] = None,
    run_id: Optional[str] = None,
) -> Tuple[List[SessionLogs], Optional[int]]:
    async with async_session() as s:
        q = select(SessionLogs).where(SessionLogs.session_id == session_id)
        if run_id:
            q = q.where(SessionLogs.run_id == run_id)
        if before_id:
            q = q.where(SessionLogs.id < before_id)
        q = q.order_by(SessionLogs.id.desc()).limit(limit)
        res = await s.execute(q)
        rows = list(res.scalars().all())
        next_before = rows[-1].id if rows and len(rows) == limit else None
        return rows, next_before

async def clear_session_logs(session_id: int) -> int:
    async with async_session() as s:
        res = await s.execute(delete(SessionLogs).where(SessionLogs.session_id == session_id))
        await s.commit()
        return res.rowcount or 0