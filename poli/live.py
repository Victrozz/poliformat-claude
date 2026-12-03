"""Act on PoliformaT directly from a machine that has the credentials, instead of
pushing a request file and waiting for GitHub Actions. Every action keeps the
repo the single source of truth: pull first, then commit and push what changed.

Results are recorded in requests/done/<id>.json exactly like the Actions
runner does, so the submit safety check (a recent successful preview of the
same assignment and files) works whichever way the preview ran."""
import contextlib
import os
import subprocess
import sys
import threading
import time
import traceback

from . import query, requests_runner, sync
from .client import Poli
from .client import LoginError
from .util import dump, is_git_repo, iso, now, path, safe_name

_lock = threading.RLock()
_poli = None
_last_pull = 0.0


def git(*args, check=True):
    r = subprocess.run(["git", *args], cwd=path(), capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:300]}")
    return r


def pull(max_age=0):
    """Bring the clone up to date with GitHub (where the routines push)."""
    global _last_pull
    if not is_git_repo() or time.time() - _last_pull < max_age:
        return None
    r = git("pull", "-q", "--rebase", "--autostash", check=False)
    if r.returncode:
        return f"git pull failed, answering from the local copy: {(r.stderr or r.stdout).strip()[:200]}"
    _last_pull = time.time()
    return None


def commit_push(msg, paths=("DIGEST.md", "data", "config", "files", "requests", "outbox")):
    if not is_git_repo():
        return "saved"
    git("add", "-A", "--", *[p for p in paths if os.path.exists(path(p))])
    if not git("diff", "--cached", "--quiet", check=False).returncode:
        return "nothing to commit"
    git("commit", "-q", "-m", msg)
    for i in range(4):
        if not git("push", "-q", check=False).returncode:
            return "pushed"
        git("pull", "-q", "--rebase", "--autostash", check=False)
        time.sleep(2 * (i + 1))
    return "committed locally, push failed (will go out with the next push)"


class SetupError(RuntimeError):
    pass


def poli():
    global _poli
    if not (os.environ.get("UPV_USER") and os.environ.get("UPV_PASSWORD")):
        raise SetupError("No UPV user/PIN configured. In Claude Desktop: Settings > Desktop app (bottom of the list) > Extensions (bottom of the page) > Manage extensions > PoliformaT: "
                         "enter the UPV user (DNI) and PIN, save, and try again in a new chat.")
    if _poli is None:
        _poli = Poli()
    try:
        _poli.ensure()
    except LoginError as e:
        _poli = None
        raise SetupError(f"UPV did not accept the login ({e}). Check the user (DNI) and PIN in "
                         "Settings > Desktop app (bottom of the list) > Extensions (bottom of the page) > Manage extensions > PoliformaT.") from e
    return _poli


@contextlib.contextmanager
def quiet():
    """The sync code prints progress; on an MCP stdio server stdout is the protocol."""
    with contextlib.redirect_stdout(sys.stderr):
        yield


def run_sync():
    with _lock, quiet():
        note = pull()
        msg = sync.run(poli())
        pushed = commit_push("sync (on demand)")
    return "\n".join(filter(None, [note, f"{msg} · {pushed}", "", query.whats_new(days=0.05), "", query.due()]))


def record(action, req, fn):
    """Run one request the way the Actions runner does and keep its result."""
    rid = f"{now().astimezone().strftime('%Y-%m-%d-%H%M%S')}-{action}-{safe_name(req.get('assignment') or 'x', 12)}"
    req = {"action": action, **req}
    try:
        result = fn(poli(), req, rid)
    except Exception as e:
        traceback.print_exc()
        result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    dump(f"requests/done/{rid}.json", {"id": rid, "request": req, "result": result, "finished": iso(now()), "via": "live"})
    return rid, result


def fetch(urls):
    with _lock, quiet():
        note = pull()
        already, todo = [], []
        for u in urls:
            dest = requests_runner.repo_path_for(u)
            (already if os.path.isfile(path(dest)) else todo).append((u, dest))
        res = {"ok": True, "files": [], "failed": []}
        if todo:
            _, res = record("fetch", {"urls": [u for u, _ in todo]}, requests_runner.do_fetch)
            commit_push("fetch (on demand)")
    lines = [note] if note else []
    lines += [f"- {os.path.normpath(path(d))}  (already downloaded)" for _, d in already]
    lines += [f"- {os.path.normpath(path(f['file']))}  ({f['size'] // 1024} KB, downloaded)" for f in res.get("files", [])]
    lines += [f"- FAILED {f['url']}: {f['error']}" for f in res.get("failed", [])]
    return "\n".join(lines) or "nothing to fetch"


def assignment_action(action, req):
    """preview | draft | submit, with the same rules as the request queue."""
    with _lock, quiet():
        pull()
        _, result = record(action, req, requests_runner.HANDLERS[action])
        commit_push(f"{action} (on demand): {result.get('assignment') or req.get('assignment')}"
                    f" -> {'ok' if result.get('ok') else 'FAILED'}")
    return result


def mute(assignment_id, on=True):
    with _lock:
        pull()
        out = query.mute(assignment_id, on)
        commit_push(f"{'mute' if on else 'unmute'} {assignment_id}", ("config",))
    return out


# -- freshness ---------------------------------------------------------------

STALE_BLOCK_H = 12   # older than this (or no data at all): sync before answering
STALE_BG_H = 2       # older than this: answer now, refresh in the background
_bg = None


def data_age_hours():
    st = query.load("data/status.json", {})
    last = st.get("last_sync")
    if not last:
        return None
    from datetime import datetime
    return (now() - datetime.fromisoformat(last)).total_seconds() / 3600


def ensure_fresh():
    """Called before read answers. Returns a note to prepend, or None."""
    global _bg
    age = data_age_hours()
    if age is None or age > STALE_BLOCK_H:
        try:
            run_sync()
        except SetupError as e:
            return str(e)
        except Exception as e:
            return f"Could not refresh from PoliformaT ({type(e).__name__}: {e}); answering from older data."
        return None
    if age > STALE_BG_H and (_bg is None or not _bg.is_alive()) and not is_git_repo():
        _bg = threading.Thread(target=lambda: _quiet_sync(), daemon=True)
        _bg.start()
    return None


def _quiet_sync():
    try:
        run_sync()
    except Exception:
        traceback.print_exc()


# -- reading and opening downloaded files ------------------------------------

def local_file(ref):
    """A repo/data-folder path, absolute path, or PoliformaT url -> local absolute path."""
    if ref.startswith("http"):
        dest = requests_runner.repo_path_for(ref)
        if not os.path.isfile(path(dest)):
            fetch([ref])
        return path(dest)
    p = ref if os.path.isabs(ref) else path(ref)
    if not os.path.isfile(p):
        raise FileNotFoundError(f"no such file: {ref}")
    return p


def extract_text(p, pages=None, limit=60000):
    ext = os.path.splitext(p)[1].lower()
    if ext == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(p)
        n = len(reader.pages)
        first, last = 1, n
        if pages:
            a, _, b = str(pages).partition("-")
            first, last = int(a), int(b or a)
        out = [f"[{os.path.basename(p)}: PDF, {n} pages; showing {first}-{min(last, n)}]"]
        for i in range(first - 1, min(last, n)):
            out.append(f"\n--- page {i + 1} ---\n" + (reader.pages[i].extract_text() or "(no text: scanned page?)"))
            if sum(map(len, out)) > limit:
                out.append(f"\n[stopped at page {i + 1}: ask for pages={i + 2}-{n} to continue]")
                break
        return "".join(out)
    if ext in (".docx", ".pptx", ".xlsx", ".odt", ".odp", ".ods"):
        import re
        import zipfile
        with zipfile.ZipFile(p) as z:
            names = sorted(n for n in z.namelist() if re.match(
                r"(word/document|ppt/slides/slide\d+|xl/sharedStrings|content)\.xml$", n))
            names.sort(key=lambda n: int(re.sub(r"\D", "", n) or 0))
            parts = []
            for n in names:
                xml = z.read(n).decode("utf-8", "replace")
                xml = re.sub(r"</(w:p|a:p|text:p|text:h)>", "\n", xml)
                parts.append(re.sub(r"<[^>]+>", "", xml))
        return f"[{os.path.basename(p)}]\n" + "\n".join(parts)[:limit]
    if ext == ".zip":
        import zipfile
        with zipfile.ZipFile(p) as z:
            return f"[{os.path.basename(p)}: zip]\n" + "\n".join(z.namelist()[:300])
    with open(p, "rb") as f:
        data = f.read(limit + 1)
    if b"\0" in data[:4096]:
        return f"[{os.path.basename(p)}: binary file, {os.path.getsize(p) // 1024} KB; can't show as text]"
    return f"[{os.path.basename(p)}]\n" + data[:limit].decode("utf-8", "replace")


def read_file(ref, pages=None):
    p = os.path.normpath(local_file(ref))
    return f"Saved at: {p}\n" + extract_text(p, pages)


def open_path(ref=None):
    """Open a file (or the downloads folder) in the computer's default app."""
    p = local_file(ref) if ref else path("files")
    os.makedirs(p, exist_ok=True) if not ref else None
    if sys.platform == "win32":
        os.startfile(p)  # noqa: S606 (local file the user asked to open)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", p])
    return f"Opened {p}"


def setup_status():
    lines = [f"Data folder: {path()}", query.freshness()]
    try:
        me = poli().me
        lines.insert(0, f"Logged in to PoliformaT as {me.get('userDisplayName') or me.get('userEid')}.")
    except SetupError as e:
        lines.insert(0, str(e))
    courses = [c for c in query.load("data/courses.json", []) if c.get("current")]
    if courses:
        lines.append("This year's courses: " + ", ".join(f"{c['code']} ({c['name']})" for c in courses))
    return "\n".join(lines) + "\n\n" + TIPS


TIPS = r"""Things the student can ask (pass these on, in their language, when they're new or ask what this can do):
- "What's due this week?" / "Anything I haven't handed in?" (each assignment with its submission state)
- "Anything new?" / "Any avisos in BDA?" / "Read me the last announcement from CPA"
- "When are my exams?" / "How am I doing in SIN?" (grades)
- "Find the slides on <topic>" / "Summarize lab 3's PDF" / "Open the AIC exams folder"
- "Explain this exercise" or "make me a summary / practice questions" from any course file
- "What does assignment X ask for?" (instructions, attached files, deadlines)
- "Hand in C:\Users\me\Desktop\report.pdf for lab 3": always a preview first, then a draft or
  the real submission only after they explicitly say so
- "Check PoliformaT now" for fresh data; "stop reminding me about X" mutes an assignment
- If an automatic course code looks odd, it can be renamed in <data folder>/config/courses.json"""
