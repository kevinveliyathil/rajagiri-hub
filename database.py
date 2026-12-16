import base64
import hashlib
import hmac
import json
import os
import secrets
import shutil
import sqlite3
import threading
from datetime import datetime

if os.name == "nt":
    import ctypes
    import ctypes.wintypes
else:
    ctypes = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def get_data_dir():
    win_local = os.environ.get("LOCALAPPDATA")
    if win_local:
        return os.path.join(win_local, "RajagiriHub")
    xdg_data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(xdg_data or BASE_DIR, "RajagiriHub")


DATA_DIR = get_data_dir()
os.makedirs(DATA_DIR, exist_ok=True)

LEGACY_DB_NAME = os.path.join(BASE_DIR, "hub.db")
DB_NAME = os.path.join(DATA_DIR, "hub.db")
_LOCAL_KEY_FILE = os.path.join(DATA_DIR, ".vault_key")

_DPAPI_PREFIX = "dpapi:"
_LOCAL_PREFIX = "local:"
_DPAPI_ENTROPY = b"RajagiriHub::Vault::DPAPI::v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_DB_LOCK = threading.RLock()

# Thread-safe in-memory caches so startup doesn't repeat ~20 SQLite + DPAPI decrypt calls
_CRED_CACHE = None
_SETTINGS_CACHE = None


# ---------------- Windows DPAPI Encryption (Zero External Dependencies) ----------------

if os.name == "nt" and ctypes is not None:
    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", ctypes.wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]
else:
    _DATA_BLOB = None


def _make_blob(raw: bytes):
    buf = (ctypes.c_char * len(raw)).from_buffer_copy(raw)
    return _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi_available():
    return os.name == "nt" and ctypes is not None and hasattr(ctypes, "windll") and hasattr(ctypes.windll, "crypt32")


def _get_local_vault_key() -> bytes:
    if os.path.isfile(_LOCAL_KEY_FILE):
        try:
            with open(_LOCAL_KEY_FILE, "rb") as f:
                raw = f.read().strip()
            if len(raw) >= 32:
                return raw[:32]
        except Exception:
            pass
    key = secrets.token_bytes(32)
    try:
        with open(_LOCAL_KEY_FILE, "wb") as f:
            f.write(key)
        try:
            os.chmod(_LOCAL_KEY_FILE, 0o600)
        except Exception:
            pass
    except Exception:
        pass
    return key


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    ctr = 0
    while len(out) < length:
        out.extend(hashlib.sha256(key + nonce + ctr.to_bytes(4, "big")).digest())
        ctr += 1
    return bytes(out[:length])


def _local_encrypt(plaintext: str) -> str:
    key = _get_local_vault_key()
    nonce = secrets.token_bytes(16)
    pt = plaintext.encode("utf-8")
    ks = _keystream(key, nonce, len(pt))
    ct = bytes(a ^ b for a, b in zip(pt, ks))
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()
    return _LOCAL_PREFIX + base64.b64encode(nonce + tag + ct).decode("ascii")


def _local_decrypt(stored: str) -> str:
    try:
        blob = base64.b64decode(stored[len(_LOCAL_PREFIX):])
        if len(blob) < 48:
            return ""
        nonce, tag, ct = blob[:16], blob[16:48], blob[48:]
        key = _get_local_vault_key()
        expected = hmac.new(key, nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            return ""
        ks = _keystream(key, nonce, len(ct))
        return bytes(a ^ b for a, b in zip(ct, ks)).decode("utf-8", errors="ignore")
    except Exception:
        return ""


def _dpapi_encrypt(plaintext: str) -> str:
    text = "" if plaintext is None else str(plaintext)
    if not text:
        return ""
    if text.startswith((_DPAPI_PREFIX, _LOCAL_PREFIX)):
        return text
    if not _dpapi_available():
        return _local_encrypt(text)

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
    if val.startswith(_LOCAL_PREFIX):
        return _local_decrypt(val)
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
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _secure_delete_file(path: str):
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
    if os.path.abspath(LEGACY_DB_NAME) == os.path.abspath(DB_NAME):
        return
    if os.path.isfile(LEGACY_DB_NAME) and not os.path.exists(DB_NAME):
        shutil.copy2(LEGACY_DB_NAME, DB_NAME)
        conn = _connect()
        conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        conn.close()
        _secure_delete_file(LEGACY_DB_NAME)


def _encrypt_existing_rows(conn):
    if not _dpapi_available():
        return
    c = conn.cursor()
    c.execute("SELECT service, username, password FROM credentials")
    rows = c.fetchall()
    changed = False
    for service, u, p in rows:
        u_str = u or ""
        p_str = p or ""
        u_needs = bool(u_str) and not u_str.startswith((_DPAPI_PREFIX, _LOCAL_PREFIX))
        p_needs = bool(p_str) and not p_str.startswith((_DPAPI_PREFIX, _LOCAL_PREFIX))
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
        conn.execute("VACUUM")


def _load_cred_cache():
    global _CRED_CACHE
    if _CRED_CACHE is not None:
        return _CRED_CACHE
    conn = _connect()
    rows = conn.execute("SELECT service, username, password FROM credentials").fetchall()
    conn.close()
    _CRED_CACHE = {
        svc: {"username": _dpapi_decrypt(u), "password": _dpapi_decrypt(p)}
        for svc, u, p in rows
    }
    return _CRED_CACHE


def _load_settings_cache():
    global _SETTINGS_CACHE
    if _SETTINGS_CACHE is not None:
        return _SETTINGS_CACHE
    conn = _connect()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    conn.close()
    _SETTINGS_CACHE = {k: v for k, v in rows}
    return _SETTINGS_CACHE


# ---------------- Core Database Initialization & Credentials ----------------

def init_db():
    global _CRED_CACHE, _SETTINGS_CACHE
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
        try:
            if os.path.isfile(DB_NAME):
                os.chmod(DB_NAME, 0o600)
        except Exception:
            pass
        _CRED_CACHE = None
        _SETTINGS_CACHE = None


def save_cred(service, username, password):
    with _DB_LOCK:
        clean_u = (username or "").strip()
        clean_p = password or ""
        enc_u = _dpapi_encrypt(clean_u)
        enc_p = _dpapi_encrypt(clean_p)
        conn = _connect()
        conn.execute("""
            INSERT INTO credentials (service, username, password)
            VALUES (?, ?, ?)
            ON CONFLICT(service) DO UPDATE SET username=excluded.username, password=excluded.password
        """, (service, enc_u, enc_p))
        conn.commit()
        conn.close()
        cache = _load_cred_cache()
        cache[service] = {"username": clean_u, "password": clean_p}


def get_cred(service):
    with _DB_LOCK:
        entry = _load_cred_cache().get(service)
        if not entry:
            return {"username": "", "password": ""}
        return dict(entry)


def get_all_usernames():
    with _DB_LOCK:
        return {svc: val["username"] for svc, val in _load_cred_cache().items()}


def get_saved_status():
    with _DB_LOCK:
        status = {}
        for service, val in _load_cred_cache().items():
            dec_u = val["username"]
            dec_p = val["password"]
            status[service] = bool(dec_u) if service == "mail" else bool(dec_u and dec_p)
        return status


def wipe_all_credentials():
    global _CRED_CACHE
    with _DB_LOCK:
        conn = _connect()
        conn.execute("DELETE FROM credentials")
        conn.commit()
        conn.execute("VACUUM")
        conn.close()
        _CRED_CACHE = {}


def delete_cred(service):
    """Deletes a single service's saved credentials from SQLite and memory cache."""
    with _DB_LOCK:
        conn = _connect()
        conn.execute("DELETE FROM credentials WHERE service = ?", (service,))
        conn.commit()
        conn.close()
        cache = _load_cred_cache()
        cache.pop(service, None)


def get_vault_security_status():
    dpapi = _dpapi_available()
    return {
        "encrypted": True,
        "method": "Windows DPAPI (User-Bound)" if dpapi else "Local Key-File Vault (HMAC-SHA256)",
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
        val_str = str(value)
        conn = _connect()
        conn.execute("""
            INSERT INTO settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """, (key, val_str))
        conn.commit()
        conn.close()
        _load_settings_cache()[key] = val_str


def get_setting(key, default=""):
    with _DB_LOCK:
        return _load_settings_cache().get(key, default)


def get_all_settings():
    with _DB_LOCK:
        data = dict(_load_settings_cache())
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
        "moodle_filter": data.get("moodle_filter", "sem2") if data.get("moodle_filter") in ("sem2", "all") else "sem2",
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

DEFAULT_MCA_S2_TIMETABLE = {
    "tutor": "Mr. Ajay Antony Joseph",
    "mon": [
        {"start": "09:00", "end": "10:30", "subject": "FSD L", "room": "AAJ"},
        {"start": "11:00", "end": "11:50", "subject": "DAA", "room": "SMA"},
        {"start": "11:50", "end": "12:40", "subject": "AD", "room": "JV"},
        {"start": "13:40", "end": "14:40", "subject": "OR", "room": "SG"},
        {"start": "14:40", "end": "15:40", "subject": "JP L", "room": "AB"},
        {"start": "15:40", "end": "16:30", "subject": "JP L", "room": "AB"},
    ],
    "tue": [
        {"start": "09:00", "end": "10:30", "subject": "AI", "room": "VMV"},
        {"start": "11:00", "end": "11:50", "subject": "JP", "room": "AB"},
        {"start": "11:50", "end": "12:40", "subject": "AD L", "room": "JV"},
        {"start": "13:40", "end": "16:30", "subject": "CSTAR", "room": ""},
    ],
    "wed": [
        {"start": "09:00", "end": "10:30", "subject": "OR", "room": "SG"},
        {"start": "11:00", "end": "11:50", "subject": "DAA", "room": "SMA"},
        {"start": "11:50", "end": "12:40", "subject": "DAA", "room": "SMA"},
        {"start": "13:40", "end": "14:40", "subject": "AD L", "room": "JV"},
        {"start": "14:40", "end": "15:40", "subject": "JP L", "room": "AB"},
        {"start": "15:40", "end": "16:30", "subject": "JP L", "room": "AB"},
    ],
    "thu": [
        {"start": "09:00", "end": "10:30", "subject": "JP", "room": "AB"},
        {"start": "11:00", "end": "11:50", "subject": "FSD L", "room": "AAJ"},
        {"start": "11:50", "end": "12:40", "subject": "FSD L", "room": "AAJ"},
        {"start": "13:40", "end": "14:40", "subject": "AI L", "room": "VMV"},
        {"start": "14:40", "end": "15:40", "subject": "AI L", "room": "VMV"},
        {"start": "15:40", "end": "16:30", "subject": "Aptitude", "room": "S"},
    ],
    "fri": [
        {"start": "09:00", "end": "10:30", "subject": "AD", "room": "JV"},
        {"start": "11:00", "end": "11:50", "subject": "JP", "room": "AB"},
        {"start": "11:50", "end": "12:40", "subject": "AI", "room": "VMV"},
        {"start": "13:40", "end": "14:40", "subject": "DAA", "room": "SMA"},
        {"start": "14:40", "end": "15:40", "subject": "OR", "room": "SG"},
    ],
    "sat": [
        {"start": "09:00", "end": "10:30", "subject": "FSD", "room": "AAJ"},
        {"start": "11:00", "end": "11:50", "subject": "(SLL) JP L", "room": "AB"},
        {"start": "11:50", "end": "12:40", "subject": "(SLL) JP L", "room": "AB"},
    ],
    "sat_jan2027": [
        {"start": "09:00", "end": "10:30", "subject": "FSD", "room": "AAJ"},
        {"start": "11:00", "end": "11:50", "subject": "Aptitude", "room": "S"},
        {"start": "11:50", "end": "12:40", "subject": "Aptitude", "room": "S"},
    ],
}


def get_default_timetable(course=None, semester=None):
    c = (course or get_setting("student_course", "MCA") or "MCA").strip()
    sem = (semester or get_setting("student_semester", "Sem 2") or "Sem 2").strip()
    if c == "MCA" and sem == "Sem 2":
        out = json.loads(json.dumps(DEFAULT_MCA_S2_TIMETABLE))
        out["course_label"] = "MCA Sem 2"
        return out
    return {
        "tutor": "",
        "course_label": f"{c} {sem}".strip(),
        "mon": [],
        "tue": [],
        "wed": [],
        "thu": [],
        "fri": [],
        "sat": [],
        "sat_jan2027": [],
    }


def get_timetable():
    raw = get_setting("timetable_json", "")
    default_tt = get_default_timetable()
    if not raw:
        return default_tt
    try:
        parsed = json.loads(raw)
        has_any = any(
            isinstance(parsed.get(d), list) and len(parsed.get(d)) > 0
            for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sat_jan2027")
        )
        if not has_any and not parsed.get("_user_cleared"):
            return default_tt
        out = {
            "tutor": parsed.get("tutor") if parsed.get("tutor") is not None else default_tt["tutor"],
            "course_label": parsed.get("course_label") or default_tt.get("course_label", ""),
        }
        for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sat_jan2027"):
            if isinstance(parsed.get(day), list):
                out[day] = parsed[day]
            else:
                out[day] = list(default_tt.get(day, [])) if day == "sat_jan2027" else []
        return out
    except Exception:
        return default_tt


def save_timetable(data):
    c = (get_setting("student_course", "MCA") or "MCA").strip()
    sem = (get_setting("student_semester", "Sem 2") or "Sem 2").strip()
    default_tutor = DEFAULT_MCA_S2_TIMETABLE["tutor"] if (c == "MCA" and sem == "Sem 2") else ""
    tutor_val = data.get("tutor")
    cleaned = {
        "tutor": (str(tutor_val).strip()[:80] if tutor_val is not None else default_tutor),
        "course_label": str(data.get("course_label") or f"{c} {sem}".strip()).strip()[:40],
    }
    total_slots = 0
    for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sat_jan2027"):
        slots = []
        raw_day = data.get(day)
        if raw_day is None and day == "sat_jan2027" and (c == "MCA" and sem == "Sem 2"):
            raw_day = DEFAULT_MCA_S2_TIMETABLE["sat_jan2027"]
        for s in (raw_day or []):
            subject = str(s.get("subject", "")).strip()[:60]
            start = str(s.get("start", "")).strip()[:5]
            end = str(s.get("end", "")).strip()[:5]
            room = str(s.get("room", "")).strip()[:30]
            if subject and len(start) == 5 and len(end) == 5:
                slots.append({"start": start, "end": end, "subject": subject, "room": room})
        slots.sort(key=lambda x: x["start"])
        cleaned[day] = slots
        total_slots += len(slots)
    if total_slots == 0:
        cleaned["_user_cleared"] = True
    set_setting("timetable_json", json.dumps(cleaned))
    return cleaned


DEFAULT_MCA_S2_MARKS = [
    {"code": "FSD", "name": "Full Stack Development", "series1": "", "series2": "", "assign": ""},
    {"code": "DAA", "name": "Design & Analysis of Algorithms", "series1": "", "series2": "", "assign": ""},
    {"code": "AD", "name": "Agile Development", "series1": "", "series2": "", "assign": ""},
    {"code": "OR", "name": "Operations Research", "series1": "", "series2": "", "assign": ""},
    {"code": "JP", "name": "Java Programming", "series1": "", "series2": "", "assign": ""},
    {"code": "AI", "name": "Artificial Intelligence", "series1": "", "series2": "", "assign": ""},
]


def get_marks_data():
    raw = get_setting("marks_json", "")
    if not raw:
        c = (get_setting("student_course", "MCA") or "MCA").strip()
        sem = (get_setting("student_semester", "Sem 2") or "Sem 2").strip()
        if c == "MCA" and sem == "Sem 2":
            return [dict(row) for row in DEFAULT_MCA_S2_MARKS]
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return parsed
    except Exception:
        pass
    return [dict(row) for row in DEFAULT_MCA_S2_MARKS]


def save_marks_data(rows):
    cleaned = []
    for row in (rows or [])[:16]:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code", "")).strip()[:16]
        name = str(row.get("name", "")).strip()[:64]
        if not code and not name:
            continue
        cleaned.append({
            "code": code or name[:6].upper(),
            "name": name or code,
            "series1": str(row.get("series1", "")).strip()[:8],
            "series2": str(row.get("series2", "")).strip()[:8],
            "assign": str(row.get("assign", "")).strip()[:8],
        })
    set_setting("marks_json", json.dumps(cleaned))
    return cleaned


def get_calendar_events():
    with _DB_LOCK:
        conn = _connect()
        rows = conn.execute("""
            SELECT id, title, event_date, event_time, category, notes
            FROM calendar_events
            ORDER BY event_date ASC, event_time ASC, id ASC
        """).fetchall()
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
        conn.execute(
            "INSERT INTO calendar_events (title, event_date, event_time, category, notes) VALUES (?, ?, ?, ?, ?)",
            (title[:80], event_date[:10], event_time[:5], category, notes[:160]),
        )
        conn.commit()
        conn.close()
    return get_calendar_events()


def delete_calendar_event(event_id):
    with _DB_LOCK:
        conn = _connect()
        conn.execute("DELETE FROM calendar_events WHERE id = ?", (event_id,))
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