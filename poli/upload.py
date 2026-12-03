"""Copy a repo folder into his My Workspace > Resources over WebDAV, keeping its
structure, then read every file back through the /access/content/ URL the
Resources page links to (what he gets when he clicks it in the web UI).

{"action": "upload", "site": "~<id>", "src": "outbox/workspace/KIT", "dest": "KIT"}
Files already there are left alone unless the request has "overwrite": true.
"""
import hashlib
import mimetypes
import os
from urllib.parse import quote, unquote, urlparse

from .client import BASE
from .util import path

# Shown in the browser instead of downloaded.
TEXT = {".c", ".h", ".cpp", ".sh", ".txt", ".md", ".py", ".java", ".csv", ".log"}


def content_type(name):
    if os.path.splitext(name)[1].lower() in TEXT:
        return "text/plain; charset=utf-8"
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Dav:
    def __init__(self, p, root):
        self.p, self.root, self.auth = p, root.rstrip("/"), None

    def req(self, method, rel="", folder=False, **kw):
        url = self.root + "/" + "/".join(quote(s) for s in rel.split("/") if s)
        if folder and rel:
            url += "/"
        kw.setdefault("timeout", 180)
        return self.p.s.request(method, self.p.url(url), auth=self.auth, allow_redirects=False, **kw)

    def connect(self):
        """The CAS session cookie if DAV takes it, else Basic auth with the PIN."""
        tries = [("session", None), ("UPV_USER", (self.p.user, self.p.password))]
        if self.p.me.get("userEid") not in (None, self.p.user):
            tries.append(("eid", (self.p.me["userEid"], self.p.password)))
        seen = []
        for how, self.auth in tries:
            r = self.req("PROPFIND", headers={"Depth": "0"}, timeout=60)
            if r.status_code == 207:
                return how
            seen.append(f"{how}: {r.status_code}")
        raise RuntimeError("WebDAV refused every login: " + ", ".join(seen))

    def exists(self, rel):
        return self.req("PROPFIND", rel, headers={"Depth": "0"}, timeout=60).status_code == 207


def upload(p, req, rid):
    uid, eid = p.me.get("userId"), p.me.get("userEid")
    site = req.get("site") or f"~{uid}"
    if site not in (f"~{uid}", f"~{eid}"):
        return {"ok": False, "error": f"{site} is not his My Workspace (userId {uid}, eid {eid})"}
    src = req["src"].strip("/")
    dest = (req.get("dest") or os.path.basename(src)).strip("/")
    files = sorted(os.path.relpath(os.path.join(d, f), path(src)).replace(os.sep, "/")
                   for d, _, fs in os.walk(path(src)) for f in fs)
    if not files:
        return {"ok": False, "error": f"no files under {src}"}

    dav = Dav(p, f"/dav/{site}")
    how = dav.connect()
    existing = [f"{dest}/{f}" for f in files if dav.exists(f"{dest}/{f}")]
    if existing and not req.get("overwrite"):
        return {"ok": False, "auth": how, "existing": existing,
                "error": f"{len(existing)} file(s) already in Resources; resend with \"overwrite\": true to replace them"}

    folders = set()
    for f in files:
        parts = dest.split("/") + f.split("/")[:-1]
        folders.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    for folder in sorted(folders, key=lambda s: s.count("/")):
        r = dav.req("MKCOL", folder, folder=True)
        if r.status_code not in (201, 405):  # 405: already there
            return {"ok": False, "auth": how, "error": f"MKCOL {folder}: {r.status_code} {r.text[:200]}"}

    put, failed = [], []
    for f in files:
        with open(path(src, f), "rb") as fh:
            data = fh.read()
        r = dav.req("PUT", f"{dest}/{f}", data=data, headers={"Content-Type": content_type(f)})
        if r.status_code in (200, 201, 204):
            put.append({"path": f"{dest}/{f}", "size": len(data), "sha": sha(data)})
        else:
            failed.append({"path": f"{dest}/{f}", "error": f"PUT {r.status_code}: {r.text[:200]}"})

    # Read back what the Resources page lists and serves. DAV takes ~eid, but the
    # workspace site itself is ~<userId>.
    listed = {}
    r = p.get(f"/direct/content/site/~{uid}.json")
    if r.ok:
        for x in r.json().get("content_collection", []):
            if x.get("type") != "collection":
                listed[unquote(urlparse(x.get("url") or "").path)] = x
    for it in put:
        x = next((v for k, v in listed.items() if k.endswith("/" + it["path"])), None)
        url = p.url(x["url"]) if x else p.url(f"/access/content/user/{uid}/" + quote(it["path"]))
        g = p.get(url)
        it.update(url=url, listed=bool(x), type=(x or {}).get("type") or g.headers.get("content-type"),
                  readable=g.status_code == 200 and "cas.upv.es" not in g.url and sha(g.content) == it.pop("sha"))
    bad = [it["path"] for it in put if not it["readable"]]
    return {"ok": not failed and not bad, "auth": how, "site": site, "resources": f"{BASE}/portal/site/~{uid}",
            "uploaded": len(put), "replaced": existing, "unreadable": bad, "failed": failed, "files": put}
