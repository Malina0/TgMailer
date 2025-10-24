# # bot/services/boot_autoreply.py
# from __future__ import annotations

# import asyncio
# from sqlalchemy import select

# from core.database import async_session
# from core.models import SessionsTable, Settings
# from bot.services.autoreply import (
#     start_autoreply,
#     is_running,
#     _load_string_session_from_file,  # используем аккуратный фолбэк с ретраями
# )

# async def autoreply_autostart():
#     """
#     На старте поднимает автоответчик для всех сессий,
#     где Settings.autoreply_enabled = True и есть непустой answer.
#     Стартуем на StringSession, чтобы не блокировать файловую .session.
#     """
#     async with async_session() as s:
#         res = await s.execute(
#             select(SessionsTable, Settings)
#             .join(Settings, Settings.session_id == SessionsTable.id)
#             .where(Settings.autoreply_enabled == True)  # noqa: E712
#         )
#         rows = res.all()

#     # простой логгер-заглушка (не спамим в чат)
#     async def _progress(_msg: str):
#         pass

#     for rec, _st in rows:
#         if not (rec.answer and rec.answer.strip()):
#             continue
#         if is_running(rec.id):
#             continue

#         try:
#             # Получаем строковую сессию из файловой (с коротким открытием и ретраями)
#             sess_str, proxy_tuple = await _load_string_session_from_file(rec, rec.owner_user_id)

#             # Запускаем без обращения к файлу
#             await start_autoreply(
#                 rec,
#                 rec.owner_user_id,
#                 _progress,
#                 sess_str=sess_str,
#                 proxy_tuple=proxy_tuple,
#             )
#         except Exception:
#             # по желанию: лог в файл/консоль
#             continue