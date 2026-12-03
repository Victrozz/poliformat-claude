"""MCP server (stdio): `python -m poli mcp`.

Read tools answer from data/ in one call: in a git clone they first pull (at
most every 2 minutes); data older than 12 h is re-synced first, older than 2 h
is refreshed in the background (outside a clone). Live tools log into
PoliformaT directly with UPV_USER / UPV_PASSWORD (the extension's settings, the
environment, or .env), then, in a clone, commit and push what changed."""
import functools
import sys

import anyio
from mcp.server.mcpserver import MCPServer

from . import live, query

INSTRUCTIONS = """PoliformaT (UPV's Sakai) for the student whose credentials this server holds.
Read tools answer from the last sync (each answer starts with its age) and refresh old data
on their own; call `sync` when the student asks to check now. To show a course file, use
`read_file` (it downloads it if needed); `open_file` opens it on their computer.
If a tool says the UPV user/PIN is missing or wrong, walk them through fixing it in Claude
Desktop: Settings > Desktop app (bottom of the list) > Extensions (bottom of the page) > Manage extensions > PoliformaT. Never ask for the PIN in the chat.
Answer briefly; dates like "Wed 28 Oct 09:30 (in 1d 11h)". The first time, or when asked what
this can do, call `setup_status` and pass on its tips in a few lines.
Submitting is irreversible: `preview_submission` first, show the student what will be sent
(course, assignment, due date, files, text), and call `submit_assignment` with
confirmed=true only after they explicitly said to submit exactly that. `save_draft` sends
nothing to the instructor. Report what the tool result says, never what you hoped."""

mcp = MCPServer("poliformat", instructions=INSTRUCTIONS)


def threaded(fn, pull=True):
    """Run blocking code off the event loop; read tools pull from GitHub first."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        def call():
            note = live.pull(max_age=120) if pull else None
            if pull:
                note = live.ensure_fresh() or note
            out = fn(*args, **kwargs)
            return f"({note})\n{out}" if note else out
        return await anyio.to_thread.run_sync(call)
    return wrapper


def read_tool(fn):
    return mcp.tool(annotations={"readOnlyHint": True}, structured_output=False)(threaded(fn))


@read_tool
def whats_due(days: int = 14, course: str | None = None, include_submitted: bool = True) -> str:
    """Assignments due in the next `days` days with the student's submission state (submitted /
    draft only / NOT SUBMITTED), plus exams, tests and deadlines from the calendar.
    `course` is a course code (setup_status lists them)."""
    return query.due(days, course, include_submitted)


@read_tool
def whats_new(days: float = 2) -> str:
    """Everything the syncs saw change in the last `days` days: new assignments,
    announcements, grades, files, calendar entries, alerts, due-date changes."""
    return query.whats_new(days)


@read_tool
def assignment_details(ref: str) -> str:
    """One assignment in full: instructions, attachments (local path or url), dates,
    submission type, and the student's submission (files, text, grade, feedback).
    `ref` is an assignment id or words from its course and title (e.g. "BDA practice 2")."""
    return query.assignment(ref)


@read_tool
def announcements(course: str | None = None, days: int = 7, query_text: str | None = None,
                  full: bool = False) -> str:
    """Announcements (avisos) from the last `days` days (up to ~150), optionally for one
    course and/or containing `query_text`. full=true includes the bodies."""
    return query.announcements(course, days, query_text, full)


@read_tool
def grades(course: str | None = None) -> str:
    """Graded gradebook items and graded assignments, per course."""
    return query.grades(course)


@read_tool
def calendar(days: int = 30, course: str | None = None, include_classes: bool = False) -> str:
    """Exams, tests, deadlines and special events in the next `days` days
    (regular classes only with include_classes=true)."""
    return query.calendar(days, course, include_classes)


@read_tool
def find_files(query_text: str | None = None, course: str | None = None, year: str | None = None,
               limit: int = 40) -> str:
    """Search the files in the courses' Resources (this academic year unless `year`,
    e.g. "2025-26"). Each hit shows its local path if already downloaded, else its url
    for read_file. Words are matched accent-insensitively against course, path, title."""
    return query.find_files(query_text, course, year, limit)


@mcp.tool(structured_output=False)
@functools.partial(threaded, pull=False)
def get_files(urls: list[str]) -> str:
    """Download PoliformaT files (Resources, assignment or announcement attachments) by
    url into the files/ folder (in a git clone: commit and push them). Returns local paths."""
    return live.fetch(urls)


@mcp.tool(structured_output=False)
@functools.partial(threaded, pull=False)
def sync() -> str:
    """Pull everything fresh from PoliformaT now (about 20-30 s), then return what changed
    and what is due."""
    return live.run_sync()


def _req(assignment, files, text, replace_files, remove_files, accept_honor_pledge):
    req = {"assignment": assignment, "files": files or []}
    if text is not None:
        req["text"] = text
    if replace_files:
        req["replace_files"] = True
    if remove_files:
        req["remove_files"] = remove_files
    if accept_honor_pledge:
        req["accept_honor_pledge"] = True
    return req


@mcp.tool()
@functools.partial(threaded, pull=False)
def preview_submission(assignment: str, files: list[str] | None = None, text: str | None = None,
                       replace_files: bool = False, remove_files: list[str] | None = None,
                       accept_honor_pledge: bool = False) -> dict:
    """Safe: uploads the files into PoliformaT's unsaved working copy and opens the
    preview; nothing is saved or sent. Required before submit_assignment with the same
    assignment and files. `assignment` is the id; `files` are full paths of files on this
    computer (or relative to the data folder); `text` plain text or HTML.
    accept_honor_pledge only after the student said yes to it."""
    return live.assignment_action("preview", _req(assignment, files, text, replace_files,
                                                  remove_files, accept_honor_pledge))


@mcp.tool()
@functools.partial(threaded, pull=False)
def save_draft(assignment: str, files: list[str] | None = None, text: str | None = None,
               replace_files: bool = False, remove_files: list[str] | None = None,
               accept_honor_pledge: bool = False) -> dict:
    """Saves the files/text as a draft in PoliformaT. The instructor receives nothing.
    Returns what PoliformaT shows afterwards."""
    return live.assignment_action("draft", _req(assignment, files, text, replace_files,
                                                remove_files, accept_honor_pledge))


@mcp.tool(annotations={"destructiveHint": True})
@functools.partial(threaded, pull=False)
def submit_assignment(assignment: str, confirmed: bool, files: list[str] | None = None,
                      text: str | None = None, replace_files: bool = False,
                      remove_files: list[str] | None = None, accept_honor_pledge: bool = False) -> dict:
    """IRREVERSIBLE: hands the assignment in. Refused unless confirmed=true and a successful
    preview_submission of the same assignment with the same files ran in the last 24 h.
    Set confirmed=true only after the student explicitly said to submit exactly these files
    to this assignment. Returns what PoliformaT shows afterwards (status, dateSubmitted, files)."""
    req = _req(assignment, files, text, replace_files, remove_files, accept_honor_pledge)
    req["confirmed"] = confirmed is True
    return live.assignment_action("submit", req)


@mcp.tool(structured_output=False)
@functools.partial(threaded, pull=False)
def mute_reminders(assignment: str, mute: bool = True) -> str:
    """Stop (or with mute=false, restart) reminders and phone warnings for an assignment id."""
    return live.mute(assignment, mute)


@mcp.tool(structured_output=False)
@functools.partial(threaded, pull=False)
def read_file(file: str, pages: str | None = None) -> str:
    """Text of a course file: `file` is a path or `file:` value from find_files /
    assignment_details / announcements, or a PoliformaT url (downloaded first). PDFs
    (pages like "3-8" for long ones), Word/PowerPoint/Excel/OpenDocument, text and code;
    zip files list their contents."""
    return live.read_file(file, pages)


@mcp.tool(structured_output=False)
@functools.partial(threaded, pull=False)
def open_file(file: str | None = None) -> str:
    """Open a course file in the computer's default app (downloading it first if it is a
    url), or with no `file`, open the folder where downloaded course files are kept."""
    return live.open_path(file)


@mcp.tool(structured_output=False)
@functools.partial(threaded, pull=False)
def setup_status() -> str:
    """Check the setup: whether the UPV login works, where data is kept, how old it is,
    and this year's courses. Use it first when the student is setting things up."""
    return live.setup_status()


def main():
    print("poliformat MCP server on stdio", file=sys.stderr)
    mcp.run("stdio")
