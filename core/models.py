from sqlalchemy import BigInteger, Boolean, Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from core.database import Base

class SessionsTable(Base):
    __tablename__ = 'sessions_table'
    id = Column(Integer, primary_key=True, autoincrement=True)
    owner_user_id = Column(BigInteger, nullable=False)
    api_id   = Column(Integer, nullable=False)
    api_hash = Column(String(100), nullable=False)  
    session_name = Column(String(100), nullable=False)
    account_name = Column(String(100), nullable=False)
    account_lastname = Column(String(100), nullable=False)
    username = Column(String(100), nullable=False)
    proxy = Column(String(100), nullable=False)
    geo = Column(String(100), nullable=False)
    phone = Column(String(100), nullable=True)
    answer = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

class Texts(Base):
    __tablename__ = 'texts_table'
    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, nullable=False)
    text = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

class Answers(Base):
    __tablename__ = 'answers_table'
    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, nullable=False)
    text = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

class Settings(Base):
    __tablename__ = 'settings_table'
    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, nullable=False)
    change_letters = Column(Boolean, nullable=False, default=False, server_default="0")
    delay = Column(Integer, nullable=False, default=3, server_default="8")
    delay_spread = Column(Integer, nullable=False, default=1, server_default="15")
    delay_in_chat = Column(Integer, nullable=False, default=5, server_default="5")
    maximum_in_chat = Column(Integer, nullable=False, default=1, server_default="1")
    autoreply_enabled = Column(Boolean, nullable=False, default=False, server_default="0")
    delay_cycle = Column(Integer, nullable=False, default=800, server_default="800")
    cycle_enabled = Column(Boolean, nullable=False, default=False, server_default="1")
    cycles_total     = Column(Integer, nullable=False, default=0, server_default="0")
    messages_total   = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, nullable=False, server_default=func.now())

class Pairs(Base):
    __tablename__ = 'pairs'
    id = Column(Integer, primary_key=True, autoincrement=True)
    app_name = Column(String(100), nullable=False)
    api_id = Column(Integer, nullable=False)
    api_hash = Column(String(100), nullable=False)

class SessionProfile(Base):
    __tablename__ = "session_profiles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, ForeignKey("sessions_table.id", ondelete="CASCADE"), nullable=False, unique=True)

    device_model = Column(String(100), nullable=False)
    system_version = Column(String(100), nullable=False)
    app_version = Column(String(100), nullable=False)
    lang_code = Column(String(8), nullable=False, default="ru")
    system_lang_code = Column(String(8), nullable=False, default="ru")

    __table_args__ = (
        UniqueConstraint("session_id", name="uq_session_profiles_session_id"),
    )

class SessionLogs(Base):
    __tablename__ = "session_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(Integer, ForeignKey("sessions_table.id", ondelete="CASCADE"), nullable=False, index=True)
    run_id = Column(String(64), nullable=False, index=True)
    level = Column(String(20), nullable=False, server_default="info")
    message = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now(), index=True)