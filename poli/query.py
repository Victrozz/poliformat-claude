"""Read-only answers from data/ (what the last sync saw), as short text.

Each function returns ready-to-read lines, so a client (the MCP server, the CLI)
needs one call per question instead of opening and searching JSON files."""
import glob
import json
import os
import re
import unicodedata
from datetime import datetime, timedelta

from .util import load, local, now, path, until

CAL_NOTABLE = {"Exam", "Quiz", "Deadline", "Special event", "Computer Session"}


def _dt(s):
    return datetime.fromisoformat(s) if s else None


def when(s):
    d = _dt(s)
    return f"{local(d)} ({until(d)})" if d else "no date"


def fold(s):
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def matches(query, *fields):
    if not query:
        return True
    hay = fold(" ".join(f or "" for f in fields))
    return all(w in hay for w in fold(query).split())


def same_course(course, code):
    """course matches a code exactly, or words of the course's name ("paralela")."""
    if not course or fold(course) == fold(code):
        return True
    names = {c["code"]: c.get("name") or "" for c in load("data/courses.json", [])}
    return len(course) > 3 and matches(course, names.get(code, ""))


def freshness():
    st = load("data/status.json", {})
    last = _dt(st.get("last_sync"))
    line = f"Data from the sync of {local(last)} ({until(last)})." if last else "No sync yet."
    if st.get("errors"):
        line += " Sync problems: " + "; ".join(st["errors"])
    return line


def _sub_state(a):
    me = a["me"]
    if me["submitted"]:
        return f"submitted {me['dateSubmitted']}" + (f" · grade {me['grade']}" if me["grade"] else "")
    if a["type"] == "NON_ELECTRONIC_ASSIGNMENT_SUBMISSION" or a.get("noDeliverable"):
        return "nothing to hand in online"
    if me["draft"]:
        return "DRAFT ONLY, not submitted"
    if me.get("canSubmit") is False:
        return f"cannot submit ({me['status']})"
    return f"NOT SUBMITTED ({me['status']})"


def _muted():
    return set(load("config/muted.json", {"assignments": []}).get("assignments", []))


def due(days=14, course=None, include_submitted=True):
    t0, muted = now(), _muted()
    rows = []
    for a in load("data/assignments.json", []):
        d = _dt(a["due"])
        if not d or not (t0 < d <= t0 + timedelta(days=days)) or not same_course(course, a["course"]):
            continue
        if not include_submitted and a["me"]["submitted"]:
            continue
        mute = " · muted" if a["id"] in muted else ""
        rows.append((d, f"- {a['course']} · {a['title']} — due {when(a['due'])} — {_sub_state(a)}{mute} · id {a['id']}"))
    out = [freshness(), f"Assignments due in the next {days} days:"]
    out += [r for _, r in sorted(rows)] or ["- nothing"]
    exams = calendar(days=min(days, 60), course=course, header=False)
    return "\n".join(out + ["", "Exams, tests and dates:"] + exams)


def find_assignment(ref):
    items = load("data/assignments.json", [])
    hit = [a for a in items if a["id"] == ref]
    if hit:
        return hit
    return [a for a in items if matches(ref, a["course"], a["title"])]


def assignment(ref):
    hits = find_assignment(ref)
    if not hits:
        return f"No assignment matches {ref!r}."
    if len(hits) > 1:
        return f"{len(hits)} assignments match {ref!r}; pass the id:\n" + "\n".join(
            f"- {a['course']} · {a['title']} — due {when(a['due'])} — {_sub_state(a)} · id {a['id']}" for a in hits[:20])
    a = hits[0]
    me = a["me"]
    L = [freshness(), f"{a['course']} · {a['title']}  (id {a['id']})",
         f"Status {a['status']} · type {a['type']} · opens {when(a['open'])} · due {when(a['due'])} · closes {when(a['close'])}",
         f"Resubmission {'allowed' if a['allowResubmission'] else 'not allowed'}"
         + (" · asks for the honor pledge" if a.get("honorPledge") else ""),
         f"His submission: {_sub_state(a)}" + (f" · files: {', '.join(me['files'])}" if me["files"] else ""),
         f"Link: {a['url']}"]
    if me.get("text"):
        L += ["Submitted text: " + me["text"]]
    if me.get("feedback"):
        L += ["Feedback: " + me["feedback"]]
    if a["attachments"]:
        L += ["Attachments:"] + [f"- {f['name']} — " + (f"downloaded: {f['file']}" if f.get("file") else f"url: {f['url']}")
                                 for f in a["attachments"]]
    L += ["", "Instructions:", a["instructions"] or "(none)"]
    return "\n".join(L)


def announcements(course=None, days=7, query=None, full=False, limit=25):
    cutoff = now() - timedelta(days=days)
    rows = [n for n in load("data/announcements.json", [])
            if n["date"] and _dt(n["date"]) > cutoff and same_course(course, n["course"])
            and matches(query, n["title"], n["body"], n["author"])]
    L = [freshness(), f"{len(rows)} announcement(s) in the last {days} days" + (f" matching {query!r}" if query else "") + ":"]
    for n in rows[:limit]:
        att = "; ".join(f"{f['name']} ({f['file'] or f['url']})" for f in n["attachments"])
        L.append(f"- {n['course']} · {n['title']} — {n['author']}, {when(n['date'])}" + (f" · attachments: {att}" if att else ""))
        if full:
            L += ["  " + n["body"].replace("\n", "\n  "), ""]
    if len(rows) > limit:
        L.append(f"... {len(rows) - limit} more; narrow with course/query.")
    return "\n".join(L)


def grades(course=None):
    g = load("data/grades.json", {})
    L = [freshness()]
    for code, rec in sorted(g.items()):
        if not same_course(course, code):
            continue
        graded = [i for i in rec["items"] if not i["grade"].startswith("-")]
        L.append(f"{code}" + (f" — course grade {rec['courseGrade']}" if rec.get("courseGrade") else "")
                 + ("" if graded else " — nothing graded yet"))
        L += [f"- {i['item']}: {i['grade']}" + (f" ({i['comment']})" if i["comment"] else "") for i in graded]
    for a in load("data/assignments.json", []):
        if a["me"]["grade"] and same_course(course, a["course"]):
            L.append(f"- assignment {a['course']} · {a['title']}: {a['me']['grade']}")
    return "\n".join(L)


def calendar(days=30, course=None, classes=False, header=True):
    t0 = now()
    L = [freshness()] if header else []
    for e in load("data/calendar.json", []):
        s = _dt(e["start"])
        if not (t0 <= s <= t0 + timedelta(days=days)) or not same_course(course, e["course"]):
            continue
        if not classes and (e["type"] not in CAL_NOTABLE or e["assignmentId"]):
            continue
        L.append(f"- {e['course']} · {e['type']}: {e['title']} — {when(e['start'])}")
    return "\n".join(L) if header else (L or ["- nothing in the calendar"])


def whats_new(days=2):
    cutoff = now() - timedelta(days=days)
    rows = []
    for f in sorted(glob.glob(path("data", "changes", "*.jsonl")))[-2:]:
        with open(f, encoding="utf-8") as fh:
            rows += [c for c in map(json.loads, filter(None, fh.read().splitlines())) if _dt(c["ts"]) > cutoff]
    L = [freshness(), f"{len(rows)} change(s) seen by syncs in the last {days} day(s):"]
    for c in rows:
        detail = (c["detail"] or "").splitlines()[0][:160] if c["detail"] else ""
        L.append(f"- [{c['kind']}] {c['course']} · {c['title']}" + (f" — {detail}" if detail else "") + f" ({local(_dt(c['ts']))})")
    return "\n".join(L)


def find_files(query=None, course=None, year=None, limit=40):
    """Search the course Resources indexes (data/resources/<year>/<CODE>.json)."""
    years = sorted(os.path.basename(d) for d in glob.glob(path("data", "resources", "*")))
    years = [year] if year else years[-1:]
    hits = []
    for y in years:
        for idx in sorted(glob.glob(path("data", "resources", y, "*.json"))):
            data = load(os.path.relpath(idx, path()), {})
            if not same_course(course, data.get("course", "")):
                continue
            for it in data.get("items", []):
                if matches(query, data["course"], it["path"], it["title"]):
                    hits.append((data["course"], it))
    L = [f"{len(hits)} file(s) in {', '.join(years)}" + (f" matching {query!r}" if query else "")
         + (f" in {course}" if course else "") + ". `file` = already downloaded; otherwise read_file(url) downloads it."]
    for code, it in hits[:limit]:
        size = f"{(it['size'] or 0) / 1048576:.1f} MB" if (it.get("size") or 0) > 1048576 else f"{(it.get('size') or 0) // 1024} KB"
        where = f"file: {it['file']}" if it.get("file") else f"url: {it['url']}"
        L.append(f"- {code} · {it['path']} · {size} · {(it.get('modified') or '')[:10]} · {where}")
    if len(hits) > limit:
        L.append(f"... {len(hits) - limit} more; narrow the query.")
    return "\n".join(L)


def mute(assignment_id, on=True):
    from .util import dump
    cfg = load("config/muted.json", {"assignments": []})
    ids = set(cfg.get("assignments", []))
    ids.add(assignment_id) if on else ids.discard(assignment_id)
    cfg["assignments"] = sorted(ids)
    dump("config/muted.json", cfg)
    hits = find_assignment(assignment_id)
    name = f"{hits[0]['course']} · {hits[0]['title']}" if len(hits) == 1 else assignment_id
    return f"{'Muted' if on else 'Unmuted'}: {name}"
