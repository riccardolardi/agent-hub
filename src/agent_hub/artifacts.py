"""Files workers make for the user to look at (mockups, screenshots, reports), delivered through Telegram.

Each worker gets ARTIFACTS/<name>/. Files that appear or change there during a turn go out with its "finished"
message as attachments, each with a tailnet link served by the dashboard (/artifacts/<name>/<file>).
"""

import re
import shutil
from pathlib import Path
from urllib.parse import quote

from .config import ARTIFACTS, DASHBOARD_URL, PROJECTS_DIR

MAX_FILES = 10                  # per turn; the rest are only listed as links
MAX_SEND = 45 * 1024 * 1024     # Telegram bots can upload up to 50 MB
MAX_PHOTO = 10 * 1024 * 1024    # larger images go as documents
IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
VIEWABLE = IMAGES | {".html", ".htm", ".svg", ".pdf"}  # the only kinds attached because a reply names them
MENTION_ROOTS = (Path("/tmp"), PROJECTS_DIR)       # where a named file may live; never home or config dirs
PATH_RE = re.compile(r"/[^\s`'\"()<>\[\]]+")


def folder(name: str) -> Path:
    d = ARTIFACTS / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def instructions(name: str) -> str:
    return (
        f"Files for the user to look at (HTML mockups, design options, screenshots, diagrams, PDFs, reports) go in "
        f"{folder(name)}, never /tmp or the repo. The user follows you on Telegram, usually on a phone, and cannot "
        f"open paths on this machine: every file you write or change there during this turn is sent to them "
        f"automatically with your final message, with a browser link. Make HTML files self-contained (inline CSS, JS "
        f"and images, no references to local files). Name the files in your final message. Never put secrets, tokens "
        f"or .env values in them. Never paste a file's contents (HTML, SVG) into your message: the user can't view "
        f"it there. To show a file again, or one that lives elsewhere, write its full path in your final message; "
        f"the hub attaches every HTML, image, SVG or PDF file whose full path you mention."
    )


def new_since(name: str, since: float) -> list[Path]:
    """Files in the worker's folder written or changed at or after `since`, oldest first."""
    d = ARTIFACTS / name
    if not d.is_dir():
        return []
    files = [p for p in d.rglob("*") if p.is_file() and not p.name.startswith(".") and p.stat().st_mtime >= since]
    return sorted(files, key=lambda p: p.stat().st_mtime)


def mentioned(name: str, text: str) -> list[Path]:
    """Viewable files a reply names by full path. Ones outside the artifacts folder are copied into the worker's
    folder first, so the dashboard can serve them."""
    roots = [ARTIFACTS.resolve(), *(r.resolve() for r in MENTION_ROOTS)]
    found: list[Path] = []
    for raw in PATH_RE.findall(text):
        p = Path("/" + raw.lstrip("/").rstrip(".,:;!?*")).resolve()  # file:///x -> /x
        if p.suffix.lower() not in VIEWABLE or not p.is_file() or not any(p.is_relative_to(r) for r in roots):
            continue
        if not p.is_relative_to(roots[0]):
            dest = folder(name) / p.name
            shutil.copyfile(p, dest)
            p = dest
        if p not in found:
            found.append(p)
    return found


def url(path: Path) -> str:
    if not DASHBOARD_URL:
        return ""
    return f"{DASHBOARD_URL}/artifacts/{quote(str(path.relative_to(ARTIFACTS)))}"


def resolve(rel: str) -> Path | None:
    """The file a dashboard URL points at, or None if it is missing or outside the artifacts folder."""
    root = ARTIFACTS.resolve()
    p = (root / rel).resolve()
    return p if p.is_relative_to(root) and p.is_file() else None


def is_photo(path: Path) -> bool:
    return path.suffix.lower() in IMAGES and path.stat().st_size <= MAX_PHOTO
