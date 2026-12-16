import hashlib
import html as html_lib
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

from database import DATA_DIR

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
SYNC_COOLDOWN_SEC = 5

_sync_lock = threading.Lock()
_session_lock = threading.Lock()
_last_sync_ts = 0.0
_SSL_CTX = ssl._create_unverified_context()
_session_state = {"opener": None, "sesskey": "", "username": "", "pw_hash": "", "ts": 0.0, "cj": None}

# Filter strictly to PG First Year MCA Sem 2 timetable subjects
_SEM1_EXCLUDE_RE = re.compile(
    r"(?:\b|2\d)(mca\s*[-_]?10\d|sem\s*1|s1|first\s+sem)\b|"
    r"\b(dbms|database\s+management|data\s+structure|"
    r"operating\s+system|computer\s+network|pscm|digital\s+fundamental|c\s+programming)\b",
    re.I,
)
_SEM2_NAME_RE = re.compile(
    r"(?:\b|2\d)(mca\s*[-_]?20[1-6]|sem\s*2|s2|second\s+sem)\b|"
    r"\b(operations\s+research|java\s+programming|agile\s+development|"
    r"design\s+and\s+analysis|algorithms|artificial\s+intelligence|gen\s*ai|full\s*stack|"
    r"cstar|cscstar|aptitude|csaddapt)\b",
    re.I,
)
_SEM2_CODE_RE = re.compile(r"\b(FSD|DAA|JP|AD|AI|OR|CSTAR|SLL)\b", re.I)

_VIDEO_EXTS = {"MP4", "WEBM", "MKV", "MOV", "M4V", "AVI", "OGV"}
_VIDEO_MIME_MAP = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".ogv": "video/ogg",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}
_VIDEO_TITLE_RE = re.compile(r"\b(video|recording|recorded|lecture\s*video|class\s*recording|youtube|vimeo|mp4|webm|mkv|stream)\b", re.I)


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


def _is_moodle_url(url):
    try:
        p = urllib.parse.urlparse(str(url or "").strip())
        return p.scheme == "https" and (p.hostname or "").lower() == "lms.rajagiri.edu"
    except Exception:
        return False


def _strip_forcedownload(url):
    """Removes forcedownload=1 from Moodle pluginfile URLs so videos stream inline."""
    u = (url or "").strip()
    if not u or "forcedownload=" not in u.lower():
        return u
    parsed = urllib.parse.urlparse(u)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True) if k.lower() != "forcedownload"]
    return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(q)))


def infer_video_mime(url="", content_type=""):
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype.startswith("video/"):
        return ctype
    path_low = urllib.parse.urlparse(url or "").path.lower()
    for ext, mime in _VIDEO_MIME_MAP.items():
        if path_low.endswith(ext):
            return mime
    return "video/mp4"


def _extract_video_embed(url):
    u = (url or "").strip()
    if not u:
        return None
    low = u.lower()

    m = re.search(r"(?:youtube(?:-nocookie)?\.com/(?:watch\?(?:[^#]*&)?v=|embed/|shorts/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})", u)
    if m:
        vid = m.group(1)
        return {"kind": "iframe", "provider": "YouTube", "embed_url": f"https://www.youtube.com/embed/{vid}?rel=0&playsinline=1", "external_url": u}

    m = re.search(r"drive\.google\.com/(?:file/d/|open\?(?:[^#]*&)?id=|uc\?(?:[^#]*&)?id=)([A-Za-z0-9_-]{15,})", u)
    if m:
        fid = m.group(1)
        return {"kind": "iframe", "provider": "Google Drive", "embed_url": f"https://drive.google.com/file/d/{fid}/preview", "external_url": u}

    m = re.search(r"vimeo\.com/(?:video/)?(\d+)", u)
    if m:
        return {"kind": "iframe", "provider": "Vimeo", "embed_url": f"https://player.vimeo.com/video/{m.group(1)}", "external_url": u}

    path_low = urllib.parse.urlparse(u).path.lower()
    if any(path_low.endswith(ext) for ext in _VIDEO_MIME_MAP):
        clean_u = _strip_forcedownload(u) if _is_moodle_url(u) else u
        return {"kind": "video", "provider": "Direct Video", "raw_url": clean_u, "external_url": u}

    for host_key, label in (
        ("sharepoint.com", "SharePoint"),
        ("onedrive.live.com", "OneDrive"),
        ("1drv.ms", "OneDrive"),
        ("stream.microsoft.com", "Microsoft Stream"),
        ("web.microsoftstream.com", "Microsoft Stream"),
        ("teams.microsoft.com", "Microsoft Teams"),
        ("zoom.us", "Zoom"),
        ("panopto", "Panopto"),
    ):
        if host_key in low:
            return {"kind": "external", "provider": label, "external_url": u}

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


def get_recent_downloads(limit=20):
    items = []
    seen = set()
    try:
        if os.path.isdir(NOTES_ROOT):
            for root, _dirs, files in os.walk(NOTES_ROOT):
                rel_course = os.path.relpath(root, NOTES_ROOT).split(os.sep)[0]
                course_label = "Notes" if rel_course == "." else rel_course
                for fn in files:
                    fp = os.path.abspath(os.path.join(root, fn))
                    if fp in seen:
                        continue
                    seen.add(fp)
                    try:
                        st = os.stat(fp)
                        ext = os.path.splitext(fn)[1].lstrip(".").upper()[:6] or "FILE"
                        items.append({
                            "name": fn,
                            "course": course_label,
                            "ext": ext,
                            "local_path": fp,
                            "size_kb": max(1, round(st.st_size / 1024)),
                            "mtime": st.st_mtime,
                            "modified_label": datetime.fromtimestamp(st.st_mtime).strftime("%d %b, %I:%M %p").lstrip("0"),
                        })
                    except Exception:
                        continue
    except Exception:
        pass
    for _k, fp in (get_downloads_map() or {}).items():
        if not fp:
            continue
        ap = os.path.abspath(fp)
        if ap in seen or not os.path.isfile(ap) or not is_safe_notes_path(ap):
            continue
        seen.add(ap)
        try:
            st = os.stat(ap)
            fn = os.path.basename(ap)
            ext = os.path.splitext(fn)[1].lstrip(".").upper()[:6] or "FILE"
            items.append({
                "name": fn,
                "course": os.path.basename(os.path.dirname(ap)) or "Notes",
                "ext": ext,
                "local_path": ap,
                "size_kb": max(1, round(st.st_size / 1024)),
                "mtime": st.st_mtime,
                "modified_label": datetime.fromtimestamp(st.st_mtime).strftime("%d %b, %I:%M %p").lstrip("0"),
            })
        except Exception:
            continue
    items.sort(key=lambda x: x.get("mtime", 0), reverse=True)
    return items[:max(1, int(limit))]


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


def get_moodle_cache(course_filter="sem2"):
    default_data = {"deadlines": [], "courses": [], "last_synced": ""}
    raw = _load_json_file(CACHE_FILE, {})
    if not raw:
        return default_data
    raw_courses = _clean_list(raw.get("courses", []))
    filtered_courses = []
    for c in raw_courses:
        if course_filter == "all" or _is_sem2_course(c.get("name", ""), c.get("code", "")):
            entry = dict(c)
            if not entry.get("id"):
                entry["id"] = _extract_course_id(entry.get("url", ""))
            filtered_courses.append(entry)
    if not filtered_courses and raw_courses and course_filter != "all":
        for c in raw_courses:
            entry = dict(c)
            if not entry.get("id"):
                entry["id"] = _extract_course_id(entry.get("url", ""))
            filtered_courses.append(entry)
    return {
        "deadlines": _clean_list(raw.get("deadlines", [])),
        "courses": filtered_courses,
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

        if self._act is None and (t in ("h2", "h3", "h4") or "sectionname" in cls or attr.get("data-for") == "section_title"):
            if self._in_sec_title == 0:
                self._sec_title_buf = []
            self._in_sec_title += 1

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
                    "downloadable": _is_moodle_url(src),
                })

        if t == "video" and (attr.get("data-setup") or attr.get("data-setup-lazy")):
            raw_setup = attr.get("data-setup") or attr.get("data-setup-lazy") or ""
            for m_u in re.finditer(r'"src"\s*:\s*"([^"]+)"', html_lib.unescape(raw_setup)):
                src = urllib.parse.urljoin(MOODLE_BASE, m_u.group(1).replace("\\/", "/").strip())
                if src and src not in self._embedded_seen:
                    self._embedded_seen.add(src)
                    self._sec["items"].append({
                        "id": f"vid_{len(self._embedded_seen)}",
                        "modname": "video",
                        "name": (attr.get("title") or "Class Video")[:80],
                        "url": src,
                        "ext": "VIDEO",
                        "is_video": True,
                        "downloadable": _is_moodle_url(src),
                    })

        if self._act is not None:
            if "instancename" in cls:
                self._in_inst_name += 1
                if self._in_inst_name == 1:
                    self._inst_name_buf = []
            elif "activitybadge" in cls or "resourcelinkdetails" in cls:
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
            ext_map = {"resource": "FILE", "folder": "FOLDER", "url": "LINK", "assign": "ASSIGN", "quiz": "QUIZ", "forum": "FORUM", "page": "PAGE"}
            ext = ext_map.get(mod, mod.upper()[:8])

        is_video = (
            ext in _VIDEO_EXTS
            or mod == "bigbluebuttonbn"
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


def _pw_digest(password):
    return hashlib.sha256((password or "").encode("utf-8")).hexdigest()


def _get_session(username, password, force_login=False):
    """Returns a cached authenticated (opener, sesskey) for fast sync/course/file/video operations."""
    username = (username or "").strip()
    password = password or ""
    pw_h = _pw_digest(password)
    if not username or not password:
        return None, "", "Save Moodle LMS credentials in the Vault first."

    with _session_lock:
        now = time.time()
        if (
            not force_login
            and _session_state["opener"] is not None
            and _session_state["username"] == username
            and _session_state["pw_hash"] == pw_h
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
            _session_state.update({"opener": None, "sesskey": "", "username": "", "pw_hash": "", "ts": 0.0, "cj": None})
            return None, "", "Moodle login rejected. Check LMS credentials in the Vault."

        sesskey = _extract_sesskey(land_html)
        if not sesskey:
            land_url, land_html = _http_get(opener, MOODLE_MY_URL)
            sesskey = _extract_sesskey(land_html)

        if not sesskey:
            _save_json_file(DEBUG_FILE, {"land_url": land_url, "snippet": land_html[:2000]})
            return None, "", "Signed into Moodle, but couldn't read session key."

        _session_state.update({"opener": opener, "sesskey": sesskey, "username": username, "pw_hash": pw_h, "ts": time.time(), "cj": cj})
        return opener, sesskey, ""


def get_session_cookies(username=""):
    """Returns cached Moodle session cookies without blocking on network."""
    with _session_lock:
        cj = _session_state.get("cj")
        if cj is None or (_session_state.get("username") and username and _session_state["username"] != username.strip()):
            return []
        if time.time() - _session_state.get("ts", 0.0) >= 900:
            return []
        return list(cj)


def _ajax_needs_relogin(ajax_res):
    if not isinstance(ajax_res, list) or not ajax_res:
        return True
    first = ajax_res[0]
    if not isinstance(first, dict) or not first.get("error"):
        return False
    exc = first.get("exception") or {}
    code = str(exc.get("errorcode") or first.get("errorcode") or "").lower()
    msg = str(exc.get("message") or "").lower()
    return any(k in code or k in msg for k in ("servicerequireslogin", "invalidsesskey", "requirelogin", "session"))


# ---------------- Pure-HTTP Moodle Dashboard Sync ----------------

def test_moodle_login(username, password):
    _, _, err = _get_session(username, password, force_login=True)
    if err:
        return False, err
    return True, "Moodle LMS login verified!"


def sync_moodle_http(username, password, force=False, course_filter="sem2"):
    """Pure-HTTP Moodle sync: reuses cached session (1 AJAX call) and re-logs in only on session expiry."""
    global _last_sync_ts
    cached = get_moodle_cache(course_filter=course_filter)
    now = time.time()

    if not force and (now - _last_sync_ts) < SYNC_COOLDOWN_SEC:
        wait_s = max(1, int(SYNC_COOLDOWN_SEC - (now - _last_sync_ts)))
        return {"ok": False, "message": f"Wait {wait_s}s before syncing Moodle again.", "data": cached}

    if not _sync_lock.acquire(blocking=False):
        return {"ok": False, "message": "Moodle sync already running...", "data": cached}

    _last_sync_ts = now
    t0 = time.perf_counter()

    try:
        opener, sesskey, err = _get_session(username, password, force_login=False)
        if err:
            return {"ok": False, "message": err, "data": cached}

        now_ts = int(time.time())
        calls = [
            {
                "index": 0,
                "methodname": "core_calendar_get_action_events_by_timesort",
                "args": {"limitnum": 20, "timesortfrom": now_ts - 86400, "limittononsuspendedevents": True},
            },
            {
                "index": 1,
                "methodname": "core_course_get_enrolled_courses_by_timeline_classification",
                "args": {"offset": 0, "limit": 30, "classification": "all", "sort": "fullname"},
            },
        ]

        ajax_res = None
        try:
            ajax_res = _moodle_ajax(opener, sesskey, calls)
        except Exception:
            ajax_res = None

        if _ajax_needs_relogin(ajax_res):
            opener, sesskey, err = _get_session(username, password, force_login=True)
            if err:
                return {"ok": False, "message": err, "data": cached}
            ajax_res = _moodle_ajax(opener, sesskey, calls)

        with _session_lock:
            _session_state["ts"] = time.time()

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
                raw_visible = []
                for c in (ajax_res[1].get("data") or {}).get("courses", []):
                    cname = str(c.get("fullname") or c.get("shortname") or "Course")[:52]
                    ccode = str(c.get("shortname") or "")[:20]
                    curl = c.get("viewurl") or MOODLE_MY_URL
                    cid = c.get("id") or _extract_course_id(curl)
                    visible = c.get("visible", True)
                    if visible is False:
                        continue
                    item = {
                        "id": cid,
                        "name": cname,
                        "code": ccode,
                        "url": curl,
                        "progress": c.get("progress"),
                    }
                    raw_visible.append(item)
                    if course_filter == "all" or _is_sem2_course(cname, ccode, visible=visible):
                        courses.append(item)
                if not courses and raw_visible and course_filter != "all":
                    non_sem1 = [it for it in raw_visible if not _SEM1_EXCLUDE_RE.search(f"{it['code']} {it['name']}")]
                    courses = non_sem1 or raw_visible

        limit_courses = 24 if course_filter == "all" else 10
        updated = save_moodle_cache({
            "deadlines": deadlines[:15],
            "courses": courses[:limit_courses],
            "last_synced": datetime.now().strftime("%I:%M %p").lstrip("0"),
        })

        elapsed = round(time.perf_counter() - t0, 1)
        scope_lbl = "courses" if course_filter == "all" else "Sem 2 courses"
        return {
            "ok": True,
            "message": f"Moodle synced in {elapsed}s • {len(updated['deadlines'])} due, {len(updated['courses'])} {scope_lbl}",
            "data": updated,
        }

    except Exception as e:
        return {"ok": False, "message": f"Moodle sync error: {str(e)[:120]}", "data": cached}
    finally:
        _sync_lock.release()


# ---------------- Course Modules, Notes Download & Class Videos ----------------

def _attach_download_status(course_id, sections):
    dmap = get_downloads_map()
    enriched = []
    for sec in sections:
        items = []
        for it in sec.get("items", []):
            key = f"{course_id}:{it.get('id')}"
            local_path = dmap.get(key, "")
            exists = bool(local_path and os.path.exists(local_path))
            items.append({**it, "key": key, "downloaded": exists, "local_path": local_path if exists else ""})
        enriched.append({
            "id": sec.get("id", ""),
            "number": sec.get("number", 0),
            "title": sec.get("title", "Module"),
            "items": items,
        })
    return enriched


def _parse_course_state_fallback(opener, sesskey, course_id):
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

    target_url = course_url if _is_moodle_url(course_url) else f"{MOODLE_BASE}/course/view.php?id={cid}"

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
    if not _is_moodle_url(item_url):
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


def _build_stream_payload(stream_url, external_url, title, provider="Moodle Recording"):
    clean_url = _strip_forcedownload(stream_url)
    return {
        "ok": True,
        "kind": "video",
        "provider": provider,
        "title": title or "Class Video",
        "stream_url": f"/api/moodle/video/stream?url={urllib.parse.quote(clean_url, safe='')}",
        "external_url": external_url,
    }


def _scan_html_for_video(html_text, base_url, item_name, item_url):
    unescaped = html_lib.unescape(html_text or "")
    candidates = []
    for pat in (
        r'(?:src|href|data-src)\s*=\s*["\']([^"\']+)["\']',
        r'"(?:src|file|url|streamUrl|videoUrl)"\s*:\s*"([^"]+)"',
        r'(https?://[^\s"\'<>\\]+)',
    ):
        for m in re.finditer(pat, unescaped, re.I):
            raw = m.group(1).replace("\\/", "/").strip()
            if raw and not raw.startswith(("javascript:", "data:", "#")):
                candidates.append(urllib.parse.urljoin(base_url, raw))

    seen = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        found = _extract_video_embed(cand)
        if found:
            if found["kind"] == "video" and _is_moodle_url(found["raw_url"]):
                return _build_stream_payload(found["raw_url"], item_url, item_name)
            return {"ok": True, "title": item_name or "Class Video", **found}
    return None


def resolve_moodle_video(username, password, item_url, item_name="", item_key=""):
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
        if direct["kind"] == "video" and _is_moodle_url(direct["raw_url"]):
            return _build_stream_payload(direct["raw_url"], item_url, item_name or "Class Recording", provider="Moodle Video")
        return {"ok": True, "title": item_name or "Class Video", **direct}

    if not _is_moodle_url(item_url):
        return {"ok": False, "message": "Unsupported video URL.", "external_url": item_url}

    probe_url = item_url
    if ("/mod/resource/view.php" in probe_url or "/mod/url/view.php" in probe_url) and "redirect=" not in probe_url:
        probe_url += ("&" if "?" in probe_url else "?") + "redirect=1"

    for force_login in (False, True):
        opener, _, err = _get_session(username, password, force_login=force_login)
        if err:
            return {"ok": False, "message": err, "external_url": item_url}

        try:
            req = urllib.request.Request(
                probe_url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36",
                    "Range": "bytes=0-65535",
                },
            )
            with opener.open(req, timeout=12.0) as resp:
                final_url = resp.geturl()
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                cdisp = resp.headers.get("Content-Disposition") or ""

                if "/login/" in final_url.lower():
                    if not force_login:
                        continue
                    return {"ok": False, "message": "Moodle session expired — opening in Moodle.", "external_url": item_url}

                if ctype.startswith("video/"):
                    return _build_stream_payload(final_url, final_url, item_name)

                emb = _extract_video_embed(final_url)
                if emb:
                    if emb["kind"] == "video" and _is_moodle_url(emb["raw_url"]):
                        return _build_stream_payload(emb["raw_url"], final_url, item_name)
                    return {"ok": True, "title": item_name or "Class Video", **emb}

                # Moodle pluginfile often serves .mp4/.mkv as application/octet-stream
                if ctype == "application/octet-stream":
                    has_vid_ext = any(ext in (final_url + " " + cdisp).lower() for ext in _VIDEO_MIME_MAP)
                    if has_vid_ext or _VIDEO_TITLE_RE.search(item_name or ""):
                        return _build_stream_payload(final_url, final_url, item_name)

                if "html" in ctype or not ctype:
                    html_txt = resp.read(250_000).decode("utf-8", errors="ignore")
                    if not force_login and ("/login/index.php" in html_txt.lower() and 'name="password"' in html_txt.lower()):
                        continue
                    found = _scan_html_for_video(html_txt, final_url, item_name, item_url)
                    if found:
                        return found

                return {"ok": False, "message": "No playable video found here—opening in Moodle instead.", "external_url": item_url}
        except Exception as e:
            if not force_login:
                continue
            return {"ok": False, "message": f"Video load error: {str(e)[:90]}", "external_url": item_url}

    return {"ok": False, "message": "No playable video found here—opening in Moodle instead.", "external_url": item_url}


def open_moodle_video_stream(username, password, video_url, range_header=None):
    if not _is_moodle_url(video_url):
        return None, "Blocked non-Moodle stream URL."
    clean_url = _strip_forcedownload(video_url)

    for force_login in (False, True):
        opener, _, err = _get_session(username, password, force_login=force_login)
        if err:
            return None, err

        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36"}
        if range_header:
            headers["Range"] = range_header
        req = urllib.request.Request(clean_url, headers=headers)
        try:
            resp = opener.open(req, timeout=20.0)
            final_url = (resp.geturl() or "").lower()
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if "/login/" in final_url or "text/html" in ctype:
                try:
                    resp.close()
                except Exception:
                    pass
                if not force_login:
                    continue
                return None, "Moodle session expired for video stream."
            return resp, ""
        except urllib.error.HTTPError as he:
            if he.code in (200, 206):
                return he, ""
            if he.code in (401, 403) and not force_login:
                continue
            return None, f"Stream HTTP {he.code}"
        except Exception as e:
            if not force_login:
                continue
            return None, str(e)

    return None, "Could not open Moodle video stream."


# ---------------- WebView Auto-Login & Freeze-Recovery JS ----------------

def build_moodle_login_js(username, password):
    template = r"""
    (function() {
        const href = (window.location.href || "").toLowerCase();
        const u = document.querySelector('#username, input[name="username"]');
        const p = document.querySelector('#password, input[name="password"]');
        if (!u || !p) {
            if (!href.includes("/login/")) sessionStorage.removeItem('__hub_moodle_attempts');
            return "not_login_page";
        }

        const attempts = parseInt(sessionStorage.getItem('__hub_moodle_attempts') || "0", 10);
        const errBox = document.querySelector('.loginerrors, #loginerrormessage');
        const alertBox = document.querySelector('.alert-danger');
        const errTxt = ((errBox && errBox.textContent) || (alertBox && alertBox.textContent) || "").toLowerCase();
        const isInvalidCreds = !!errBox || errTxt.includes("invalid login") || errTxt.includes("incorrect") || errTxt.includes("try again");

        if (attempts >= 1 && (isInvalidCreds || attempts >= 2)) {
            return "auth_error";
        }
        if (window.__hubMoodleLoginSent) return "already_sent";

        window.__hubMoodleLoginSent = true;
        sessionStorage.setItem('__hub_moodle_attempts', String(attempts + 1));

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
        setTimeout(() => {
            if (btn && !btn.disabled) btn.click();
            else if (form) form.submit();
        }, 60);
        return "submitted";
    })();
    """
    return template.replace("__USER__", json.dumps(username)).replace("__PASS__", json.dumps(password))


def build_moodle_fix_js():
    return r"""
    (function() {
        if (window.__hubMoodleGuard) return;
        window.__hubMoodleGuard = true;
        if (!(window.location.pathname || "").toLowerCase().startsWith("/my")) return;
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