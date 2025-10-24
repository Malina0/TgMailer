from sqlalchemy import select
from core.database import async_session
from core.models import SessionsTable

async def load_session(session_id: int):
    async with async_session() as s:
        res = await s.execute(
            select(SessionsTable).where(SessionsTable.id == session_id)
        )
        return res.scalar_one_or_none()