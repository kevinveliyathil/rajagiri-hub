import base64
import ctypes
import ctypes.wintypes
import hashlib
import hmac
import json
import os
import secrets
import shutil
import sqlite3
import threading
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or BASE_DIR, "RajagiriHub")
os.makedirs(DATA_DIR, exist_ok=True)

LEGACY_DB_NAME = os.path.join(BASE_DIR, "hub.db")
DB_NAME = os.path.join(DATA_DIR, "hub.db")

_DPAPI_PREFIX = "dpapi:"
_DPAPI_ENTROPY = b"RajagiriHub::Vault::DPAPI::v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_DB_LOCK = threading.RLock()


# ---------------- Windows DPAPI Encryption (Zero External Dependencies) ----------------

class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _make_blob(raw: bytes):
    buf = (ctypes.c_char * len(raw)).from_buffer_copy(raw)
    return _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi_available():
    return os.name == "nt" and hasattr(ctypes, "windll") and hasattr(ctypes.windll, "crypt32")


def _dpapi_encrypt(plaintext: str) -> str:
    text = "" if plaintext is None else str(plaintext)
    if not text:
        return ""
    if text.startswith(_DPAPI_PREFIX):
        return text
    if not _dpapi_available():
        return text

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = ctypes.wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, _in_buf = _make_blob(text.encode("utf-8"))
    ent_blob, _ent_buf = _make_blob(_DPAPI_ENTROPY)
    out_blob = _DATA_BLOB()

    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "RajagiriHubVault",
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise RuntimeError("Windows DPAPI CryptProtectData failed.")

    try:
        cipher = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return _DPAPI_PREFIX + base64.b64encode(cipher).decode("ascii")
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def _dpapi_decrypt(stored: str) -> str:
    val = "" if stored is None else str(stored)
    if not val:
        return ""
    if not val.startswith(_DPAPI_PREFIX):
        return val
    if not _dpapi_available():
        return ""

    raw = base64.b64decode(val[len(_DPAPI_PREFIX):])
    if not raw:
        return ""

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(ctypes.wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, _in_buf = _make_blob(raw)
    ent_blob, _ent_buf = _make_blob(_DPAPI_ENTROPY)
    out_blob = _DATA_BLOB()
    descr_ptr = ctypes.wintypes.LPWSTR()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        ctypes.byref(descr_ptr),
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        return ""

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData).decode("utf-8", errors="ignore")
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))
        if descr_ptr:
            kernel32.LocalFree(ctypes.cast(descr_ptr, ctypes.c_void_p))


def _connect():
    conn = sqlite3.connect(DB_NAME, timeout=10.0)
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _secure_delete_file(path: str):
    """Overwrites a legacy plaintext DB file with zeros before removing it."""
    try:
        size = os.path.getsize(path)
        if size > 0:
            with open(path, "r+b") as f:
                f.seek(0)
                f.write(b"\x00" * size)
                f.flush()
                os.fsync(f.fileno())
        os.remove(path)
    except Exception:
        try:
            os.remove(path)
        except Exception:
            pass


def _migrate_legacy_db():
    """Moves hub.db out of the code folder into %LOCALAPPDATA%\\RajagiriHub\\hub.db."""
    if os.path.abspath(LEGACY_DB_NAME) == os.path.abspath(DB_NAME):
        return
    if os.path.isfile(LEGACY_DB_NAME) and not os.path.exists(DB_NAME):
        shutil.copy2(LEGACY_DB_NAME, DB_NAME)
        # Verify copied database opens cleanly before wiping the old plaintext copy
        conn = _connect()
        conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        conn.close()
        _secure_delete_file(LEGACY_DB_NAME)


def _encrypt_existing_rows(conn):
    """Upgrades any legacy plaintext credential rows in SQLite to DPAPI encryption in place."""
    if not _dpapi_available():
        return
    c = conn.cursor()
    c.execute("SELECT service, username, password FROM credentials")
    rows = c.fetchall()
    changed = False
    for service, u, p in rows:
        u_str = u or ""
        p_str = p or ""
        u_needs = bool(u_str) and not u_str.startswith(_DPAPI_PREFIX)
        p_needs = bool(p_str) and not p_str.startswith(_DPAPI_PREFIX)
        if u_needs or p_needs:
            enc_u = _dpapi_encrypt(u_str) if u_str else ""
            enc_p = _dpapi_encrypt(p_str) if p_str else ""
            c.execute(
                "UPDATE credentials SET username = ?, password = ? WHERE service = ?",
                (enc_u, enc_p, service),
            )
            changed = True
    if changed:
        conn.commit()
        # Reclaim pages that previously held plaintext strings
        conn.execute("VACUUM")


# ---------------- Core Database Initialization & Credentials ----------------

def init_db():
    with _DB_LOCK:
        _migrate_legacy_db()
        conn = _connect()
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS credentials (
                service TEXT PRIMARY KEY,
                username TEXT,
                password TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS calendar_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                event_date TEXT NOT NULL,
                event_time TEXT DEFAULT '',
                category TEXT DEFAULT 'event',
                notes TEXT DEFAULT ''
            )
        """)
        conn.commit()
        _encrypt_existing_rows(conn)
        conn.close()


def save_cred(service, username, password):
    with _DB_LOCK:
        enc_u = _dpapi_encrypt((username or "").strip())
        enc_p = _dpapi_encrypt(password or "")
        conn = _connect()
        c = conn.cursor()
        c.execute("""
            INSERT INTO credentials (service, username, password)
            VALUES (?, ?, ?)
            ON CONFLICT(service) DO UPDATE SET username=excluded.username, password=excluded.password
        """, (service, enc_u, enc_p))
        conn.commit()
        conn.close()


def get_cred(service):
    with _DB_LOCK:
        conn = _connect()
        c = conn.cursor()
        c.execute("SELECT username, password FROM credentials WHERE service = ?", (service,))
        row = c.fetchone()
        conn.close()
        if not row:
            return {"username": "", "password": ""}
        return {
            "username": _dpapi_decrypt(row[0]),
            "password": _dpapi_decrypt(row[1]),
        }


def get_all_usernames():
    with _DB_LOCK:
        conn = _connect()
        c = conn.cursor()
        c.execute("SELECT service, username FROM credentials")
        rows = c.fetchall()
        conn.close()
        return {row[0]: _dpapi_decrypt(row[1]) for row in rows}


def get_saved_status():
    with _DB_LOCK:
        conn = _connect()
        c = conn.cursor()
        c.execute("SELECT service, username, password FROM credentials")
        rows = c.fetchall()
        conn.close()
        status = {}
        for service, u, p in rows:
            dec_u = _dpapi_decrypt(u)
            dec_p = _dpapi_decrypt(p)
            status[service] = bool(dec_u) if service == "mail" else bool(dec_u and dec_p)
        return status


def wipe_all_credentials():
    """Deletes all saved credentials and compacts SQLite pages."""
    with _DB_LOCK:
        conn = _connect()
        conn.execute("DELETE FROM credentials")
        conn.commit()
        conn.execute("VACUUM")
        conn.close()


def get_vault_security_status():
    return {
        "encrypted": _dpapi_available(),
        "method": "Windows DPAPI (User-Bound)" if _dpapi_available() else "Local SQLite",
        "isolated": os.path.abspath(DB_NAME) != os.path.abspath(LEGACY_DB_NAME),
        "db_location": DB_NAME,
        "pin_enabled": has_vault_pin(),
    }


# ---------------- Optional Master Vault PIN Helpers (PBKDF2-HMAC-SHA256) ----------------

def _hash_pin(pin: str, salt_hex: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), bytes.fromhex(salt_hex), 200_000)
    return dk.hex()


def has_vault_pin() -> bool:
    return bool(get_setting("vault_pin_hash", ""))


def set_vault_pin(pin: str):
    clean = str(pin or "").strip()
    if len(clean) < 4:
        raise ValueError("PIN must be at least 4 characters.")
    salt = secrets.token_hex(16)
    digest = _hash_pin(clean, salt)
    set_setting("vault_pin_hash", _dpapi_encrypt(f"{salt}:{digest}"))


def verify_vault_pin(pin: str) -> bool:
    stored = _dpapi_decrypt(get_setting("vault_pin_hash", ""))
    if ":" not in stored:
        return False
    salt, expected = stored.split(":", 1)
    actual = _hash_pin(str(pin or "").strip(), salt)
    return hmac.compare_digest(actual, expected)


def clear_vault_pin():
    set_setting("vault_pin_hash", "")


# ---------------- Settings ----------------

def set_setting(key, value):
    with _DB_LOCK:
        conn = _connect()
        c = conn.cursor()
        c.execute("""
            INSERT INTO settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """, (key, str(value)))
        conn.commit()
        conn.close()


def get_setting(key, default=""):
    with _DB_LOCK:
        conn = _connect()
        c = conn.cursor()
        c.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = c.fetchone()
        conn.close()
        return row[0] if row else default


def get_all_settings():
    with _DB_LOCK:
        conn = _connect()
        c = conn.cursor()
        c.execute("SELECT key, value FROM settings")
        rows = c.fetchall()
        conn.close()
    data = {row[0]: row[1] for row in rows}
    campus = data.get("campus_ssid", "Auto")
    if campus == "Rajagiri2":
        campus = "Rajagiri 2"
    if campus not in ("Auto", "Rajagiri", "Rajagiri 2"):
        campus = "Auto"
    try:
        min_speed = float(data.get("min_speed_mbps", "3.0"))
    except ValueError:
        min_speed = 3.0
    return {
        "keep_alive": data.get("keep_alive", "0") == "1",
        "auto_connect": data.get("auto_connect", "0") == "1",
        "auto_switch": data.get("auto_switch", "0") == "1",
        "min_speed_mbps": min_speed,
        "active_profile": data.get("active_profile", "wifi"),
        "campus_ssid": campus,
    }


def get_mail_cache():
    raw = get_setting("mail_cache_json", "")
    default_data = {"unread_count": 0, "last_synced": "", "items": []}
    if not raw:
        return default_data
    try:
        parsed = json.loads(raw)
        default_data.update(parsed)
        return default_data
    except Exception:
        return default_data


def save_mail_cache(unread_count, items):
    payload = {
        "unread_count": int(unread_count or 0),
        "last_synced": datetime.now().strftime("%d %b, %I:%M %p"),
        "items": items or [],
    }
    set_setting("mail_cache_json", json.dumps(payload))
    return payload


# ---------------- Timetable & Calendar Storage ----------------

def get_timetable():
    raw = get_setting("timetable_json", "")
    default_tt = {"mon": [], "tue": [], "wed": [], "thu": [], "fri": [], "sat": []}
    if not raw:
        return default_tt
    try:
        parsed = json.loads(raw)
        for day in default_tt:
            if isinstance(parsed.get(day), list):
                default_tt[day] = parsed[day]
        return default_tt
    except Exception:
        return default_tt


def save_timetable(data):
    cleaned = {}
    for day in ("mon", "tue", "wed", "thu", "fri", "sat"):
        slots = []
        for s in (data.get(day) or []):
            subject = str(s.get("subject", "")).strip()[:60]
            start = str(s.get("start", "")).strip()[:5]
            end = str(s.get("end", "")).strip()[:5]
            room = str(s.get("room", "")).strip()[:30]
            if subject and len(start) == 5 and len(end) == 5:
                slots.append({"start": start, "end": end, "subject": subject, "room": room})
        slots.sort(key=lambda x: x["start"])
        cleaned[day] = slots
    set_setting("timetable_json", json.dumps(cleaned))
    return cleaned


def get_calendar_events():
    with _DB_LOCK:
        conn = _connect()
        c = conn.cursor()
        c.execute("""
            SELECT id, title, event_date, event_time, category, notes
            FROM calendar_events
            ORDER BY event_date ASC, event_time ASC, id ASC
        """)
        rows = c.fetchall()
        conn.close()
    return [
        {
            "id": r[0],
            "title": r[1],
            "date": r[2],
            "time": r[3] or "",
            "category": r[4] or "event",
            "notes": r[5] or "",
            "source": "local",
        }
        for r in rows
    ]


def add_calendar_event(title, event_date, event_time="", category="event", notes=""):
    if category not in ("exam", "deadline", "event", "personal"):
        category = "event"
    with _DB_LOCK:
        conn = _connect()
        c = conn.cursor()
        c.execute(
            "INSERT INTO calendar_events (title, event_date, event_time, category, notes) VALUES (?, ?, ?, ?, ?)",
            (title[:80], event_date[:10], event_time[:5], category, notes[:160]),
        )
        conn.commit()
        conn.close()
    return get_calendar_events()


def delete_calendar_event(event_id):
    with _DB_LOCK:
        conn = _connect()
        c = conn.cursor()
        c.execute("DELETE FROM calendar_events WHERE id = ?", (event_id,))
        conn.commit()
        conn.close()
    return get_calendar_events()


def get_ical_cache():
    raw = get_setting("ical_cache_json", "")
    default_data = {"last_synced": "", "events": []}
    if not raw:
        return default_data
    try:
        parsed = json.loads(raw)
        default_data.update(parsed)
        return default_data
    except Exception:
        return default_data


def save_ical_cache(events):
    payload = {
        "last_synced": datetime.now().strftime("%d %b, %I:%M %p"),
        "events": events or [],
    }
    set_setting("ical_cache_json", json.dumps(payload))
    return payload