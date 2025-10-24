from dataclasses import dataclass
from dotenv import load_dotenv
import os

load_dotenv()

def _parse_list(env_value: str, sep: str = ","):
    return [int(item.strip()) for item in env_value.split(sep) if item.strip()]

@dataclass
class Config:
    bot_token: str
    database_url: str
    admin_ids: list[int]

def load_config() -> Config:
    return Config(
        bot_token=os.getenv('BOT_TOKEN'),
        database_url=os.getenv('DATABASE_URL'),
        admin_ids=_parse_list(os.getenv('ADMIN_IDS', ''))
    )
