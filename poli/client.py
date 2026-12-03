"""Thin client for PoliformaT (UPV's Sakai).

Login goes through UPV's CAS (cas.upv.es, user/DNI + PIN form). CAS hands a
ticket back to Sakai's login tool; after that the JSESSIONID cookie carries the
session and the JSON API under /direct/ works.
"""
import html
import json
import os
import re
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE = "https://poliformat.upv.es"
CAS_LOGIN = "https://cas.upv.es/cas/login"
SERVICE = BASE + "/sakai-login-tool/container"
UA = "Mozilla/5.0 (X11; Linux x86_64) poliformat-personal-sync"


class LoginError(RuntimeError):
    pass


class Poli:
    def __init__(self, user=None, password=None):
        self.user = user or os.environ["UPV_USER"]
        self.password = password or os.environ["UPV_PASSWORD"]
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.me = None
        self._checked = 0.0
        self._pre = {}

    # -- session -----------------------------------------------------------
    def login(self):
        r = self.s.get(BASE + "/portal/login", timeout=60)
        if "cas.upv.es" not in r.url:
            r = self.s.get(CAS_LOGIN, params={"service": SERVICE}, timeout=60)
        soup = BeautifulSoup(r.text, "html.parser")
        form = soup.find("form", id="fm1")
        if form is None:
            raise LoginError(f"no CAS login form at {r.url}")
        data = {i.get("name"): i.get("value", "") for i in form.find_all("input") if i.get("name")}
        data.update(username=self.user, password=self.password, _eventId="submit")
        r = self.s.post(urljoin(r.url, form.get("action") or "login"), data=data, timeout=60)
        if "cas.upv.es" in r.url:
            page = BeautifulSoup(r.text, "html.parser")
            err = page.select_one("#loginErrorsPanel, .alert-danger, .errors, #msg")
            title = page.title.get_text(strip=True) if page.title else ""
            raise LoginError(f"CAS did not let us through: {title!r} {err.get_text(' ', strip=True)[:200] if err else ''}")
        me = self.json("/direct/session/current.json")
        if not me.get("userEid"):
            raise LoginError(f"login did not stick (status {r.status_code}, final url {r.url})")
        self.me, self._checked = me, time.time()
        self.save_session()
        return me

    # Saved session: the CAS login costs ~3.5 s, a session check ~0.5 s. The
    # cookies live outside the repo (they are as good as the password while valid).
    @staticmethod
    def session_file():
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.cache")
        return os.path.join(base, "poliformat", "session.json")

    def save_session(self):
        try:
            f = self.session_file()
            os.makedirs(os.path.dirname(f), exist_ok=True)
            cookies = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                       for c in self.s.cookies]
            with open(f, "w", encoding="utf-8") as fh:
                json.dump({"user": self.user, "cookies": cookies}, fh)
        except OSError:
            pass

    def ensure(self, max_age=300):
        """Logged in, cheaply: reuse this object's session if checked in the last
        max_age seconds, else the saved cookies if still valid, else log in."""
        if self.me and time.time() - self._checked < max_age:
            return self.me
        if not self.me:
            try:
                with open(self.session_file(), encoding="utf-8") as fh:
                    saved = json.load(fh)
                if saved.get("user") == self.user:
                    for c in saved["cookies"]:
                        self.s.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
            except (OSError, ValueError, KeyError):
                pass
        try:
            me = self.json("/direct/session/current.json")
        except (requests.RequestException, ValueError):
            me = {}
        if not me.get("userEid"):
            self.s.cookies.clear()
            me = self.login()
        self.me, self._checked = me, time.time()
        return me

    def prefetch(self, paths, workers=6):
        """Start GETs in the background; a later get() of the same path (no extra
        arguments) takes the response instead of asking again."""
        from concurrent.futures import ThreadPoolExecutor
        ex = ThreadPoolExecutor(workers)
        for p in paths:
            self._pre[self.url(p)] = ex.submit(self._get, p)
        ex.shutdown(wait=False)

    def get(self, path, **kw):
        fut = None if kw else self._pre.pop(self.url(path), None)
        return fut.result() if fut else self._get(path, **kw)

    def _get(self, path, **kw):
        kw.setdefault("timeout", 60)
        for attempt in range(3):
            try:
                r = self.s.get(self.url(path), **kw)
                if r.status_code >= 500 and attempt < 2:
                    time.sleep(3 * (attempt + 1))
                    continue
                return r
            except requests.RequestException:
                if attempt == 2:
                    raise
                time.sleep(3 * (attempt + 1))

    def json(self, path, **kw):
        r = self.get(path, **kw)
        r.raise_for_status()
        return r.json()

    def post(self, path, **kw):
        kw.setdefault("timeout", 120)
        return self.s.post(self.url(path), **kw)

    # -- helpers -----------------------------------------------------------
    def url(self, path):
        if path.startswith("//"):
            return "https:" + path
        return path if path.startswith("http") else BASE + path

    def tool_id(self, site_id, registration):
        """Placement id of a tool (e.g. sakai.assignment.grades) in a site."""
        for page in self.json(f"/direct/site/{site_id}/pages.json"):
            for tool in page.get("tools", []):
                if tool.get("toolId") == registration:
                    return tool["id"]
        return None

    def _get_past_copyright(self, url):
        """GET url (streamed). Files with a copyright alert answer with an HTML
        'Aviso de restricción de copyright' page whose 'Acepto' link is
        /access/accept?ref=...&url=...; following it records the acceptance and
        serves the real file."""
        r = self.s.get(url, stream=True, timeout=180)
        if "text/html" not in r.headers.get("Content-Type", "").lower():
            return r
        body = r.content  # small HTML page; fine to read whole
        m = re.search(rb'href="([^"]*/access/accept\?[^"]+)"', body)
        if not m:
            return r  # requests replays the consumed body through iter_content
        r.close()
        accept = html.unescape(m.group(1).decode("utf-8", "replace"))
        r2 = self.s.get(self.url(accept), stream=True, timeout=180)
        if "text/html" in r2.headers.get("Content-Type", "").lower() and b"/access/accept?" in r2.content:
            r2.close()
            r2 = self.s.get(url, stream=True, timeout=180)  # acceptance is per session: retry original
            if "text/html" in r2.headers.get("Content-Type", "").lower() and b"/access/accept?" in r2.content:
                raise RuntimeError("copyright alert could not be accepted")
        return r2

    def download(self, url, dest, max_bytes):
        """Stream url to dest. Returns size, or None if it exceeded max_bytes."""
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        tmp = dest + ".part"
        size = 0
        r = self._get_past_copyright(self.url(url))
        with r:
            r.raise_for_status()
            if "cas.upv.es" in r.url:
                raise LoginError("session expired while downloading")
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    size += len(chunk)
                    if size > max_bytes:
                        break
                    f.write(chunk)
        if size > max_bytes:
            os.remove(tmp)
            return None
        os.replace(tmp, dest)
        return size
