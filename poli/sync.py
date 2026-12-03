"""Pull everything from PoliformaT into data/, download new course files into
files/, diff against the previous run, write DIGEST.md and push alerts."""
import glob
import json
import os
import re
import subprocess
import traceback
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlparse

from bs4 import BeautifulSoup

from .client import BASE, LoginError, Poli
from .util import (AUTO_MAX_BYTES, TZ, academic_year, dump, from_epoch, html_text, is_git_repo, iso, load,
                   local, now, path, safe_name, site_year, until, year_label)

ASSIGN_TOOL = "sakai.assignment.grades"
ANNC_TOOL = "sakai.announcements"
GRADEBOOK_TOOLS = ("sakai.gradebookng", "sakai.gradebook.tool")
CAL_NOTABLE = {"Exam", "Quiz", "Deadline", "Special event", "Computer Session"}  # "Meeting" = regular classes
NO_DELIVERABLE = re.compile(r"no se debe entregar nada|nothing is to be handed|no cal lliurar", re.I)


def change(kind, course, title, detail="", url=None, priority="default"):
    return {"ts": iso(now()), "kind": kind, "course": course, "title": title,
            "detail": detail, "url": url, "priority": priority}


def parse_iso(s):
    return datetime.fromisoformat(s) if s else None


def git_tracked(prefix="files"):
    """Files already mirrored: tracked in git, or (outside a repo) on disk."""
    if not is_git_repo():
        out = set()
        for d, _, names in os.walk(path(prefix)):
            out.update(os.path.relpath(os.path.join(d, n), path()).replace(os.sep, "/") for n in names)
        return out
    try:
        out = subprocess.run(["git", "ls-files", "-z", prefix], cwd=path(), capture_output=True, check=True)
        return set(filter(None, out.stdout.decode("utf-8").split("\0")))
    except Exception:
        return set()


def auto_code(site):
    title = re.sub(r"^\d{4}-|^\d\d/\d\d\s+GII-", "", site.get("title") or site["id"])
    title = re.sub(r"\b(GIINF|\d{4}[-/]\d{2,4})\b", " ", title).strip()
    title = re.sub(r"[^\w\s]|_", " ", title)
    words = [w for w in title.split() if w[:1].isalpha()]
    if len(words) == 1:
        return words[0][:8].upper()
    return "".join(w[0] for w in words if len(w) > 2 or w[0].isupper()).upper()[:6] or site["id"]


class Courses:
    def __init__(self, p, write=True):
        self.cfg = load("config/courses.json", {})
        sites = p.json("/direct/site.json?_limit=500").get("site_collection", [])
        cur = academic_year()
        self.items = {}
        p.prefetch(f"/direct/site/{s['id']}/pages.json" for s in sites if site_year(s["id"]) == cur)
        for s in sites:
            sid = s["id"]
            cfg = self.cfg.setdefault(sid, {"code": auto_code(s), "name": s.get("title")})
            year = site_year(sid)
            sem = re.search(r"SEMESTRE\s+([AB])\b", html_text(s.get("description")), re.I)
            rec = {"siteId": sid, "code": cfg["code"], "name": cfg.get("name") or s.get("title"),
                   "title": s.get("title"), "year": year_label(year), "current": year == cur,
                   "semester": sem.group(1).upper() if sem else None,
                   "url": f"{BASE}/portal/site/{sid}", "tools": {}}
            if rec["current"]:
                try:
                    for page in p.json(f"/direct/site/{sid}/pages.json"):
                        for t in page.get("tools", []):
                            rec["tools"].setdefault(t.get("toolId"), t.get("id"))
                except Exception as e:
                    print("pages failed for", sid, e)
            self.items[sid] = rec
        if not write:
            return
        dump("config/courses.json", dict(sorted(self.cfg.items())))
        dump("data/courses.json", sorted(self.items.values(), key=lambda r: (not r["current"], r["year"], r["code"])))

    def code(self, sid):
        return (self.items.get(sid) or self.cfg.get(sid) or {}).get("code") or sid

    def current(self, sid):
        return bool(self.items.get(sid, {}).get("current"))

    def folder(self, sid):
        rec = self.items.get(sid)
        return f"files/{rec['year'] if rec else 'other'}/{safe_name(self.code(sid))}"

    def tool(self, sid, *registrations):
        tools = self.items.get(sid, {}).get("tools", {})
        return next((tools[r] for r in registrations if tools.get(r)), None)


class Files:
    """Downloads into the repo, remembering url -> repo path in the state."""

    def __init__(self, p, st):
        self.p, self.map, self.got, self.skipped = p, st.setdefault("files", {}), [], []

    def get(self, url, repo_path, max_bytes=AUTO_MAX_BYTES, force=False):
        url = self.p.url(url)
        if url in self.map and not force:
            return self.map[url]
        try:
            size = self.p.download(url, path(repo_path), max_bytes)
        except LoginError:
            raise
        except Exception as e:
            self.skipped.append({"url": url, "reason": str(e)[:200]})
            return None
        if size is None:
            self.skipped.append({"url": url, "reason": f"larger than {max_bytes // 1048576} MB"})
            return None
        self.map[url] = repo_path
        self.got.append(repo_path)
        return repo_path


# -- sections ----------------------------------------------------------------

def sync_assignments(p, C, st, changes, baseline, files):
    raw = p.json("/direct/assignment/my.json").get("assignment_collection", [])
    seen = st.setdefault("assign", {})
    out = []
    for a in raw:
        sid, course, title = a["context"], C.code(a["context"]), (a.get("title") or "").strip()

        def t(key):
            v = a.get(key)
            return from_epoch(v["epochSecond"]) if isinstance(v, dict) and v.get("epochSecond") else None

        due = t("dueTime")
        subs = a.get("submissions") or []
        sub = next((s for s in subs if s.get("userSubmission")), subs[0] if subs else None)
        me = {
            "status": (sub or {}).get("status") or "No ha empezado",
            "submitted": bool(sub and sub.get("dateSubmitted") and not sub.get("draft")),
            "dateSubmitted": (sub or {}).get("dateSubmitted"),
            "draft": bool(sub and sub.get("draft")),
            "canSubmit": sub.get("canSubmit") if sub else None,
            "returned": bool(sub and sub.get("returned")),
            "grade": ((sub or {}).get("grade") or "").strip(),
            "feedback": html_text(((sub or {}).get("feedbackText") or "") + "\n" + ((sub or {}).get("feedbackComment") or ""), 3000),
            "feedbackFiles": [{"name": f.get("name"), "url": f.get("url")} for f in (sub or {}).get("feedbackAttachments") or []],
            "files": [f.get("name") for f in (sub or {}).get("submittedAttachments") or []],
            "text": html_text((sub or {}).get("submittedText"), 1500),
        }
        tool = C.tool(sid, ASSIGN_TOOL)
        url = (f"{BASE}/portal/site/{sid}/tool/{tool}?assignmentReference=/assignment/a/{sid}/{a['id']}"
               f"&sakai_action=doView_submission") if tool else f"{BASE}/portal/site/{sid}"
        instructions = html_text(a.get("instructions"), 6000)
        rec = {
            "id": a["id"], "siteId": sid, "course": course, "title": title, "status": a.get("status"),
            "open": iso(t("openTime")), "due": iso(due), "close": iso(t("closeTime")),
            "type": a.get("submissionType"), "gradeScale": a.get("gradeScale"),
            "honorPledge": bool(a.get("honorPledge")), "allowResubmission": bool(a.get("allowResubmission")),
            "noDeliverable": bool(NO_DELIVERABLE.search(instructions)),
            "instructions": instructions,
            "attachments": [{"name": f.get("name"), "url": f.get("url"), "size": f.get("size"),
                             "type": f.get("type"), "file": None} for f in a.get("attachments") or []],
            "me": me, "url": url,
        }
        if C.current(sid) and (not baseline or a.get("status") == "OPEN"):
            for att in rec["attachments"]:
                att["file"] = files.get(att["url"], f"{C.folder(sid)}/_assignments/{safe_name(title, 60)}/{safe_name(att['name'])}")
        else:
            for att in rec["attachments"]:
                att["file"] = files.map.get(p.url(att["url"] or ""))

        prev = seen.get(a["id"])
        if not baseline:
            future = bool(due and due > now())
            if prev is None and (future or a.get("status") == "OPEN"):
                changes.append(change("assignment", course, f"New assignment: {title}",
                                      f"Due {local(due)} ({until(due)})" if due else "", url))
            elif prev:
                if prev.get("due") != rec["due"] and future:
                    changes.append(change("deadline", course, f"Due date changed: {title}",
                                          f"{local(parse_iso(prev.get('due')))} -> {local(due)}", url, "high"))
                if (me["grade"] and me["grade"] != prev.get("grade")) or (me["returned"] and not prev.get("returned")):
                    changes.append(change("grade", course, f"Graded: {title}",
                                          f"Grade: {me['grade'] or '-'}\n{me['feedback'][:300]}", url))
                if me["submitted"] and not prev.get("submitted"):
                    changes.append(change("submitted", course, f"Submission registered: {title}",
                                          f"{me['dateSubmitted']} · files: {', '.join(me['files']) or 'none'}", url, "low"))
        seen[a["id"]] = {"due": rec["due"], "grade": me["grade"], "returned": me["returned"], "submitted": me["submitted"]}
        out.append(rec)
    out.sort(key=lambda r: r["due"] or "", reverse=True)
    dump("data/assignments.json", out)
    return out


def sync_announcements(p, C, st, changes, baseline, files):
    raw = p.json("/direct/announcement/user.json?n=300&d=150").get("announcement_collection", [])
    seen = set(st.get("annc", []))
    out = []
    for n in raw:
        sid, course = n.get("siteId"), C.code(n.get("siteId"))
        when = datetime.fromtimestamp(n["createdOn"] / 1000, timezone.utc) if n.get("createdOn") else None
        tool = C.tool(sid, ANNC_TOOL)
        url = (f"{BASE}/portal/directtool/{tool}?itemReference=/announcement/msg/{sid}/main/{n.get('announcementId')}"
               f"&sakai_action=doShowmetadata") if tool else f"{BASE}/portal/site/{sid}"
        rec = {"id": n["id"], "siteId": sid, "course": course, "title": (n.get("title") or "").strip(),
               "author": n.get("createdByDisplayName"), "date": iso(when), "body": html_text(n.get("body"), 8000),
               "attachments": [{"name": f.get("name"), "url": f.get("url"), "file": None} for f in n.get("attachments") or []],
               "url": url}
        is_new = n["id"] not in seen
        recent = when and when > now() - timedelta(days=14)
        if C.current(sid) and ((is_new and not baseline) or (baseline and recent)):
            for att in rec["attachments"]:
                stamp = when.astimezone(TZ).strftime("%Y-%m-%d") if when else "undated"
                att["file"] = files.get(att["url"], f"{C.folder(sid)}/_announcements/{stamp} {safe_name(rec['title'], 50)}/{safe_name(att['name'])}")
        else:
            for att in rec["attachments"]:
                att["file"] = files.map.get(p.url(att["url"] or ""))
        if is_new and not baseline:
            extra = f"\n[{len(rec['attachments'])} attachment(s)]" if rec["attachments"] else ""
            changes.append(change("announcement", course, rec["title"], rec["body"][:400] + extra, url))
        seen.add(n["id"])
        out.append(rec)
    out.sort(key=lambda r: r["date"] or "", reverse=True)
    st["annc"] = sorted(seen)[-3000:]
    dump("data/announcements.json", out)
    return out


ALERT_LABELS = {"sam.assessment": "Test", "forums": "Forum", "messages": "Message", "lessonbuilder": "Lessons",
                "calendar": "Calendar", "content": "Resources", "commons": "Commons", "syllabus": "Syllabus"}


def sync_notifications(p, C, st, changes, baseline):
    """Portal 'bullhorn' alerts. Announcements and assignments are already covered."""
    raw = p.json("/api/users/me/notifications")
    seen = set(st.get("alerts", []))
    out = []
    for n in raw if isinstance(raw, list) else []:
        when = from_epoch(n["eventDate"]) if n.get("eventDate") else None
        sid = n.get("siteId")
        event = n.get("event") or ""
        label = next((v for k, v in ALERT_LABELS.items() if event.startswith(k)), n.get("tool") or "Alert")
        rec = {"id": n["id"], "course": C.code(sid) if sid else n.get("siteTitle"), "siteId": sid,
               "event": event, "label": label, "title": n.get("title"), "from": n.get("fromDisplayName"),
               "date": iso(when), "url": n.get("url"), "tool": n.get("tool")}
        if n["id"] not in seen and not baseline and n.get("tool") not in (ANNC_TOOL, ASSIGN_TOOL):
            changes.append(change("alert", rec["course"], f"{label}: {rec['title']}",
                                  f"{event} · {rec['from'] or ''}", rec["url"]))
        seen.add(n["id"])
        out.append(rec)
    st["alerts"] = sorted(seen)[-3000:]
    dump("data/notifications.json", out[:150])
    return out


def sync_calendar(p, C, st, changes, baseline):
    raw = p.json("/direct/calendar/my.json").get("calendar_collection", [])
    seen = set(st.get("cal", []))
    t0 = now()
    out = []
    for e in raw:
        ft = (e.get("firstTime") or {}).get("time")
        if not ft:
            continue
        start = datetime.fromtimestamp(ft / 1000, timezone.utc)
        notable = e.get("type") in CAL_NOTABLE
        horizon = timedelta(days=200 if notable else 21)
        if not (t0 - timedelta(days=1) <= start <= t0 + horizon):
            continue
        sid = e.get("siteId")
        rec = {"id": e.get("eventId"), "siteId": sid, "course": C.code(sid), "type": e.get("type"),
               "title": (e.get("title") or "").strip(), "start": iso(start),
               "end": iso(start + timedelta(milliseconds=e.get("duration") or 0)),
               "assignmentId": e.get("assignmentId") or None,
               "description": html_text(e.get("description"), 600)}
        key = f"{rec['id']}@{rec['start']}"
        if notable and not rec["assignmentId"] and key not in seen and not baseline:
            changes.append(change("calendar", rec["course"], f"{rec['type']}: {rec['title']}",
                                  f"{local(start)} ({until(start)})", f"{BASE}/portal/site/{sid}"))
        seen.add(key)
        out.append(rec)
    out.sort(key=lambda r: r["start"])
    st["cal"] = sorted(seen)[-4000:]
    dump("data/calendar.json", out)
    return out


def sync_grades(p, C, st, changes, baseline):
    seen = st.setdefault("grades", {})
    out = {}
    for sid, c in C.items.items():
        tid = C.tool(sid, *GRADEBOOK_TOOLS)
        if not c["current"] or not tid:
            continue
        soup = BeautifulSoup(p.get(f"/portal/site/{sid}/tool/{tid}").text, "html.parser")
        table = soup.find("table")
        rows = []
        for tr in (table.find_all("tr")[1:] if table else []):
            cells = [td.get_text(" ", strip=True) for td in tr.find_all(["th", "td"])]
            if len(cells) < 2 or not cells[0]:
                continue
            item = re.sub(r"\s*Comparar$", "", cells[0]).strip()
            grade = re.sub(r"\s+", " ", cells[1])
            rows.append({"item": item, "grade": grade, "due": cells[2] if len(cells) > 2 else "",
                         "comment": cells[3] if len(cells) > 3 else ""})
            key = f"{sid}|{item}"
            graded = not grade.startswith("-")
            if not baseline and graded and seen.get(key) != grade:
                changes.append(change("grade", c["code"], f"New grade: {item}", grade, f"{BASE}/portal/site/{sid}/tool/{tid}"))
            seen[key] = grade
        course_grade = re.search(r"Calificaci[oó]n (?:final )?del curso\s*:?\s*([^\n]{1,40})", soup.get_text("\n"))
        out[c["code"]] = {"siteId": sid, "courseGrade": course_grade.group(1).strip() if course_grade else None, "items": rows}
    dump("data/grades.json", out)
    return out


def fmt_modified(s):
    try:
        return iso(datetime.strptime(s[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc))
    except Exception:
        return s


def resource_entry(p, C, sid, x):
    base = f"/content/group/{sid}/"
    url = p.url(x.get("url") or "")
    container = x.get("container") or ""
    rel_dir = container[len(base):] if container.startswith(base) else ""
    fname = unquote(urlparse(url).path.rsplit("/", 1)[-1]) or x.get("title") or "file"
    rel = rel_dir + fname
    repo = C.folder(sid) + "/" + "/".join(safe_name(part) for part in rel.split("/") if part)
    return {"path": rel, "title": x.get("title"), "type": x.get("type"), "size": x.get("size"),
            "modified": fmt_modified(x.get("modifiedDate") or ""), "url": url, "file": None,
            "hidden": bool(x.get("hidden"))}, repo


def index_site(p, C, sid, tracked, files=None, st=None, changes=None, baseline=True):
    raw = p.json(f"/direct/content/site/{sid}.json").get("content_collection", [])
    seen = st.setdefault("res", {}) if st is not None else {}
    code = C.code(sid)
    items, new = [], []
    for x in raw:
        if x.get("type") == "collection":
            continue
        item, repo = resource_entry(p, C, sid, x)
        mod = x.get("modifiedDate")
        if st is not None and seen.get(item["url"]) != mod:
            if not baseline:
                kind = x.get("type") or ""
                if files and kind != "text/url" and not kind.startswith(("video/", "audio/")):
                    files.get(item["url"], repo, force=item["url"] in seen)
                new.append(item)
            seen[item["url"]] = mod
        if repo in tracked or (files and files.map.get(item["url"]) == repo):
            item["file"] = repo
        items.append(item)
    items.sort(key=lambda i: i["path"].lower())
    rec = C.items.get(sid, {})
    dump(f"data/resources/{rec.get('year', 'other')}/{safe_name(code)}.json",
         {"siteId": sid, "course": code, "updated": iso(now()), "count": len(items), "items": items})
    if new and changes is not None:
        title = f"New file: {new[0]['title']}" if len(new) == 1 else f"{len(new)} new/updated files"
        changes.append(change("files", code, title, "\n".join("- " + n["path"] for n in new[:15]),
                              f"{BASE}/portal/site/{sid}", "low"))
    return items


def sync_resources(p, C, st, changes, baseline, files):
    tracked = git_tracked()
    for sid, c in C.items.items():
        if c["current"]:
            index_site(p, C, sid, tracked, files, st, changes, baseline)


# -- reminders + digest ------------------------------------------------------

def reminders(assignments, events, st, changes):
    sent = st.setdefault("reminders", {})
    t0 = now()
    marks = [(2, "urgent"), (6, "high"), (24, "high"), (48, "default")]
    muted = set(load("config/muted.json", {"assignments": []}).get("assignments", []))
    for a in assignments:
        due, me = parse_iso(a["due"]), a["me"]
        if (not due or due <= t0 or me["submitted"] or me["canSubmit"] is False or a["noDeliverable"]
                or a["id"] in muted or a["type"] == "NON_ELECTRONIC_ASSIGNMENT_SUBMISSION"):
            continue
        hours = (due - t0).total_seconds() / 3600
        hit = next(((h, pr) for h, pr in marks if hours <= h and f"{a['id']}@{h}" not in sent), None)
        if hit:
            for h, _ in marks:
                if h >= hit[0]:
                    sent[f"{a['id']}@{h}"] = iso(t0)
            state = "draft saved" if me["draft"] else me["status"]
            changes.append(change("reminder", a["course"], f"Due {until(due)}: {a['title']}",
                                  f"Due {local(due)}. Not submitted yet ({state}).", a["url"], hit[1]))
    for e in events:
        start = parse_iso(e["start"])
        if e["type"] not in ("Exam", "Quiz") or not start or start <= t0:
            continue
        hours = (start - t0).total_seconds() / 3600
        for h in (24, 72):
            key = f"cal:{e['id']}@{h}"
            if hours <= h and key not in sent:
                sent[key] = iso(t0)
                changes.append(change("reminder", e["course"], f"{e['type']} {until(start)}: {e['title']}",
                                      local(start), None, "high"))
                break
    cutoff = iso(t0 - timedelta(days=60))
    st["reminders"] = {k: v for k, v in sent.items() if v >= cutoff}


def recent_changes(days):
    cutoff = iso(now() - timedelta(days=days))
    out = []
    for f in sorted(glob.glob(path("data", "changes", "*.jsonl")))[-3:]:
        with open(f, encoding="utf-8") as fh:
            out += [c for c in map(json.loads, filter(None, fh.read().splitlines())) if c["ts"] >= cutoff]
    return out


def write_digest(C, assignments, annc, events, status):
    t0 = now()
    L = ["# PoliformaT digest", "",
         f"Synced {local(t0)} (Madrid). Raw data in `data/`, downloaded course files in `files/`.", ""]
    if status.get("errors"):
        L += ["**Sync problems:** " + "; ".join(status["errors"]), ""]

    def a_line(a):
        due, me = parse_iso(a["due"]), a["me"]
        if me["submitted"]:
            st = f"submitted {me['dateSubmitted']}" + (f" · grade {me['grade']}" if me["grade"] else "")
        elif a["type"] == "NON_ELECTRONIC_ASSIGNMENT_SUBMISSION" or a["noDeliverable"]:
            st = "nothing to hand in online"
        elif me["draft"]:
            st = "**DRAFT ONLY, not submitted**"
        else:
            st = f"**NOT SUBMITTED** ({me['status']})"
        return f"- **{a['course']}** · {a['title']} — due {local(due)} ({until(due)}) — {st} · id `{a['id']}`"

    soon = [a for a in assignments if a["due"] and t0 < parse_iso(a["due"]) <= t0 + timedelta(days=14)]
    later = [a for a in assignments if a["due"] and parse_iso(a["due"]) > t0 + timedelta(days=14)]
    L += ["## Due in the next 14 days", ""] + ([a_line(a) for a in sorted(soon, key=lambda a: a["due"])] or ["- nothing"]) + [""]
    exams = [e for e in events if e["type"] in CAL_NOTABLE and not e["assignmentId"]
             and t0 <= parse_iso(e["start"]) <= t0 + timedelta(days=30)]
    L += ["## Exams, tests and other dates (next 30 days)", ""]
    L += [f"- **{e['course']}** · {e['type']}: {e['title']} — {local(parse_iso(e['start']))} ({until(parse_iso(e['start']))})"
          for e in exams] or ["- nothing in the calendar"]
    L += [""]
    week = t0 - timedelta(days=7)
    new_annc = [n for n in annc if n["date"] and parse_iso(n["date"]) > week]
    L += ["## Announcements, last 7 days", ""]
    for n in new_annc[:25]:
        att = f" · {len(n['attachments'])} attachment(s)" if n["attachments"] else ""
        L.append(f"- **{n['course']}** · {n['title']} — {n['author']}, {local(parse_iso(n['date']))}{att}")
    L += (["- none"] if not new_annc else []) + [""]
    recent = recent_changes(7)
    grades = [c for c in recent if c["kind"] == "grade"]
    filesc = [c for c in recent if c["kind"] == "files"]
    alerts = [c for c in recent if c["kind"] in ("alert", "calendar", "deadline")]
    if grades:
        L += ["## Grades, last 7 days", ""] + [f"- **{c['course']}** · {c['title']}: {c['detail'].splitlines()[0]}" for c in grades] + [""]
    if filesc:
        L += ["## New course files, last 7 days", ""] + [f"- **{c['course']}** · {c['title']}" for c in filesc] + [""]
    if alerts:
        L += ["## Other alerts, last 7 days", ""] + [f"- **{c['course']}** · {c['title']} ({c['detail'].splitlines()[0] if c['detail'] else ''})" for c in alerts[-20:]] + [""]
    if later:
        L += ["## Open later", ""] + [a_line(a) for a in sorted(later, key=lambda a: a["due"])] + [""]
    cur = [c for c in C.items.values() if c["current"]]
    L += ["## This year's courses", "", ", ".join(f"{c['code']} ({c['name']})" for c in sorted(cur, key=lambda c: c["code"])), ""]
    with open(path("DIGEST.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L))


def log_changes(changes):
    if not changes:
        return
    month = now().astimezone(TZ).strftime("%Y-%m")
    p = path("data", "changes", f"{month}.jsonl")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        for c in changes:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")


# -- entry point -------------------------------------------------------------

def run(p=None):
    st = load("data/state.json", {})
    status = {"last_sync": iso(now()), "ok": False, "errors": [], "baseline": not st.get("baseline_done")}
    changes = []
    try:
        p = p or Poli()
        if not p.me:
            p.login()
    except Exception as e:
        status["errors"].append(f"login failed: {e}")
        dump("data/status.json", status)
        dump("data/state.json", st)
        raise SystemExit(1)
    baseline = status["baseline"]
    C = Courses(p)
    # Every request the sections below make, started together (the server answers
    # them one by one in ~75 s; SIN's resource list alone takes ~15 s).
    cur = [sid for sid, c in C.items.items() if c["current"]]
    p.prefetch(["/direct/assignment/my.json", "/direct/announcement/user.json?n=300&d=150",
                "/api/users/me/notifications", "/direct/calendar/my.json"]
               + [f"/direct/content/site/{sid}.json" for sid in cur]
               + [f"/portal/site/{sid}/tool/{C.tool(sid, *GRADEBOOK_TOOLS)}" for sid in cur if C.tool(sid, *GRADEBOOK_TOOLS)])
    files = Files(p, st)
    results = {}
    for name, fn in [("assignments", lambda: sync_assignments(p, C, st, changes, baseline, files)),
                     ("announcements", lambda: sync_announcements(p, C, st, changes, baseline, files)),
                     ("notifications", lambda: sync_notifications(p, C, st, changes, baseline)),
                     ("calendar", lambda: sync_calendar(p, C, st, changes, baseline)),
                     ("grades", lambda: sync_grades(p, C, st, changes, baseline)),
                     ("resources", lambda: sync_resources(p, C, st, changes, baseline, files))]:
        try:
            results[name] = fn()
        except Exception as e:
            traceback.print_exc()
            status["errors"].append(f"{name}: {type(e).__name__}: {str(e)[:200]}")
            results[name] = load(f"data/{name}.json", [])
    reminders(results["assignments"] or [], results["calendar"] or [], st, changes)
    log_changes(changes)
    st["baseline_done"] = True
    status.update(ok=not status["errors"], changes=len(changes), downloaded=files.got,
                  skipped=files.skipped[:50], courses=sum(c["current"] for c in C.items.values()))
    dump("data/status.json", status)
    dump("data/state.json", st)
    write_digest(C, results["assignments"] or [], results["announcements"] or [], results["calendar"] or [], status)
    summary = f"sync: {len(changes)} change(s), {len(files.got)} file(s)" + (" [baseline]" if baseline else "")
    print(summary)
    for c in changes:
        print(" -", c["kind"], c["course"], c["title"])
    return summary
