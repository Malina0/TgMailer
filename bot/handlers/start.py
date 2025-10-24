from aiogram import Router
from aiogram.types import Message
from aiogram.filters import Command

router = Router()

@router.message(Command("start"))
async def cmd_start(m: Message):
    await m.answer("Привет! Жми /create_session чтобы начать.")

