"""Preview, save a draft of, or submit an assignment by driving PoliformaT's own
student form, step by step, exactly as the browser does (Sakai AssignmentAction):

  view page ── pick a file ──> doAttachUpload (file joins the unsaved working copy)
            ── "Vista preliminar" ──> preview page          (nothing saved)
            ── "Guardar borrador" ──> draft saved            (instructor gets nothing)
            ── "Continuar envío" ──> draft saved + confirmation page
                                     ── "Enviar" ──> submitted

submit() only presses "Enviar" after the confirmation page lists every file,
and only when the request carries "confirmed": true.
"""
import html
import mimetypes
import os
import re

from bs4 import BeautifulSoup

from .util import html_text, path, text_to_html

TEXT = "Assignment.view_submission_text"


class SubmitError(RuntimeError):
    pass


def my_submission(a):
    subs = a.get("submissions") or []
    return next((s for s in subs if s.get("userSubmission")), subs[0] if subs else None)


def buttons(soup):
    """[(form id, option, label)] for every ASN.submitForm(...) button on the page."""
    out = []
    for b in soup.find_all(["input", "button"]):
        m = re.search(r"submitForm\(\s*'([^']+)'\s*,\s*'([^']+)'", b.get("onclick") or "")
        if m:
            out.append((m.group(1), m.group(2), (b.get("value") or b.get_text(" ", strip=True)).strip()))
    return out


def form_fields(form):
    data = []
    for i in form.find_all(["input", "textarea", "select"]):
        name = i.get("name")
        if not name:
            continue
        if i.name == "textarea":
            data.append((name, i.text))
        elif i.name == "select":
            opt = i.find("option", selected=True) or i.find("option")
            data.append((name, opt.get("value", "") if opt else ""))
        else:
            kind = (i.get("type") or "text").lower()
            if kind in ("button", "submit", "file", "image", "reset"):
                continue
            if kind in ("checkbox", "radio") and not i.has_attr("checked"):
                continue
            data.append((name, i.get("value", "")))
    return data


def page_messages(soup):
    sel = (".sak-banner-error, .sak-banner-warn, .alertMessage, .messageError, .sak-banner-success, "
           ".messageSuccess, .sak-banner-info")
    return [m.get_text(" ", strip=True)[:300] for m in soup.select(sel) if m.get_text(strip=True)]


def working_attachments(soup):
    """{file name: attachment id} for files in the unsaved working copy (with remove links)."""
    out = {}
    for a in soup.find_all(onclick=re.compile(r"'removeAttachment'")):
        m = re.search(r"'removeAttachment'\s*,\s*'([^']+)'", a.get("onclick"))
        if m:
            out[m.group(1).rstrip("/").rsplit("/", 1)[-1]] = m.group(1)
    return out


class AssignmentForm:
    def __init__(self, p, assignment_id, debug_dir=None):
        self.p = p
        self.a = self.fetch(assignment_id)
        self.site = self.a["context"]
        self.tool = p.tool_id(self.site, "sakai.assignment.grades")
        if not self.tool:
            raise SubmitError("no Assignments tool in that site")
        self.debug_dir = debug_dir
        self.steps = []

    def fetch(self, assignment_id):
        for a in self.p.json("/direct/assignment/my.json").get("assignment_collection", []):
            if a["id"] == assignment_id:
                return a
        raise SubmitError(f"assignment {assignment_id} is not among your assignments")

    def _page(self, label, r):
        if "cas.upv.es" in r.url:
            raise SubmitError("PoliformaT session was lost")
        if self.debug_dir:
            os.makedirs(path(self.debug_dir), exist_ok=True)
            with open(path(self.debug_dir, f"{len(self.steps):02d}-{label}.html"), "w", encoding="utf-8") as f:
                f.write(r.text)
        soup = BeautifulSoup(r.text, "html.parser")
        self.steps.append({"step": label, "http": r.status_code, "messages": page_messages(soup),
                           "buttons": [o for _, o, _ in buttons(soup)],
                           "working_files": sorted(working_attachments(soup))})
        if r.status_code >= 400:
            raise SubmitError(f"PoliformaT answered HTTP {r.status_code} at step {label}")
        return soup

    def open(self):
        ref = f"/assignment/a/{self.site}/{self.a['id']}"
        r = self.p.get(f"/portal/site/{self.site}/tool/{self.tool}",
                       params={"assignmentReference": ref, "sakai_action": "doView_submission"})
        return self._page("view", r)

    def _post_form(self, form, data, url=None, files=()):
        url = url or form.get("action")
        if (form.get("enctype") or "").lower() == "multipart/form-data" or files:
            r = self.p.post(url, files=[(k, (None, v)) for k, v in data] + list(files))
        else:
            r = self.p.post(url, data=data)
        return r

    def accept_pledge(self, soup):
        form = soup.find("form", attrs={"name": "assignmentHonorPledgeForm"})
        if form is None:
            raise SubmitError("expected the honor-pledge page but did not find it")
        data = form_fields(form) + [("eventSubmit_doAccept_assignment_honor_pledge", "x")]
        self._page("honor-pledge", self._post_form(form, data))
        return self.open()

    def form_page(self, accept_pledge=False):
        soup = self.open()
        if soup.find("form", id="addSubmissionForm"):
            return soup
        if soup.find("form", attrs={"name": "assignmentHonorPledgeForm"}):
            if not accept_pledge:
                raise SubmitError("this assignment first asks you to accept the honor pledge (cláusula de "
                                  "veracidad). the student must agree to it; then retry with \"accept_honor_pledge\": true.")
            soup = self.accept_pledge(soup)
            if soup.find("form", id="addSubmissionForm"):
                return soup
        sub = my_submission(self.a) or {}
        raise SubmitError(f"PoliformaT shows no submission form (status {sub.get('status')!r}, "
                          f"canSubmit {sub.get('canSubmit')}); it may be closed or already submitted")

    def remove(self, soup, names=None):
        """Drop files from the working copy (all of them when names is None)."""
        for name, att_id in working_attachments(soup).items():
            if names is not None and name not in names:
                continue
            form = soup.find("form", id="addSubmissionForm")
            data = [(k, v) for k, v in form_fields(form) if k not in ("option", "currentAttachment")]
            data += [("option", "removeAttachment"), ("currentAttachment", att_id)]
            soup = self._page("remove", self._post_form(form, data))
        return soup

    def upload(self, soup, fpath, text=None):
        """What the page does on picking a file: post the form to doAttachUpload."""
        inp = soup.find("input", attrs={"type": "file", "name": "upload"})
        m = re.search(r"\.action\s*=\s*'([^']+)'", (inp.get("onchange") or "") if inp else "")
        if not m:
            raise SubmitError("this page has no file upload (text-only assignment?)")
        form = soup.find("form", id="addSubmissionForm")
        data = form_fields(form)
        if text is not None:
            data = [(k, v) for k, v in data if k != TEXT] + [(TEXT, text)]
        name = os.path.basename(fpath)
        mime = mimetypes.guess_type(fpath)[0] or "application/octet-stream"
        with open(fpath, "rb") as fh:
            r = self._post_form(form, data, html.unescape(m.group(1)), [("upload", (name, fh, mime))])
        soup = self._page("upload", r)
        if name not in working_attachments(soup) and name not in soup.get_text(" "):
            raise SubmitError(f"PoliformaT did not accept {name}: {page_messages(soup)}")
        return soup

    def click(self, soup, option, text=None):
        target = next((f for f, o, _ in buttons(soup) if o == option), None)
        if target is None:
            raise SubmitError(f"no '{option}' button on this page; it offers {[o for _, o, _ in buttons(soup)]}")
        form = soup.find("form", id=target) or soup.find("form", attrs={"name": target})
        data = [(k, v) for k, v in form_fields(form) if k != "option" and not (text is not None and k == TEXT)]
        data.append(("option", option))
        if text is not None and form.find("textarea", attrs={"name": TEXT}):
            data.append((TEXT, text))
        return self._page(option, self._post_form(form, data))

    def prepare(self, req):
        """Open the form and build the working copy: remove/replace files, upload new ones."""
        text = text_to_html(req["text"]) if req.get("text") is not None else None
        files = [path(f) for f in req.get("files") or []]
        for f in files:
            if not os.path.isfile(f):
                raise SubmitError(f"file not found: {f}")
        soup = self.form_page(req.get("accept_honor_pledge"))
        if req.get("replace_files"):
            soup = self.remove(soup)
        elif req.get("remove_files"):
            soup = self.remove(soup, set(req["remove_files"]))
        for f in files:
            soup = self.upload(soup, f, text)
        return soup, text, [os.path.basename(f) for f in files]

    def state(self):
        s = my_submission(self.fetch(self.a["id"])) or {}
        return {"status": s.get("status"), "draft": s.get("draft"), "dateSubmitted": s.get("dateSubmitted"),
                "files": [f.get("name") for f in s.get("submittedAttachments") or []],
                "text": html_text(s.get("submittedText"), 500)}


def missing_on(soup, names):
    shown = soup.get_text(" ")
    return [n for n in names if n not in shown]


def preview(p, req, debug_dir):
    """Uploads into the unsaved working copy and opens the preview. Nothing is saved."""
    form = AssignmentForm(p, req["assignment"], debug_dir)
    soup, text, names = form.prepare(req)
    soup = form.click(soup, "preview", text)
    missing = missing_on(soup, names)
    return {"ok": not missing, "assignment": form.a["title"], "shown_files": sorted(set(names) - set(missing)),
            "missing": missing, "preview_text": html_text(str(soup.find(id="addSubmissionForm") or ""), 1500),
            "steps": form.steps, "note": "preview only, nothing was saved"}


def draft(p, req, debug_dir):
    form = AssignmentForm(p, req["assignment"], debug_dir)
    soup, text, names = form.prepare(req)
    form.click(soup, "save", text)
    after = form.state()
    missing = [n for n in names if n not in after["files"]]
    return {"ok": bool(after["draft"]) and not missing, "assignment": form.a["title"], "after": after,
            "missing": missing, "steps": form.steps}


def submit(p, req, debug_dir):
    if req.get("confirmed") is not True:
        raise SubmitError('refusing to submit without "confirmed": true (the student must confirm this exact submission)')
    form = AssignmentForm(p, req["assignment"], debug_dir)
    sub = my_submission(form.a) or {}
    if sub.get("dateSubmitted") and not sub.get("draft") and not form.a.get("allowResubmission"):
        raise SubmitError("already submitted and PoliformaT does not allow resubmission")
    soup, text, names = form.prepare(req)
    soup = form.click(soup, "confirm", text)  # saves a draft, shows the confirmation page
    missing = missing_on(soup, names)
    if missing or "post" not in [o for _, o, _ in buttons(soup)]:
        return {"ok": False, "assignment": form.a["title"], "after": form.state(), "steps": form.steps,
                "error": f"stopped before Enviar: confirmation page {'misses ' + str(missing) if missing else 'has no Enviar button'}. "
                         "A draft was saved; nothing was submitted."}
    form.click(soup, "post")
    after = form.state()
    ok = bool(after["dateSubmitted"]) and not after["draft"]
    return {"ok": ok, "assignment": form.a["title"], "after": after, "steps": form.steps,
            **({} if ok else {"error": "PoliformaT does not show it as submitted; check the steps and the draft"})}
