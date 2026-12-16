import hashlib
import http.cookiejar
import json
import math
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

CACHE_FILE = os.path.join(DATA_DIR, "fedena_cache.json")
DEBUG_FILE = os.path.join(DATA_DIR, "fedena_debug.json")

FEDENA_BASE = "https://fedena.rajagiri.edu/"
FEDENA_ATTENDANCE_URL = "https://fedena.rajagiri.edu/attendance_reports/consolidated_attendance_report"
SYNC_COOLDOWN_SEC = 5
_SESSION_TTL_SEC = 900.0

_sync_lock = threading.Lock()
_session_lock = threading.Lock()
_last_sync_ts = 0.0
_SSL_CTX = ssl._create_unverified_context()
_session_state = {"opener": None, "username": "", "pw_hash": "", "ts": 0.0, "cj": None}


# ---------------- 75% Attendance Math & Payload Enrichment ----------------

def calc_attendance_metrics(present, total, od=0, include_od=False, target_pct=75.0, fallback_pct=None, no_classes=False):
    """Computes percentage and exact 75% (or custom target) safe-skip / recovery hours."""
    present = max(0.0, float(present or 0))
    total = max(0.0, float(total or 0))
    od = max(0.0, float(od or 0))
    target_pct = max(50.0, min(95.0, float(target_pct or 75.0)))
    ratio = target_pct / 100.0

    if no_classes:
        return {
            "effective_present": 0,
            "pct": None,
            "status": "pending",
            "margin_hours": 0,
            "margin_text": "No classes held yet",
        }

    if total <= 0:
        if fallback_pct is not None:
            pct = round(float(fallback_pct), 2)
            status = "safe" if pct >= target_pct else ("danger" if pct < (target_pct - 5) else "warning")
            return {
                "effective_present": round(present, 1),
                "pct": pct,
                "status": status,
                "margin_hours": 0,
                "margin_text": "Above target" if pct >= target_pct else f"Below {int(target_pct)}% target",
            }
        return {
            "effective_present": 0,
            "pct": 0.0,
            "status": "empty",
            "margin_hours": 0,
            "margin_text": "No attendance synced yet",
        }

    effective = min(total, present + (od if include_od else 0.0))
    pct = round((effective / total) * 100.0, 2)

    if pct >= target_pct:
        safe_skip = max(0, math.floor((effective / ratio) - total))
        if safe_skip == 0:
            margin_text = f"On the edge ({int(target_pct)}% limit)"
        else:
            unit = "hr" if safe_skip == 1 else "hrs"
            margin_text = f"Safe to skip {safe_skip} {unit}"
        return {
            "effective_present": round(effective, 1),
            "pct": pct,
            "status": "safe",
            "margin_hours": safe_skip,
            "margin_text": margin_text,
        }

    need = max(1, math.ceil(((ratio * total) - effective) / (1.0 - ratio)))
    unit = "hr" if need == 1 else "hrs"
    return {
        "effective_present": round(effective, 1),
        "pct": pct,
        "status": "danger" if pct < (target_pct - 5) else "warning",
        "margin_hours": -need,
        "margin_text": f"Attend next {need} {unit}",
    }


def _normalize_subjects(subjects):
    """Ensures subjects is always a clean list of dicts so malformed cache data never crashes."""
    if isinstance(subjects, str):
        try:
            subjects = json.loads(subjects)
        except Exception:
            return []
    if isinstance(subjects, dict):
        subjects = list(subjects.values())
    if not isinstance(subjects, list):
        return []
    return [s for s in subjects if isinstance(s, dict)]


def enrich_fedena_payload(data):
    """Attaches calculated overall & per-subject 75% metrics to cached Fedena data."""
    if not isinstance(data, dict):
        data = {}

    include_od = bool(data.get("include_od", False))
    target_pct = float(data.get("target_pct", 75.0) or 75.0)
    subjects = _normalize_subjects(data.get("subjects", []))

    active_subjects = []
    pending_subjects = []
    sum_present = 0.0
    sum_total = 0.0
    sum_od = 0.0

    for sub in subjects:
        p = float(sub.get("present", 0) or 0)
        t = float(sub.get("total", 0) or 0)
        o = float(sub.get("od", 0) or 0)
        is_pending = bool(sub.get("no_classes")) or (t <= 0 and sub.get("pct") is None)
        fb_pct = sub.get("pct_with_od") if include_od and sub.get("pct_with_od") is not None else sub.get("pct")

        if not is_pending:
            sum_present += p
            sum_total += t
            sum_od += o

        m = calc_attendance_metrics(
            p,
            t,
            o,
            include_od=include_od,
            target_pct=target_pct,
            fallback_pct=fb_pct if t <= 0 else None,
            no_classes=is_pending,
        )
        entry = {
            "name": sub.get("name", "Subject"),
            "code": sub.get("code", ""),
            "present": int(p) if p.is_integer() else round(p, 1),
            "total": int(t) if t.is_integer() else round(t, 1),
            "od": int(o) if o.is_integer() else round(o, 1),
            "pct_with_od": sub.get("pct_with_od"),
            "no_classes": is_pending,
            **m,
        }
        if is_pending:
            pending_subjects.append(entry)
        else:
            active_subjects.append(entry)

    enriched_subjects = active_subjects + pending_subjects

    overall_present = float(data.get("present", 0) or 0)
    overall_total = float(data.get("total", 0) or 0)
    overall_od = float(data.get("od", 0) or 0)
    overall_fb = data.get("overall_pct")

    if active_subjects and sum_total > 0 and overall_total == 0:
        overall_present = sum_present
        overall_total = sum_total
        overall_od = sum_od

    if overall_total == 0 and overall_fb is None and active_subjects:
        valid_pcts = [s["pct"] for s in active_subjects if s.get("pct") is not None]
        if valid_pcts:
            overall_fb = round(sum(valid_pcts) / len(valid_pcts), 2)

    overall_metrics = calc_attendance_metrics(
        overall_present,
        overall_total,
        overall_od,
        include_od=include_od,
        target_pct=target_pct,
        fallback_pct=overall_fb if overall_total <= 0 else None,
        no_classes=(bool(pending_subjects) and not active_subjects and overall_total <= 0 and overall_fb is None),
    )

    return {
        "student_name": data.get("student_name", ""),
        "semester": data.get("semester", ""),
        "attendance_url": data.get("attendance_url", FEDENA_ATTENDANCE_URL),
        "present": int(overall_present) if overall_present.is_integer() else round(overall_present, 1),
        "total": int(overall_total) if overall_total.is_integer() else round(overall_total, 1),
        "od": int(overall_od) if overall_od.is_integer() else round(overall_od, 1),
        "include_od": include_od,
        "target_pct": target_pct,
        "last_synced": data.get("last_synced", ""),
        "subjects": enriched_subjects,
        "overall": overall_metrics,
    }


# ---------------- Local Cache Helpers ----------------

def get_fedena_cache():
    default_data = {
        "student_name": "",
        "semester": "",
        "attendance_url": FEDENA_ATTENDANCE_URL,
        "present": 0,
        "total": 0,
        "od": 0,
        "include_od": False,
        "target_pct": 75.0,
        "last_synced": "",
        "subjects": [],
    }
    if not os.path.exists(CACHE_FILE):
        return enrich_fedena_payload(default_data)
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            default_data.update(raw)
        return enrich_fedena_payload(default_data)
    except Exception:
        return enrich_fedena_payload({**default_data, "subjects": []})


def save_fedena_cache(raw_data):
    if not isinstance(raw_data, dict):
        raw_data = {}
    existing = get_fedena_cache()
    raw_subjects = raw_data.get("subjects") if "subjects" in raw_data else existing.get("subjects", [])
    merged = {
        "student_name": raw_data.get("student_name", existing.get("student_name", "")),
        "semester": raw_data.get("semester", existing.get("semester", "")),
        "attendance_url": raw_data.get("attendance_url") or existing.get("attendance_url") or FEDENA_ATTENDANCE_URL,
        "present": raw_data.get("present", 0),
        "total": raw_data.get("total", 0),
        "od": raw_data.get("od", 0),
        "overall_pct": raw_data.get("overall_pct", None),
        "include_od": raw_data.get("include_od", existing.get("include_od", False)),
        "target_pct": raw_data.get("target_pct", existing.get("target_pct", 75.0)),
        "last_synced": raw_data.get("last_synced", existing.get("last_synced", "")),
        "subjects": _normalize_subjects(raw_subjects),
    }
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(merged, f, indent=2)
    except Exception:
        pass
    return enrich_fedena_payload(merged)


def update_fedena_prefs(include_od=None, target_pct=None):
    cur = get_fedena_cache()
    if include_od is not None:
        cur["include_od"] = bool(include_od)
    if target_pct is not None:
        try:
            cur["target_pct"] = max(50.0, min(95.0, float(target_pct)))
        except ValueError:
            pass
    return save_fedena_cache(cur)


# ---------------- Lightweight HTML Parser (No External Packages) ----------------

class _FedenaHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = []
        self._cur_form = None
        self.links = []
        self._cur_link = None
        self.tables = []
        self._table_stack = []
        self._in_cell = False
        self._cell_buf = []
        self.csrf_token = ""

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        t = tag.lower()

        if t == "meta" and (attr.get("name") or "").lower() == "csrf-token":
            self.csrf_token = attr.get("content", "")

        elif t == "form":
            self._cur_form = {
                "action": attr.get("action", ""),
                "method": (attr.get("method") or "post").lower(),
                "inputs": [],
            }
            self.forms.append(self._cur_form)

        elif t == "input" and self._cur_form is not None:
            self._cur_form["inputs"].append({
                "name": attr.get("name", ""),
                "type": (attr.get("type") or "text").lower(),
                "value": attr.get("value", ""),
                "id": attr.get("id", ""),
            })

        elif t == "a" and attr.get("href"):
            self._cur_link = {"href": attr.get("href", ""), "buf": []}

        elif t == "table":
            self._table_stack.append([])

        elif t == "tr" and self._table_stack:
            self._table_stack[-1].append([])

        elif t in ("td", "th") and self._table_stack and self._table_stack[-1]:
            self._in_cell = True
            self._cell_buf = []

    def handle_data(self, data):
        if self._cur_link is not None:
            self._cur_link["buf"].append(data)
        if self._in_cell:
            self._cell_buf.append(data)

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "form":
            self._cur_form = None
        elif t == "a" and self._cur_link is not None:
            text = re.sub(r"\s+", " ", "".join(self._cur_link["buf"])).strip()
            self.links.append({"href": self._cur_link["href"], "text": text})
            self._cur_link = None
        elif t in ("td", "th") and self._in_cell:
            cell_txt = re.sub(r"\s+", " ", "".join(self._cell_buf)).strip()
            if self._table_stack and self._table_stack[-1]:
                self._table_stack[-1][-1].append(cell_txt)
            self._in_cell = False
            self._cell_buf = []
        elif t == "table" and self._table_stack:
            tbl = [r for r in self._table_stack.pop() if r]
            if tbl:
                self.tables.append(tbl)


def _parse_num(s):
    if s is None:
        return None
    cleaned = str(s).replace(",", "").replace("%", "").strip()
    if not cleaned:
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", cleaned):
        return float(cleaned)
    return None


def _find_header_row_idx(rows):
    for idx, row in enumerate(rows[:4]):
        joined = " ".join(c.lower() for c in row)
        if any(k in joined for k in ("subject", "total hours attended", "duty leave", "percentage")):
            if any(k in joined for k in ("attend", "present", "percentage", "duty leave")):
                return idx
    return -1


def _extract_attendance_from_tables(tables, page_url):
    """Parses Rajagiri's 6-column Consolidated attendance report (and generic Fedena tables)."""
    subjects = []
    overall_present = 0.0
    overall_total = 0.0
    overall_od = 0.0
    overall_pct = None

    for rows in tables:
        if len(rows) < 2:
            continue
        hdr_idx = _find_header_row_idx(rows)
        if hdr_idx < 0:
            continue

        headers = [c.lower() for c in rows[hdr_idx]]

        def find_col(pred):
            for idx, h in enumerate(headers):
                if pred(h):
                    return idx
            return -1

        idx_sub = find_col(lambda h: h == "subject" or "subject" in h or "course" in h or "paper" in h)
        idx_code = find_col(lambda h: h == "code" or "code" in h)
        idx_pres = find_col(lambda h: ("attended" in h or "present" in h) and "duty" not in h and "od" not in h)
        idx_pres_od = find_col(lambda h: ("duty" in h or "od" in h) and ("attended" in h or "hour" in h or "total" in h))
        idx_pct = find_col(lambda h: ("percent" in h or "%" in h) and "duty" not in h and "od" not in h)
        idx_pct_od = find_col(lambda h: ("percent" in h or "%" in h) and ("duty" in h or "od" in h))
        idx_tot = find_col(
            lambda h: (
                "working" in h or "held" in h or "conducted" in h or "max" in h or h in ("total", "total hours")
            ) and "attended" not in h and "duty" not in h
        )
        idx_abs = find_col(lambda h: "absent" in h or "leaves" in h)

        is_consolidated = idx_pres >= 0 and idx_pct >= 0 and idx_tot < 0

        for cells in rows[hdr_idx + 1:]:
            if len(cells) < 2:
                continue
            label = cells[idx_sub] if (0 <= idx_sub < len(cells)) else cells[0]
            code = cells[idx_code] if (0 <= idx_code < len(cells)) else ""
            if not label:
                continue

            is_total = bool(re.fullmatch(r"(total|overall|aggregate|grand total)", label.strip(), re.I))
            pres = _parse_num(cells[idx_pres]) if (0 <= idx_pres < len(cells)) else None
            pres_od = _parse_num(cells[idx_pres_od]) if (0 <= idx_pres_od < len(cells)) else None
            pct_val = _parse_num(cells[idx_pct]) if (0 <= idx_pct < len(cells)) else None
            pct_od_val = _parse_num(cells[idx_pct_od]) if (0 <= idx_pct_od < len(cells)) else None
            tot = _parse_num(cells[idx_tot]) if (0 <= idx_tot < len(cells)) else None
            ab = _parse_num(cells[idx_abs]) if (0 <= idx_abs < len(cells)) else None

            if is_consolidated:
                od = max(0.0, pres_od - pres) if (pres is not None and pres_od is not None) else 0.0
                if tot is None:
                    if pres and pct_val and pct_val > 0:
                        tot = round((pres * 100.0) / pct_val)
                    elif pres_od and pct_od_val and pct_od_val > 0:
                        tot = round((pres_od * 100.0) / pct_od_val)

                no_classes = (
                    pct_val is None
                    and pct_od_val is None
                    and (pres is None or pres == 0)
                    and (pres_od is None or pres_od == 0)
                )

                if is_total:
                    if pres is not None:
                        overall_present = pres
                    if tot and tot > 0:
                        overall_total = tot
                    overall_od = od
                    if pct_val is not None:
                        overall_pct = pct_val
                else:
                    subjects.append({
                        "name": label[:48],
                        "code": code[:16],
                        "present": pres or 0,
                        "total": tot if (tot and tot > 0) else 0,
                        "od": od,
                        "pct": pct_val,
                        "pct_with_od": pct_od_val,
                        "no_classes": no_classes,
                    })
                continue

            if pres is None and tot is not None and ab is not None:
                pres = max(0.0, tot - ab)
            if pres is not None and tot is not None and tot > 0 and pres <= tot * 1.1:
                if is_total:
                    overall_present = pres
                    overall_total = tot
                else:
                    subjects.append({
                        "name": label[:48],
                        "code": code[:16],
                        "present": pres,
                        "total": tot,
                        "od": 0,
                        "pct": pct_val,
                        "no_classes": False,
                    })

        if subjects or overall_total > 0 or overall_pct is not None:
            return {
                "attendance_url": page_url,
                "present": overall_present,
                "total": overall_total,
                "od": overall_od,
                "overall_pct": overall_pct,
                "subjects": subjects,
            }

    return None


def _http_get(opener, url, timeout=10.0):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    last_err = None
    for attempt in range(2):
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.geturl(), resp.read().decode("utf-8", errors="ignore")
        except Exception as e:
            last_err = e
            if attempt == 0:
                time.sleep(0.25)
    raise last_err


def _http_post(opener, url, payload, referer="", timeout=10.0):
    data = urllib.parse.urlencode(payload).encode("utf-8")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Origin": FEDENA_BASE.rstrip("/"),
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with opener.open(req, timeout=timeout) as resp:
        return resp.geturl(), resp.read().decode("utf-8", errors="ignore")


def _find_login_form(forms):
    for f in forms:
        for inp in f["inputs"]:
            if inp["type"] == "password" or "password" in inp["name"].lower():
                return f
    return None


def _pw_digest(password):
    return hashlib.sha256((password or "").encode("utf-8")).hexdigest()


def _invalidate_session():
    with _session_lock:
        _session_state.update({"opener": None, "username": "", "pw_hash": "", "ts": 0.0, "cj": None})


def _get_session(username, password, force_login=False):
    """Returns a cached authenticated opener + (dash_url, dash_html) when fresh login occurred."""
    username = (username or "").strip()
    password = password or ""
    pw_h = _pw_digest(password)
    if not username or not password:
        return None, "", "", "Save Fedena credentials in the Vault first."

    with _session_lock:
        now = time.time()
        if (
            not force_login
            and _session_state["opener"] is not None
            and _session_state["username"] == username
            and _session_state["pw_hash"] == pw_h
            and (now - _session_state["ts"] < _SESSION_TTL_SEC)
        ):
            return _session_state["opener"], "", "", ""

        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=_SSL_CTX),
            urllib.request.HTTPCookieProcessor(cj),
        )

        login_url, login_html = _http_get(opener, FEDENA_BASE)
        p_login = _FedenaHTMLParser()
        p_login.feed(login_html)
        form = _find_login_form(p_login.forms)
        if not form:
            return None, "", "", "Could not detect Fedena login form."

        payload = {}
        user_field = "user[username]"
        pass_field = "user[password]"
        for inp in form["inputs"]:
            name = inp["name"]
            if not name:
                continue
            itype = inp["type"]
            if itype == "password" or "password" in name.lower():
                pass_field = name
            elif itype == "text" and ("user" in name.lower() or "login" in name.lower()):
                user_field = name
            elif itype in ("hidden", "submit"):
                payload[name] = inp["value"]

        if p_login.csrf_token and "authenticity_token" not in payload:
            payload["authenticity_token"] = p_login.csrf_token
        payload[user_field] = username
        payload[pass_field] = password

        post_url = urllib.parse.urljoin(login_url, form["action"] or "/")
        dash_url, dash_html = _http_post(opener, post_url, payload, referer=login_url)

        p_dash = _FedenaHTMLParser()
        p_dash.feed(dash_html)
        if _find_login_form(p_dash.forms):
            _session_state.update({"opener": None, "username": "", "pw_hash": "", "ts": 0.0, "cj": None})
            return None, "", "", "Fedena login rejected. Check your username/password in the Vault."

        _session_state.update({"opener": opener, "username": username, "pw_hash": pw_h, "ts": time.time(), "cj": cj})
        return opener, dash_url, dash_html, ""


def get_session_cookies(username=""):
    """Returns cached Fedena session cookies without blocking on network."""
    with _session_lock:
        cj = _session_state.get("cj")
        if cj is None or (_session_state.get("username") and username and _session_state["username"] != username.strip()):
            return []
        if time.time() - _session_state.get("ts", 0.0) >= _SESSION_TTL_SEC:
            return []
        return list(cj)


def test_fedena_login(username, password):
    _, _, _, err = _get_session(username, password, force_login=True)
    if err:
        return False, err
    return True, "Fedena ERP login verified!"


def _rank_next_hop_urls(links, base_url, extra_html=""):
    candidates = []
    seen = set()

    def add(raw_href, score):
        href = (raw_href or "").strip()
        if not href or href == "#" or href.lower().startswith("javascript:"):
            return
        full = urllib.parse.urljoin(base_url, href).split("#")[0]
        low = full.lower()
        if any(bad in low for bad in ("logout", "sign_out", "setting", "pdf", "leave_application", "csv", "xls")):
            return
        p = urllib.parse.urlparse(full)
        if p.scheme != "https" or (p.hostname or "").lower() != "fedena.rajagiri.edu":
            return
        if full not in seen:
            seen.add(full)
            candidates.append((score, full))

    for lnk in links:
        href = lnk.get("href", "")
        txt = (lnk.get("text") or "").strip().lower()
        low_h = href.lower()
        score = 0

        if any(k in txt for k in ("current attendnce", "current attendance", "consolidated attendance", "attendance report")):
            score = 100
        elif "attendance" in txt or "attendnce" in txt:
            score = 88
        elif "attendance_report" in low_h or "student_attendance" in low_h or "consolidated" in low_h:
            score = 92
        elif "attend" in low_h:
            score = 80
        elif "report center" in txt or "report_center" in low_h or "reports" in txt or "/student/reports" in low_h:
            score = 68
        elif "my profile" in txt or txt == "profile" or "/student/profile" in low_h:
            score = 55

        if score > 0:
            add(href, score)

    for m in re.finditer(r"""['"]((?:/|https?://fedena\.rajagiri\.edu/)[^'"\s<>]*(?:attend|report|profile)[^'"\s<>]*)['"]""", extra_html, re.I):
        path = m.group(1)
        if not any(ext in path.lower() for ext in (".js", ".css", ".png", ".jpg", ".svg", ".ico", ".pdf")):
            low_p = path.lower()
            sc = 82 if "attend" in low_p else (62 if "report" in low_p else 45)
            add(path, sc)

    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates


def _finish_sync(parsed, t0):
    parsed["last_synced"] = datetime.now().strftime("%I:%M %p").lstrip("0")
    updated = save_fedena_cache(parsed)
    elapsed = round(time.perf_counter() - t0, 1)
    ov = updated["overall"]
    summary = f"{ov['pct']}% ({ov['margin_text']})" if ov.get("pct") is not None else "No classes held yet"
    return {
        "ok": True,
        "message": f"Fedena synced in {elapsed}s • {summary}",
        "data": updated,
    }


def sync_fedena_http(username, password, force=False):
    """
    Fast Pure-HTTP Fedena sync with 15-minute persistent session caching:
    - Reuses active cookies (1 HTTPS request total -> ~0.3-0.5s).
    - Re-authenticates automatically once if session expires.
    """
    global _last_sync_ts
    username = (username or "").strip()
    password = password or ""
    cached = get_fedena_cache()

    if not username or not password:
        return {"ok": False, "message": "Save Fedena credentials in the Vault first.", "data": cached}

    now = time.time()
    if not force and (now - _last_sync_ts) < SYNC_COOLDOWN_SEC:
        wait_s = max(1, int(SYNC_COOLDOWN_SEC - (now - _last_sync_ts)))
        return {"ok": False, "message": f"Wait {wait_s}s before syncing Fedena again.", "data": cached}

    if not _sync_lock.acquire(blocking=False):
        return {"ok": False, "message": "Fedena sync already running...", "data": cached}

    _last_sync_ts = now
    t0 = time.perf_counter()

    try:
        opener, dash_url, dash_html, err = _get_session(username, password, force_login=False)
        if err:
            return {"ok": False, "message": err, "data": cached}

        used_cached_session = not bool(dash_html)
        direct_urls = []
        for u in (
            cached.get("attendance_url"),
            FEDENA_ATTENDANCE_URL,
            "https://fedena.rajagiri.edu/student_attendance_reports",
            "https://fedena.rajagiri.edu/attendance_reports",
        ):
            if u and u not in direct_urls:
                direct_urls.append(u)

        debug_visited = []

        def _try_direct(op):
            for url in direct_urls:
                try:
                    final_url, html = _http_get(op, url, timeout=7.0)
                    p = _FedenaHTMLParser()
                    p.feed(html)
                    if _find_login_form(p.forms):
                        return None, True
                    debug_visited.append({"score": 120, "url": final_url, "tables": len(p.tables)})
                    parsed = _extract_attendance_from_tables(p.tables, final_url)
                    if parsed:
                        return parsed, False
                except Exception as e:
                    debug_visited.append({"score": 120, "url": url, "error": str(e)[:80]})
            return None, False

        parsed, session_expired = _try_direct(opener)
        if parsed:
            with _session_lock:
                _session_state["ts"] = time.time()
            return _finish_sync(parsed, t0)

        # If cached session expired, re-login cleanly once and retry direct fetch
        if used_cached_session and session_expired:
            opener, dash_url, dash_html, err = _get_session(username, password, force_login=True)
            if err:
                return {"ok": False, "message": err, "data": cached}
            parsed, _ = _try_direct(opener)
            if parsed:
                return _finish_sync(parsed, t0)

        # Fallback breadcrumb crawler only if direct endpoint changed
        if not dash_html:
            dash_url, dash_html = _http_get(opener, FEDENA_BASE, timeout=7.0)
        p_dash = _FedenaHTMLParser()
        p_dash.feed(dash_html)
        if _find_login_form(p_dash.forms):
            _invalidate_session()
            return {"ok": False, "message": "Fedena session expired. Try Sync again.", "data": cached}

        queued = {dash_url.split("#")[0]} | {u.split("#")[0] for u in direct_urls}
        queue = []

        def enqueue(score, url):
            clean = url.split("#")[0]
            if clean and clean not in queued:
                queued.add(clean)
                queue.append((score, clean))

        for sc, u in _rank_next_hop_urls(p_dash.links, dash_url, extra_html=dash_html):
            enqueue(sc, u)

        try:
            _, menu_raw = _http_get(opener, urllib.parse.urljoin(FEDENA_BASE, "/user/get_autosuggest_menuitems"), timeout=4.0)
            for sc, u in _rank_next_hop_urls([], FEDENA_BASE, extra_html=menu_raw):
                enqueue(sc, u)
        except Exception:
            pass

        steps = 0
        while queue and steps < 8:
            queue.sort(key=lambda x: x[0], reverse=True)
            score, url = queue.pop(0)
            steps += 1
            try:
                final_url, html = _http_get(opener, url, timeout=7.0)
                p = _FedenaHTMLParser()
                p.feed(html)
                debug_visited.append({"score": score, "url": final_url, "tables": len(p.tables)})
                parsed = _extract_attendance_from_tables(p.tables, final_url)
                if parsed:
                    return _finish_sync(parsed, t0)
                for nsc, nu in _rank_next_hop_urls(p.links, final_url, extra_html=html)[:6]:
                    enqueue(nsc, nu)
            except Exception as e:
                debug_visited.append({"score": score, "url": url, "error": str(e)[:80]})

        with open(DEBUG_FILE, "w", encoding="utf-8") as df:
            json.dump({"dash_url": dash_url, "dash_links": p_dash.links[:40], "tried": debug_visited}, df, indent=2)

        return {
            "ok": False,
            "message": "Signed in, but couldn't read the Attendance Report table. Check fedena_debug.json.",
            "data": cached,
        }

    except Exception as e:
        return {"ok": False, "message": f"Fedena sync error: {str(e)[:120]}", "data": cached}
    finally:
        _sync_lock.release()


# ---------------- Auto-Capture Helper for "Open Portal" ----------------

def build_scrape_js():
    return r"""
    (function() {
        if (document.querySelector('#user_password, input[name="user[password]"]')) return null;

        const parseNum = (s) => {
            if (s === null || s === undefined) return NaN;
            const cleaned = String(s).replace(/,/g, '').replace('%', '').trim();
            if (!cleaned) return NaN;
            const m = cleaned.match(/^-?\d+(\.\d+)?$/);
            return m ? parseFloat(m[0]) : NaN;
        };

        let subjects = [];
        let overallPresent = 0, overallTotal = 0, overallOd = 0, overallPct = null;

        for (const table of Array.from(document.querySelectorAll('table'))) {
            const rows = Array.from(table.querySelectorAll('tr'));
            if (rows.length < 2) continue;

            let hdrIdx = -1;
            let headers = [];
            for (let i = 0; i < Math.min(4, rows.length); i++) {
                const h = Array.from(rows[i].querySelectorAll('th, td')).map(c =>
                    (c.innerText || '').replace(/\s+/g, ' ').trim().toLowerCase()
                );
                const joined = h.join(' ');
                if ((joined.includes('subject') || joined.includes('duty leave')) && (joined.includes('attend') || joined.includes('percent'))) {
                    hdrIdx = i;
                    headers = h;
                    break;
                }
            }
            if (hdrIdx < 0) continue;

            const idxSub = headers.findIndex(h => h === 'subject' || h.includes('subject') || h.includes('course'));
            const idxCode = headers.findIndex(h => h === 'code' || h.includes('code'));
            const idxPres = headers.findIndex(h => (h.includes('attended') || h.includes('present')) && !h.includes('duty') && !h.includes('od'));
            const idxPresOd = headers.findIndex(h => (h.includes('duty') || h.includes('od')) && (h.includes('attended') || h.includes('hour') || h.includes('total')));
            const idxPct = headers.findIndex(h => (h.includes('percent') || h.includes('%')) && !h.includes('duty') && !h.includes('od'));
            const idxPctOd = headers.findIndex(h => (h.includes('percent') || h.includes('%')) && (h.includes('duty') || h.includes('od')));

            if (idxPres < 0 || idxPct < 0) continue;

            for (let r = hdrIdx + 1; r < rows.length; r++) {
                const cells = Array.from(rows[r].querySelectorAll('td, th')).map(c => (c.innerText || '').replace(/\s+/g, ' ').trim());
                if (cells.length < 2) continue;
                const label = (idxSub >= 0 ? cells[idxSub] : cells[0]) || '';
                const code = (idxCode >= 0 && cells[idxCode]) ? cells[idxCode] : '';
                if (!label) continue;

                const pres = parseNum(cells[idxPres]);
                const presOd = idxPresOd >= 0 ? parseNum(cells[idxPresOd]) : NaN;
                const pctVal = parseNum(cells[idxPct]);
                const pctOdVal = idxPctOd >= 0 ? parseNum(cells[idxPctOd]) : NaN;
                const od = (!isNaN(pres) && !isNaN(presOd)) ? Math.max(0, presOd - pres) : 0;

                let tot = 0;
                if (!isNaN(pres) && pres > 0 && !isNaN(pctVal) && pctVal > 0) tot = Math.round((pres * 100.0) / pctVal);
                else if (!isNaN(presOd) && presOd > 0 && !isNaN(pctOdVal) && pctOdVal > 0) tot = Math.round((presOd * 100.0) / pctOdVal);

                const noClasses = (isNaN(pctVal) && isNaN(pctOdVal) && (isNaN(pres) || pres === 0));
                subjects.push({
                    name: label.slice(0, 48),
                    code: code.slice(0, 16),
                    present: isNaN(pres) ? 0 : pres,
                    total: tot,
                    od: od,
                    pct: isNaN(pctVal) ? null : pctVal,
                    pct_with_od: isNaN(pctOdVal) ? null : pctOdVal,
                    no_classes: noClasses
                });
            }
            if (subjects.length > 0) break;
        }

        const bodyTxt = (document.body ? document.body.innerText : '').toLowerCase();
        if (subjects.length === 0) {
            if (bodyTxt.includes('consolidated attendance report') || bodyTxt.includes('current attendnce report')) {
                return JSON.stringify({ attendance_url: window.location.href, subjects: [] });
            }
            return null;
        }
        return JSON.stringify({
            attendance_url: window.location.href,
            present: overallPresent,
            total: overallTotal,
            od: overallOd,
            overall_pct: overallPct,
            subjects: subjects
        });
    })();
    """