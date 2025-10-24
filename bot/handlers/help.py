from aiogram import Router
from aiogram.types import Message
from aiogram.filters import Command

router = Router()

@router.message(Command("help"))
async def cmd_help(m: Message):
    help_text = """
🤖 **Доступные команды:**

/help - Показать эту справку
/create_session         - Создать новую сессию Telegram
/create_session_json    - Создать новую сессию Telegram из json
/show_sessions          - Показать все созданные сессии
/api_pairs              - Управление парами api-hash

📝 **Как использовать:**
1. Используйте /create_session для создания новой сессии
2. Просматривайте сессии командой /show_sessions
3. В настройках установите 
        delay           - задержка в минутах между сообщениями
        delay_spread    - разброс задержки в минутах. Задержка между сообщениями delay ± delay_spread
        maximum_in_chat - максимальное количество сообщений в 1 чат за рассылку
        delay_in_chat   - задержка в количестве сообщений в 1 чат за рассылку.
    """
    await m.answer(help_text)

