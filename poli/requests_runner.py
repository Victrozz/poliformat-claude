"""Work through requests/pending/*.json (written by Claude or by hand) and leave
each result in requests/done/<id>.json. See CLAUDE.md for the request format."""
import glob
import json
import os
import re
import traceback
from datetime import timedelta
from urllib.parse import unquote, urlparse

from . import submit, sync, upload
from .client import Poli
from .sync import Courses, git_tracked, index_site
from .util import HARD_MAX_BYTES, dump, iso, load, now, path, safe_name, site_year, year_label


def repo_path_for(url):
    """Where a PoliformaT file belongs in files/, mirroring the course layout."""
    for idx in glob.glob(path("data", "resources", "*", "*.json")):
        data = load(os.path.relpath(idx, path()), {})
        for item in data.get("items", []):
            if item["url"] == url:
                year = os.path.basename(os.path.dirname(idx))
                return f"files/{year}/{safe_name(data['course'])}/" + "/".join(safe_name(s) for s in item["path"].split("/") if s)
    m = re.search(r"/access/content/(group|attachment)/([^/]+)/(.+)$", urlparse(url).path)
    if m:
        kind, site, rest = m.group(1), m.group(2), unquote(m.group(3))
        code = load("config/courses.json", {}).get(site, {}).get("code") or site
        base = f"files/{year_label(site_year(site))}/{safe_name(code)}"
        if kind == "group":
            return base + "/" + "/".join(safe_name(s) for s in rest.split("/") if s)
        return f"{base}/_attachments/{safe_name(rest.rsplit('/', 1)[-1])}"
    return "files/_fetched/" + safe_name(unquote(urlparse(url).path.rsplit("/", 1)[-1]) or "file")


def do_fetch(p, req, rid):
    items = [{"url": u} if isinstance(u, str) else u for u in req.get("urls") or req.get("items") or []]
    got, failed = [], []
    for it in items:
        url = p.url(it["url"])
        dest = it.get("dest") or repo_path_for(url)
        try:
            size = p.download(url, path(dest), HARD_MAX_BYTES)
            if size is None:
                failed.append({"url": url, "error": "over 95 MB, too big for GitHub"})
            else:
                got.append({"url": url, "file": dest, "size": size})
        except Exception as e:
            failed.append({"url": url, "error": f"{type(e).__name__}: {e}"[:300]})
    return {"ok": not failed, "files": got, "failed": failed}


def do_index(p, req, rid):
    """Write data/resources/<year>/<course>.json for any site, e.g. a past year's."""
    C = Courses(p, write=False)
    sites = req.get("sites") or [req["site"]]
    out = {}
    for sid in sites:
        items = index_site(p, C, sid, git_tracked())
        out[sid] = {"course": C.code(sid), "count": len(items)}
    return {"ok": True, "indexed": out}


def do_sync(p, req, rid):
    return {"ok": True, "message": sync.run(p)}


def do_probe(p, req, rid):
    """Save raw responses for debugging. Paths are PoliformaT URLs or paths."""
    out_dir = f"requests/done/{rid}"
    saved = []
    for i, pth in enumerate(req.get("paths") or []):
        r = p.get(pth)
        name = f"{i:02d}-{safe_name(re.sub(r'[^A-Za-z0-9._-]+', '_', pth))[:80]}.{r.status_code}.txt"
        os.makedirs(path(out_dir), exist_ok=True)
        with open(path(out_dir, name), "w", encoding="utf-8") as f:
            f.write(r.text)
        saved.append(f"{out_dir}/{name}")
    return {"ok": True, "saved": saved}


def previewed(req, hours=24):
    """True if a successful preview of this assignment with these files ran recently."""
    cutoff = iso(now() - timedelta(hours=hours))
    for f in glob.glob(path("requests", "done", "*.json")):
        done = load(os.path.relpath(f, path()), {})
        prev, res = done.get("request", {}), done.get("result", {})
        if (prev.get("action") == "preview" and res.get("ok") and (done.get("finished") or "") >= cutoff
                and prev.get("assignment") == req.get("assignment")
                and sorted(prev.get("files") or []) == sorted(req.get("files") or [])):
            return True
    return False


def do_assignment(action):
    def run(p, req, rid):
        if action == "submit" and not previewed(req):
            return {"ok": False, "error": "no successful preview of this assignment with these exact files in the "
                                          "last 24 h; run a preview request first, show it to the student, then submit"}
        return getattr(submit, action)(p, req, f"requests/done/{rid}")
    return run


HANDLERS = {
    "fetch": do_fetch,
    "index": do_index,
    "sync": do_sync,
    "probe": do_probe,
    "preview": do_assignment("preview"),
    "draft": do_assignment("draft"),
    "submit": do_assignment("submit"),
    "upload": upload.upload,
}


def run():
    pending = sorted(glob.glob(path("requests", "pending", "*.json")))
    if not pending:
        print("no pending requests")
        return "requests: none"
    p = Poli()
    p.login()
    done = []
    for f in pending:
        rid = os.path.splitext(os.path.basename(f))[0]
        try:
            with open(f, encoding="utf-8") as fh:
                req = json.load(fh)
        except Exception as e:
            req = {"action": None, "parse_error": str(e)}
        action = req.get("action")
        try:
            handler = HANDLERS.get(action)
            if handler is None:
                raise ValueError(f"unknown action {action!r}; known: {sorted(HANDLERS)}")
            result = handler(p, req, rid)
        except Exception as e:
            traceback.print_exc()
            result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        dump(f"requests/done/{rid}.json", {"id": rid, "request": req, "result": result, "finished": iso(now())})
        os.remove(f)
        done.append(f"{action}:{'ok' if result.get('ok') else 'FAILED'}")
        print(rid, action, "->", json.dumps(result, ensure_ascii=False)[:500])
    return "requests: " + ", ".join(done)
