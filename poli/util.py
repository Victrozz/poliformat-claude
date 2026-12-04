import json
import os
import re
import sys
from datetime import datetime, timezone
from html import escape
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

TZ = ZoneInfo("Europe/Madrid")
CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Where data/, files/, config/ live: a git clone of the data repo, or the
# folder chosen when installing the Claude Desktop extension (POLI_HOME).
def _known_folder(name):
    """The real Documents/Desktop/Downloads folder (Windows may redirect it, e.g. to OneDrive)."""
    if sys.platform == "win32":
        import ctypes
        import uuid
        guids = {"DOCUMENTS": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
                 "DESKTOP": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641",
                 "DOWNLOADS": "374DE290-123F-4565-9164-39C4925E467B"}
        if name in guids:
            try:
                guid = uuid.UUID(guids[name]).bytes_le
                buf = ctypes.c_wchar_p()
                if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.c_char_p(guid), 0, None, ctypes.byref(buf)) == 0:
                    folder = buf.value
                    ctypes.windll.ole32.CoTaskMemFree(buf)
                    return folder
            except Exception:
                pass
    if name == "HOME":
        return os.path.expanduser("~")
    return os.path.join(os.path.expanduser("~"), name.capitalize())


def _data_home():
    """POLI_HOME as given; Claude Desktop may pass a default like "${DOCUMENTS}/PoliformaT"
    unexpanded, so placeholders are filled in here, and anything that still isn't a real
    absolute path falls back to Documents/PoliformaT."""
    home = os.environ.get("POLI_HOME", "").strip().strip('"')
    if not home:
        return None
    home = re.sub(r"\$\{(DOCUMENTS|DESKTOP|DOWNLOADS|HOME)\}", lambda m: _known_folder(m.group(1)).replace("\\", "/"), home)
    home = os.path.expanduser(home)
    if "${" in home or not os.path.isabs(home):
        return os.path.join(_known_folder("DOCUMENTS"), "PoliformaT")
    return home


_home = _data_home()
if not _home and not os.path.isdir(os.path.join(CODE_DIR, ".git")):
    _home = os.path.join(_known_folder("DOCUMENTS"), "PoliformaT")  # installed extension, no folder chosen
ROOT = os.path.abspath(_home or CODE_DIR)
os.makedirs(ROOT, exist_ok=True)


def is_git_repo():
    return os.path.isdir(os.path.join(ROOT, ".git"))

# Auto-download limits for new course files (anything else: fetch on demand).
AUTO_MAX_BYTES = 25 * 1024 * 1024
HARD_MAX_BYTES = 95 * 1024 * 1024  # GitHub rejects files over 100 MB


def path(*parts):
    return os.path.join(ROOT, *parts)


def now():
    return datetime.now(timezone.utc)


def from_epoch(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


def iso(dt):
    return dt.astimezone(TZ).isoformat(timespec="minutes") if dt else None


def local(dt):
    return dt.astimezone(TZ).strftime("%a %d %b %H:%M") if dt else "?"


def until(dt, ref=None):
    """'in 1d 12h' / '3h ago' style distance from now."""
    secs = (dt - (ref or now())).total_seconds()
    past, secs = secs < 0, abs(int(secs))
    d, h, m = secs // 86400, secs % 86400 // 3600, secs % 3600 // 60
    txt = f"{d}d {h}h" if d else (f"{h}h {m}m" if h else f"{m}m")
    return f"{txt} ago" if past else f"in {txt}"


def academic_year(dt=None):
    dt = (dt or now()).astimezone(TZ)
    return dt.year if dt.month >= 8 else dt.year - 1


def site_year(site_id):
    m = re.search(r"_(\d{4})$", site_id or "")
    return int(m.group(1)) if m else None


def year_label(year):
    return f"{year}-{str(year + 1)[-2:]}" if year else "other"


def html_text(html, limit=None):
    if not html:
        return ""
    text = BeautifulSoup(html, "html.parser").get_text("\n")
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r" *\n[ \n]*\n+", "\n\n", text).strip()
    if limit and len(text) > limit:
        text = text[:limit].rstrip() + " …"
    return text


def text_to_html(text):
    if re.search(r"<(p|br|div|ul|ol|strong|em)\b", text or "", re.I):
        return text
    paras = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    return "".join("<p>" + escape(p).replace("\n", "<br />") + "</p>" for p in paras)


def safe_name(name, maxlen=100):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "").strip(" .")
    return name[:maxlen].strip(" .") or "_"


def load(rel, default):
    try:
        with open(path(rel), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def dump(rel, obj):
    p = path(rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.write("\n")
