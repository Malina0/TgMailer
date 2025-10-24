import asyncio
from bot import bot as main_bot, dispatcher
from aiogram.types import BotCommand, BotCommandScopeDefault
import os
from aiogram import types
from sqlalchemy.ext.asyncio import create_async_engine
from bot.services.autoreply import start_autoreply_service
from core.database import Base  

engine = create_async_engine(os.getenv('DATABASE_URL'), echo=True)

async def create_tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

async def set_bot_commands(bot):
    commands = [
        BotCommand(command="create_session", description="Создать сессию"),
        BotCommand(command="create_session_json", description="Создать сессию с json файла"),
        BotCommand(command="api_pairs", description="Пары айди-хэш"),
        BotCommand(command="show_sessions", description="Показать сессии"),
        BotCommand(command="help", description="Помощь")
    ]

    for scope in (
        types.BotCommandScopeDefault(),
        types.BotCommandScopeAllPrivateChats(),
        types.BotCommandScopeAllGroupChats(),
        types.BotCommandScopeAllChatAdministrators(),
    ):
        await bot.delete_my_commands(scope=scope)
        
    await bot.set_my_commands(commands, scope=BotCommandScopeDefault())

async def main():
    await set_bot_commands(main_bot)
    await create_tables()

    start_autoreply_service()
    # asyncio.create_task(autoreply_autostart())

    await dispatcher.start_polling(main_bot)

if __name__ == '__main__':
    asyncio.run(main())
