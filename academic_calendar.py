import json
import os
import uuid
from datetime import date, datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or BASE_DIR, "RajagiriHub")
os.makedirs(DATA_DIR, exist_ok=True)

CUSTOM_EVENTS_FILE = os.path.join(DATA_DIR, "academic_events.json")

SEM2_META = {
    "batch": "PG First Year (2026–2028) • MCA Sem 2",
    "start_date": "2026-12-02",
    "last_working_day": "2027-03-22",
    "total_working_days": 73,
}

# Preloaded from ACADEMIC CALENDAR 2026-27 (PG First Year 2026-2028 MCA - Sem 2)
DEFAULT_ACADEMIC_EVENTS = [
    {"id": "sys_sem2_start", "date": "2026-12-02", "title": "Sem 2 Commences (Day 1)", "type": "milestone"},
    {"id": "sys_xmas_celeb", "date": "2026-12-16", "title": "Christmas Celebrations (Day 9)", "type": "milestone"},
    {"id": "sys_xmas_1", "date": "2026-12-25", "title": "Christmas Holiday", "type": "holiday"},
    {"id": "sys_newyear", "date": "2027-01-01", "title": "New Year / Christmas Holidays", "type": "holiday"},
    {"id": "sys_cae1_1", "date": "2027-01-19", "title": "CAE 1 Exam (Day 30)", "type": "exam"},
    {"id": "sys_cae1_2", "date": "2027-01-20", "title": "CAE 1 Exam (Day 31)", "type": "exam"},
    {"id": "sys_cae1_3", "date": "2027-01-21", "title": "CAE 1 Exam (Day 32)", "type": "exam"},
    {"id": "sys_cae1_4", "date": "2027-01-22", "title": "CAE 1 Exam (Day 33)", "type": "exam"},
    {"id": "sys_cae1_5", "date": "2027-01-25", "title": "CAE 1 Exam (Day 34)", "type": "exam"},
    {"id": "sys_repday", "date": "2027-01-26", "title": "Republic Day", "type": "holiday"},
    {"id": "sys_cae1_6", "date": "2027-01-27", "title": "CAE 1 Exam (Day 35)", "type": "exam"},
    {"id": "sys_cae2_1", "date": "2027-03-04", "title": "CAE 2 Exam (Day 62)", "type": "exam"},
    {"id": "sys_cae2_2", "date": "2027-03-05", "title": "CAE 2 Exam (Day 63)", "type": "exam"},
    {"id": "sys_sivaratri", "date": "2027-03-06", "title": "Sivaratri", "type": "holiday"},
    {"id": "sys_cae2_3", "date": "2027-03-08", "title": "CAE 2 Exam (Day 64)", "type": "exam"},
    {"id": "sys_cae2_4", "date": "2027-03-09", "title": "CAE 2 Exam (Day 65)", "type": "exam"},
    {"id": "sys_eid", "date": "2027-03-10", "title": "Eid al-Fitr", "type": "holiday"},
    {"id": "sys_cae2_5", "date": "2027-03-11", "title": "CAE 2 Exam (Day 66)", "type": "exam"},
    {"id": "sys_lwd", "date": "2027-03-22", "title": "Last Working Day (Day 73)", "type": "milestone"},
    {"id": "sys_maundy", "date": "2027-03-25", "title": "Maundy Thursday", "type": "holiday"},
    {"id": "sys_goodfri", "date": "2027-03-26", "title": "Good Friday", "type": "holiday"},
    {"id": "sys_ese1", "date": "2027-03-29", "title": "ESE-1 Theory Exam", "type": "exam"},
    {"id": "sys_ese2", "date": "2027-03-31", "title": "ESE-2 Theory Exam", "type": "exam"},
    {"id": "sys_ese3", "date": "2027-04-02", "title": "ESE-3 Theory Exam", "type": "exam"},
    {"id": "sys_ese4", "date": "2027-04-05", "title": "ESE-4 Theory Exam", "type": "exam"},
    {"id": "sys_ese5", "date": "2027-04-07", "title": "ESE-5 Theory Exam", "type": "exam"},
    {"id": "sys_eselab1", "date": "2027-04-09", "title": "ESE LAB-2 JAVA / ESE-6 FSD", "type": "exam"},
    {"id": "sys_eselab2", "date": "2027-04-12", "title": "ESE LAB-2 JAVA / ESE-6 FSD", "type": "exam"},
    {"id": "sys_ambedkar", "date": "2027-04-14", "title": "Ambedkar Jayanti", "type": "holiday"},
    {"id": "sys_vishu", "date": "2027-04-15", "title": "Vishu", "type": "holiday"},
]


def _load_custom_store():
    if not os.path.exists(CUSTOM_EVENTS_FILE):
        return {"added": [], "hidden_ids": []}
    try:
        with open(CUSTOM_EVENTS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            return {
                "added": [x for x in raw.get("added", []) if isinstance(x, dict)],
                "hidden_ids": list(raw.get("hidden_ids", [])),
            }
    except Exception:
        pass
    return {"added": [], "hidden_ids": []}


def _save_custom_store(store):
    try:
        with open(CUSTOM_EVENTS_FILE, "w", encoding="utf-8") as f:
            json.dump(store, f, indent=2)
    except Exception:
        pass


def _moodle_deadlines_to_events(extra_events):
    """Converts synced Moodle assignment deadlines into marked calendar Submission Days."""
    out = []
    if not isinstance(extra_events, list):
        return out
    for idx, ev in enumerate(extra_events):
        if not isinstance(ev, dict):
            continue
        d_str = str(ev.get("date") or "").strip()
        if not d_str:
            continue
        try:
            datetime.strptime(d_str, "%Y-%m-%d")
        except ValueError:
            continue
        title = str(ev.get("title") or "Assignment").strip()
        course = str(ev.get("course") or "Moodle").strip()
        due_time = str(ev.get("due_time") or "").strip()
        label = f"Submission: {title}"
        if course:
            label = f"{label} ({course})"
        out.append({
            "id": f"moodle_{idx}",
            "date": d_str,
            "title": label[:84],
            "due_time": due_time,
            "url": str(ev.get("url") or ""),
            "type": "submission",
            "custom": False,
        })
    return out


def get_calendar_payload(extra_events=None):
    """Returns merged Sem 2 academic events, Moodle submission days, and upcoming schedule."""
    store = _load_custom_store()
    hidden = set(store.get("hidden_ids", []))

    events = [dict(e, custom=False) for e in DEFAULT_ACADEMIC_EVENTS if e["id"] not in hidden]
    events.extend(dict(e, custom=True) for e in store.get("added", []))
    events.extend(_moodle_deadlines_to_events(extra_events))
    events.sort(key=lambda x: (x.get("date", ""), 0 if x.get("type") == "submission" else 1, x.get("title", "")))

    today = date.today()
    today_str = today.isoformat()
    upcoming = []
    for ev in events:
        d_str = ev.get("date", "")
        if d_str < today_str:
            continue
        try:
            dt = datetime.strptime(d_str, "%Y-%m-%d").date()
            days_left = (dt - today).days
        except Exception:
            continue
        upcoming.append({**ev, "days_left": days_left})

    return {
        "meta": SEM2_META,
        "events": events,
        "upcoming": upcoming[:8],
    }


def add_calendar_event(date_str, title, ev_type="note", extra_events=None):
    date_str = (date_str or "").strip()
    title = (title or "").strip()[:80]
    ev_type = (ev_type or "note").strip().lower()
    if ev_type not in ("note", "exam", "holiday", "milestone", "submission"):
        ev_type = "note"
    if not date_str or not title:
        return {"ok": False, "message": "Enter a date and event title.", "data": get_calendar_payload(extra_events)}
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return {"ok": False, "message": "Invalid date format.", "data": get_calendar_payload(extra_events)}

    store = _load_custom_store()
    store["added"].append({
        "id": f"usr_{uuid.uuid4().hex[:8]}",
        "date": date_str,
        "title": title,
        "type": ev_type,
    })
    _save_custom_store(store)
    return {"ok": True, "message": f"Added '{title}' on {date_str}.", "data": get_calendar_payload(extra_events)}


def delete_calendar_event(event_id, extra_events=None):
    event_id = (event_id or "").strip()
    if not event_id:
        return {"ok": False, "message": "Missing event ID.", "data": get_calendar_payload(extra_events)}
    store = _load_custom_store()
    before = len(store["added"])
    store["added"] = [e for e in store["added"] if e.get("id") != event_id]
    if len(store["added"]) == before and event_id.startswith("sys_"):
        if event_id not in store["hidden_ids"]:
            store["hidden_ids"].append(event_id)
    _save_custom_store(store)
    return {"ok": True, "message": "Event removed from calendar.", "data": get_calendar_payload(extra_events)}