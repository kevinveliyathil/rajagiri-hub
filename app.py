import ctypes
import glob
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from urllib.parse import quote, urlparse

IS_WINDOWS = os.name == "nt"
IS_LINUX = sys.platform.startswith("linux")
IS_MAC = sys.platform == "darwin"
BG_MODE = "--background" in sys.argv
WEB_MODE = ("--web" in sys.argv) or ("--lan" in sys.argv)
LAN_MODE = "--lan" in sys.argv
_RUNTIME_WEB_FALLBACK = {"active": False}


def _resolve_data_dir():
    base = os.environ.get("LOCALAPPDATA") if IS_WINDOWS else ""
    if not base:
        if IS_LINUX:
            base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
        elif IS_MAC:
            base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
        else:
            base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~") or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "RajagiriHub")


_DATA_DIR = _resolve_data_dir()
_RUNTIME_FILE = os.path.join(_DATA_DIR, "runtime.json")
_LOCK_FILE = os.path.join(_DATA_DIR, "hub.lock")
_INSTANCE_MUTEX = None


def _acquire_single_instance_mutex():
    """Prevents two desktop instances from colliding over local WebView storage."""
    if IS_WINDOWS:
        try:
            k32 = ctypes.windll.kernel32
            k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
            k32.CreateMutexW.restype = ctypes.c_void_p
            k32.GetLastError.restype = ctypes.c_uint32
            handle = k32.CreateMutexW(None, False, "Local\\RajagiriHubSingleInstanceMutex")
            already_running = (k32.GetLastError() == 183)
            return handle, already_running
        except Exception:
            return None, False
    try:
        import fcntl
        os.makedirs(_DATA_DIR, exist_ok=True)
        fh = open(_LOCK_FILE, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh, False
        except OSError:
            fh.close()
            return None, True
    except Exception:
        return None, False


def _call_running_instance(endpoint, timeout=0.35):
    port, token = 18421, ""
    try:
        with open(_RUNTIME_FILE, "r", encoding="utf-8") as f:
            rt = json.load(f)
        port = int(rt.get("port") or 18421)
        token = str(rt.get("token") or "")
    except Exception:
        return False
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{endpoint}",
        headers={"X-Hub-Token": token},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status == 200


# Fast wake/quit path BEFORE importing Flask or WebView2
if __name__ == "__main__":
    if "--quit" in sys.argv:
        try:
            _call_running_instance("/api/quit", timeout=0.6)
        except Exception:
            pass
        sys.exit(0)

    if not LAN_MODE:
        _INSTANCE_MUTEX, _already = _acquire_single_instance_mutex()
        if _already:
            if BG_MODE:
                sys.exit(0)
            for _ in range(16):
                try:
                    if _call_running_instance("/api/wake", timeout=0.35):
                        sys.exit(0)
                except Exception:
                    pass
                time.sleep(0.2)
            sys.exit(0)

if IS_WINDOWS:
    os.environ.setdefault(
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
        "--disable-component-update --disable-extensions --no-first-run "
        "--disable-background-timer-throttling --disable-renderer-backgrounding "
        "--disable-backgrounding-occluded-windows --proxy-bypass-list=127.0.0.1;localhost;172.16.0.20;*.rajagiri.edu",
    )

from datetime import datetime
import threading
import traceback
import webbrowser
try:
    import webview
except Exception:
    webview = None
from flask import Flask, Response, jsonify, render_template, request, send_file, stream_with_context
from werkzeug.serving import make_server
from database import (
    init_db,
    save_cred,
    delete_cred,
    get_cred,
    get_all_usernames,
    get_saved_status,
    get_all_settings,
    get_setting,
    set_setting,
    get_vault_security_status,
    has_vault_pin,
    set_vault_pin,
    verify_vault_pin,
    clear_vault_pin,
    get_timetable,
    save_timetable,
    get_default_timetable,
    get_marks_data,
    save_marks_data,
    wipe_all_credentials,
)
from wifi_engine import (
    CAMPUS_SSIDS,
    canonical_ssid,
    is_campus_ssid,
    connect_best_wifi,
    disconnect_wifi,
    reauth_portal,
    check_wifi_status,
    get_campus_signal_map,
    send_portal_keepalive,
    run_speed_test,
    smart_switch_by_speed,
)
from mail_engine import (
    build_gmail_read_body_js,
    build_gmail_refresh_js,
    build_gmail_scrape_js,
    build_gmail_state_js,
    get_daily_mail_cache,
    ingest_scraped_mails,
    save_mail_debug,
    set_agent_signed_in,
    sync_mail_imap,
    update_mail_full_body,
)
from fedena_engine import (
    build_scrape_js,
    get_fedena_cache,
    get_session_cookies as get_fedena_session_cookies,
    save_fedena_cache,
    sync_fedena_http,
    test_fedena_login,
    update_fedena_prefs,
)
from moodle_engine import (
    MOODLE_MY_URL,
    build_moodle_fix_js,
    build_moodle_login_js,
    download_moodle_resource,
    fetch_course_modules,
    get_downloads_map,
    get_recent_downloads,
    get_moodle_cache,
    get_session_cookies as get_moodle_session_cookies,
    get_subject_notes_folder,
    infer_video_mime,
    is_safe_notes_path,
    open_moodle_video_stream,
    resolve_moodle_video,
    sync_moodle_http,
    test_moodle_login,
)
from academic_calendar import (
    add_calendar_event,
    delete_calendar_event,
    get_calendar_payload,
)

IS_FROZEN = getattr(sys, "frozen", False)
BUNDLE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
BASE_DIR = os.path.dirname(sys.executable) if IS_FROZEN else os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, template_folder=os.path.join(BUNDLE_DIR, "templates"))
app.config["TEMPLATES_AUTO_RELOAD"] = False
init_db()

HUB_API_TOKEN = secrets.token_urlsafe(32)
ALLOWED_SSID_PREFS = ("Auto",) + CAMPUS_SSIDS
VAULT_SERVICES = ("wifi", "fedena", "lms", "mail")
SERVICE_LABELS = {
    "wifi": "Rajagiri Wi-Fi",
    "fedena": "Fedena ERP",
    "lms": "Moodle LMS",
    "mail": "College Mail",
}
ALLOWED_COURSES = ("MCA", "MBA", "MSc", "MSW", "MA", "BCom", "BBA", "BSc", "BSW", "BA")
ALLOWED_SEMESTERS = ("Sem 1", "Sem 2", "Sem 3", "Sem 4", "Sem 5", "Sem 6", "Sem 7", "Sem 8")
MAIL_AGENT_TITLE = "College Mail Agent"
_STARTUP_SYNC_COOLDOWN = 120.0
_EMAIL_RE = re.compile(r"^[^\s@]+@rajagiri\.edu$", re.I)

_EMPTY_FEDENA_CACHE = {"overall": {"status": "empty", "pct": None, "margin_text": ""}, "subjects": [], "present": 0, "total": 0, "last_synced": ""}
_EMPTY_MOODLE_CACHE = {"deadlines": [], "courses": [], "last_synced": ""}
_EMPTY_MAIL_CACHE = {"today_items": [], "yesterday_items": [], "items": [], "today_count": 0, "yesterday_count": 0, "unread_count": 0, "last_synced": "", "date_label": "", "agent_signed_in": False}

_AUTH_ERR_KEYWORDS = (
    "invalid", "wrong", "incorrect", "login failed", "failed login",
    "authentication failed", "auth failed", "bad credentials", "unauthorized",
    "access denied", "denied", "check your username", "check username",
    "check password", "mismatch", "couldn't find your google account",
    "wrong password", "invalid username", "invalid password", "rejected",
    "unable to login", "sign-in failed", "cannot login",
)
_2FA_KEYWORDS = (
    "2fa", "two-factor", "two factor", "2-step", "otp", "verification code",
    "authenticator", "captcha", "verify your phone", "approve sign", "sso",
)

wifi_lock = threading.Lock()
wifi_refresh_lock = threading.Lock()
wifi_connect_lock = threading.Lock()
switch_lock = threading.Lock()
fedena_sync_lock = threading.Lock()
moodle_sync_lock = threading.Lock()

main_win_ref = {"win": None, "quitting": False, "centered": not BG_MODE}
wifi_session = {
    "connected_since": None, "last_speed_mbps": None, "last_switch_note": "",
    "last_switch_ts": 0.0, "switching": False, "manual_disconnect": False,
}
wifi_status_cache = {
    "state": "checking", "label": "Checking Wi-Fi...", "on_campus": False,
    "network_name": "--", "connected_ssid": "", "signal": "",
    "ping_ms": None, "portal_host": "172.16.0.20:8090", "updated_at": 0.0,
}

_mail_agent_lock = threading.Lock()
_mail_agent_state = {"win": None, "watcher_active": False}

_startup_sync_lock = threading.Lock()
_startup_sync_state = {
    "running": False, "loader_ready": True, "started_ts": 0.0, "completed_ts": 0.0,
    "steps": {"wifi": "idle", "fedena": "idle", "moodle": "idle", "mail": "idle"},
    "messages": {}, "auth_errors": {},
}


# ---------------- Local API Security Guard ----------------

def _is_allowed_host(host):
    clean = (host or "").split(":")[0].strip().lower()
    if clean in ("127.0.0.1", "localhost", "::1", "[::1]"):
        return True
    if not LAN_MODE:
        return False
    try:
        ip = ipaddress.ip_address(clean.strip("[]"))
        return ip.is_private or ip.is_loopback
    except ValueError:
        return clean.endswith(".local")


@app.before_request
def _guard_local_api():
    if not _is_allowed_host(request.host):
        return jsonify({"ok": False, "message": "Blocked non-local host."}), 403
    if not request.path.startswith("/api/"):
        return None
    origin = (request.headers.get("Origin") or "").strip().lower()
    if origin:
        origin_host = (urlparse(origin).hostname or "").lower()
        if not _is_allowed_host(origin_host):
            return jsonify({"ok": False, "message": "Blocked cross-origin request."}), 403
    sent = request.headers.get("X-Hub-Token") or request.args.get("token") or ""
    if not hmac.compare_digest(sent, HUB_API_TOKEN):
        return jsonify({"ok": False, "message": "Unauthorized local API request."}), 403


def _eval_js_safe(win, script, timeout=3.5):
    """Runs win.evaluate_js with a hard timeout so navigation/close never deadlocks worker locks."""
    if win is None:
        return None
    box = {"res": None}
    done = threading.Event()

    def _run():
        try:
            box["res"] = win.evaluate_js(script)
        except Exception:
            box["res"] = None
        finally:
            done.set()

    threading.Thread(target=_run, daemon=True).start()
    done.wait(timeout=timeout)
    return box["res"]


def _is_auth_failure(msg):
    low = str(msg or "").lower()
    if any(w in low for w in ("no internet", "offline", "timed out", "connection")):
        return False
    return any(k in low for k in _AUTH_ERR_KEYWORDS)


def _is_2fa_challenge(msg):
    low = str(msg or "").lower()
    return any(k in low for k in _2FA_KEYWORDS)


def _fast_tls_reachable(host="1.1.1.1", timeout=1.5):
    targets = [(host, 443)]
    if host != "1.1.1.1":
        targets.insert(0, ("1.1.1.1", 443))
    for target_host, port in targets:
        try:
            ctx = ssl.create_default_context()
            with socket.create_connection((target_host, port), timeout=timeout) as sock:
                with ctx.wrap_socket(sock, server_hostname=target_host):
                    return True
        except Exception:
            continue
    return False


def _clean_settings():
    s = get_all_settings()
    norm = canonical_ssid(s.get("campus_ssid", "Auto"))
    s["campus_ssid"] = norm if norm in ALLOWED_SSID_PREFS else "Auto"
    return s


def _clean_saved_status(mail_cred=None):
    raw = get_saved_status()
    mc = mail_cred if mail_cred is not None else get_cred("mail")
    out = {}
    for svc in VAULT_SERVICES:
        if svc == "mail":
            pw = mc.get("password", "")
            out["mail"] = bool(mc.get("username") and pw and pw != "agent_session")
        else:
            out[svc] = bool(raw.get(svc))
    return out


def _get_student_profile():
    name = (get_setting("student_name", "") or "").strip()[:60]
    course = (get_setting("student_course", "MCA") or "MCA").strip()
    semester = (get_setting("student_semester", "Sem 2") or "Sem 2").strip()
    if course not in ALLOWED_COURSES:
        course = "MCA"
    if semester not in ALLOWED_SEMESTERS:
        semester = "Sem 2"
    return {"name": name, "course": course, "semester": semester}


def _needs_initial_setup(saved=None):
    s = saved if saved is not None else _clean_saved_status()
    return not bool(s.get("wifi"))


def _safe_fedena_cache(saved=None):
    s = saved if saved is not None else _clean_saved_status()
    return get_fedena_cache() if s.get("fedena") else dict(_EMPTY_FEDENA_CACHE)


def _moodle_filter_mode():
    explicit = get_setting("moodle_filter", "")
    if explicit == "all":
        return "all"
    if explicit == "sem2":
        prof = _get_student_profile()
        if prof["course"] != "MCA" or prof["semester"] != "Sem 2":
            return "all"
        return "sem2"
    prof = _get_student_profile()
    return "sem2" if (prof["course"] == "MCA" and prof["semester"] == "Sem 2") else "all"


def _safe_moodle_cache(saved=None):
    s = saved if saved is not None else _clean_saved_status()
    return get_moodle_cache(course_filter=_moodle_filter_mode()) if s.get("lms") else dict(_EMPTY_MOODLE_CACHE)


def _safe_mail_cache(saved=None):
    s = saved if saved is not None else _clean_saved_status()
    return get_daily_mail_cache() if s.get("mail") else dict(_EMPTY_MAIL_CACHE)


def _unconfigured_wifi_status(settings=None):
    return {
        "state": "unconfigured", "label": "Not Set Up", "on_campus": False,
        "network_name": "--", "connected_ssid": "", "signal": "", "ping_ms": None,
        "portal_host": "172.16.0.20:8090", "uptime_sec": 0,
        "settings": settings if settings is not None else _clean_settings(),
        "last_speed_mbps": None, "last_switch_note": "Enter Wi-Fi credentials in Credentials Vault to connect.",
        "switching": False, "manual_disconnect": False, "configured": False,
    }


def _wipe_service_cache_files(patterns):
    for root in (_DATA_DIR, BASE_DIR):
        if not os.path.isdir(root):
            continue
        for pat in patterns:
            for path in glob.glob(os.path.join(root, pat)):
                name = os.path.basename(path).lower()
                if "calendar" in name or name == "runtime.json":
                    continue
                try:
                    os.remove(path)
                except Exception:
                    pass


def _wipe_all_local_caches():
    try:
        save_fedena_cache(dict(_EMPTY_FEDENA_CACHE))
    except Exception:
        pass
    _reset_mail_agent_session(clear_cache_file=True, force_logout=True)
    _wipe_service_cache_files(("*fedena*.json", "*moodle*.json", "*mail*.json"))
    with wifi_lock:
        wifi_session.update({"connected_since": None, "last_speed_mbps": None, "last_switch_note": "", "last_switch_ts": 0.0, "switching": False, "manual_disconnect": False})
        wifi_status_cache.update({"state": "unconfigured", "label": "Not Set Up", "on_campus": False, "network_name": "--", "connected_ssid": "", "signal": "", "ping_ms": None, "updated_at": 0.0})


def _center_coords():
    try:
        scr = webview.screens[0] if webview is not None else None
        sw, sh = (scr.width, scr.height) if scr else (1920, 1080)
    except Exception:
        sw, sh = 1920, 1080
    return max(40, int((sw - 980) / 2)), max(30, int((sh - 780) / 2))


def _active_wifi_cred():
    return get_cred("wifi")


def _active_mail_email():
    return (get_cred("mail").get("username") or "").strip()


def _calendar_with_moodle(moodle_data=None, saved=None):
    data = moodle_data if isinstance(moodle_data, dict) else _safe_moodle_cache(saved=saved)
    deadlines = data.get("deadlines", [])
    try:
        return get_calendar_payload(extra_events=deadlines)
    except TypeError:
        return get_calendar_payload()


def _is_non_campus_wifi_active(status):
    cur = (status or {}).get("connected_ssid", "").strip()
    return bool(cur) and not bool((status or {}).get("on_campus")) and not is_campus_ssid(cur)


def _is_adapter_busy(status):
    return (status or {}).get("adapter_state", "") in ("associating", "authenticating", "discovering")


def _resolve_target_ssid(status, preferred):
    """Always respects the user's locked SSID; only falls back to current campus SSID in Auto mode."""
    pref = canonical_ssid(preferred or "Auto")
    if pref in CAMPUS_SSIDS:
        return pref
    cur = canonical_ssid((status or {}).get("connected_ssid", ""))
    if cur in CAMPUS_SSIDS:
        return cur
    return "Auto"


def _sync_session_timer(status):
    with wifi_lock:
        if status["state"] == "connected":
            if wifi_session["connected_since"] is None:
                wifi_session["connected_since"] = time.time()
            uptime_sec = int(time.time() - wifi_session["connected_since"])
        else:
            wifi_session["connected_since"] = None
            uptime_sec = 0
    return uptime_sec


def _refresh_wifi_cache(force=False):
    if not _clean_saved_status().get("wifi"):
        return _unconfigured_wifi_status()
    with wifi_refresh_lock:
        if not force:
            with wifi_lock:
                age = time.time() - wifi_status_cache.get("updated_at", 0.0)
                if age < 8.0 and wifi_status_cache.get("updated_at", 0.0) > 0:
                    return dict(wifi_status_cache)
        preferred = canonical_ssid(get_setting("campus_ssid", "Auto"))
        status = check_wifi_status(preferred_label=preferred)
        with wifi_lock:
            wifi_status_cache.update(status)
            wifi_status_cache["updated_at"] = time.time()
            if status.get("state") == "connected" and "Enter Wi-Fi credentials" in wifi_session.get("last_switch_note", ""):
                wifi_session["last_switch_note"] = ""
        _sync_session_timer(status)
        return dict(status)


def _trigger_async_wifi_refresh(force=False):
    if wifi_refresh_lock.locked() or not _clean_saved_status().get("wifi"):
        return
    threading.Thread(target=_refresh_wifi_cache, kwargs={"force": force}, daemon=True).start()


def _mark_connected_fast(active_net):
    now = time.time()
    with wifi_lock:
        wifi_session["connected_since"] = now
        wifi_session["last_switch_note"] = f"Connected to {active_net}."
        wifi_status_cache.update({
            "state": "connected", "label": f"{active_net} Active", "on_campus": True,
            "network_name": active_net, "connected_ssid": active_net, "updated_at": now,
        })
    threading.Thread(target=lambda: (time.sleep(1.5), _refresh_wifi_cache(force=True)), daemon=True).start()


def _connect_wifi_serialized(target_ssid=None, force_switch=False, cred_override=None):
    with wifi_connect_lock:
        cred = cred_override if cred_override is not None else _active_wifi_cred()
        if not cred.get("username") or not cred.get("password"):
            return False, "Save Rajagiri Wi-Fi credentials first.", ""
        target = canonical_ssid(target_ssid or _clean_settings()["campus_ssid"])
        if target not in ALLOWED_SSID_PREFS:
            target = "Auto"
        ok, msg, active_net = connect_best_wifi(
            cred["username"], cred["password"], target_ssid=target, force_switch=force_switch,
        )
        if ok:
            _mark_connected_fast(active_net)
        elif _is_auth_failure(msg) and cred_override is None:
            wifi_session["manual_disconnect"] = True
        return ok, msg, active_net


def wifi_watchdog_worker():
    """Waits briefly for Wi-Fi adapter after boot and connects before Windows NCSI opens a browser."""
    time.sleep(1.2)
    try:
        if _clean_saved_status().get("wifi"):
            settings = _clean_settings()
            preferred = settings["campus_ssid"]
            status = _refresh_wifi_cache(force=True)
            already_online = (status["state"] == "connected") or _fast_tls_reachable(timeout=0.55)
            if (
                not already_online
                and settings["auto_connect"]
                and not wifi_session["manual_disconnect"]
                and not _is_non_campus_wifi_active(status)
                and not _is_adapter_busy(status)
            ):
                if status["state"] == "login_needed":
                    target = _resolve_target_ssid(status, preferred)
                    force_sw = (preferred in CAMPUS_SSIDS and canonical_ssid(status.get("connected_ssid", "")) != preferred)
                    _connect_wifi_serialized(target_ssid=target, force_switch=force_sw)
                elif status["state"] == "offline" and not status.get("connected_ssid"):
                    # Only auto-join from fully disconnected state if campus AP is visible
                    if get_campus_signal_map():
                        _connect_wifi_serialized(target_ssid=preferred, force_switch=(preferred in CAMPUS_SSIDS))
    except Exception:
        pass

    last_speed_check = time.time()
    last_keepalive = time.time()
    while True:
        time.sleep(25)
        try:
            if not _clean_saved_status().get("wifi") or wifi_session["manual_disconnect"]:
                continue
            settings = _clean_settings()
            preferred = settings["campus_ssid"]
            status = _refresh_wifi_cache(force=True)
            now = time.time()

            if _is_non_campus_wifi_active(status) or _is_adapter_busy(status):
                continue

            if settings["keep_alive"] and (now - last_keepalive >= 55):
                last_keepalive = now
                cred = _active_wifi_cred()
                if not cred.get("username") or not cred.get("password"):
                    continue
                if status["state"] == "connected" and status["on_campus"]:
                    if not send_portal_keepalive(cred["username"], status.get("connected_ssid", "")):
                        fresh = _refresh_wifi_cache(force=True)
                        if fresh["state"] == "login_needed" and not _is_non_campus_wifi_active(fresh):
                            target = _resolve_target_ssid(fresh, preferred)
                            force_sw = (preferred in CAMPUS_SSIDS and canonical_ssid(fresh.get("connected_ssid", "")) != preferred)
                            _connect_wifi_serialized(target_ssid=target, force_switch=force_sw)
                elif status["state"] == "login_needed":
                    target = _resolve_target_ssid(status, preferred)
                    force_sw = (preferred in CAMPUS_SSIDS and canonical_ssid(status.get("connected_ssid", "")) != preferred)
                    _connect_wifi_serialized(target_ssid=target, force_switch=force_sw)

            # Gentle Auto-Switch: only when set to Auto, on campus, connected, at most every 10 minutes
            if settings["auto_switch"] and preferred == "Auto" and (now - last_speed_check >= 600):
                last_speed_check = now
                if now - wifi_session["last_switch_ts"] < 600 or not status["on_campus"] or status["state"] != "connected":
                    continue
                if not switch_lock.acquire(blocking=False):
                    continue
                try:
                    wifi_session["switching"] = True
                    cred = _active_wifi_cred()
                    result = smart_switch_by_speed(
                        cred["username"], cred["password"],
                        preferred_net=preferred, min_speed_mbps=settings["min_speed_mbps"], force_compare=False,
                    )
                    if result.get("mbps", 0) > 0:
                        wifi_session["last_speed_mbps"] = result["mbps"]
                    if result["switched"]:
                        wifi_session["last_switch_ts"] = time.time()
                        wifi_session["last_switch_note"] = result["message"]
                        _mark_connected_fast(result["active_network"])
                    elif result.get("mbps", 0) > 0 and result["mbps"] < settings["min_speed_mbps"]:
                        wifi_session["last_switch_ts"] = time.time()
                        wifi_session["last_switch_note"] = result["message"]
                finally:
                    wifi_session["switching"] = False
                    switch_lock.release()
        except Exception:
            pass


# ---------------- Account-Isolated & 2FA-Aware WebView2 Mail Agent ----------------

def _get_mail_login_url(email_override=None):
    email_addr = (email_override if email_override is not None else _active_mail_email()).strip()
    cont = quote("https://mail.google.com/mail/u/0/#inbox", safe="")
    if email_addr:
        return f"https://accounts.google.com/ServiceLogin?service=mail&Email={quote(email_addr)}&continue={cont}"
    return f"https://accounts.google.com/ServiceLogin?service=mail&continue={cont}"


def _get_mail_logout_then_login_url(email_override=None):
    return f"https://accounts.google.com/Logout?continue={quote(_get_mail_login_url(email_override=email_override), safe='')}"


def _get_mail_agent_url(email_override=None):
    email_addr = (email_override if email_override is not None else _active_mail_email()).strip()
    if email_addr:
        return f"https://mail.google.com/mail/u/?authuser={quote(email_addr)}#inbox"
    base = (get_daily_mail_cache().get("gmail_base") or "https://mail.google.com/mail/u/0/").rstrip("/")
    return f"{base}/#inbox"


def _is_login_or_landing_url(url):
    low = (url or "").lower()
    return "accounts.google.com" in low or "workspace.google.com" in low or "/gmail/about" in low


def _hide_agent_quietly(win):
    try:
        win.hide()
    except Exception:
        pass


def _show_agent_front(win):
    cx, cy = _center_coords()
    try:
        win.restore()
        win.move(cx, cy)
        win.show()
        win.on_top = True
        time.sleep(0.08)
        win.on_top = False
    except Exception:
        pass


def _reset_mail_agent_session(clear_cache_file=False, force_logout=False):
    set_agent_signed_in(False)
    if force_logout:
        set_setting("mail_force_logout", "1")
    mw = _mail_agent_state.get("win")
    _mail_agent_state["win"] = None
    if mw is not None:
        try:
            mw.destroy()
        except Exception:
            pass
    if clear_cache_file:
        _wipe_service_cache_files(("*mail*.json",))


def _get_gmail_active_email_js():
    return r"""
    (function() {
        const re = /([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})/;
        const mTitle = (document.title || "").match(re);
        if (mTitle) return mTitle[1].toLowerCase();
        const acct = document.querySelector('a[aria-label*="Google Account"], a[aria-label*="@"], [data-email]');
        if (acct) {
            const raw = acct.getAttribute('data-email') || acct.getAttribute('aria-label') || "";
            const m = raw.match(re);
            if (m) return m[1].toLowerCase();
        }
        return "";
    })()
    """


def _build_gmail_state_and_email_js():
    st_expr = build_gmail_state_js().strip().rstrip(";")
    em_expr = _get_gmail_active_email_js().strip().rstrip(";")
    return (
        "(function(){try{"
        f"const s=({st_expr});"
        f"const e=({em_expr});"
        "return JSON.stringify({state:s,email:e});"
        "}catch(err){return '';}})();"
    )


def _build_gmail_login_js(email_addr, password):
    return f"""
    (function() {{
        const href = (window.location.href || "").toLowerCase();
        if (!href.includes("accounts.google.com")) return "not_google_login";
        const isVis = (el) => !!(el && (el.offsetWidth || el.offsetHeight));
        const nativeSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
        const setVal = (el, val) => {{
            el.focus();
            if (nativeSetter) nativeSetter.call(el, val);
            else el.value = val;
            el.dispatchEvent(new Event("input", {{ bubbles: true }}));
            el.dispatchEvent(new Event("change", {{ bubbles: true }}));
        }};
        const email = {json.dumps(email_addr or "")};
        const pass = {json.dumps(password or "")};

        const p = document.querySelector('input[type="password"][name="Passwd"], input[type="password"]');
        if (pass && isVis(p) && !p.dataset.hubFilled) {{
            p.dataset.hubFilled = "1"; setVal(p, pass);
            const b = document.querySelector('#passwordNext button, #passwordNext');
            if (b) setTimeout(() => b.click(), 140);
            return "pass_submitted";
        }}

        const u = document.querySelector('input[type="email"]#identifierId, input[type="email"]');
        if (email && isVis(u) && !u.dataset.hubFilled) {{
            u.dataset.hubFilled = "1"; setVal(u, email);
            const b = document.querySelector('#identifierNext button, #identifierNext');
            if (b) setTimeout(() => b.click(), 140);
            return "email_submitted";
        }}

        if (email && !window.__hubGmailChooserClicked) {{
            const items = document.querySelectorAll('[data-identifier], li[role="link"]');
            for (const it of items) {{
                const idAttr = (it.getAttribute('data-identifier') || "").toLowerCase();
                if (idAttr && idAttr === email.toLowerCase()) {{
                    window.__hubGmailChooserClicked = true;
                    it.click();
                    return "chooser_matched";
                }}
            }}
            const other = document.querySelector('#other, div[role="link"][data-profileindex="-1"]');
            if (other && isVis(other)) {{
                window.__hubGmailChooserClicked = true;
                other.click();
                return "chooser_other";
            }}
        }}
        return "idle";
    }})();
    """


def _build_gmail_login_step_js(email_addr, password):
    login_expr = _build_gmail_login_js(email_addr, password).strip().rstrip(";")
    return f"""
    (function() {{
        const href = (window.location.href || "").toLowerCase();
        if (!href.includes("accounts.google.com")) return JSON.stringify({{kind: "not_google"}});
        const nodes = document.querySelectorAll('[aria-live="assertive"], .o6cuMc, .OyEIQ, div[jsname="B34EJ"]');
        for (const n of nodes) {{
            if (!n || !(n.offsetWidth || n.offsetHeight)) continue;
            const txt = (n.textContent || "").trim();
            const low = txt.toLowerCase();
            if (low.includes("wrong password") || low.includes("couldn't find your google account") || low.includes("couldn’t find your google account") || low.includes("enter a valid email")) {{
                return JSON.stringify({{kind: "auth_error", error: txt}});
            }}
        }}
        const isChallenge = !href.includes("/challenge/pwd") && !href.includes("/identifier") && (href.includes("/challenge/") || href.includes("/speedbump") || href.includes("/interstitials"));
        const bodyLow = ((document.body && document.body.innerText) || "").toLowerCase();
        if (isChallenge || bodyLow.includes("2-step verification") || bodyLow.includes("check your phone") || bodyLow.includes("tap yes") || bodyLow.includes("verify it's you") || bodyLow.includes("verify it’s you") || bodyLow.includes("enter the code") || bodyLow.includes("verification code") || bodyLow.includes("google authenticator") || bodyLow.includes("use your passkey")) {{
            return JSON.stringify({{kind: "needs_2fa"}});
        }}
        const act = ({login_expr});
        return JSON.stringify({{kind: "login", action: act}});
    }})();
    """


def _is_gmail_loading_js():
    return r"""
    (function() {
        const el = document.querySelector('.v1, div[role="alert"] .vh');
        if (!el) return false;
        const txt = (el.textContent || "").toLowerCase();
        return !!(el.offsetWidth || el.offsetHeight) && (txt.includes("loading") || txt.includes("working"));
    })();
    """


def _ensure_mail_agent_window(allow_popup=False, cred_override=None):
    if webview is None or WEB_MODE or _RUNTIME_WEB_FALLBACK["active"]:
        return None, {"status": "no_webview", "href": ""}, False
    win = _mail_agent_state["win"]
    is_fresh = False
    cred = cred_override if cred_override is not None else get_cred("mail")
    mail_u = (cred.get("username") or "").strip().lower()
    mail_p = cred.get("password") or ""
    if mail_p == "agent_session":
        mail_p = ""

    force_logout = get_setting("mail_force_logout", "") == "1"
    start_url = _get_mail_logout_then_login_url(email_override=mail_u) if force_logout else _get_mail_agent_url(email_override=mail_u)
    if force_logout:
        set_setting("mail_force_logout", "0")

    if win is None:
        is_fresh = True
        loaded_evt = threading.Event()
        win = webview.create_window(MAIL_AGENT_TITLE, start_url, width=1020, height=700, minimized=True, focus=False)
        _mail_agent_state["win"] = win
        win.events.closed += lambda: _mail_agent_state.__setitem__("win", None)
        win.events.loaded += lambda: (_optimize_webview_performance(win), loaded_evt.set())
        loaded_evt.wait(timeout=1.5)
    elif force_logout:
        try:
            win.load_url(start_url)
        except Exception:
            pass

    state = {"status": "loading", "href": ""}
    state_and_email_js = _build_gmail_state_and_email_js()
    has_creds = bool(mail_u or mail_p)
    login_step_js = _build_gmail_login_step_js(mail_u, mail_p)

    deadline = time.time() + (22.0 if (is_fresh or force_logout) else 12.0)
    login_wait = 3.5 if has_creds else 0.4
    login_detected_at = 0.0
    redirected_landing = False
    switched_account = False

    while time.time() < deadline:
        if _mail_agent_state["win"] is None:
            return None, {"status": "closed", "href": ""}, is_fresh
        cur_url = ""
        try:
            cur_url = win.get_current_url() or ""
        except Exception:
            pass
        if cur_url:
            state["href"] = cur_url
        low_url = cur_url.lower()

        if _is_login_or_landing_url(low_url):
            if not redirected_landing and ("workspace.google.com" in low_url or "/gmail/about" in low_url):
                redirected_landing = True
                try:
                    win.load_url(_get_mail_login_url(email_override=mail_u))
                except Exception:
                    pass
                time.sleep(0.4)
                continue

            if login_detected_at == 0.0:
                login_detected_at = time.time()

            if "accounts.google.com" in low_url:
                try:
                    step_raw = _eval_js_safe(win, login_step_js, timeout=3.0)
                    step = json.loads(step_raw) if isinstance(step_raw, str) and step_raw.startswith("{") else (step_raw or {})
                    if step.get("kind") == "auth_error":
                        state = {"status": "auth_error", "href": cur_url, "error": str(step.get("error") or "")}
                        break
                    if step.get("kind") == "needs_2fa":
                        state = {"status": "needs_2fa", "href": cur_url}
                        break
                    if step.get("action") in ("email_submitted", "pass_submitted", "chooser_matched", "chooser_other"):
                        deadline = max(deadline, time.time() + 8.0)
                except Exception:
                    pass

            if time.time() - login_detected_at >= login_wait:
                state = {"status": "login", "href": cur_url}
                break
            time.sleep(0.4)
            continue

        try:
            raw = _eval_js_safe(win, state_and_email_js, timeout=3.0)
            if raw:
                bundle = json.loads(raw) if isinstance(raw, str) else raw
                st_raw = bundle.get("state")
                st = json.loads(st_raw) if isinstance(st_raw, str) else (st_raw or {})
                if st.get("status") == "ready":
                    active_addr = (bundle.get("email") or "").strip().lower()
                    if mail_u and active_addr and active_addr != mail_u:
                        if not switched_account:
                            switched_account = True
                            set_agent_signed_in(False)
                            _wipe_service_cache_files(("*mail*.json",))
                            try:
                                win.load_url(_get_mail_logout_then_login_url(email_override=mail_u))
                            except Exception:
                                pass
                            login_detected_at = 0.0
                            deadline = time.time() + 14.0
                            time.sleep(0.5)
                            continue
                        state = {"status": "needs_2fa", "href": cur_url}
                        break
                    state = st
                    break
        except Exception:
            pass
        time.sleep(0.14)

    if state.get("status") == "loading" and _is_login_or_landing_url(state.get("href", "")):
        state = {"status": "login", "href": state.get("href", "")}

    if state.get("status") == "auth_error":
        set_agent_signed_in(False)
        _hide_agent_quietly(win)
    elif state.get("status") == "needs_2fa":
        set_agent_signed_in(False)
        _show_agent_front(win)
        _start_mail_login_watcher()
    elif state.get("status") == "login":
        set_agent_signed_in(False)
        if allow_popup:
            _show_agent_front(win)
            _start_mail_login_watcher()
        else:
            _hide_agent_quietly(win)
    elif state.get("status") == "ready":
        set_agent_signed_in(True, state.get("base", ""))
    return win, state, is_fresh


def _start_mail_login_watcher():
    if _mail_agent_state["watcher_active"]:
        return
    _mail_agent_state["watcher_active"] = True

    def _watch():
        try:
            state_and_email_js = _build_gmail_state_and_email_js()
            cred = get_cred("mail")
            mail_u = (cred.get("username") or "").strip().lower()
            mail_p = cred.get("password") or ""
            if mail_p == "agent_session":
                mail_p = ""
            login_js = _build_gmail_login_js(mail_u, mail_p) if (mail_u or mail_p) else ""

            deadline = time.time() + 300.0
            while time.time() < deadline:
                win = _mail_agent_state["win"]
                if win is None:
                    return
                try:
                    cur_url = (win.get_current_url() or "").lower()
                    if login_js and "accounts.google.com" in cur_url and "/challenge/" not in cur_url:
                        _eval_js_safe(win, login_js, timeout=3.0)
                    elif "mail.google.com/mail/" in cur_url:
                        raw = _eval_js_safe(win, state_and_email_js, timeout=3.0)
                        if raw:
                            bundle = json.loads(raw) if isinstance(raw, str) else raw
                            st_raw = bundle.get("state")
                            st = json.loads(st_raw) if isinstance(st_raw, str) else (st_raw or {})
                            active_addr = (bundle.get("email") or "").strip().lower()
                            if st.get("status") == "ready" and (not mail_u or not active_addr or active_addr == mail_u):
                                time.sleep(0.5)
                                run_mail_agent_sync(allow_popup=False, trigger_refresh=False)
                                return
                except Exception:
                    pass
                time.sleep(0.6)
        finally:
            _mail_agent_state["watcher_active"] = False

    threading.Thread(target=_watch, daemon=True).start()


_imap_needs_webview_emails = set()


def run_mail_agent_sync(allow_popup=False, trigger_refresh=True, cred_override=None):
    saved = _clean_saved_status()
    cached = _safe_mail_cache(saved=saved)
    if cred_override is None and not saved.get("mail"):
        return {"ok": False, "message": "Save College Mail credentials first.", "data": cached}
    if not _mail_agent_lock.acquire(blocking=False):
        return {"ok": False, "message": "Mail Agent sync already running...", "data": cached}

    win = None
    keep_visible = False
    try:
        cred = cred_override if cred_override is not None else get_cred("mail")
        mail_u = (cred.get("username") or "").strip().lower()
        mail_p = cred.get("password") or ""
        no_webview = (webview is None or WEB_MODE or _RUNTIME_WEB_FALLBACK["active"])
        try_imap = bool(mail_u and mail_p and mail_p != "agent_session") and (
            no_webview or IS_LINUX or (mail_u not in _imap_needs_webview_emails)
        )
        if try_imap:
            imap_res = sync_mail_imap(mail_u, mail_p)
            if imap_res.get("ok"):
                _imap_needs_webview_emails.discard(mail_u)
                return imap_res
            if imap_res.get("needs_app_pw"):
                _imap_needs_webview_emails.add(mail_u)
            if no_webview:
                if imap_res.get("needs_app_pw"):
                    return {"ok": False, "needs_login": True, "message": imap_res.get("message", ""), "data": cached}
                return {"ok": False, "message": imap_res.get("message", "Mail sync unavailable in browser mode."), "data": cached}

        win, state, is_fresh = _ensure_mail_agent_window(allow_popup=allow_popup, cred_override=cred_override)
        if state.get("status") == "no_webview":
            return {"ok": False, "message": "Install WebKitGTK (`sudo apt install python3-gi gir1.2-webkit2-4.1`) or use a Google App Password for IMAP Mail sync.", "data": cached}
        if state.get("status") == "auth_error":
            return {"ok": False, "auth_error": True, "service": "mail", "service_label": SERVICE_LABELS["mail"], "message": "The username or password for College Mail is wrong.", "data": cached}
        if state.get("status") == "needs_2fa":
            keep_visible = True
            return {"ok": False, "needs_login": True, "needs_2fa": True, "message": "Approve Google 2FA on your phone in the opened window — Mail will sync & hide automatically.", "data": cached}
        if state.get("status") == "login":
            keep_visible = bool(allow_popup)
            return {"ok": False, "needs_login": True, "message": "Complete Google sign-in in the opened window — Mail will sync automatically." if allow_popup else "Click Sync on College Mail once to complete Google verification.", "data": cached}
        if win is None or state.get("status") != "ready":
            seen_url = (state.get("href") or "blank")[:60]
            save_mail_debug({"error": "not_ready", "state": state})
            return {"ok": False, "message": f"Mail Agent timed out ({seen_url}). Try Sync again.", "data": cached}

        if trigger_refresh and not is_fresh:
            try:
                _eval_js_safe(win, build_gmail_refresh_js(), timeout=3.0)
                time.sleep(0.22)
                load_js = _is_gmail_loading_js()
                wait_until = time.time() + 0.85
                while time.time() < wait_until:
                    if not _eval_js_safe(win, load_js, timeout=2.0):
                        break
                    time.sleep(0.12)
            except Exception:
                pass

        scraped = None
        scrape_js = build_gmail_scrape_js()
        for _ in range(6):
            try:
                raw = _eval_js_safe(win, scrape_js, timeout=3.5)
                if raw:
                    scraped = json.loads(raw) if isinstance(raw, str) else raw
                    if scraped.get("rows"):
                        break
            except Exception:
                pass
            time.sleep(0.12)

        rows = (scraped or {}).get("rows", [])
        gmail_base = (scraped or {}).get("base") or state.get("base") or "https://mail.google.com/mail/u/0/"
        if not rows:
            save_mail_debug({"error": "zero_rows", "state": state, "scraped": scraped})
            return {"ok": False, "message": "Gmail loaded, but 0 inbox rows were readable. Click Sync once more.", "data": cached}

        fresh = ingest_scraped_mails(rows, gmail_base=gmail_base)
        msg = f"Synced {len(rows)} inbox rows • 0 today, {fresh['yesterday_count']} yesterday." if fresh["today_count"] == 0 else f"Mail Agent synced • {fresh['today_count']} today ({fresh['unread_count']} unread)"
        return {"ok": True, "message": msg, "data": fresh}
    except Exception as e:
        save_mail_debug({"error": str(e)})
        return {"ok": False, "message": f"Mail Agent error: {str(e)[:110]}", "data": cached}
    finally:
        if win is not None and not keep_visible:
            _hide_agent_quietly(win)
        _mail_agent_lock.release()


def run_mail_agent_fetch_body(uid, legacy_id="", subject=""):
    if not _clean_saved_status().get("mail"):
        return {"ok": False, "message": "Save College Mail credentials first."}
    cache_now = get_daily_mail_cache()
    for bucket in ("today_items", "yesterday_items"):
        for it in cache_now.get(bucket, []):
            if str(it.get("uid")) == str(uid) and it.get("body_loaded") and it.get("body_text"):
                return {"ok": True, "item": it, "data": cache_now}
    if webview is None or WEB_MODE or _RUNTIME_WEB_FALLBACK["active"]:
        return {"ok": False, "message": "Click Go to Mail ↗ to open this message in Gmail."}
    if not _mail_agent_lock.acquire(timeout=8.0):
        return {"ok": False, "message": "Mail Agent is busy syncing. Try again in a moment."}
    win = None
    keep_visible = False
    try:
        win, state, _ = _ensure_mail_agent_window(allow_popup=True)
        if state.get("status") == "auth_error":
            return {"ok": False, "auth_error": True, "service": "mail", "service_label": SERVICE_LABELS["mail"], "message": "The username or password for College Mail is wrong."}
        if state.get("status") in ("login", "needs_2fa"):
            keep_visible = True
            return {"ok": False, "needs_login": True, "message": "Approve Google sign-in / 2FA in the opened window first."}
        if win is None or state.get("status") != "ready":
            return {"ok": False, "message": "Could not load full email from Mail Agent."}

        nav_js = f"window.location.hash = {json.dumps('#inbox/' + legacy_id)};" if legacy_id else f"window.location.hash = {json.dumps('#search/' + quote(subject))};"
        _eval_js_safe(win, nav_js, timeout=3.0)
        read_js = build_gmail_read_body_js()
        parsed = None
        for _ in range(16):
            time.sleep(0.18)
            try:
                raw = _eval_js_safe(win, read_js, timeout=3.0)
                if raw:
                    parsed = json.loads(raw) if isinstance(raw, str) else raw
                    if parsed and parsed.get("body_text"):
                        break
            except Exception:
                pass
        try:
            _eval_js_safe(win, "window.location.hash = '#inbox';", timeout=2.0)
        except Exception:
            pass
        if not parsed or not parsed.get("body_text"):
            return {"ok": False, "message": "Could not read message body. Click Go to Mail to view in Gmail."}
        item, fresh = update_mail_full_body(uid, parsed.get("body_text", ""), html_links=parsed.get("links", []), attachments=parsed.get("attachments", []))
        return {"ok": True, "item": item, "data": fresh}
    except Exception as e:
        return {"ok": False, "message": f"Body load error: {str(e)[:100]}"}
    finally:
        if win is not None and not keep_visible:
            _hide_agent_quietly(win)
        _mail_agent_lock.release()


def mail_agent_worker():
    """Lazy background refresher — never spawns a second Chromium process during laptop boot."""
    while True:
        time.sleep(300)
        try:
            if _mail_agent_state["win"] is None or not _clean_saved_status().get("mail"):
                continue
            cache = get_daily_mail_cache()
            if cache.get("agent_signed_in") and _fast_tls_reachable(timeout=0.5):
                run_mail_agent_sync(allow_popup=False, trigger_refresh=True)
        except Exception:
            pass


# ---------------- Interactive Portal Helpers ----------------

_portal_windows_lock = threading.Lock()
_portal_windows = {"fedena": None, "lms": None}


def _optimize_webview_performance(win):
    """Detaches unused pywebview per-request WebResourceRequested hooks to prevent UI-thread lag."""
    try:
        native = getattr(win, "native", None)
        browser = getattr(native, "browser", None)
        wv = getattr(browser, "webview", None)
        if wv is None or getattr(browser, "_hub_optimized", False):
            return

        def _apply():
            try:
                core = wv.CoreWebView2
                if core is None:
                    return
                browser._hub_optimized = True
                try:
                    core.WebResourceRequested -= browser.on_web_resource_request
                except Exception:
                    pass
                try:
                    core.WebResourceResponseReceived -= browser.on_web_resource_response
                except Exception:
                    pass
                try:
                    from Microsoft.Web.WebView2.Core import CoreWebView2WebResourceContext
                    core.RemoveWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All)
                except Exception:
                    pass
            except Exception:
                pass

        from System import Action
        if wv.InvokeRequired:
            wv.Invoke(Action(_apply))
        else:
            _apply()
    except Exception:
        pass


def _inject_cookies_into_webview(win, cookies, fallback_domain):
    """Copies authenticated HTTP session cookies into Edge WebView2 so portals skip the login page."""
    if not cookies:
        return
    try:
        native = getattr(win, "native", None)
        browser = getattr(native, "browser", None)
        wv = getattr(browser, "webview", None)
        if wv is None:
            return

        def _apply():
            try:
                core = wv.CoreWebView2
                if core is None:
                    return
                mgr = core.CookieManager
                for c in cookies:
                    dom = (c.domain or fallback_domain).lstrip(".")
                    path = c.path or "/"
                    ck = mgr.CreateCookie(str(c.name), str(c.value or ""), dom, path)
                    ck.IsSecure = bool(c.secure)
                    mgr.AddOrUpdateCookie(ck)
            except Exception:
                pass

        from System import Action
        if wv.InvokeRequired:
            wv.Invoke(Action(_apply))
        else:
            _apply()
    except Exception:
        pass


def _bring_window_front(win):
    for fn in (win.restore, win.show):
        try:
            fn()
        except Exception:
            pass
    try:
        win.on_top = True
        time.sleep(0.06)
        win.on_top = False
    except Exception:
        pass


def _build_fedena_login_js(username, password):
    return f"""
    (function() {{
        const p = document.querySelector('#user_password, input[name="user[password]"], input[type="password"]');
        if (!p) {{
            sessionStorage.removeItem('__hub_fedena_attempts');
            return "not_login_page";
        }}
        const form = p.closest('form');
        const u = (form && form.querySelector('#user_username, input[name="user[username]"], input[type="text"]'))
               || document.querySelector('#user_username, input[name="user[username]"]');
        if (!u) return "not_login_page";

        const attempts = parseInt(sessionStorage.getItem('__hub_fedena_attempts') || "0", 10);
        const errEl = document.querySelector('#error, .errorExplanation, .flash_msg, .alert-danger');
        if (attempts >= 1 && (errEl || attempts >= 2)) return "auth_error";
        if (window.__hubFedenaLoginSent) return "already_sent";

        window.__hubFedenaLoginSent = true;
        sessionStorage.setItem('__hub_fedena_attempts', String(attempts + 1));
        const setVal = (el, val) => {{
            el.focus();
            el.value = val;
            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
        }};
        setVal(u, {json.dumps(username)});
        setVal(p, {json.dumps(password)});
        const btn = form && form.querySelector('input[type="submit"], button[type="submit"], .submit');
        setTimeout(() => {{
            if (btn && !btn.disabled) btn.click();
            else if (form) form.submit();
        }}, 60);
        return "submitted";
    }})();
    """


def _open_portal_window(key, title, target_url, fallback_domain, width, height, get_cookies_fn, login_js, after_load_js=None, after_load_cb=None):
    if webview is None or WEB_MODE or _RUNTIME_WEB_FALLBACK["active"]:
        webbrowser.open(target_url)
        return None
    with _portal_windows_lock:
        existing = _portal_windows.get(key)
        if existing is not None:
            entry = existing
            win = entry["win"]
            entry["login_js"] = login_js
            entry["after_load_js"] = after_load_js
            entry["after_load_cb"] = after_load_cb

            def _reuse():
                _optimize_webview_performance(win)
                _inject_cookies_into_webview(win, get_cookies_fn(), fallback_domain)
                _bring_window_front(win)
                try:
                    win.load_url(target_url)
                except Exception:
                    pass

            threading.Thread(target=_reuse, daemon=True).start()
            return win

        placeholder = (
            "<!doctype html><html><body style='margin:0;background:#08090c;color:#a1a1aa;"
            "font-family:Segoe UI,sans-serif;display:flex;align-items:center;justify-content:center;"
            f"height:100vh;font-size:14px'>Opening {title}...</body></html>"
        )
        win = webview.create_window(title, html=placeholder, width=width, height=height, background_color="#08090c")
        entry = {
            "win": win,
            "booted": False,
            "lock": threading.Lock(),
            "login_js": login_js,
            "after_load_js": after_load_js,
            "after_load_cb": after_load_cb,
        }
        _portal_windows[key] = entry

        def on_closed():
            with _portal_windows_lock:
                if _portal_windows.get(key) is entry:
                    _portal_windows[key] = None

        def on_loaded():
            def _worker():
                if not entry["lock"].acquire(blocking=False):
                    return
                try:
                    if not entry["booted"]:
                        entry["booted"] = True
                        _optimize_webview_performance(win)
                        _inject_cookies_into_webview(win, get_cookies_fn(), fallback_domain)
                        try:
                            win.load_url(target_url)
                        except Exception:
                            pass
                        return

                    time.sleep(0.18)
                    try:
                        res = _eval_js_safe(win, entry["login_js"], timeout=3.5)
                        if res in ("submitted", "auth_error", "already_sent"):
                            return
                    except Exception:
                        pass

                    if entry["after_load_js"]:
                        try:
                            _eval_js_safe(win, entry["after_load_js"], timeout=3.0)
                        except Exception:
                            pass
                    if entry["after_load_cb"]:
                        try:
                            entry["after_load_cb"](win)
                        except Exception:
                            pass
                finally:
                    entry["lock"].release()

            threading.Thread(target=_worker, daemon=True).start()

        win.events.closed += on_closed
        win.events.loaded += on_loaded
        return win


def _open_fedena_interactive_window(cred):
    scrape_js = build_scrape_js()

    def _after_fedena(win):
        raw = _eval_js_safe(win, scrape_js, timeout=3.5)
        if raw:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            if parsed and parsed.get("subjects"):
                parsed["last_synced"] = datetime.now().strftime("%I:%M %p").lstrip("0")
                save_fedena_cache(parsed)

    return _open_portal_window(
        key="fedena",
        title="Fedena Portal",
        target_url="https://fedena.rajagiri.edu/",
        fallback_domain="fedena.rajagiri.edu",
        width=1100,
        height=750,
        get_cookies_fn=lambda: get_fedena_session_cookies(cred.get("username", "")),
        login_js=_build_fedena_login_js(cred["username"], cred["password"]),
        after_load_cb=_after_fedena,
    )


def _open_moodle_interactive_window(cred, target_url=MOODLE_MY_URL):
    return _open_portal_window(
        key="lms",
        title="Moodle LMS",
        target_url=target_url,
        fallback_domain="lms.rajagiri.edu",
        width=1150,
        height=760,
        get_cookies_fn=lambda: get_moodle_session_cookies(cred.get("username", "")),
        login_js=build_moodle_login_js(cred["username"], cred["password"]),
        after_load_js=build_moodle_fix_js(),
    )


# ---------------- Fast Non-Blocking Auto-Sync Orchestrator ----------------

def _set_startup_step(name, status, message="", auth_error=False):
    with _startup_sync_lock:
        _startup_sync_state["steps"][name] = status
        if message:
            _startup_sync_state["messages"][name] = message
        if auth_error:
            _startup_sync_state["auth_errors"][name] = message or f"The username or password for {SERVICE_LABELS.get(name, name)} is wrong."


_snapshot_payload_cache = {"ts": 0.0, "running": None, "data": None}


def _get_startup_sync_snapshot():
    saved = _clean_saved_status()
    with _startup_sync_lock:
        snap = {
            "ok": True,
            "running": _startup_sync_state["running"],
            "loader_ready": _startup_sync_state["loader_ready"],
            "completed_ts": _startup_sync_state["completed_ts"],
            "steps": dict(_startup_sync_state["steps"]),
            "messages": dict(_startup_sync_state["messages"]),
            "auth_errors": dict(_startup_sync_state["auth_errors"]),
        }
    now = time.time()
    if snap["running"] and _snapshot_payload_cache["data"] is not None and (now - _snapshot_payload_cache["ts"] < 0.75):
        snap.update(_snapshot_payload_cache["data"])
        return snap
    moodle_data = _safe_moodle_cache(saved=saved)
    payload = {
        "fedena": _safe_fedena_cache(saved=saved),
        "moodle": moodle_data,
        "calendar": _calendar_with_moodle(moodle_data, saved=saved),
        "mail": _safe_mail_cache(saved=saved),
    }
    _snapshot_payload_cache.update({"ts": now, "data": payload})
    snap.update(payload)
    return snap


def start_startup_sync(force=False, allow_mail_popup=False, target_services=None, wifi_creds_changed=False):
    saved = _clean_saved_status()
    if not saved.get("wifi"):
        return False
    targets = {k for k in (VAULT_SERVICES if target_services is None else target_services) if k in VAULT_SERVICES and saved.get(k)}
    if not targets:
        return False

    # Avoid spawning a second heavy Chromium process on cold boot; sync Mail immediately only when explicitly requested or already warm
    run_mail_now = ("mail" in targets) and (force or _mail_agent_state["win"] is not None)

    now = time.time()
    with _startup_sync_lock:
        if _startup_sync_state["running"]:
            return False
        if not force and (now - _startup_sync_state["completed_ts"] < _STARTUP_SYNC_COOLDOWN):
            return False
        _startup_sync_state["running"] = True
        _startup_sync_state["loader_ready"] = False
        _startup_sync_state["started_ts"] = now
        _startup_sync_state["steps"] = {
            "wifi": "syncing",
            "fedena": "queued" if "fedena" in targets else "skipped",
            "moodle": "queued" if "lms" in targets else "skipped",
            "mail": "queued" if run_mail_now else "skipped",
        }
        _startup_sync_state["messages"] = {}
        _startup_sync_state["auth_errors"] = {}

    def _orchestrate():
        try:
            wifi_ok = False
            with wifi_lock:
                cached_w = dict(wifi_status_cache)

            if not wifi_creds_changed and (
                (cached_w.get("state") == "connected" and (time.time() - cached_w.get("updated_at", 0.0)) < 60.0)
                or _fast_tls_reachable(timeout=0.55)
            ):
                wifi_ok = True
                _set_startup_step("wifi", "done", "Online")
                _trigger_async_wifi_refresh(force=False)
            else:
                wifi_session["manual_disconnect"] = False
                preferred = _clean_settings()["campus_ssid"]
                if wifi_creds_changed:
                    ok_w, msg_w, _ = _connect_wifi_serialized(target_ssid=preferred, force_switch=(preferred in CAMPUS_SSIDS))
                    if ok_w:
                        wifi_ok = True
                        _set_startup_step("wifi", "done", msg_w or "Connected")
                    elif _is_auth_failure(msg_w):
                        _set_startup_step("wifi", "auth_error", "The username or password for Rajagiri Wi-Fi is wrong.", auth_error=True)
                    else:
                        wifi_ok = _fast_tls_reachable(timeout=0.55)
                        _set_startup_step("wifi", "done" if wifi_ok else "offline", msg_w or "Offline")
                        _trigger_async_wifi_refresh(force=True)
                else:
                    ok_w, msg_w = ensure_internet(fast=True, try_portal_login=True)
                    if ok_w:
                        wifi_ok = True
                        _set_startup_step("wifi", "done", "Online")
                    elif _is_auth_failure(msg_w):
                        _set_startup_step("wifi", "auth_error", "The username or password for Rajagiri Wi-Fi is wrong.", auth_error=True)
                    else:
                        _set_startup_step("wifi", "offline", msg_w or "Offline")

            if not wifi_ok:
                for k, svc in (("fedena", "fedena"), ("moodle", "lms"), ("mail", "mail")):
                    if svc in targets:
                        _set_startup_step(k, "skipped", "Connect to Wi-Fi first")
                return

            def _sync_fedena_task():
                cred = get_cred("fedena")
                if not cred.get("username") or not cred.get("password"):
                    _set_startup_step("fedena", "skipped")
                    return
                if not fedena_sync_lock.acquire(blocking=False):
                    _set_startup_step("fedena", "done")
                    return
                _set_startup_step("fedena", "syncing")
                try:
                    res = sync_fedena_http(cred["username"], cred["password"])
                    msg = res.get("message", "")
                    if res.get("ok"):
                        _set_startup_step("fedena", "done", msg or "Synced")
                    elif _is_2fa_challenge(msg):
                        _open_fedena_interactive_window(cred)
                        _set_startup_step("fedena", "needs_login", "Complete Fedena 2FA in the opened window.")
                    elif _is_auth_failure(msg):
                        _set_startup_step("fedena", "auth_error", "The username or password for Fedena ERP is wrong.", auth_error=True)
                    else:
                        _set_startup_step("fedena", "error", msg or "Sync failed")
                except Exception as e:
                    _set_startup_step("fedena", "error", str(e)[:80])
                finally:
                    fedena_sync_lock.release()

            def _sync_moodle_task():
                cred = get_cred("lms")
                if not cred.get("username") or not cred.get("password"):
                    _set_startup_step("moodle", "skipped")
                    return
                if not moodle_sync_lock.acquire(blocking=False):
                    _set_startup_step("moodle", "done")
                    return
                _set_startup_step("moodle", "syncing")
                try:
                    res = sync_moodle_http(cred["username"], cred["password"], course_filter=_moodle_filter_mode())
                    msg = res.get("message", "")
                    if res.get("ok"):
                        _set_startup_step("moodle", "done", msg or "Synced")
                    elif _is_2fa_challenge(msg):
                        _open_moodle_interactive_window(cred)
                        _set_startup_step("moodle", "needs_login", "Complete Moodle 2FA in the opened window.")
                    elif _is_auth_failure(msg):
                        _set_startup_step("moodle", "auth_error", "The username or password for Moodle LMS is wrong.", auth_error=True)
                    else:
                        _set_startup_step("moodle", "error", msg or "Sync failed")
                except Exception as e:
                    _set_startup_step("moodle", "error", str(e)[:80])
                finally:
                    moodle_sync_lock.release()

            def _sync_mail_task():
                _set_startup_step("mail", "syncing")
                try:
                    res = run_mail_agent_sync(allow_popup=allow_mail_popup, trigger_refresh=True)
                    if res.get("auth_error"):
                        _set_startup_step("mail", "auth_error", "The username or password for College Mail is wrong.", auth_error=True)
                    elif res.get("needs_2fa") or res.get("needs_login"):
                        _set_startup_step("mail", "needs_login", res.get("message", ""))
                    elif res.get("ok"):
                        _set_startup_step("mail", "done", res.get("message", "Synced"))
                    else:
                        _set_startup_step("mail", "error", res.get("message", "Sync failed"))
                except Exception as e:
                    _set_startup_step("mail", "error", str(e)[:80])

            fast_threads = []
            if "fedena" in targets:
                fast_threads.append(threading.Thread(target=_sync_fedena_task, daemon=True))
            if "lms" in targets:
                fast_threads.append(threading.Thread(target=_sync_moodle_task, daemon=True))
            mail_thread = threading.Thread(target=_sync_mail_task, daemon=True) if run_mail_now else None

            for t in fast_threads:
                t.start()
            if mail_thread:
                mail_thread.start()

            deadline_loader = time.time() + 2.5
            for t in fast_threads:
                t.join(timeout=max(0.0, deadline_loader - time.time()))
            if mail_thread:
                mail_thread.join(timeout=min(0.8, max(0.0, deadline_loader - time.time())))

            with _startup_sync_lock:
                _startup_sync_state["loader_ready"] = True

            for t in fast_threads:
                if t.is_alive():
                    t.join(timeout=15.0)
            if mail_thread and mail_thread.is_alive():
                mail_thread.join(timeout=18.0)
        finally:
            with _startup_sync_lock:
                for k, v in list(_startup_sync_state["steps"].items()):
                    if v in ("syncing", "queued"):
                        _startup_sync_state["steps"][k] = "error"
                        _startup_sync_state["messages"][k] = "Sync timed out"
                _startup_sync_state["loader_ready"] = True
                _startup_sync_state["running"] = False
                _startup_sync_state["completed_ts"] = time.time()

    threading.Thread(target=_orchestrate, daemon=True).start()
    return True


@app.errorhandler(Exception)
def handle_error(e):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "message": f"Server error: {e}"}), 500
    return f"<pre style='color:#ff6b6b;background:#08090c;padding:20px;font-family:monospace'>{traceback.format_exc()}</pre>", 500


def ensure_internet_for_open():
    """Fast non-blocking connectivity check for interactive Open Portal/Moodle/Mail actions."""
    with wifi_lock:
        cached = dict(wifi_status_cache)
    if cached.get("state") == "connected":
        if (time.time() - cached.get("updated_at", 0.0)) > 45.0:
            _trigger_async_wifi_refresh(force=False)
        return True, ""
    if _fast_tls_reachable("1.1.1.1", timeout=1.1):
        _trigger_async_wifi_refresh(force=False)
        return True, ""
    if not _clean_saved_status().get("wifi"):
        return False, "No internet detected. Connect to Wi-Fi or save Rajagiri Wi-Fi credentials in Vault."
    return ensure_internet(fast=True, try_portal_login=True)


def ensure_internet(fast=True, try_portal_login=True):
    has_wifi_creds = bool(_clean_saved_status().get("wifi"))
    if fast:
        with wifi_lock:
            cached = dict(wifi_status_cache)
        if cached.get("state") == "connected" and (time.time() - cached.get("updated_at", 0.0)) < 90.0:
            return True, ""
        if _fast_tls_reachable(timeout=1.3):
            _trigger_async_wifi_refresh(force=False)
            return True, ""
    if not has_wifi_creds:
        return False, "No internet detected. Connect to Wi-Fi or save Rajagiri Wi-Fi credentials in Vault."

    preferred = canonical_ssid(get_setting("campus_ssid", "Auto"))
    status = _refresh_wifi_cache(force=True)
    if status["state"] == "connected":
        return True, ""
    if try_portal_login and not wifi_session["manual_disconnect"] and not _is_non_campus_wifi_active(status) and not _is_adapter_busy(status):
        if status["state"] == "login_needed":
            target = _resolve_target_ssid(status, preferred)
            force_sw = (preferred in CAMPUS_SSIDS and canonical_ssid(status.get("connected_ssid", "")) != preferred)
            ok, msg, _ = _connect_wifi_serialized(target_ssid=target, force_switch=force_sw)
            return ok, msg
        if status["state"] == "offline" and not status.get("connected_ssid") and get_campus_signal_map():
            ok, msg, _ = _connect_wifi_serialized(target_ssid=preferred, force_switch=(preferred in CAMPUS_SSIDS))
            return ok, msg
    return False, "Wi-Fi is not connected. Connect to Rajagiri Wi-Fi or internet first."


@app.route("/favicon.ico")
def favicon():
    return "", 204


@app.route("/api/wake", methods=["GET"])
def api_wake():
    win = main_win_ref["win"]
    if win is None:
        return jsonify({"ok": False}), 503

    def _bring_to_front():
        if not main_win_ref["centered"]:
            cx, cy = _center_coords()
            try:
                win.move(cx, cy)
            except Exception:
                pass
            main_win_ref["centered"] = True
        for fn in (win.restore, win.show):
            try:
                fn()
            except Exception:
                pass
        try:
            win.on_top = True
            time.sleep(0.08)
            win.on_top = False
        except Exception:
            pass
        if _clean_saved_status().get("wifi"):
            start_startup_sync(force=False, allow_mail_popup=False)

    threading.Thread(target=_bring_to_front, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/quit", methods=["GET", "POST"])
def api_quit():
    main_win_ref["quitting"] = True

    def _shutdown_windows():
        _destroy_tray_icon()
        with _portal_windows_lock:
            portal_wins = [e["win"] for e in _portal_windows.values() if e and e.get("win") is not None]
        for w in [*portal_wins, _mail_agent_state.get("win"), main_win_ref.get("win")]:
            if w is not None:
                try:
                    w.destroy()
                except Exception:
                    pass
        time.sleep(1.2)
        try:
            if os.path.exists(_RUNTIME_FILE):
                os.remove(_RUNTIME_FILE)
        except Exception:
            pass
        os._exit(0)

    threading.Thread(target=_shutdown_windows, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/")
def index():
    users = get_all_usernames()
    mail_cred = get_cred("mail")
    saved = _clean_saved_status(mail_cred=mail_cred)
    profile = _get_student_profile()
    moodle_data = _safe_moodle_cache(saved=saved)
    mail_addr = (mail_cred.get("username") or "").strip() if saved.get("mail") else ""

    return render_template(
        "index.html",
        users=users,
        saved=saved,
        settings=_clean_settings(),
        student_name=profile["name"],
        student_course=profile["course"],
        student_semester=profile["semester"],
        mail_email=mail_addr or "username@rajagiri.edu",
        mail_cache=_safe_mail_cache(saved=saved),
        fedena_cache=_safe_fedena_cache(saved=saved),
        moodle_cache=moodle_data,
        calendar_data=_calendar_with_moodle(moodle_data, saved=saved),
        timetable=get_timetable(),
        marks_data=get_marks_data(),
        recent_downloads=get_recent_downloads(limit=20),
        startup_enabled=_is_windows_startup_enabled(),
        hub_token=HUB_API_TOKEN,
        vault_security=get_vault_security_status(),
        needs_setup=_needs_initial_setup(saved=saved),
        is_linux=IS_LINUX,
        compact_default=IS_LINUX,
        platform_label="Ubuntu / Linux" if IS_LINUX else ("macOS" if IS_MAC else "Windows"),
        lan_mode=LAN_MODE,
    )


_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <rect width="128" height="128" rx="28" fill="#09090b"/>
  <rect x="6" y="6" width="116" height="116" rx="24" fill="none" stroke="#6366f1" stroke-opacity="0.45" stroke-width="3"/>
  <path d="M36 92V36h26c16 0 26 8 26 21 0 10-6 17-16 20l18 15H72L56 79h-6v13H36zm14-25h11c8 0 13-4 13-10s-5-10-13-10H50v20z" fill="#fafafa"/>
  <circle cx="96" cy="34" r="9" fill="#10b981"/>
</svg>"""


@app.route("/icon.svg")
def pwa_icon_svg():
    return Response(_ICON_SVG, mimetype="image/svg+xml")


@app.route("/manifest.webmanifest")
def pwa_manifest():
    manifest = {
        "name": "Rajagiri Hub",
        "short_name": "Rajagiri Hub",
        "description": "Rajagiri student workspace for Wi-Fi, Fedena ERP, Moodle LMS, Mail & Timetable",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#09090b",
        "theme_color": "#09090b",
        "icons": [
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}
        ],
    }
    return Response(json.dumps(manifest), mimetype="application/manifest+json")


@app.route("/sw.js")
def pwa_service_worker():
    sw_js = """
const CACHE_NAME = 'rajagiri-hub-shell-v1';
self.addEventListener('install', (event) => { self.skipWaiting(); });
self.addEventListener('activate', (event) => { event.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (url.pathname.startsWith('/api/')) return;
  event.respondWith(
    fetch(event.request).catch(() => caches.match(event.request))
  );
});
""".strip()
    return Response(sw_js, mimetype="application/javascript", headers={"Service-Worker-Allowed": "/"})


@app.route("/api/startup-sync", methods=["GET", "POST"])
def api_startup_sync():
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        start_startup_sync(force=bool(body.get("force", False)), allow_mail_popup=bool(body.get("allow_mail_popup", False)))
    return jsonify(_get_startup_sync_snapshot())


def _save_profile_and_creds(data, require_name=False):
    old_creds = {s: get_cred(s) for s in VAULT_SERVICES}
    saved_before = _clean_saved_status(mail_cred=old_creds["mail"])

    full_name = str(data.get("full_name") or "").strip()[:60]
    if require_name and not full_name:
        return None, ("full_name", "Enter your full name.")

    course = str(data.get("course") or "").strip()
    semester = str(data.get("semester") or "").strip()

    wifi_u = str(data.get("wifi_user") or "").strip()
    wifi_p = str(data.get("wifi_pass") or "")
    will_have_wifi = saved_before.get("wifi") or bool(wifi_u and wifi_p)

    other_provided = any(
        bool(str(data.get(f"{s}_user") or "").strip() or str(data.get(f"{s}_pass") or ""))
        for s in ("fedena", "lms", "mail")
    )
    if (require_name or other_provided) and not will_have_wifi:
        if not wifi_u:
            return None, ("wifi_user", "Rajagiri Wi-Fi is required first. Enter your Wi-Fi username and password before saving other services.")
        return None, ("wifi_pass", "Enter your Rajagiri Wi-Fi password to connect Wi-Fi first.")

    pending = {}
    updated_services = []
    for svc in VAULT_SERVICES:
        u = str(data.get(f"{svc}_user") or "").strip()
        p = str(data.get(f"{svc}_pass") or "")
        existing = old_creds[svc]
        existing_u = (existing.get("username") or "").strip()
        existing_pw = "" if (svc == "mail" and existing["password"] == "agent_session") else existing["password"]

        if not u and not p:
            continue
        if svc == "mail" and u and not _EMAIL_RE.match(u):
            return None, ("mail_user", "College Mail must end with @rajagiri.edu.")
        if p and not u:
            return None, (f"{svc}_user", f"Enter username for {SERVICE_LABELS[svc]}.")
        if u and not p and not existing_pw:
            return None, (f"{svc}_pass", f"Enter password for {SERVICE_LABELS[svc]}.")

        final_p = p if p else existing_pw
        if u != existing_u or (p and p != existing_pw) or not existing_pw:
            pending[svc] = (u, final_p)
            updated_services.append(svc)

    if "full_name" in data and (full_name or not require_name):
        set_setting("student_name", full_name)
    if course in ALLOWED_COURSES:
        set_setting("student_course", course)
    if semester in ALLOWED_SEMESTERS:
        set_setting("student_semester", semester)
    if (course in ALLOWED_COURSES or semester in ALLOWED_SEMESTERS):
        prof_now = _get_student_profile()
        if prof_now["course"] != "MCA" or prof_now["semester"] != "Sem 2":
            set_setting("moodle_filter", "all")
    for svc, (u, final_p) in pending.items():
        save_cred(svc, u, final_p)

    new_mail = get_cred("mail")
    new_wifi = get_cred("wifi")
    new_fedena = get_cred("fedena")
    new_lms = get_cred("lms")
    saved_after = _clean_saved_status(mail_cred=new_mail)
    if saved_after.get("wifi"):
        set_setting("setup_completed", "1")

    mail_user_changed = (new_mail.get("username") or "").strip().lower() != (old_creds["mail"].get("username") or "").strip().lower()
    if mail_user_changed:
        _reset_mail_agent_session(clear_cache_file=True, force_logout=True)
    if (new_fedena.get("username") or "").strip().lower() != (old_creds["fedena"].get("username") or "").strip().lower():
        try:
            save_fedena_cache(dict(_EMPTY_FEDENA_CACHE))
        except Exception:
            pass
    if (new_lms.get("username") or "").strip().lower() != (old_creds["lms"].get("username") or "").strip().lower():
        _wipe_service_cache_files(("*moodle*.json",))

    wifi_changed = (
        (new_wifi.get("username") or "") != (old_creds["wifi"].get("username") or "")
        or (new_wifi.get("password") or "") != (old_creds["wifi"].get("password") or "")
    )

    sync_targets = updated_services if updated_services else [k for k in VAULT_SERVICES if saved_after.get(k)]
    started_sync = False
    if sync_targets and saved_after.get("wifi"):
        started_sync = start_startup_sync(
            force=True,
            allow_mail_popup=mail_user_changed,
            target_services=sync_targets,
            wifi_creds_changed=wifi_changed,
        )

    prof = _get_student_profile()
    return {
        "ok": True,
        "status": "ok",
        "student_name": prof["name"],
        "student_course": prof["course"],
        "student_semester": prof["semester"],
        "saved": saved_after,
        "updated_services": updated_services,
        "started_sync": started_sync,
        "timetable": get_timetable(),
        "marks_data": get_marks_data(),
        "mail_email": ((new_mail.get("username") or "").strip() if saved_after.get("mail") else "") or "username@rajagiri.edu",
        "startup": _get_startup_sync_snapshot(),
    }, None


_vault_unlock_state = {"until": 0.0}


def _vault_session_unlock(ttl=1800.0):
    _vault_unlock_state["until"] = time.time() + ttl


def _vault_session_lock():
    _vault_unlock_state["until"] = 0.0


def _is_vault_authorized(body=None):
    if not has_vault_pin():
        return True
    if time.time() <= _vault_unlock_state["until"]:
        return True
    pin = str((body or {}).get("pin") or "").strip()
    if pin and verify_vault_pin(pin):
        _vault_session_unlock()
        return True
    return False


@app.route("/api/setup/complete", methods=["POST"])
def api_setup_complete():
    data = request.get_json(silent=True) or {}
    res, err = _save_profile_and_creds(data, require_name=True)
    if err:
        return jsonify({"ok": False, "field": err[0], "message": err[1]}), 400
    res["message"] = f"Welcome to Rajagiri Hub, {res['student_name']}!"
    return jsonify(res)


@app.route("/api/save", methods=["POST"])
def api_save():
    data = request.get_json(silent=True) or {}
    if not _is_vault_authorized(data):
        return jsonify({"ok": False, "pin_required": True, "message": "Unlock Vault with your Master PIN before editing credentials."}), 403
    res, err = _save_profile_and_creds(data, require_name=False)
    if err:
        return jsonify({"ok": False, "field": err[0], "message": err[1]}), 400
    if res["updated_services"]:
        names = ", ".join(SERVICE_LABELS[s] for s in res["updated_services"])
        res["message"] = f"Saved {names}!"
    else:
        res["message"] = f"Welcome to Rajagiri Hub, {res['student_name']}!" if res["student_name"] else "Profile saved!"
    return jsonify(res)


_tray_state = {"icon": None}
_STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_STARTUP_REG_NAME = "RajagiriHub"


def _linux_autostart_path():
    cfg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(cfg, "autostart", "rajagiri-hub.desktop")


def _is_windows_startup_enabled():
    if IS_LINUX:
        return os.path.isfile(_linux_autostart_path())
    if not IS_WINDOWS:
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, _STARTUP_REG_NAME)
            return bool(val)
    except Exception:
        return False


def _set_windows_startup_enabled(enabled):
    if IS_LINUX:
        desktop_path = _linux_autostart_path()
        try:
            if enabled:
                os.makedirs(os.path.dirname(desktop_path), exist_ok=True)
                exec_cmd = f'"{sys.executable}" --background' if IS_FROZEN else f'"{sys.executable}" "{os.path.abspath(__file__)}" --background'
                entry = "\n".join([
                    "[Desktop Entry]",
                    "Type=Application",
                    "Name=Rajagiri Hub",
                    "Comment=Rajagiri Campus Wi-Fi, Fedena, Moodle & Mail Workspace",
                    f"Exec={exec_cmd}",
                    "Terminal=false",
                    "X-GNOME-Autostart-enabled=true",
                    "",
                ])
                with open(desktop_path, "w", encoding="utf-8") as f:
                    f.write(entry)
            elif os.path.exists(desktop_path):
                os.remove(desktop_path)
            return True, "Startup auto-launch enabled." if enabled else "Startup auto-launch disabled."
        except Exception as e:
            return False, f"Could not update Linux autostart setting: {e}"
    if not IS_WINDOWS:
        return False, "Startup registration is only supported on Windows and Linux."
    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _STARTUP_REG_PATH) as key:
            if enabled:
                if IS_FROZEN:
                    cmd = f'"{sys.executable}" --background'
                else:
                    exe = sys.executable
                    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
                    launcher = pyw if os.path.isfile(pyw) else exe
                    cmd = f'"{launcher}" "{os.path.abspath(__file__)}" --background'
                winreg.SetValueEx(key, _STARTUP_REG_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, _STARTUP_REG_NAME)
                except FileNotFoundError:
                    pass
        return True, "Startup auto-launch enabled." if enabled else "Startup auto-launch disabled."
    except Exception as e:
        return False, f"Could not update startup setting: {e}"


def _setup_tray_icon(win):
    if os.name != "nt" or _tray_state["icon"] is not None:
        return
    try:
        native = getattr(win, "native", None)
        if native is None:
            return
        import System.Drawing as Drawing
        import System.Windows.Forms as WinForms
        from System import Action

        def _create():
            if _tray_state["icon"] is not None:
                return
            ni = WinForms.NotifyIcon()
            ni.Text = "Rajagiri Hub"
            ni.Icon = native.Icon or Drawing.SystemIcons.Application
            menu = WinForms.ContextMenuStrip()

            def _open_hub(_s=None, _e=None):
                def _wake():
                    if not main_win_ref["centered"]:
                        cx, cy = _center_coords()
                        try:
                            win.move(cx, cy)
                        except Exception:
                            pass
                        main_win_ref["centered"] = True
                    _bring_window_front(win)
                threading.Thread(target=_wake, daemon=True).start()

            def _reconnect(_s=None, _e=None):
                threading.Thread(target=lambda: _connect_wifi_serialized(), daemon=True).start()

            def _quit(_s=None, _e=None):
                api_quit()

            it_open = WinForms.ToolStripMenuItem("Open Rajagiri Hub")
            it_open.Click += _open_hub
            it_wifi = WinForms.ToolStripMenuItem("Reconnect Campus Wi-Fi")
            it_wifi.Click += _reconnect
            it_quit = WinForms.ToolStripMenuItem("Quit")
            it_quit.Click += _quit
            menu.Items.Add(it_open)
            menu.Items.Add(it_wifi)
            menu.Items.Add(WinForms.ToolStripSeparator())
            menu.Items.Add(it_quit)

            ni.ContextMenuStrip = menu
            ni.DoubleClick += _open_hub
            ni.Visible = True
            _tray_state["icon"] = ni

        if native.InvokeRequired:
            native.Invoke(Action(_create))
        else:
            _create()
    except Exception:
        pass


def _notify_tray(title, message):
    if IS_LINUX:
        try:
            subprocess.Popen(
                ["notify-send", "-a", "Rajagiri Hub", str(title or "Rajagiri Hub")[:63], str(message or "")[:240]],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception:
            return False
    ni = _tray_state.get("icon")
    win = main_win_ref.get("win")
    native = getattr(win, "native", None) if win else None
    if ni is None or native is None:
        return False
    try:
        import System.Windows.Forms as WinForms
        from System import Action

        def _show():
            try:
                ni.ShowBalloonTip(4000, str(title or "Rajagiri Hub")[:63], str(message or "")[:240], WinForms.ToolTipIcon.Info)
            except Exception:
                pass

        if native.InvokeRequired:
            native.Invoke(Action(_show))
        else:
            _show()
        return True
    except Exception:
        return False


def _destroy_tray_icon():
    ni = _tray_state.get("icon")
    _tray_state["icon"] = None
    if ni is None:
        return
    win = main_win_ref.get("win")
    native = getattr(win, "native", None) if win else None

    def _cleanup():
        try:
            ni.Visible = False
            ni.Dispose()
        except Exception:
            pass

    try:
        from System import Action
        if native is not None and native.InvokeRequired:
            native.Invoke(Action(_cleanup))
        else:
            _cleanup()
    except Exception:
        _cleanup()


@app.route("/api/vault/wipe", methods=["POST"])
def api_vault_wipe():
    if has_vault_pin():
        body = request.get_json(silent=True) or {}
        if not verify_vault_pin(body.get("pin", "")):
            return jsonify({"ok": False, "pin_required": True, "message": "Enter your Master Vault PIN to wipe credentials."}), 403
    wipe_all_credentials()
    clear_vault_pin()
    _vault_session_lock()
    set_setting("setup_completed", "0")
    set_setting("student_name", "")
    set_setting("student_course", "MCA")
    set_setting("student_semester", "Sem 2")
    _wipe_all_local_caches()
    return jsonify({
        "ok": True, "message": "All saved credentials & cached data cleared.",
        "saved": _clean_saved_status(), "student_name": "", "student_course": "MCA", "student_semester": "Sem 2",
        "needs_setup": True, "pin_enabled": False,
        "calendar": _calendar_with_moodle(_EMPTY_MOODLE_CACHE, saved={}),
    })


@app.route("/api/vault/remove", methods=["POST"])
def api_vault_remove():
    body = request.get_json(silent=True) or {}
    if not _is_vault_authorized(body):
        return jsonify({"ok": False, "pin_required": True, "message": "Unlock Vault with your Master PIN before removing credentials."}), 403
    svc = str(body.get("service") or "").strip().lower()
    if svc not in VAULT_SERVICES:
        return jsonify({"ok": False, "message": "Unknown service."}), 400
    delete_cred(svc)
    if svc == "mail":
        _reset_mail_agent_session(clear_cache_file=True, force_logout=True)
    elif svc == "fedena":
        try:
            save_fedena_cache(dict(_EMPTY_FEDENA_CACHE))
        except Exception:
            pass
    elif svc == "lms":
        _wipe_service_cache_files(("*moodle*.json",))
    elif svc == "wifi":
        with wifi_lock:
            wifi_session.update({"connected_since": None, "last_speed_mbps": None, "last_switch_note": "", "last_switch_ts": 0.0, "switching": False, "manual_disconnect": False})
            wifi_status_cache.update({"state": "unconfigured", "label": "Not Set Up", "on_campus": False, "network_name": "--", "connected_ssid": "", "signal": "", "ping_ms": None, "updated_at": 0.0})
    saved_after = _clean_saved_status()
    moodle_data = _safe_moodle_cache(saved=saved_after)
    return jsonify({
        "ok": True,
        "service": svc,
        "message": f"Removed {SERVICE_LABELS[svc]} credentials.",
        "saved": saved_after,
        "needs_setup": _needs_initial_setup(saved=saved_after),
        "fedena": _safe_fedena_cache(saved=saved_after),
        "moodle": moodle_data,
        "mail": _safe_mail_cache(saved=saved_after),
        "calendar": _calendar_with_moodle(moodle_data, saved=saved_after),
    })


@app.route("/api/vault/test", methods=["POST"])
def api_vault_test():
    body = request.get_json(silent=True) or {}
    svc = str(body.get("service") or "").strip().lower()
    if svc not in VAULT_SERVICES:
        return jsonify({"ok": False, "message": "Unknown service."}), 400
    existing = get_cred(svc)
    u = str(body.get("username") or existing.get("username") or "").strip()
    p = str(body.get("password") or "")
    if not p:
        p = "" if (svc == "mail" and existing.get("password") == "agent_session") else existing.get("password", "")
    if not u or not p:
        return jsonify({"ok": False, "message": f"Enter username and password for {SERVICE_LABELS[svc]} first."})

    if svc == "wifi":
        ok, msg, _ = _connect_wifi_serialized(cred_override={"username": u, "password": p})
        return jsonify({"ok": ok, "message": msg})
    if svc == "fedena":
        ok, msg = test_fedena_login(u, p)
        return jsonify({"ok": ok, "message": msg})
    if svc == "lms":
        ok, msg = test_moodle_login(u, p)
        return jsonify({"ok": ok, "message": msg})
    if not _EMAIL_RE.match(u):
        return jsonify({"ok": False, "message": "College Mail must end with @rajagiri.edu."})
    res = run_mail_agent_sync(allow_popup=True, trigger_refresh=False, cred_override={"username": u, "password": p})
    return jsonify({"ok": bool(res.get("ok")), "message": res.get("message", "Mail check finished.")})


@app.route("/api/vault/pin", methods=["GET", "POST"])
def api_vault_pin():
    if request.method == "GET":
        return jsonify({"ok": True, "pin_enabled": has_vault_pin()})
    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or "").lower()
    pin = str(body.get("pin") or "").strip()
    if action == "verify":
        ok = verify_vault_pin(pin)
        if ok:
            _vault_session_unlock()
        return jsonify({"ok": ok, "pin_enabled": has_vault_pin(), "message": "Vault unlocked." if ok else "Incorrect Vault PIN."})
    if action == "lock":
        _vault_session_lock()
        return jsonify({"ok": True, "pin_enabled": has_vault_pin(), "message": "Vault locked."})
    if action == "set":
        if has_vault_pin() and not verify_vault_pin(str(body.get("old_pin") or "")):
            return jsonify({"ok": False, "message": "Enter current PIN before changing it."}), 403
        try:
            set_vault_pin(pin)
            _vault_session_unlock()
            return jsonify({"ok": True, "pin_enabled": True, "message": "Master Vault PIN enabled."})
        except ValueError as e:
            return jsonify({"ok": False, "message": str(e)}), 400
    if action == "clear":
        if has_vault_pin() and not verify_vault_pin(pin):
            return jsonify({"ok": False, "message": "Incorrect current PIN."}), 403
        clear_vault_pin()
        _vault_session_lock()
        return jsonify({"ok": True, "pin_enabled": False, "message": "Master Vault PIN removed."})
    return jsonify({"ok": False, "message": "Invalid PIN action."}), 400


@app.route("/api/system/startup", methods=["GET", "POST"])
def api_system_startup():
    if request.method == "GET":
        return jsonify({"ok": True, "enabled": _is_windows_startup_enabled()})
    body = request.get_json(silent=True) or {}
    enabled = bool(body.get("enabled", False))
    ok, msg = _set_windows_startup_enabled(enabled)
    return jsonify({"ok": ok, "enabled": _is_windows_startup_enabled(), "message": msg})


@app.route("/api/notify", methods=["POST"])
def api_notify():
    body = request.get_json(silent=True) or {}
    sent = _notify_tray(body.get("title", "Rajagiri Hub"), body.get("message", ""))
    return jsonify({"ok": sent})


@app.route("/api/timetable", methods=["GET", "POST"])
def api_timetable():
    if request.method == "GET":
        return jsonify({"ok": True, "data": get_timetable()})
    body = request.get_json(silent=True) or {}
    if body.get("clear"):
        prof = _get_student_profile()
        blank = save_timetable({
            "tutor": "",
            "course_label": f"{prof['course']} {prof['semester']}",
            "mon": [], "tue": [], "wed": [], "thu": [], "fri": [], "sat": [], "sat_jan2027": [],
        })
        return jsonify({"ok": True, "data": blank, "message": f"Cleared {prof['course']} {prof['semester']} timetable."})
    if body.get("reset"):
        saved_tt = save_timetable(get_default_timetable("MCA", "Sem 2"))
        return jsonify({"ok": True, "data": saved_tt, "message": "Loaded official MCA S2 timetable."})
    saved_tt = save_timetable(body.get("data") if isinstance(body.get("data"), dict) else body)
    return jsonify({"ok": True, "data": saved_tt, "message": "Timetable saved."})


@app.route("/api/marks", methods=["GET", "POST"])
def api_marks():
    if request.method == "GET":
        return jsonify({"ok": True, "data": get_marks_data()})
    body = request.get_json(silent=True) or {}
    saved_m = save_marks_data(body.get("rows") if isinstance(body.get("rows"), list) else [])
    return jsonify({"ok": True, "data": saved_m, "message": "Internal marks saved."})


@app.route("/api/moodle/downloads", methods=["GET"])
def api_moodle_downloads():
    return jsonify({"ok": True, "items": get_recent_downloads(limit=24)})


# ---------------- Wi-Fi Routes ----------------

@app.route("/api/wifi/status", methods=["GET"])
def api_wifi_status():
    force = request.args.get("force") == "1"
    settings = _clean_settings()
    if not _clean_saved_status().get("wifi"):
        return jsonify(_unconfigured_wifi_status(settings=settings))

    if force and not wifi_refresh_lock.locked():
        status = dict(_refresh_wifi_cache(force=True))
    else:
        with wifi_lock:
            status = dict(wifi_status_cache)
            age = time.time() - status.get("updated_at", 0.0)
        if force or age > 15.0 or status.get("updated_at", 0.0) == 0.0 or status.get("state") in ("unconfigured", "checking"):
            if status.get("state") == "unconfigured":
                status["state"] = "checking"
                status["label"] = "Checking Wi-Fi..."
            _trigger_async_wifi_refresh(force=True)

    status.update({
        "configured": True, "uptime_sec": _sync_session_timer(status), "settings": settings,
        "last_speed_mbps": wifi_session["last_speed_mbps"], "last_switch_note": wifi_session["last_switch_note"],
        "switching": wifi_session["switching"], "manual_disconnect": wifi_session["manual_disconnect"],
    })
    return jsonify(status)


@app.route("/api/wifi/settings", methods=["POST"])
def api_wifi_settings():
    data = request.get_json(silent=True) or {}
    for k in ("keep_alive", "auto_connect", "auto_switch"):
        if k in data:
            set_setting(k, "1" if data[k] else "0")
    if "min_speed_mbps" in data:
        try:
            set_setting("min_speed_mbps", str(max(0.5, min(100.0, float(data["min_speed_mbps"])))))
        except ValueError:
            pass
    if "campus_ssid" in data:
        norm = canonical_ssid(data["campus_ssid"])
        if norm in ALLOWED_SSID_PREFS:
            set_setting("campus_ssid", norm)
    return jsonify({"ok": True, "settings": _clean_settings()})


@app.route("/api/wifi/connect", methods=["POST"])
def api_wifi():
    if not _clean_saved_status().get("wifi"):
        return jsonify({"ok": False, "needs_creds": True, "service": "wifi", "message": "Save Rajagiri Wi-Fi credentials first."})
    data = request.get_json(silent=True) or {}
    target_net = canonical_ssid(data.get("network") or get_setting("campus_ssid", "Auto"))
    if target_net not in ALLOWED_SSID_PREFS:
        target_net = "Auto"
    set_setting("campus_ssid", target_net)
    wifi_session["manual_disconnect"] = False
    ok, msg, active_net = _connect_wifi_serialized(target_ssid=target_net, force_switch=(target_net in CAMPUS_SSIDS))
    auth_err = (not ok) and _is_auth_failure(msg)
    if not ok:
        with wifi_lock:
            wifi_session["last_switch_note"] = msg
        _trigger_async_wifi_refresh(force=True)
    return jsonify({
        "ok": ok, "auth_error": auth_err, "service": "wifi", "service_label": SERVICE_LABELS["wifi"],
        "message": "The username or password for Rajagiri Wi-Fi is wrong." if auth_err else msg, "active_network": active_net,
    })


@app.route("/api/wifi/disconnect", methods=["POST"])
def api_wifi_disconnect():
    wifi_session["manual_disconnect"] = True
    ok, msg = disconnect_wifi(_active_wifi_cred().get("username", ""))
    if ok:
        now = time.time()
        with wifi_lock:
            wifi_session["connected_since"] = None
            wifi_session["last_speed_mbps"] = None
            wifi_session["last_switch_note"] = "Disconnected (Keep-Alive paused until you reconnect)."
            wifi_status_cache.update({"state": "offline", "label": "Disconnected", "on_campus": False, "network_name": "Offline", "connected_ssid": "", "signal": "", "ping_ms": None, "updated_at": now})
    return jsonify({"ok": ok, "message": msg})


@app.route("/api/wifi/speedtest", methods=["POST"])
def api_wifi_speedtest():
    if not _clean_saved_status().get("wifi"):
        return jsonify({"ok": False, "mbps": 0, "ping_ms": None, "message": "Save Wi-Fi credentials first."})
    ok, mbps, ping, msg = run_speed_test(duration=2.2)
    if ok and mbps > 0:
        wifi_session["last_speed_mbps"] = mbps
    return jsonify({"ok": ok, "mbps": mbps, "ping_ms": ping, "message": msg})


@app.route("/api/wifi/reauth", methods=["POST"])
def api_wifi_reauth():
    cred = _active_wifi_cred()
    if not cred.get("username") or not cred.get("password"):
        return jsonify({"ok": False, "needs_creds": True, "service": "wifi", "message": "Save Rajagiri Wi-Fi credentials first."})
    ok, msg, active_net = reauth_portal(cred["username"], cred["password"])
    if ok:
        _mark_connected_fast(active_net)
    return jsonify({"ok": ok, "message": msg, "active_network": active_net})


@app.route("/api/wifi/smart-switch", methods=["POST"])
def api_wifi_smart_switch():
    if not _clean_saved_status().get("wifi"):
        return jsonify({"ok": False, "message": "Save Wi-Fi credentials first."})
    if not switch_lock.acquire(blocking=False):
        return jsonify({"ok": False, "message": "Speed comparison already in progress..."})
    try:
        wifi_session["switching"] = True
        wifi_session["manual_disconnect"] = False
        cred = _active_wifi_cred()
        settings = _clean_settings()
        result = smart_switch_by_speed(cred["username"], cred["password"], preferred_net=settings["campus_ssid"], min_speed_mbps=settings["min_speed_mbps"], force_compare=True)
        if result.get("mbps", 0) > 0:
            wifi_session["last_speed_mbps"] = result["mbps"]
        wifi_session["last_switch_note"] = result["message"]
        wifi_session["last_switch_ts"] = time.time()
        if result["ok"]:
            _mark_connected_fast(result["active_network"])
        elif _is_auth_failure(result.get("message", "")):
            result.update({"auth_error": True, "service": "wifi", "service_label": SERVICE_LABELS["wifi"], "message": "The username or password for Rajagiri Wi-Fi is wrong."})
        return jsonify(result)
    finally:
        wifi_session["switching"] = False
        switch_lock.release()


# ---------------- Fedena ERP Routes ----------------

@app.route("/api/fedena/open", methods=["POST"])
def api_fedena():
    cred = get_cred("fedena")
    if not cred["username"] or not cred["password"]:
        return jsonify({"ok": False, "needs_creds": True, "service": "fedena", "message": "Save Fedena credentials in Vault first."})
    ok, err = ensure_internet_for_open()
    if not ok:
        return jsonify({"ok": False, "message": err})
    _open_fedena_interactive_window(cred)
    return jsonify({"ok": True, "message": "Opening Fedena..."})


@app.route("/api/fedena/data", methods=["GET"])
def api_fedena_data():
    return jsonify({"ok": True, "data": _safe_fedena_cache()})


@app.route("/api/fedena/sync", methods=["POST"])
def api_fedena_sync():
    cred = get_cred("fedena")
    if not cred.get("username") or not cred.get("password"):
        return jsonify({"ok": False, "needs_creds": True, "service": "fedena", "message": "Save Fedena credentials first.", "data": _EMPTY_FEDENA_CACHE})
    ok, err = ensure_internet()
    if not ok:
        return jsonify({"ok": False, "message": err, "data": _safe_fedena_cache()})
    if not fedena_sync_lock.acquire(blocking=False):
        return jsonify({"ok": False, "message": "Fedena sync already running...", "data": _safe_fedena_cache()})
    try:
        res = sync_fedena_http(cred.get("username", ""), cred.get("password", ""))
        msg = res.get("message", "")
        if not res.get("ok") and _is_2fa_challenge(msg):
            _open_fedena_interactive_window(cred)
            res.update({"needs_2fa": True, "message": "Fedena requested verification — complete it in the opened window to sync."})
        elif not res.get("ok") and _is_auth_failure(msg):
            res.update({"auth_error": True, "service": "fedena", "service_label": SERVICE_LABELS["fedena"], "message": "The username or password for Fedena ERP is wrong."})
        return jsonify(res)
    finally:
        fedena_sync_lock.release()


@app.route("/api/fedena/prefs", methods=["POST"])
def api_fedena_prefs():
    body = request.get_json(silent=True) or {}
    return jsonify({"ok": True, "data": update_fedena_prefs(include_od=body.get("include_od"), target_pct=body.get("target_pct"))})


# ---------------- Moodle LMS Routes ----------------

def _is_moodle_url_app(url):
    try:
        p = urlparse(str(url or "").strip())
        return p.scheme == "https" and (p.hostname or "").lower() == "lms.rajagiri.edu"
    except Exception:
        return False


@app.route("/api/lms/open", methods=["POST"])
def api_lms():
    body = request.get_json(silent=True) or {}
    req_url = str(body.get("url") or "").strip()
    if req_url.startswith(("http://", "https://")) and not _is_moodle_url_app(req_url):
        ok, err = ensure_internet_for_open()
        if not ok:
            return jsonify({"ok": False, "message": err})
        webbrowser.open(req_url)
        return jsonify({"ok": True, "message": "Opening external link in browser..."})

    cred = get_cred("lms")
    if not cred["username"] or not cred["password"]:
        return jsonify({"ok": False, "needs_creds": True, "service": "lms", "message": "Save Moodle LMS credentials in Vault first."})
    ok, err = ensure_internet_for_open()
    if not ok:
        return jsonify({"ok": False, "message": err})

    target_url = req_url if _is_moodle_url_app(req_url) else MOODLE_MY_URL
    _open_moodle_interactive_window(cred, target_url=target_url)
    return jsonify({"ok": True, "message": "Opening Moodle LMS..."})


@app.route("/api/moodle/data", methods=["GET"])
def api_moodle_data():
    return jsonify({"ok": True, "data": _safe_moodle_cache()})


@app.route("/api/moodle/filter", methods=["POST"])
def api_moodle_filter():
    body = request.get_json(silent=True) or {}
    mode = "all" if body.get("mode") == "all" else "sem2"
    set_setting("moodle_filter", mode)
    data = _safe_moodle_cache()
    return jsonify({"ok": True, "mode": mode, "data": data, "calendar": _calendar_with_moodle(data)})


@app.route("/api/moodle/sync", methods=["POST"])
def api_moodle_sync():
    cred = get_cred("lms")
    if not cred.get("username") or not cred.get("password"):
        return jsonify({"ok": False, "needs_creds": True, "service": "lms", "message": "Save Moodle LMS credentials first.", "data": _EMPTY_MOODLE_CACHE})
    ok, err = ensure_internet()
    if not ok:
        return jsonify({"ok": False, "message": err, "data": _safe_moodle_cache()})
    if not moodle_sync_lock.acquire(blocking=False):
        return jsonify({"ok": False, "message": "Moodle sync already running...", "data": _safe_moodle_cache()})
    try:
        res = sync_moodle_http(cred.get("username", ""), cred.get("password", ""), course_filter=_moodle_filter_mode())
        msg = res.get("message", "")
        if res.get("ok") and isinstance(res.get("data"), dict):
            res["calendar"] = _calendar_with_moodle(res["data"])
        elif not res.get("ok") and _is_2fa_challenge(msg):
            _open_moodle_interactive_window(cred)
            res.update({"needs_2fa": True, "message": "Moodle requested verification — complete it in the opened window."})
        elif not res.get("ok") and _is_auth_failure(msg):
            res.update({"auth_error": True, "service": "lms", "service_label": SERVICE_LABELS["lms"], "message": "The username or password for Moodle LMS is wrong."})
        return jsonify(res)
    finally:
        moodle_sync_lock.release()


@app.route("/api/moodle/course", methods=["POST"])
def api_moodle_course():
    body = request.get_json(silent=True) or {}
    force = bool(body.get("force", False))
    cred = get_cred("lms")
    if force:
        ok, err = ensure_internet()
        if not ok:
            return jsonify({"ok": False, "message": err})
    res = fetch_course_modules(cred.get("username", ""), cred.get("password", ""), body.get("course_id", 0), course_name=body.get("course_name", ""), course_url=body.get("course_url", ""), force=force)
    if not res.get("ok") and not force and "credentials" not in str(res.get("message", "")).lower():
        ok, _ = ensure_internet()
        if ok:
            res = fetch_course_modules(cred.get("username", ""), cred.get("password", ""), body.get("course_id", 0), course_name=body.get("course_name", ""), course_url=body.get("course_url", ""), force=True)
    return jsonify(res)


@app.route("/api/moodle/download", methods=["POST"])
def api_moodle_download():
    ok, err = ensure_internet()
    if not ok:
        return jsonify({"ok": False, "message": err})
    body = request.get_json(silent=True) or {}
    cred = get_cred("lms")
    return jsonify(download_moodle_resource(cred.get("username", ""), cred.get("password", ""), body.get("course_id", 0), body.get("course_name", ""), body.get("module_name", ""), body.get("item_id", ""), body.get("item_name", ""), body.get("item_url", "")))


def _open_path_native(target):
    if IS_WINDOWS:
        os.startfile(target)
    elif IS_MAC:
        subprocess.Popen(["open", target])
    else:
        subprocess.Popen(["xdg-open", target], start_new_session=True)


@app.route("/api/moodle/open-local", methods=["POST"])
def api_moodle_open_local():
    body = request.get_json(silent=True) or {}
    mode = str(body.get("mode", "file")).lower()
    target = get_subject_notes_folder(body.get("course_name", "Course")) if mode == "subject_folder" else str(body.get("path") or "").strip()
    if not target or not os.path.exists(target) or not is_safe_notes_path(target):
        return jsonify({"ok": False, "message": "Local note/folder not found. Download it first."})
    try:
        _open_path_native(os.path.dirname(target) if (mode == "folder" and os.path.isfile(target)) else target)
        return jsonify({"ok": True, "message": f"Opened {os.path.basename(target)}"})
    except Exception as e:
        return jsonify({"ok": False, "message": f"Could not open file: {e}"})


@app.route("/api/moodle/video/resolve", methods=["POST"])
def api_moodle_video_resolve():
    body = request.get_json(silent=True) or {}
    cred = get_cred("lms")
    return jsonify(resolve_moodle_video(cred.get("username", ""), cred.get("password", ""), body.get("item_url", ""), item_name=body.get("item_name", ""), item_key=body.get("item_key", "")))


@app.route("/api/moodle/video/local", methods=["GET"])
def api_moodle_video_local():
    path = get_downloads_map().get(request.args.get("key", ""), "")
    if not path or not os.path.isfile(path) or not is_safe_notes_path(path):
        return "Not found", 404
    return send_file(path, conditional=True)


@app.route("/api/moodle/video/stream", methods=["GET"])
def api_moodle_video_stream():
    cred = get_cred("lms")
    video_url = request.args.get("url", "")
    resp, err = open_moodle_video_stream(cred.get("username", ""), cred.get("password", ""), video_url, range_header=request.headers.get("Range"))
    if err or resp is None:
        return err or "Stream error", 502
    out_headers = {h: resp.headers.get(h) for h in ("Content-Range", "Accept-Ranges", "Content-Length") if resp.headers.get(h)}
    out_headers.setdefault("Accept-Ranges", "bytes")
    out_headers["Content-Disposition"] = "inline"
    ctype = infer_video_mime(video_url, resp.headers.get("Content-Type"))
    status_code = getattr(resp, "status", 200) or 200

    def _generate():
        try:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                resp.close()
            except Exception:
                pass
    return Response(stream_with_context(_generate()), status=status_code, headers=out_headers, content_type=ctype)


# ---------------- College Mail & Calendar Routes ----------------

@app.route("/api/mail/open", methods=["POST"])
def api_mail():
    if not _clean_saved_status().get("mail"):
        return jsonify({"ok": False, "needs_creds": True, "service": "mail", "message": "Save College Mail credentials in Vault first."})
    ok, err = ensure_internet_for_open()
    if not ok:
        return jsonify({"ok": False, "message": err})
    body = request.get_json(silent=True) or {}
    view = str(body.get("view", "inbox")).lower()
    email_addr = _active_mail_email()
    base = f"https://mail.google.com/mail/u/?authuser={quote(email_addr)}" if email_addr else "https://mail.google.com/mail/u/0/"
    label = email_addr or "College Mail"
    if view == "thread" and str(body.get("legacy_id", "")).strip():
        webbrowser.open(f"{base}#inbox/{quote(str(body['legacy_id']).strip())}")
        return jsonify({"ok": True, "message": f"Opening exact mail in {label}..."})
    if view == "search" and str(body.get("query", "")).strip():
        webbrowser.open(f"{base}#search/{quote(str(body['query']).strip())}")
        return jsonify({"ok": True, "message": f"Opening thread in {label}..."})
    webbrowser.open(base)
    return jsonify({"ok": True, "message": f"Opening {label}..."})


@app.route("/api/mail/data", methods=["GET"])
def api_mail_data():
    return jsonify({"ok": True, "data": _safe_mail_cache()})


@app.route("/api/mail/sync", methods=["POST"])
def api_mail_sync():
    if not _clean_saved_status().get("mail"):
        return jsonify({"ok": False, "needs_creds": True, "service": "mail", "message": "Save College Mail credentials first.", "data": _EMPTY_MAIL_CACHE})
    ok, err = ensure_internet()
    if not ok:
        return jsonify({"ok": False, "message": err, "data": _safe_mail_cache()})
    return jsonify(run_mail_agent_sync(allow_popup=True, trigger_refresh=True))


@app.route("/api/mail/body", methods=["POST"])
def api_mail_body():
    ok, err = ensure_internet()
    if not ok:
        return jsonify({"ok": False, "message": err})
    body = request.get_json(silent=True) or {}
    return jsonify(run_mail_agent_fetch_body(body.get("uid", ""), legacy_id=body.get("legacy_id", ""), subject=body.get("subject", "")))


@app.route("/api/calendar/events", methods=["GET", "POST"])
def api_calendar_events():
    extra = _safe_moodle_cache().get("deadlines", [])
    if request.method == "GET":
        return jsonify({"ok": True, "data": _calendar_with_moodle({"deadlines": extra})})
    body = request.get_json(silent=True) or {}
    try:
        out = add_calendar_event(body.get("date", ""), body.get("title", ""), body.get("type", "note"), extra_events=extra)
    except TypeError:
        out = add_calendar_event(body.get("date", ""), body.get("title", ""), body.get("type", "note"))
    return jsonify(out)


@app.route("/api/calendar/events/delete", methods=["POST"])
def api_calendar_delete():
    body = request.get_json(silent=True) or {}
    extra = _safe_moodle_cache().get("deadlines", [])
    try:
        out = delete_calendar_event(body.get("id", ""), extra_events=extra)
    except TypeError:
        out = delete_calendar_event(body.get("id", ""))
    return jsonify(out)


def _detect_lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.25)
            s.connect(("172.16.0.20", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    server = None
    try:
        bind_host = "0.0.0.0" if LAN_MODE else "127.0.0.1"
        chosen_port = 0
        for candidate in (18421, 28421, 0):
            if candidate == 0:
                chosen_port = 0
                break
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                    probe.bind((bind_host, candidate))
                    chosen_port = probe.getsockname()[1]
                    break
            except OSError:
                continue

        try:
            server = make_server(bind_host, chosen_port, app, threaded=True)
        except (OSError, SystemExit):
            server = make_server(bind_host, 0, app, threaded=True)
        port = server.server_port

        os.makedirs(_DATA_DIR, exist_ok=True)
        with open(_RUNTIME_FILE, "w", encoding="utf-8") as f:
            json.dump({"port": port, "token": HUB_API_TOKEN}, f)
        try:
            os.chmod(_RUNTIME_FILE, 0o600)
        except Exception:
            pass

        # Start Flask and create window FIRST so boot-to-screen is immediate
        threading.Thread(target=server.serve_forever, daemon=True).start()

        # Start background workers
        threading.Thread(target=wifi_watchdog_worker, daemon=True).start()
        threading.Thread(target=mail_agent_worker, daemon=True).start()

        if WEB_MODE or webview is None:
            lan_ip = _detect_lan_ip() if LAN_MODE else "127.0.0.1"
            print(f"Rajagiri Hub running at http://127.0.0.1:{port}/")
            if LAN_MODE:
                print(f"Android / Mobile PWA URL (same Wi-Fi): http://{lan_ip}:{port}/")
                print("WARNING: --lan exposes Rajagiri Hub on your local network. Use only on a trusted private Wi-Fi/hotspot.")
            if not BG_MODE and not LAN_MODE:
                webbrowser.open(f"http://127.0.0.1:{port}/")
            while not main_win_ref["quitting"]:
                time.sleep(0.4)
        else:
            cache_dir = os.path.join(_DATA_DIR, "webview")
            os.makedirs(cache_dir, exist_ok=True)

            start_pos = {"x": -32000, "y": -32000} if (BG_MODE and IS_WINDOWS) else {}
            win_w, win_h = (1020, 670) if IS_LINUX else (1260, 820)
            min_w, min_h = (720, 520) if IS_LINUX else (820, 620)
            win = webview.create_window(
                "Rajagiri Hub",
                f"http://127.0.0.1:{port}/",
                width=win_w,
                height=win_h,
                min_size=(min_w, min_h),
                background_color="#09090b",
                **start_pos,
            )
            main_win_ref["win"] = win

            def on_closing():
                if main_win_ref["quitting"] or not IS_WINDOWS:
                    main_win_ref["quitting"] = True
                    return True
                threading.Thread(target=win.hide, daemon=True).start()
                return False

            win.events.closing += on_closing
            win.events.loaded += lambda: (_optimize_webview_performance(win), _setup_tray_icon(win))

            if BG_MODE and IS_WINDOWS:
                def hide_after_warm():
                    if not main_win_ref["centered"]:
                        cx, cy = _center_coords()
                        try:
                            win.move(cx, cy)
                        except Exception:
                            pass
                        main_win_ref["centered"] = True
                    try:
                        win.hide()
                    except Exception:
                        pass
                win.events.loaded += lambda: threading.Thread(target=hide_after_warm, daemon=True).start()

            try:
                if IS_WINDOWS:
                    webview.start(gui="edgechromium", private_mode=False, storage_path=cache_dir)
                else:
                    webview.start(private_mode=False, storage_path=cache_dir)
            except Exception as gui_err:
                _RUNTIME_WEB_FALLBACK["active"] = True
                print(f"Desktop WebView unavailable ({gui_err}); opening browser at http://127.0.0.1:{port}/")
                webbrowser.open(f"http://127.0.0.1:{port}/")
                while not main_win_ref["quitting"]:
                    time.sleep(0.4)
    except Exception:
        err = traceback.format_exc()
        print(err)
        try:
            os.makedirs(_DATA_DIR, exist_ok=True)
            with open(os.path.join(_DATA_DIR, "error.log"), "w", encoding="utf-8") as f:
                f.write(err)
        except Exception:
            pass
    finally:
        if server is not None:
            server.shutdown()
        try:
            if os.path.exists(_RUNTIME_FILE):
                os.remove(_RUNTIME_FILE)
        except Exception:
            pass