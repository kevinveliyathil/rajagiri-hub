import http.cookiejar
import json
import mimetypes
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from html.parser import HTMLParser

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or BASE_DIR, "RajagiriHub")
os.makedirs(DATA_DIR, exist_ok=True)

_DOCS_DIR = os.path.join(os.path.expanduser("~"), "Documents")
NOTES_ROOT = os.path.join(_DOCS_DIR if os.path.isdir(_DOCS_DIR) else DATA_DIR, "RajagiriNotes", "Sem2")
os.makedirs(NOTES_ROOT, exist_ok=True)

CACHE_FILE = os.path.join(DATA_DIR, "moodle_cache.json")
COURSES_CACHE_FILE = os.path.join(DATA_DIR, "moodle_courses_cache.json")
DOWNLOADS_FILE = os.path.join(DATA_DIR, "moodle_downloads.json")
DEBUG_FILE = os.path.join(DATA_DIR, "moodle_debug.json")

MOODLE_BASE = "https://lms.rajagiri.edu"
MOODLE_LOGIN_URL = f"{MOODLE_BASE}/login/index.php"
MOODLE_MY_URL = f"{MOODLE_BASE}/my/"
SYNC_COOLDOWN_SEC = 8

_sync_lock = threading.Lock()
_session_lock = threading.Lock()
_last_sync_ts = 0.0
_SSL_CTX = ssl._create_unverified_context()
_session_state = {"opener": None, "sesskey": "", "username": "", "ts": 0.0}

# Filter strictly to PG First Year MCA Sem 2 timetable subjects
_SEM1_EXCLUDE_RE = re.compile(
    r"\b(mca\s*10\d|sem\s*1|s1|first\s+sem|dbms|database\s+management|data\s+structure|"
    r"operating\s+system|computer\s+network|pscm|digital\s+fundamental|c\s+programming)\b",
    re.I,
)
_SEM2_NAME_RE = re.compile(
    r"\b(mca\s*20[1-6]|operations\s+research|java\s+programming|agile\s+development|"
    r"design\s+and\s+analysis|algorithms|artificial\s+intelligence|gen\s*ai|full\s*stack|"
    r"cstar|cscstar|aptitude|csaddapt|sem\s*2|s2|second\s+sem)\b",
    re.I,
)
_SEM2_CODE_RE = re.compile(r"\b(FSD|DAA|JP|AD|AI|OR|CSTAR|SLL)\b")

_VIDEO_EXTS = {"MP4", "WEBM", "MKV", "MOV", "M4V", "AVI"}
_VIDEO_TITLE_RE = re.compile(r"\b(video|recording|recorded|lecture\s*video|class\s*recording|youtube|vimeo|mp4|webm)\b", re.I)


def _is_sem2_course(name="", code="", visible=True):
    if visible is False:
        return False
    combined = f"{code} {name}".strip()
    if not combined:
        return False
    if _SEM1_EXCLUDE_RE.search(combined):
        return False
    if _SEM2_NAME_RE.search(combined):
        return True
    return bool(_SEM2_CODE_RE.search(code or "") or _SEM2_CODE_RE.search(name or ""))


def _extract_course_id(url):
    m = re.search(r"[?&]id=(\d+)", str(url or ""))
    return int(m.group(1)) if m else 0


def _safe_fs_name(name, fallback="Item", max_len=64):
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", str(name or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return (cleaned[:max_len].strip(" .") or fallback)


def _extract_video_embed(url):
    """Detects YouTube, Google Drive, Vimeo, or direct video file URLs."""
    u = (url or "").strip()
    if not u:
        return None

    # YouTube (watch, youtu.be, shorts, live, embed)
    m = re.search(r"(?:youtube\.com/(?:watch\?v=|embed/|shorts/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})", u)
    if m:
        vid = m.group(1)
        return {
            "kind": "iframe",
            "provider": "YouTube",
            "embed_url": f"https://www.youtube.com/embed/{vid}?rel=0",
            "external_url": u,
        }

    # Google Drive preview
    m = re.search(r"drive\.google\.com/(?:file/d/|open\?id=)([A-Za-z0-9_-]{15,})", u)
    if m:
        fid = m.group(1)
        return {
            "kind": "iframe",
            "provider": "Google Drive",
            "embed_url": f"https://drive.google.com/file/d/{fid}/preview",
            "external_url": u,
        }

    # Vimeo
    m = re.search(r"vimeo\.com/(?:video/)?(\d+)", u)
    if m:
        return {
            "kind": "iframe",
            "provider": "Vimeo",
            "embed_url": f"https://player.vimeo.com/video/{m.group(1)}",
            "external_url": u,
        }

    # Direct video URL
    path_low = urllib.parse.urlparse(u).path.lower()
    if any(path_low.endswith(ext) for ext in (".mp4", ".webm", ".mov", ".m4v", ".ogv")):
        return {
            "kind": "video",
            "provider": "Direct Video",
            "raw_url": u,
            "external_url": u,
        }

    return None


# ---------------- Local Cache & Download Index Helpers ----------------

def _clean_list(val):
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except Exception:
            return []
    return [x for x in val if isinstance(x, dict)] if isinstance(val, list) else []


def _load_json_file(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, type(default)):
            return raw
    except Exception:
        pass
    return default


def _save_json_file(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


def get_downloads_map():
    return _load_json_file(DOWNLOADS_FILE, {})


def _record_download(item_key, local_path):
    dmap = get_downloads_map()
    dmap[str(item_key)] = local_path
    _save_json_file(DOWNLOADS_FILE, dmap)


def get_subject_notes_folder(course_name):
    folder = os.path.join(NOTES_ROOT, _safe_fs_name(course_name, "Course"))
    os.makedirs(folder, exist_ok=True)
    return folder


def is_safe_notes_path(path):
    try:
        root = os.path.abspath(NOTES_ROOT)
        target = os.path.abspath(path)
        return os.path.commonpath([root, target]) == root
    except Exception:
        return False


def get_moodle_cache():
    default_data = {"deadlines": [], "courses": [], "last_synced": ""}
    raw = _load_json_file(CACHE_FILE, {})
    if not raw:
        return default_data
    raw_courses = _clean_list(raw.get("courses", []))
    sem2_courses = []
    for c in raw_courses:
        if _is_sem2_course(c.get("name", ""), c.get("code", "")):
            entry = dict(c)
            if not entry.get("id"):
                entry["id"] = _extract_course_id(entry.get("url", ""))
            sem2_courses.append(entry)
    return {
        "deadlines": _clean_list(raw.get("deadlines", [])),
        "courses": sem2_courses,
        "last_synced": str(raw.get("last_synced", "")),
    }


def save_moodle_cache(data):
    cleaned = {
        "deadlines": _clean_list((data or {}).get("deadlines", [])),
        "courses": _clean_list((data or {}).get("courses", [])),
        "last_synced": str((data or {}).get("last_synced", "")),
    }
    _save_json_file(CACHE_FILE, cleaned)
    return cleaned


# ---------------- Lightweight HTML Parsers ----------------

class _FormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = []
        self._cur = None

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        t = tag.lower()
        if t == "form":
            self._cur = {"action": attr.get("action", ""), "inputs": []}
            self.forms.append(self._cur)
        elif t == "input" and self._cur is not None:
            self._cur["inputs"].append({
                "name": attr.get("name", ""),
                "type": (attr.get("type") or "text").lower(),
                "value": attr.get("value", ""),
            })

    def handle_endtag(self, tag):
        if tag.lower() == "form":
            self._cur = None


class _MoodleCourseHTMLParser(HTMLParser):
    """Parses Moodle 4 Boost course sections (Module 1..5), notes (PPTX/DOCX/PDF), and embedded class videos."""

    def __init__(self):
        super().__init__()
        self.sections = []
        self._li_depth = 0
        self._sec = None
        self._sec_li_depth = -1
        self._act = None
        self._act_li_depth = -1

        self._in_sec_title = 0
        self._sec_title_buf = []
        self._in_inst_name = 0
        self._inst_name_buf = []
        self._in_badge = 0
        self._badge_buf = []
        self._in_a = 0
        self._a_href = ""
        self._a_buf = []
        self._hide_depth = 0
        self._embedded_seen = set()

    def _classes(self, attr):
        return set((attr.get("class") or "").lower().split())

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        t = tag.lower()
        cls = self._classes(attr)

        if self._hide_depth > 0 or bool(cls & {"accesshide", "sr-only", "visually-hidden"}):
            self._hide_depth += 1

        if t == "li":
            self._li_depth += 1
            el_id = attr.get("id") or ""

            # Detect Moodle course section (e.g., <li id="section-1" class="section course-section ...">)
            if self._sec is None and ("section" in cls and (el_id.startswith("section-") or "data-sectionid" in attr or "course-section" in cls)):
                num_m = re.search(r"section-(\d+)", el_id)
                sec_num = int(num_m.group(1)) if num_m else len(self.sections)
                sec_title = (attr.get("data-sectionname") or attr.get("aria-label") or "").strip()
                self._sec = {
                    "id": attr.get("data-sectionid") or str(sec_num),
                    "number": sec_num,
                    "title": sec_title,
                    "items": [],
                }
                self._sec_li_depth = self._li_depth
                return

            # Detect activity inside section (e.g., <li class="activity resource modtype_resource ..." id="module-123">)
            if self._sec is not None and self._act is None and ("activity" in cls or any(c.startswith("modtype_") for c in cls)):
                modname = "resource"
                for c in cls:
                    if c.startswith("modtype_"):
                        modname = c[8:]
                        break
                cm_id = attr.get("data-id") or ""
                if not cm_id:
                    m_id = re.search(r"module-(\d+)", el_id)
                    if m_id:
                        cm_id = m_id.group(1)
                self._act = {
                    "id": cm_id or f"s{self._sec['number']}_{len(self._sec['items'])}",
                    "modname": modname,
                    "name": "",
                    "url": "",
                    "ext": "",
                    "badge": "",
                    "is_video": False,
                }
                self._act_li_depth = self._li_depth
                return

        if self._sec is None:
            return

        # Section heading
        if self._act is None and (t in ("h2", "h3", "h4") or "sectionname" in cls or attr.get("data-for") == "section_title"):
            if self._in_sec_title == 0:
                self._sec_title_buf = []
            self._in_sec_title += 1

        # Embedded video iframe (YouTube / Google Drive / Vimeo) inside section or label
        if t == "iframe" and attr.get("src"):
            src = urllib.parse.urljoin(MOODLE_BASE, attr["src"].strip())
            emb = _extract_video_embed(src)
            if emb and src not in self._embedded_seen:
                self._embedded_seen.add(src)
                title = (attr.get("title") or f"{emb['provider']} Class Video").strip()
                self._sec["items"].append({
                    "id": f"vid_{len(self._embedded_seen)}",
                    "modname": "video",
                    "name": title[:80],
                    "url": src,
                    "ext": "VIDEO",
                    "is_video": True,
                    "downloadable": False,
                })

        # Direct HTML5 <video> / <source> inside section or label
        if t in ("video", "source") and attr.get("src"):
            src = urllib.parse.urljoin(MOODLE_BASE, attr["src"].strip())
            if src not in self._embedded_seen:
                self._embedded_seen.add(src)
                fname = urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(src).path)) or "Recorded Class Video"
                self._sec["items"].append({
                    "id": f"vid_{len(self._embedded_seen)}",
                    "modname": "video",
                    "name": fname[:80],
                    "url": src,
                    "ext": "MP4",
                    "is_video": True,
                    "downloadable": src.startswith(MOODLE_BASE),
                })

        # Inside an activity item
        if self._act is not None:
            if "instancename" in cls:
                self._in_inst_name += 1
                if self._in_inst_name == 1:
                    self._inst_name_buf = []
            elif "activitybadge" in cls or "resourcelinkdetails" in cls or "activity-altcontent" in cls:
                if "activitybadge" in cls or "resourcelinkdetails" in cls:
                    self._in_badge += 1
                    if self._in_badge == 1:
                        self._badge_buf = []

            if t == "a" and attr.get("href"):
                href = urllib.parse.urljoin(MOODLE_BASE, attr["href"].strip())
                self._in_a += 1
                self._a_href = href
                self._a_buf = []
                if not self._act["url"] and ("aalink" in cls or "/mod/" in href or _extract_video_embed(href)):
                    self._act["url"] = href
                elif "aalink" in cls:
                    self._act["url"] = href

    def handle_data(self, data):
        if self._hide_depth > 0:
            return
        if self._in_sec_title > 0 and self._act is None:
            self._sec_title_buf.append(data)
        if self._in_inst_name > 0:
            self._inst_name_buf.append(data)
        if self._in_badge > 0:
            self._badge_buf.append(data)
        if self._in_a > 0:
            self._a_buf.append(data)

    def handle_endtag(self, tag):
        t = tag.lower()

        if self._in_sec_title > 0 and self._act is None and t in ("h2", "h3", "h4", "span", "div", "a"):
            self._in_sec_title = max(0, self._in_sec_title - 1)
            if self._in_sec_title == 0:
                txt = re.sub(r"\s+", " ", "".join(self._sec_title_buf)).strip()
                if txt and self._sec is not None and not self._sec["title"]:
                    self._sec["title"] = txt

        if self._in_inst_name > 0 and t == "span":
            self._in_inst_name -= 1
            if self._in_inst_name == 0 and self._act is not None:
                txt = re.sub(r"\s+", " ", "".join(self._inst_name_buf)).strip()
                if txt:
                    self._act["name"] = txt

        if self._in_badge > 0 and t in ("span", "div"):
            self._in_badge -= 1
            if self._in_badge == 0 and self._act is not None:
                btxt = re.sub(r"\s+", " ", "".join(self._badge_buf)).strip()
                if btxt and not self._act["badge"]:
                    self._act["badge"] = btxt

        if self._in_a > 0 and t == "a":
            self._in_a -= 1
            if self._act is not None:
                atxt = re.sub(r"\s+", " ", "".join(self._a_buf)).strip()
                if not self._act["name"] and atxt and self._a_href == self._act["url"]:
                    self._act["name"] = atxt
                # Capture video links pasted inside Moodle Labels
                if self._act["modname"] == "label" and _extract_video_embed(self._a_href) and self._a_href not in self._embedded_seen:
                    self._embedded_seen.add(self._a_href)
                    self._sec["items"].append({
                        "id": f"vid_{len(self._embedded_seen)}",
                        "modname": "video",
                        "name": (atxt or "Class Video Recording")[:80],
                        "url": self._a_href,
                        "ext": "VIDEO",
                        "is_video": True,
                        "downloadable": False,
                    })

        if t == "li":
            if self._act is not None and self._li_depth == self._act_li_depth:
                self._finalize_activity()
                self._act = None
                self._act_li_depth = -1
            elif self._sec is not None and self._li_depth == self._sec_li_depth:
                if not self._sec["title"]:
                    self._sec["title"] = "General" if self._sec["number"] == 0 else f"Module {self._sec['number']}"
                self.sections.append(self._sec)
                self._sec = None
                self._sec_li_depth = -1
            self._li_depth = max(0, self._li_depth - 1)

        if self._hide_depth > 0:
            self._hide_depth -= 1

    def _finalize_activity(self):
        act = self._act
        if not act or not act["url"] or not act["name"]:
            return
        mod = act["modname"].lower()
        if mod in ("label",):
            return

        # Clean badge / file type (e.g., PPTX, DOCX, PDF, MP4)
        ext = ""
        badge = act.get("badge", "")
        if badge:
            m = re.search(r"\b(PDF|PPTX|PPT|DOCX|DOC|XLSX|XLS|ZIP|RAR|MP4|WEBM|MKV|MOV|TXT|CSV|PY|JAVA|HTML)\b", badge, re.I)
            if m:
                ext = m.group(1).upper()

        if not ext:
            m = re.search(r"\.(pdf|pptx|ppt|docx|doc|xlsx|xls|zip|mp4|webm|mkv|mov)\b", act["name"], re.I)
            if m:
                ext = m.group(1).upper()

        if not ext:
            ext_map = {
                "resource": "FILE",
                "folder": "FOLDER",
                "url": "LINK",
                "assign": "ASSIGN",
                "quiz": "QUIZ",
                "forum": "FORUM",
                "page": "PAGE",
            }
            ext = ext_map.get(mod, mod.upper()[:8])

        is_video = (
            ext in _VIDEO_EXTS
            or bool(_extract_video_embed(act["url"]))
            or (mod in ("url", "page", "resource", "lti") and bool(_VIDEO_TITLE_RE.search(act["name"])))
        )
        if is_video and ext in ("FILE", "LINK", "PAGE"):
            ext = "VIDEO"

        downloadable = mod in ("resource", "folder") or ext in _VIDEO_EXTS
        self._sec["items"].append({
            "id": str(act["id"]),
            "modname": mod,
            "name": act["name"][:96],
            "url": act["url"],
            "ext": ext,
            "is_video": is_video,
            "downloadable": downloadable,
        })


# ---------------- Authenticated HTTP Session Helpers ----------------

def _find_login_form(forms):
    for f in forms:
        for inp in f["inputs"]:
            if inp["type"] == "password" or inp["name"].lower() == "password":
                return f
    return None


def _extract_sesskey(html):
    for pat in (
        r'"sesskey"\s*:\s*"([A-Za-z0-9_-]+)"',
        r"sesskey=([A-Za-z0-9_-]+)",
        r'name=["\']sesskey["\']\s+value=["\']([A-Za-z0-9_-]+)["\']',
    ):
        m = re.search(pat, html)
        if m:
            return m.group(1)
    return ""


def _due_info(ts):
    try:
        dt = datetime.fromtimestamp(int(ts)).astimezone()
    except Exception:
        return "", "", "Upcoming", "ok"
    now = datetime.now().astimezone()
    delta_days = (dt.date() - now.date()).days
    ymd = dt.strftime("%Y-%m-%d")
    time_str = dt.strftime("%I:%M %p").lstrip("0")
    if dt < now:
        return ymd, time_str, f"Overdue • {dt.strftime('%d %b')}", "urgent"
    if delta_days == 0:
        return ymd, time_str, f"Today, {time_str}", "urgent"
    if delta_days == 1:
        return ymd, time_str, f"Tomorrow, {time_str}", "soon"
    if delta_days <= 3:
        return ymd, time_str, f"In {delta_days}d • {dt.strftime('%d %b')}", "soon"
    return ymd, time_str, f"In {delta_days}d • {dt.strftime('%d %b')}", "ok"


def _http_get(opener, url, timeout=8.0):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.geturl(), resp.read().decode("utf-8", errors="ignore")


def _http_post_form(opener, url, payload, referer="", timeout=8.0):
    data = urllib.parse.urlencode(payload).encode("utf-8")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with opener.open(req, timeout=timeout) as resp:
        return resp.geturl(), resp.read().decode("utf-8", errors="ignore")


def _moodle_ajax(opener, sesskey, calls, timeout=8.0):
    url = f"{MOODLE_BASE}/lib/ajax/service.php?sesskey={urllib.parse.quote(sesskey)}"
    body = json.dumps(calls).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": MOODLE_MY_URL,
        },
        method="POST",
    )
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def _get_session(username, password, force_login=False):
    """Returns a cached authenticated (opener, sesskey) for fast course/file/video operations."""
    username = (username or "").strip()
    password = password or ""
    if not username or not password:
        return None, "", "Save Moodle LMS credentials in the Vault first."

    with _session_lock:
        now = time.time()
        if (
            not force_login
            and _session_state["opener"] is not None
            and _session_state["username"] == username
            and (now - _session_state["ts"] < 900)
        ):
            return _session_state["opener"], _session_state["sesskey"], ""

        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=_SSL_CTX),
            urllib.request.HTTPCookieProcessor(cj),
        )

        login_url, login_html = _http_get(opener, MOODLE_LOGIN_URL)
        parser = _FormParser()
        parser.feed(login_html)
        form = _find_login_form(parser.forms)
        if not form:
            return None, "", "Could not detect Moodle login form."

        payload = {}
        for inp in form["inputs"]:
            name = inp["name"]
            if name and inp["type"] in ("hidden", "submit"):
                payload[name] = inp["value"]
        payload["username"] = username
        payload["password"] = password

        post_url = urllib.parse.urljoin(login_url, form["action"] or MOODLE_LOGIN_URL)
        land_url, land_html = _http_post_form(opener, post_url, payload, referer=login_url)

        p_land = _FormParser()
        p_land.feed(land_html)
        if _find_login_form(p_land.forms) or "loginerrormessage" in land_html.lower():
            return None, "", "Moodle login rejected. Check LMS credentials in the Vault."

        sesskey = _extract_sesskey(land_html)
        if not sesskey:
            land_url, land_html = _http_get(opener, MOODLE_MY_URL)
            sesskey = _extract_sesskey(land_html)

        if not sesskey:
            _save_json_file(DEBUG_FILE, {"land_url": land_url, "snippet": land_html[:2000]})
            return None, "", "Signed into Moodle, but couldn't read session key."

        _session_state.update({"opener": opener, "sesskey": sesskey, "username": username, "ts": now})
        return opener, sesskey, ""


# ---------------- Pure-HTTP Moodle Dashboard Sync ----------------

def sync_moodle_http(username, password, force=False):
    """Pure-HTTP Moodle sync: fetches upcoming assignment submission dates + MCA Sem 2 courses."""
    global _last_sync_ts
    cached = get_moodle_cache()
    now = time.time()

    if not force and (now - _last_sync_ts) < SYNC_COOLDOWN_SEC:
        wait_s = int(SYNC_COOLDOWN_SEC - (now - _last_sync_ts))
        return {"ok": False, "message": f"Wait {wait_s}s before syncing Moodle again.", "data": cached}

    if not _sync_lock.acquire(blocking=False):
        return {"ok": False, "message": "Moodle sync already running...", "data": cached}

    _last_sync_ts = now
    t0 = time.perf_counter()

    try:
        opener, sesskey, err = _get_session(username, password, force_login=True)
        if err:
            return {"ok": False, "message": err, "data": cached}

        now_ts = int(time.time())
        ajax_res = _moodle_ajax(
            opener,
            sesskey,
            [
                {
                    "index": 0,
                    "methodname": "core_calendar_get_action_events_by_timesort",
                    "args": {
                        "limitnum": 20,
                        "timesortfrom": now_ts - 86400,
                        "limittononsuspendedevents": True,
                    },
                },
                {
                    "index": 1,
                    "methodname": "core_course_get_enrolled_courses_by_timeline_classification",
                    "args": {
                        "offset": 0,
                        "limit": 30,
                        "classification": "all",
                        "sort": "fullname",
                    },
                },
            ],
        )

        deadlines = []
        courses = []

        if isinstance(ajax_res, list):
            if len(ajax_res) > 0 and not ajax_res[0].get("error"):
                for ev in (ajax_res[0].get("data") or {}).get("events", []):
                    due_ts = ev.get("timesort") or ev.get("timestart") or 0
                    ymd, due_time, due_text, urgency = _due_info(due_ts)
                    course_obj = ev.get("course") or {}
                    action_obj = ev.get("action") or {}
                    deadlines.append({
                        "title": str(ev.get("name") or "Assignment")[:64],
                        "course": str(course_obj.get("shortname") or course_obj.get("fullname") or "Moodle")[:40],
                        "module": str(ev.get("modulename") or "assign").upper()[:12],
                        "date": ymd,
                        "due_time": due_time,
                        "due_text": due_text,
                        "urgency": urgency,
                        "url": action_obj.get("url") or ev.get("url") or MOODLE_MY_URL,
                    })

            if len(ajax_res) > 1 and not ajax_res[1].get("error"):
                for c in (ajax_res[1].get("data") or {}).get("courses", []):
                    cname = str(c.get("fullname") or c.get("shortname") or "Course")[:52]
                    ccode = str(c.get("shortname") or "")[:20]
                    curl = c.get("viewurl") or MOODLE_MY_URL
                    cid = c.get("id") or _extract_course_id(curl)
                    if _is_sem2_course(cname, ccode, visible=c.get("visible", True)):
                        courses.append({
                            "id": cid,
                            "name": cname,
                            "code": ccode,
                            "url": curl,
                            "progress": c.get("progress"),
                        })

        updated = save_moodle_cache({
            "deadlines": deadlines[:15],
            "courses": courses[:10],
            "last_synced": datetime.now().strftime("%I:%M %p").lstrip("0"),
        })

        elapsed = round(time.perf_counter() - t0, 1)
        return {
            "ok": True,
            "message": f"Moodle synced in {elapsed}s • {len(updated['deadlines'])} due, {len(updated['courses'])} Sem 2 courses",
            "data": updated,
        }

    except Exception as e:
        return {"ok": False, "message": f"Moodle sync error: {str(e)[:120]}", "data": cached}
    finally:
        _sync_lock.release()


# ---------------- Phase 1: Course Modules, Notes Download & Class Videos ----------------

def _attach_download_status(course_id, sections):
    dmap = get_downloads_map()
    enriched = []
    for sec in sections:
        items = []
        for it in sec.get("items", []):
            key = f"{course_id}:{it.get('id')}"
            local_path = dmap.get(key, "")
            exists = bool(local_path and os.path.exists(local_path))
            items.append({
                **it,
                "key": key,
                "downloaded": exists,
                "local_path": local_path if exists else "",
            })
        enriched.append({
            "id": sec.get("id", ""),
            "number": sec.get("number", 0),
            "title": sec.get("title", "Module"),
            "items": items,
        })
    return enriched


def _parse_course_state_fallback(opener, sesskey, course_id):
    """Fallback to Moodle 4 AJAX core_courseformat_get_state if course HTML structure differs."""
    res = _moodle_ajax(
        opener,
        sesskey,
        [{"index": 0, "methodname": "core_courseformat_get_state", "args": {"courseid": int(course_id)}}],
    )
    if not (isinstance(res, list) and res and not res[0].get("error")):
        return []
    raw_data = res[0].get("data")
    state = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
    if not isinstance(state, dict):
        return []

    cm_by_id = {str(cm.get("id")): cm for cm in state.get("cm", []) if isinstance(cm, dict)}
    sections = []
    for sec in state.get("section", []):
        if not isinstance(sec, dict):
            continue
        items = []
        for cmid in sec.get("cmlist", []):
            cm = cm_by_id.get(str(cmid))
            if not cm or not cm.get("url"):
                continue
            mod = str(cm.get("module") or "resource").lower()
            name = str(cm.get("name") or "Resource")[:96]
            is_vid = bool(_VIDEO_TITLE_RE.search(name))
            items.append({
                "id": str(cm.get("id")),
                "modname": mod,
                "name": name,
                "url": cm.get("url"),
                "ext": "VIDEO" if is_vid else mod.upper()[:8],
                "is_video": is_vid,
                "downloadable": mod in ("resource", "folder"),
            })
        sections.append({
            "id": str(sec.get("id", "")),
            "number": int(sec.get("number", len(sections))),
            "title": str(sec.get("title") or f"Module {sec.get('number', 0)}"),
            "items": items,
        })
    return sections


def fetch_course_modules(username, password, course_id, course_name="", course_url="", force=False):
    """Fetches Module 1..5 sections, notes, and class videos for a clicked Moodle subject."""
    cid = int(course_id or _extract_course_id(course_url) or 0)
    if cid <= 0:
        return {"ok": False, "message": "Invalid Moodle course ID."}

    all_cached = _load_json_file(COURSES_CACHE_FILE, {})
    cached_entry = all_cached.get(str(cid))
    if cached_entry and not force:
        sections = _attach_download_status(cid, cached_entry.get("sections", []))
        return {
            "ok": True,
            "cached": True,
            "course": {
                "id": cid,
                "name": course_name or cached_entry.get("name", "Course"),
                "url": course_url or cached_entry.get("url", f"{MOODLE_BASE}/course/view.php?id={cid}"),
                "folder": get_subject_notes_folder(course_name or cached_entry.get("name", "Course")),
                "last_synced": cached_entry.get("last_synced", ""),
            },
            "sections": sections,
        }

    opener, sesskey, err = _get_session(username, password)
    if err:
        return {"ok": False, "message": err}

    target_url = course_url if (course_url and course_url.startswith(MOODLE_BASE)) else f"{MOODLE_BASE}/course/view.php?id={cid}"

    try:
        final_url, html = _http_get(opener, target_url, timeout=10.0)
        if "/login/" in final_url.lower():
            opener, sesskey, err = _get_session(username, password, force_login=True)
            if err:
                return {"ok": False, "message": err}
            final_url, html = _http_get(opener, target_url, timeout=10.0)

        p = _MoodleCourseHTMLParser()
        p.feed(html)
        sections = p.sections

        if not sections:
            sections = _parse_course_state_fallback(opener, sesskey, cid)

        # Keep General only if it has non-forum resources; keep all Module 1..5 sections
        cleaned_sections = []
        for s in sections:
            if s["number"] == 0:
                non_forum = [i for i in s["items"] if i.get("modname") != "forum"]
                if non_forum:
                    cleaned_sections.append({**s, "items": non_forum})
            else:
                cleaned_sections.append(s)

        now_label = datetime.now().strftime("%I:%M %p").lstrip("0")
        all_cached[str(cid)] = {
            "id": cid,
            "name": course_name or f"Course {cid}",
            "url": target_url,
            "last_synced": now_label,
            "sections": cleaned_sections,
        }
        _save_json_file(COURSES_CACHE_FILE, all_cached)

        return {
            "ok": True,
            "cached": False,
            "course": {
                "id": cid,
                "name": course_name or f"Course {cid}",
                "url": target_url,
                "folder": get_subject_notes_folder(course_name or f"Course {cid}"),
                "last_synced": now_label,
            },
            "sections": _attach_download_status(cid, cleaned_sections),
        }
    except Exception as e:
        return {"ok": False, "message": f"Could not load course modules: {str(e)[:120]}"}


def _filename_from_response(resp, fallback_name, fallback_url=""):
    cd = resp.headers.get("Content-Disposition") or ""
    m_utf = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", cd, re.I)
    if m_utf:
        return _safe_fs_name(urllib.parse.unquote(m_utf.group(1)), fallback_name, max_len=110)
    m_plain = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
    if m_plain:
        return _safe_fs_name(urllib.parse.unquote(m_plain.group(1)), fallback_name, max_len=110)

    url_path = urllib.parse.unquote(urllib.parse.urlparse(resp.geturl() or fallback_url).path)
    base = os.path.basename(url_path)
    if "." in base and not base.lower().endswith(".php"):
        return _safe_fs_name(base, fallback_name, max_len=110)

    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    ext = mimetypes.guess_extension(ctype) or ""
    if ext == ".jpe":
        ext = ".jpg"
    fname = _safe_fs_name(fallback_name, "Note", max_len=95)
    if ext and not fname.lower().endswith(ext.lower()):
        fname += ext
    return fname


def _download_single_url(opener, url, dest_dir, fallback_name):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36"},
    )
    with opener.open(req, timeout=25.0) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype:
            html = resp.read().decode("utf-8", errors="ignore")
            links = re.findall(r'href=["\'](https?://lms\.rajagiri\.edu/pluginfile\.php[^"\']+)["\']', html, re.I)
            if not links:
                links = re.findall(r'src=["\'](https?://lms\.rajagiri\.edu/pluginfile\.php[^"\']+)["\']', html, re.I)
            if links:
                # Download all discovered pluginfile links (handles Moodle Folder resources too)
                saved_paths = []
                seen = set()
                for lnk in links:
                    clean_lnk = lnk.replace("&amp;", "&")
                    if clean_lnk in seen:
                        continue
                    seen.add(clean_lnk)
                    saved_paths.append(_download_single_url(opener, clean_lnk, dest_dir, fallback_name))
                return saved_paths[0] if len(saved_paths) == 1 else dest_dir
            raise ValueError("This Moodle item is a web page, not a downloadable file.")

        fname = _filename_from_response(resp, fallback_name, url)
        out_path = os.path.join(dest_dir, fname)
        with open(out_path, "wb") as f:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                f.write(chunk)
        return out_path


def download_moodle_resource(username, password, course_id, course_name, module_name, item_id, item_name, item_url):
    """Downloads a Moodle note/PPTX/DOCX/PDF/video into Documents/RajagiriNotes/Sem2/<Subject>/<Module>/."""
    if not item_url or not item_url.startswith(MOODLE_BASE):
        return {"ok": False, "message": "External links cannot be downloaded directly; use Open instead."}

    opener, _, err = _get_session(username, password)
    if err:
        return {"ok": False, "message": err}

    dest_dir = os.path.join(
        NOTES_ROOT,
        _safe_fs_name(course_name, "Course"),
        _safe_fs_name(module_name, "Module"),
    )
    os.makedirs(dest_dir, exist_ok=True)

    dl_url = item_url
    if "/mod/resource/view.php" in dl_url and "redirect=" not in dl_url:
        dl_url += ("&" if "?" in dl_url else "?") + "redirect=1"

    try:
        saved_path = _download_single_url(opener, dl_url, dest_dir, item_name or "Note")
    except Exception:
        # Retry once with fresh login if Moodle session timed out
        opener, _, err2 = _get_session(username, password, force_login=True)
        if err2:
            return {"ok": False, "message": err2}
        try:
            saved_path = _download_single_url(opener, dl_url, dest_dir, item_name or "Note")
        except Exception as e:
            return {"ok": False, "message": f"Download failed: {str(e)[:110]}"}

    item_key = f"{course_id}:{item_id}"
    _record_download(item_key, saved_path)
    return {
        "ok": True,
        "item_key": item_key,
        "local_path": saved_path,
        "filename": os.path.basename(saved_path),
        "folder": dest_dir,
        "message": f"Saved to {os.path.basename(dest_dir)}/{os.path.basename(saved_path)}",
    }


def resolve_moodle_video(username, password, item_url, item_name="", item_key=""):
    """Resolves any uploaded Moodle class video or YouTube/Drive/Vimeo link for in-app playback."""
    # Play offline immediately if already downloaded as a video file
    if item_key:
        local_path = get_downloads_map().get(str(item_key), "")
        if local_path and os.path.isfile(local_path):
            ext = os.path.splitext(local_path)[1].lstrip(".").upper()
            if ext in _VIDEO_EXTS:
                return {
                    "ok": True,
                    "kind": "video",
                    "provider": "Offline Local",
                    "title": item_name or os.path.basename(local_path),
                    "stream_url": f"/api/moodle/video/local?key={urllib.parse.quote(str(item_key))}",
                    "external_url": item_url,
                }

    direct = _extract_video_embed(item_url)
    if direct:
        if direct["kind"] == "video" and direct["raw_url"].startswith(MOODLE_BASE):
            return {
                "ok": True,
                "kind": "video",
                "provider": "Moodle Video",
                "title": item_name or "Class Recording",
                "stream_url": f"/api/moodle/video/stream?url={urllib.parse.quote(direct['raw_url'], safe='')}",
                "external_url": item_url,
            }
        return {"ok": True, "title": item_name or "Class Video", **direct}

    if not item_url or not item_url.startswith(MOODLE_BASE):
        return {"ok": False, "message": "Unsupported video URL.", "external_url": item_url}

    opener, _, err = _get_session(username, password)
    if err:
        return {"ok": False, "message": err, "external_url": item_url}

    probe_url = item_url
    if ("/mod/resource/view.php" in probe_url or "/mod/url/view.php" in probe_url) and "redirect=" not in probe_url:
        probe_url += ("&" if "?" in probe_url else "?") + "redirect=1"

    try:
        req = urllib.request.Request(
            probe_url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36"},
        )
        with opener.open(req, timeout=12.0) as resp:
            final_url = resp.geturl()
            ctype = (resp.headers.get("Content-Type") or "").lower()

            if ctype.startswith("video/"):
                return {
                    "ok": True,
                    "kind": "video",
                    "provider": "Moodle Recording",
                    "title": item_name or "Class Video",
                    "stream_url": f"/api/moodle/video/stream?url={urllib.parse.quote(final_url, safe='')}",
                    "external_url": final_url,
                }

            emb = _extract_video_embed(final_url)
            if emb:
                if emb["kind"] == "video" and emb["raw_url"].startswith(MOODLE_BASE):
                    return {
                        "ok": True,
                        "kind": "video",
                        "provider": "Moodle Recording",
                        "title": item_name or "Class Video",
                        "stream_url": f"/api/moodle/video/stream?url={urllib.parse.quote(emb['raw_url'], safe='')}",
                        "external_url": final_url,
                    }
                return {"ok": True, "title": item_name or "Class Video", **emb}

            html = resp.read(200_000).decode("utf-8", errors="ignore")
            # Scan Moodle Page / URL wrapper for embedded YouTube/Drive/Vimeo or pluginfile video
            for m in re.finditer(r'(?:src|href)=["\']([^"\']+)["\']', html, re.I):
                cand = urllib.parse.urljoin(final_url, m.group(1).replace("&amp;", "&"))
                found = _extract_video_embed(cand)
                if found:
                    if found["kind"] == "video" and found["raw_url"].startswith(MOODLE_BASE):
                        return {
                            "ok": True,
                            "kind": "video",
                            "provider": "Moodle Recording",
                            "title": item_name or "Class Video",
                            "stream_url": f"/api/moodle/video/stream?url={urllib.parse.quote(found['raw_url'], safe='')}",
                            "external_url": item_url,
                        }
                    return {"ok": True, "title": item_name or "Class Video", **found}

        return {"ok": False, "message": "No playable video found here—opening in Moodle instead.", "external_url": item_url}
    except Exception as e:
        return {"ok": False, "message": f"Video load error: {str(e)[:90]}", "external_url": item_url}


def open_moodle_video_stream(username, password, video_url, range_header=None):
    """Opens an authenticated streaming response for Moodle-hosted MP4/WebM recordings with Range support."""
    if not video_url or not video_url.startswith(MOODLE_BASE):
        return None, "Blocked non-Moodle stream URL."
    opener, _, err = _get_session(username, password)
    if err:
        return None, err

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36"}
    if range_header:
        headers["Range"] = range_header
    req = urllib.request.Request(video_url, headers=headers)
    try:
        resp = opener.open(req, timeout=20.0)
        return resp, ""
    except urllib.error.HTTPError as he:
        if he.code in (200, 206):
            return he, ""
        return None, f"Stream HTTP {he.code}"
    except Exception as e:
        return None, str(e)


# ---------------- WebView Auto-Login & Freeze-Recovery JS ----------------

def build_moodle_login_js(username, password):
    """Fills and submits Moodle's login form reliably without looping on bad credentials."""
    template = r"""
    (function() {
        if (window.__hubMoodleLoginSent) return "already_sent";
        if (document.querySelector('.loginerrors, .alert-danger')) return "auth_error";

        const u = document.querySelector('#username, input[name="username"]');
        const p = document.querySelector('#password, input[name="password"]');
        if (!u || !p) return "not_login_page";

        window.__hubMoodleLoginSent = true;
        const setVal = (el, val) => {
            el.focus();
            el.value = val;
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        };
        setVal(u, __USER__);
        setVal(p, __PASS__);

        const form = p.closest('form');
        const btn = (form && form.querySelector('#loginbtn, button[type="submit"], input[type="submit"]'))
                 || document.querySelector('#loginbtn');
        if (btn) btn.click();
        else if (form) form.submit();
        return "submitted";
    })();
    """
    return template.replace("__USER__", json.dumps(username)).replace("__PASS__", json.dumps(password))


def build_moodle_fix_js():
    """Recovers once if Moodle's Course overview AJAX skeletons freeze in WebView2."""
    return r"""
    (function() {
        if (window.__hubMoodleGuard) return;
        window.__hubMoodleGuard = true;
        setTimeout(() => {
            const stuck = document.querySelectorAll('.bg-pulse-grey, [data-region="loading-placeholder-content"]').length > 0;
            const loaded = document.querySelectorAll('.course-card, [data-region="course-content"] .card, .list-group-item[data-region="course-content"]').length > 0;
            if (stuck && !loaded && !sessionStorage.getItem('__hub_moodle_reloaded')) {
                sessionStorage.setItem('__hub_moodle_reloaded', '1');
                window.location.reload();
            } else if (loaded) {
                sessionStorage.removeItem('__hub_moodle_reloaded');
            }
        }, 4000);
    })();
    """