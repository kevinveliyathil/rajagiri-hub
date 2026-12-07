import json
import os
import re
from datetime import date, datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or BASE_DIR, "RajagiriHub")
os.makedirs(DATA_DIR, exist_ok=True)

DAILY_CACHE_FILE = os.path.join(DATA_DIR, "mail_daily_cache.json")
MAIL_DEBUG_FILE = os.path.join(DATA_DIR, "mail_agent_debug.json")

_TAG_RULES = (
    ("Exam", re.compile(r"\b(exam|cae|ese|internal|viva|hall\s*ticket|time\s*table|seating|valuation|revaluation|supplementary|test)\b", re.I)),
    ("Placement", re.compile(r"\b(placement|drive|recruit|interview|internship|aptitude|shortlist|package|ctc|company|resume|hire)\b", re.I)),
    ("Deadline", re.compile(r"\b(deadline|last\s*date|submit|submission|due\s*date|register\s*before|closing\s*date|mandatory|urgent|final\s*call)\b", re.I)),
    ("Fee", re.compile(r"\b(fee|tuition|payment|challan|fine|scholarship|dues|receipt|refund)\b", re.I)),
    ("Academic", re.compile(r"\b(assignment|lab|class|lecture|syllabus|attendance|moodle|fedena|seminar|project|workshop|module|timetable)\b", re.I)),
)

_ACTION_RE = re.compile(
    r"\b(submit|register|fill|mandatory|last\s*date|deadline|before|due|tomorrow|today|venue|room|lab|time|report\s*at|bring|link|form|apply|attend|confirm)\b",
    re.I,
)

_GREETING_RE = re.compile(
    r"^(dear\s+|hi\s+|hello\s+|greetings|warm\s+greetings|good\s+(morning|afternoon|evening)|respected\s+|sir/madam|to\s+all)",
    re.I,
)

_FOOTER_RE = re.compile(
    r"^(thanks\s*&?\s*regards|with\s+regards|best\s+regards|warm\s+regards|regards,|sincerely,|sent\s+from\s+my|--\s*$|confidentiality\s+notice|disclaimer|please\s+do\s+not\s+reply|on\s+.+wrote:$)",
    re.I,
)

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def _load_json(path, default):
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


def _save_json(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


def save_mail_debug(info):
    _save_json(MAIL_DEBUG_FILE, info)


def _norm_ws(s):
    return re.sub(r"[\s\u00a0\u202f]+", " ", str(s or "")).strip()


def _parse_gmail_row_date(date_title, date_short):
    """Parses Gmail row date strings across US, India/UK, and 24-hour formats into (YYYY-MM-DD, time_str)."""
    today = date.today()
    yest = today - timedelta(days=1)
    title = _norm_ws(date_title)
    short = _norm_ws(date_short)

    time_m = re.search(r"\b(\d{1,2}:\d{2}(?:\s*(?:AM|PM))?)\b", title or short, re.I)
    time_str = time_m.group(1).upper() if time_m else short

    # 1. Clock time in short column (e.g. "10:15 AM" or "14:30") always means Today in Gmail
    if re.fullmatch(r"\d{1,2}:\d{2}(?:\s*(?:AM|PM))?", short, re.I):
        return today.isoformat(), short.upper()

    # 2. "Dec 5, 2026" or "December 5, 2026"
    m1 = re.search(r"\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})\b", title)
    if m1 and m1.group(1).lower() in _MONTHS:
        try:
            d = date(int(m1.group(3)), _MONTHS[m1.group(1).lower()], int(m1.group(2)))
            return d.isoformat(), time_str
        except ValueError:
            pass

    # 3. "5 Dec 2026" or "5 December 2026"
    m2 = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3,9}),?\s+(\d{4})\b", title)
    if m2 and m2.group(2).lower() in _MONTHS:
        try:
            d = date(int(m2.group(3)), _MONTHS[m2.group(2).lower()], int(m2.group(1)))
            return d.isoformat(), time_str
        except ValueError:
            pass

    # 4. Numeric DD/MM/YYYY or MM/DD/YYYY (supports both India and US locales)
    m_num = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b", title or short)
    if m_num:
        a, b, yr = int(m_num.group(1)), int(m_num.group(2)), int(m_num.group(3))
        if yr < 100:
            yr += 2000
        cands = []
        for mo, dy in ((b, a), (a, b)):  # Try DD/MM first (India), then MM/DD (US)
            try:
                cands.append(date(yr, mo, dy))
            except ValueError:
                pass
        for cand in cands:
            if cand in (today, yest):
                return cand.isoformat(), time_str
        if cands:
            return cands[0].isoformat(), time_str

    # 5. "Dec 4" or "4 Dec" (without year)
    for text in (short, title):
        ms1 = re.search(r"\b([A-Za-z]{3,9})\s+(\d{1,2})\b", text)
        if ms1 and ms1.group(1).lower() in _MONTHS:
            try:
                d = date(today.year, _MONTHS[ms1.group(1).lower()], int(ms1.group(2)))
                if d > today + timedelta(days=2):
                    d = date(today.year - 1, d.month, d.day)
                return d.isoformat(), time_str
            except ValueError:
                pass

        ms2 = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\b", text)
        if ms2 and ms2.group(2).lower() in _MONTHS:
            try:
                d = date(today.year, _MONTHS[ms2.group(2).lower()], int(ms2.group(1)))
                if d > today + timedelta(days=2):
                    d = date(today.year - 1, d.month, d.day)
                return d.isoformat(), time_str
            except ValueError:
                pass

    return "", time_str


def _extract_links(text, html_links=None):
    raw_pairs = []
    for item in (html_links or []):
        if isinstance(item, dict):
            raw_pairs.append((str(item.get("label") or ""), str(item.get("url") or "")))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            raw_pairs.append((str(item[0] or ""), str(item[1] or "")))

    for m in re.finditer(r"https?://[^\s<>\"'\)\]]+", text or ""):
        raw_pairs.append(("", m.group(0).rstrip(".,;:")))

    seen = set()
    useful = []
    skip_domains = (
        "unsubscribe", "mailto:", "schemas.microsoft", "w3.org", "fonts.googleapis",
        "doubleclick", "google-analytics", "facebook.com", "twitter.com", "instagram.com",
        "mail.google.com/mail/u/", "accounts.google.com",
    )

    for label, url in raw_pairs:
        u = url.strip()
        low = u.lower()
        if not u.startswith(("http://", "https://")) or u in seen:
            continue
        if any(bad in low for bad in skip_domains):
            continue
        if any(low.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".css", ".ico")):
            continue
        seen.add(u)

        kind = "link"
        nice = label[:36] if (label and not label.lower().startswith("http")) else ""
        if "forms.gle" in low or "docs.google.com/forms" in low or "forms.office.com" in low:
            kind = "form"
            nice = nice or "Open Google Form"
        elif "meet.google.com" in low or "zoom.us" in low or "teams.microsoft.com" in low:
            kind = "meet"
            nice = nice or "Join Meeting"
        elif "drive.google.com" in low or "docs.google.com" in low:
            kind = "doc"
            nice = nice or "Open Drive Doc"
        elif "lms.rajagiri.edu" in low:
            kind = "moodle"
            nice = nice or "Open Moodle Link"
        elif "fedena.rajagiri.edu" in low:
            kind = "fedena"
            nice = nice or "Open Fedena"
        else:
            host = re.sub(r"^https?://(www\.)?", "", u).split("/")[0]
            nice = nice or host[:28]

        useful.append({"label": nice, "url": u, "kind": kind})

    order = {"form": 0, "meet": 1, "moodle": 2, "doc": 3, "fedena": 4, "link": 5}
    useful.sort(key=lambda x: order.get(x["kind"], 9))
    return useful[:5]


def _detect_event_date(subject, body_text):
    blob = f"{subject}\n{(body_text or '')[:1800]}"
    today = date.today()

    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})(?:[\s,]+(\d{4}))?\b", blob)
    if m and m.group(2).lower() in _MONTHS:
        mon = _MONTHS[m.group(2).lower()]
        day = int(m.group(1))
        yr = int(m.group(3)) if m.group(3) else today.year
        try:
            cand = date(yr, mon, day)
            if not m.group(3) and cand < today - timedelta(days=5):
                cand = date(yr + 1, mon, day)
            return cand.isoformat()
        except ValueError:
            pass

    m2 = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b", blob)
    if m2:
        d, mo, y = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        if y < 100:
            y += 2000
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            pass

    if re.search(r"\btomorrow\b", blob, re.I):
        return (today + timedelta(days=1)).isoformat()
    return ""


def _classify_tag(subject, text, links):
    blob = f"{subject} {(text or '')[:700]}"
    for tag, rx in _TAG_RULES:
        if rx.search(blob):
            return tag
    if any(l.get("kind") == "form" for l in (links or [])):
        return "Deadline"
    return "Circular"


def _summarize_mail(subject, body_text):
    lines = []
    for raw_ln in (body_text or "").splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if _FOOTER_RE.match(ln):
            break
        if ln.startswith(">"):
            continue
        if _GREETING_RE.match(ln) and len(ln) < 75:
            continue
        lines.append(ln)

    cleaned = re.sub(r"https?://\S+", "", " ".join(lines))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return (subject or "Click to read full email.")[:180]

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if len(s.strip()) >= 12]
    if not sentences:
        return cleaned[:190]

    scored = []
    for idx, sent in enumerate(sentences[:10]):
        score = 0
        if _ACTION_RE.search(sent):
            score += 4
        if re.search(r"\b\d{1,2}[:.]\d{2}\s*(?:am|pm)?\b|\b\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b", sent, re.I):
            score += 3
        if idx == 0:
            score += 1
        scored.append((score, idx, sent))

    scored.sort(key=lambda x: (-x[0], x[1]))
    chosen = sorted(scored[:2], key=lambda x: x[1])
    summary = " ".join(s for _, _, s in chosen)
    if len(summary) > 210:
        summary = summary[:207].rstrip() + "..."
    return summary


# ---------------- Daily Auto-Reset Cache ----------------

def get_daily_mail_cache():
    today_dt = date.today()
    today_str = today_dt.isoformat()
    yest_str = (today_dt - timedelta(days=1)).isoformat()

    raw = _load_json(DAILY_CACHE_FILE, {})
    cached_date = str(raw.get("date", ""))
    today_items = raw.get("today_items", []) if isinstance(raw.get("today_items"), list) else []
    yest_items = raw.get("yesterday_items", []) if isinstance(raw.get("yesterday_items"), list) else []
    last_synced = str(raw.get("last_synced", ""))
    agent_signed_in = bool(raw.get("agent_signed_in", False))
    gmail_base = str(raw.get("gmail_base", "https://mail.google.com/mail/u/0/"))

    if cached_date != today_str:
        if cached_date == yest_str:
            yest_items = [x for x in today_items if isinstance(x, dict) and x.get("date_str") == yest_str]
        else:
            yest_items = []
        today_items = []
        last_synced = ""
        _save_json(DAILY_CACHE_FILE, {
            "date": today_str,
            "today_items": today_items,
            "yesterday_items": yest_items,
            "last_synced": last_synced,
            "agent_signed_in": agent_signed_in,
            "gmail_base": gmail_base,
        })

    today_items = [x for x in today_items if isinstance(x, dict)]
    yest_items = [x for x in yest_items if isinstance(x, dict)]
    unread_today = sum(1 for x in today_items if x.get("is_unread"))

    return {
        "date": today_str,
        "date_label": today_dt.strftime("%a, %d %b"),
        "yesterday_date": yest_str,
        "today_items": today_items,
        "yesterday_items": yest_items,
        "today_count": len(today_items),
        "yesterday_count": len(yest_items),
        "unread_count": unread_today,
        "last_synced": last_synced,
        "agent_signed_in": agent_signed_in,
        "gmail_base": gmail_base,
        "items": today_items,
    }


def set_agent_signed_in(flag, gmail_base=""):
    raw = _load_json(DAILY_CACHE_FILE, {})
    raw["date"] = raw.get("date") or date.today().isoformat()
    raw["agent_signed_in"] = bool(flag)
    if gmail_base:
        raw["gmail_base"] = gmail_base
    _save_json(DAILY_CACHE_FILE, raw)


def ingest_scraped_mails(raw_rows, gmail_base="https://mail.google.com/mail/u/0/"):
    today_dt = date.today()
    today_str = today_dt.isoformat()
    yest_str = (today_dt - timedelta(days=1)).isoformat()

    existing = get_daily_mail_cache()
    prev_by_uid = {}
    for it in existing.get("today_items", []) + existing.get("yesterday_items", []):
        if it.get("uid"):
            prev_by_uid[str(it["uid"])] = it

    today_items = []
    yest_items = []
    seen = set()
    parsed_samples = []

    for idx, r in enumerate(raw_rows or []):
        if not isinstance(r, dict):
            continue
        d_str, t_str = _parse_gmail_row_date(r.get("date_title", ""), r.get("date_short", ""))
        if idx < 5:
            parsed_samples.append({
                "raw_title": r.get("date_title", ""),
                "raw_short": r.get("date_short", ""),
                "parsed_date": d_str,
                "subject": str(r.get("subject", ""))[:40],
            })
        if d_str not in (today_str, yest_str):
            continue

        subject = _norm_ws(r.get("subject") or "(No Subject)")[:140]
        sender = _norm_ws(r.get("sender") or "College Mail")[:48]
        sender_email = str(r.get("sender_email") or "").strip()[:80]
        snippet = _norm_ws(r.get("snippet") or "")
        legacy_id = str(r.get("legacy_id") or "").strip()
        uid = legacy_id or f"{d_str}_{idx}_{abs(hash(subject + sender)) % 1000000}"
        if uid in seen:
            continue
        seen.add(uid)

        prev = prev_by_uid.get(uid, {})
        body_loaded = bool(prev.get("body_loaded"))
        body_text = prev.get("body_text", "") if body_loaded else snippet
        links = prev.get("links", []) if body_loaded else _extract_links(snippet)
        attachments = prev.get("attachments", []) if body_loaded else [
            {"filename": str(fn)[:90], "url": ""} for fn in (r.get("attachments") or []) if fn
        ]
        summary = prev.get("summary") if body_loaded else _summarize_mail(subject, snippet)
        tag = _classify_tag(subject, body_text or snippet, links)
        detected_date = prev.get("detected_date") or _detect_event_date(subject, body_text or snippet)

        item = {
            "uid": uid,
            "legacy_id": legacy_id,
            "subject": subject,
            "sender": sender,
            "sender_email": sender_email,
            "date_str": d_str,
            "time_str": t_str,
            "is_unread": bool(r.get("is_unread", False)),
            "tag": tag,
            "summary": summary,
            "snippet": snippet[:300],
            "body_text": body_text,
            "body_loaded": body_loaded,
            "links": links,
            "attachments": attachments,
            "detected_date": detected_date,
        }
        if d_str == today_str:
            today_items.append(item)
        else:
            yest_items.append(item)

    now_label = datetime.now().strftime("%I:%M %p").lstrip("0")
    _save_json(DAILY_CACHE_FILE, {
        "date": today_str,
        "today_items": today_items,
        "yesterday_items": yest_items[:25],
        "last_synced": now_label,
        "agent_signed_in": True,
        "gmail_base": gmail_base or existing.get("gmail_base") or "https://mail.google.com/mail/u/0/",
    })
    save_mail_debug({
        "synced_at": now_label,
        "today": today_str,
        "yesterday": yest_str,
        "raw_rows": len(raw_rows or []),
        "today_count": len(today_items),
        "yesterday_count": len(yest_items),
        "samples": parsed_samples,
    })
    return get_daily_mail_cache()


def update_mail_full_body(uid, body_text, html_links=None, attachments=None):
    raw = _load_json(DAILY_CACHE_FILE, {})
    uid = str(uid or "").strip()
    updated_item = None

    clean_body = re.sub(r"\r\n?", "\n", str(body_text or "")).strip()
    clean_body = re.sub(r"\n{3,}", "\n\n", clean_body)[:15000]

    for bucket in ("today_items", "yesterday_items"):
        for it in raw.get(bucket, []):
            if str(it.get("uid")) == uid:
                links = _extract_links(clean_body, html_links)
                it["body_text"] = clean_body or it.get("snippet", "")
                it["body_loaded"] = True
                it["is_unread"] = False
                it["links"] = links
                it["summary"] = _summarize_mail(it.get("subject", ""), clean_body or it.get("snippet", ""))
                it["tag"] = _classify_tag(it.get("subject", ""), clean_body, links)
                it["detected_date"] = _detect_event_date(it.get("subject", ""), clean_body)
                if attachments:
                    it["attachments"] = [
                        {"filename": str(a.get("filename") or "Attachment")[:96], "url": str(a.get("url") or "")}
                        for a in attachments if isinstance(a, dict)
                    ][:10]
                updated_item = dict(it)
                break

    if updated_item:
        _save_json(DAILY_CACHE_FILE, raw)
    return updated_item, get_daily_mail_cache()


# ---------------- WebView2 Gmail Agent JavaScript (textContent-safe) ----------------

def build_gmail_state_js():
    return r"""
    (function() {
        const href = (window.location.href || "").toLowerCase();
        if (
            href.includes("accounts.google.com") ||
            href.includes("workspace.google.com") ||
            href.includes("/gmail/about")
        ) {
            return JSON.stringify({ status: "login", href: window.location.href });
        }
        if (href.includes("mail.google.com/mail/")) {
            const m = (window.location.href || "").match(/https:\/\/mail\.google\.com\/mail\/u\/\d+\//);
            const base = m ? m[0] : "https://mail.google.com/mail/u/0/";
            const rows = document.querySelectorAll("tr.zA").length;
            const mainReady = rows > 0 || !!document.querySelector('div[role="main"], .TC');
            return JSON.stringify({ status: mainReady ? "ready" : "loading", base: base, rows: rows, href: window.location.href });
        }
        return JSON.stringify({ status: "loading", href: window.location.href });
    })();
    """


def build_gmail_refresh_js():
    return r"""
    (function() {
        if (!window.location.hash.startsWith("#inbox")) {
            window.location.hash = "#inbox";
        }
        const btn = document.querySelector('div[aria-label="Refresh"], div[data-tooltip="Refresh"], button[aria-label="Refresh"]');
        if (btn) {
            btn.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
            btn.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
            btn.click();
            return "refreshed";
        }
        return "hash_only";
    })();
    """


def build_gmail_scrape_js():
    """Uses textContent (not innerText) so scraping works reliably even when the window is off-screen."""
    return r"""
    (function() {
        const clean = s => (s || "").replace(/[\s\u00a0\u202f]+/g, " ").trim();
        const m = (window.location.href || "").match(/https:\/\/mail\.google\.com\/mail\/u\/\d+\//);
        const base = m ? m[0] : "https://mail.google.com/mail/u/0/";
        const rows = Array.from(document.querySelectorAll("tr.zA")).slice(0, 45);
        const out = [];

        for (const row of rows) {
            const isUnread = row.classList.contains("zE");
            const senderEl = row.querySelector(".yW span[email]") || row.querySelector(".yX .yP, .yX .zF, .yW span");
            const sender = senderEl ? clean(senderEl.getAttribute("name") || senderEl.textContent) : "College Mail";
            const senderEmail = senderEl ? (senderEl.getAttribute("email") || "").trim() : "";

            const subjEl = row.querySelector(".bog") || row.querySelector(".bqe") || row.querySelector(".y6 span");
            const subject = subjEl ? clean(subjEl.textContent) : "(No Subject)";

            const snipEl = row.querySelector(".y2");
            const snippet = snipEl ? clean(snipEl.textContent).replace(/^[-–—]\s*/, "") : "";

            const dateTd = row.querySelector("td.xW");
            const dateSpan = dateTd ? (dateTd.querySelector("span[title]") || dateTd.querySelector("span[aria-label]") || dateTd.querySelector("span")) : null;
            const dateTitle = dateSpan ? clean(dateSpan.getAttribute("title") || dateSpan.getAttribute("aria-label") || "") : "";
            const dateShort = clean((dateSpan ? dateSpan.textContent : "") || (dateTd ? dateTd.textContent : ""));

            const tidEl = row.querySelector("[data-legacy-thread-id]") || row.querySelector("[data-thread-id]");
            let legacyId = tidEl ? (tidEl.getAttribute("data-legacy-thread-id") || "").trim() : "";
            if (!legacyId && tidEl) {
                const rawTid = (tidEl.getAttribute("data-thread-id") || "").replace(/^#/, "");
                if (/^[0-9a-f]{12,}$/i.test(rawTid)) legacyId = rawTid;
            }

            const attachments = Array.from(row.querySelectorAll(".brc[title], .brd .brc"))
                .map(el => clean(el.getAttribute("title") || el.textContent))
                .filter(Boolean)
                .slice(0, 6);

            if (subject || snippet) {
                out.push({
                    legacy_id: legacyId,
                    sender: sender,
                    sender_email: senderEmail,
                    subject: subject,
                    snippet: snippet,
                    date_title: dateTitle,
                    date_short: dateShort,
                    is_unread: isUnread,
                    attachments: attachments
                });
            }
        }
        return JSON.stringify({ base: base, rows: out });
    })();
    """


def build_gmail_read_body_js():
    return r"""
    (function() {
        const bodies = Array.from(document.querySelectorAll(".a3s.aiL, .a3s"));
        const visibleBodies = bodies.filter(el => ((el.innerText || el.textContent || "").trim().length > 0));
        if (visibleBodies.length === 0) return null;

        const target = visibleBodies[visibleBodies.length - 1];
        const bodyText = (target.innerText || target.textContent || "").trim();

        const links = Array.from(target.querySelectorAll("a[href]"))
            .map(a => ({
                label: (a.textContent || a.getAttribute("title") || "").replace(/\s+/g, " ").trim(),
                url: a.href || ""
            }))
            .filter(l => l.url && l.url.startsWith("http"));

        const seenAtt = new Set();
        const attachments = [];
        for (const a of Array.from(document.querySelectorAll(".aQH a[href], .aZo a[href], span.aV3"))) {
            const href = a.href || (a.closest("a") ? a.closest("a").href : "");
            const name = (a.textContent || a.getAttribute("title") || a.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
            if (name && !seenAtt.has(name)) {
                seenAtt.add(name);
                attachments.push({ filename: name, url: href || "" });
            }
        }

        return JSON.stringify({
            body_text: bodyText,
            links: links.slice(0, 20),
            attachments: attachments.slice(0, 10)
        });
    })();
    """