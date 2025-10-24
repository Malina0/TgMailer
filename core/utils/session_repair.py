import glob
import os
import sqlite3
import tempfile
import time
import shutil
from contextlib import closing

def _rm_sidecars(db_path: str):
    for suf in ("-wal", "-shm", "-journal"):
        p = db_path + suf
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass

def _try_pragmas(db_path: str, timeout: float = 1.0):
    # короткое соединение только для прагм; если не удастся — вылетим, поймаем выше
    with closing(sqlite3.connect(db_path, timeout=timeout, check_same_thread=False)) as conn:
        cur = conn.cursor()
        try:
            cur.execute("PRAGMA busy_timeout=60000;")
        except Exception:
            pass
        try:
            # если был WAL — вычистить хвосты
            cur.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except Exception:
            pass
        try:
            # вернуть классический журнал (уменьшает шанс зависших -wal после краша)
            cur.execute("PRAGMA journal_mode=DELETE;")
        except Exception:
            pass
        try:
            cur.execute("VACUUM;")
        except Exception:
            pass
        conn.commit()

def _safe_iterdump_rebuild(src_path: str):
    """
    Если прям совсем не пускает — читаем построчно и пересобираем БД в новый файл.
    Делаем атомарную замену с бэкапом оригинала (на всякий).
    """
    dirn = os.path.dirname(src_path) or "."
    base = os.path.basename(src_path)
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=base + ".rebuild.", dir=dirn)
    os.close(tmp_fd)

    # Пытаемся читать ИЗ исходной БД в read-only режиме (обычно чтение не блокируется)
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=1.0, check_same_thread=False)
    dst = sqlite3.connect(tmp_path, timeout=30.0, check_same_thread=False)

    try:
        with dst:
            cur = dst.cursor()
            for line in src.iterdump():
                # пропустим BEGIN/COMMIT — sqlite сам управляет транзакцией в with dst:
                if line.startswith("BEGIN"):
                    continue
                if line.startswith("COMMIT"):
                    continue
                cur.execute(line)
    finally:
        try:
            src.close()
        except Exception:
            pass
        try:
            dst.close()
        except Exception:
            pass

    # делаем бэкап оригинала и заменяем
    backup_path = src_path + f".bak.{int(time.time())}"
    try:
        shutil.copy2(src_path, backup_path)
    except Exception:
        pass

    # атомарная замена
    os.replace(tmp_path, src_path)

def force_unlock_session_file(db_path: str) -> None:
    """
    Жёсткая «разлочка» файла Telethon .session:
    - удаляем sidecar'ы (-wal/-shm/-journal),
    - пытаемся прогнать PRAGMA (checkpoint + смена journal_mode + VACUUM),
    - если не удалось — пересобираем БД через iterdump в новый файл и заменяем оригинал.
    """
    if not os.path.exists(db_path):
        return

    # 1) удалить хвосты
    _rm_sidecars(db_path)

    # 2) попробовать быстрый вариант через PRAGMA
    try:
        _try_pragmas(db_path, timeout=0.5)
        return
    except sqlite3.OperationalError as e:
        # падаем на rebuild
        pass
    except Exception:
        # что-то ещё — попытка rebuild всё равно следующий шаг
        pass

    # 3) rebuild
    _safe_iterdump_rebuild(db_path)

    # 4) на всякий — ещё раз убрать хвосты
    _rm_sidecars(db_path)






def _kill_sidecars(path: str):
    """Удаляет -wal/-shm/-journal рядом с файлом."""
    base = path
    for suf in ( "-wal", "-shm", "-journal" ):
        try:
            p = base + suf
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass
    # На всякий случай по маске (если есть неожиданные хвосты)
    for p in glob.glob(base + "*-wal"):
        try: os.remove(p)
        except: pass
    for p in glob.glob(base + "*-shm"):
        try: os.remove(p)
        except: pass
    for p in glob.glob(base + "*-journal"):
        try: os.remove(p)
        except: pass

def _soft_unlock_sqlite(path: str) -> bool:
    """
    Мягкая чистка внутри файла (WAL checkpoint → DELETE → VACUUM).
    """
    try:
        con = sqlite3.connect(path, timeout=0, isolation_level=None)
        cur = con.cursor()
        try:
            cur.execute("PRAGMA busy_timeout=0;")
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            cur.execute("PRAGMA journal_mode=DELETE;")
            cur.execute("VACUUM;")
        finally:
            cur.close()
            con.close()
        return True
    except Exception:
        return False

def _force_unlock_sqlite(path: str) -> bool:
    """
    Жёсткий сброс блокировки: делаем копию, чистим, возвращаем копию на место атомарно.
    Это создаёт новый inode → старый lock исчезает.
    """
    try:
        if not os.path.exists(path):
            return False
        # 1) удалить побочные журналы возле исходника
        _kill_sidecars(path)

        # 2) сделать временную копию содержимого (байт-в-байт)
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".session_fix")
        tmp.close()
        shutil.copyfile(path, tmp.name)

        # 3) попытаться прогнать VACUUM на копии (не обязательно, но полезно)
        try:
            con = sqlite3.connect(tmp.name, timeout=0, isolation_level=None)
            cur = con.cursor()
            try:
                cur.execute("PRAGMA journal_mode=DELETE;")
                cur.execute("VACUUM;")
            finally:
                cur.close()
                con.close()
        except Exception:
            pass

        # 4) ещё раз почистить побочные журналы перед заменой
        _kill_sidecars(path)

        # 5) атомарная замена
        os.replace(tmp.name, path)

        # 6) подчистить, если вдруг tmp ещё остался
        try:
            if os.path.exists(tmp.name):
                os.remove(tmp.name)
        except Exception:
            pass

        # 7) на всякий — удалить свежие -wal/-shm, если внезапно появились
        _kill_sidecars(path)

        return True
    except Exception:
        return False