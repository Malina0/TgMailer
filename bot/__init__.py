from aiogram import Bot, Dispatcher, Router
from bot.middlewares.admin_check import AdminMiddleware
from core.config import load_config

from bot.handlers.start import router as start_router
from bot.handlers.create_session import router as create_session_router
from bot.handlers.show_sessions import router as show_sessions_router
from bot.handlers.help import router as help_router
from bot.handlers.create_session_json import router as create_session_json_router
from bot.handlers.api_pairs import router as api_pairs_router
from bot.common.settings import router as settings_router
from bot.common.edit_session import router as edit_router

config = load_config()

bot = Bot(token=config.bot_token)
dispatcher = Dispatcher()
router = Router()

ADMIN_IDS = set(config.admin_ids or [])
dispatcher.message.middleware(AdminMiddleware(ADMIN_IDS))

dispatcher.include_router(router)

router.include_router(start_router)
router.include_router(create_session_router)
router.include_router(show_sessions_router)
router.include_router(help_router)
router.include_router(create_session_json_router)
router.include_router(api_pairs_router)
router.include_router(settings_router)   
router.include_router(edit_router)