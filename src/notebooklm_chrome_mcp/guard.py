"""What this server refuses before anything reaches the network or the disk."""
import os
import re
from pathlib import Path

ROOTS_ENV = "NOTEBOOKLM_MCP_ALLOWED_ROOTS"
# Widening or removing other people's access to a notebook is a step for a human, in the NotebookLM interface.
HIDDEN = {"share_set_access", "share_set_user", "share_remove_user"}
# Files people and programs write by hand, where a password or a token ends up; a book or a recording is not one.
NOTES = {".txt", ".md", ".markdown", ".csv", ".html", ".htm", ".docx", ".xlsx", ".pptx"}
UPLOADS = NOTES | {
    ".pdf", ".epub",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".avif",
    ".mp3", ".m4a", ".wav", ".aac", ".ogg", ".opus", ".aiff", ".wma", ".mp4", ".mpeg", ".avi", ".3gp",
}
DOWNLOADS = {".m4a", ".mp4", ".pdf", ".pptx", ".png", ".md", ".json", ".csv", ".html"}
SECRET_FOLDERS = {"secrets", "credentials"}
SECRET_NAME = re.compile(
    r"(?:secrets?|credentials?|passwords?|passwd|passphrases?|tokens?|cookies?|id_(?:rsa|dsa|ecdsa|ed25519)"
    r"|(?:api|private|ssh|gpg|pgp)[-_ .]?keys?|^keys?(?=\.)|(?:backup|recovery)[-_ ]?codes?|seed[-_ ]?phrases?)(?![a-z])", re.I)
# Files a coding agent obeys: a generated report saved under such a name would become instructions.
INSTRUCTIONS = {"claude.md", "claude.local.md", "agent.md", "agents.md", "agents.override.md", "gemini.md", "qwen.md",
                "warp.md", "skill.md", "memory.md"}


class Refused(Exception):
    """The call is not made; the text says why."""


def broad(folder):
    """The home folder, or one above it: too much to open to a model."""
    home = Path.home().resolve()
    return folder == home or folder in home.parents or folder.parent == folder


def default_root(fallback):
    """The folder the client was started in; `fallback` when that one is too broad, hidden or kept for secrets."""
    cwd = Path.cwd().resolve()
    if not broad(cwd) and not any(p.startswith(".") or p.lower() in SECRET_FOLDERS for p in cwd.parts):
        return cwd
    fallback.mkdir(parents=True, exist_ok=True, mode=0o700)
    return fallback


def allowed(path):
    """The real path behind `path`, symlinks and «..» resolved, and its part below the allowed folder."""
    roots = os.environ.get(ROOTS_ENV, "")
    try:
        real = Path(path).expanduser().resolve()
        bases = [Path(r.strip()).expanduser().resolve() for r in roots.split(os.pathsep) if r.strip()]
    except (OSError, RuntimeError, TypeError, ValueError) as e:
        raise Refused(f"{path!r} is not a usable path: {e}") from None
    for base in bases:
        if not broad(base) and real != base and real.is_relative_to(base):
            return real, real.relative_to(base)
    raise Refused(f"{path} is outside {ROOTS_ENV} ({roots or 'not set'}; the home folder itself does not count)")


def checked_file(path, kinds):
    real, below = allowed(path)
    if any(p.startswith(".") for p in below.parts):
        raise Refused(f"{path}: hidden files and folders are off limits")
    if real.suffix.lower() not in kinds:
        raise Refused(f"{path}: only these types are allowed: {' '.join(sorted(kinds))}")
    return real, below


def upload(path):
    """The file to send. A source goes to Google whole, so anything that looks like a key or a login stays here."""
    real, below = checked_file(path, UPLOADS)
    named = real.suffix.lower() in NOTES and SECRET_NAME.search(real.name)
    if named or any(p.lower() in SECRET_FOLDERS for p in below.parts[:-1]):
        raise Refused(f"{path} looks like a key or a login. If it is safe, the user can add it in the NotebookLM interface")
    return real


def download(path):
    """The new file to write."""
    real, _ = checked_file(path, DOWNLOADS)
    if real.name.lower() in INSTRUCTIONS:
        raise Refused(f"{path}: coding agents read this file as instructions; choose another name")
    if real.exists():
        raise Refused(f"{path} already exists; choose a new name")
    return real


def checked(tool, arguments):
    """The arguments to call the tool with, or Refused. A path is replaced by the real one that was checked, so the
    library cannot read `~` or a symlink its own way."""
    if tool in HIDDEN:
        raise Refused(f"{tool} is not available here: share a notebook in the NotebookLM interface")
    if tool == "source_add" and arguments.get("fallback_fetch"):
        raise Refused("fallback_fetch is off in this server. If Google could not fetch the page, use another address of "
                      "the same text, or save it to a file and add the file")
    if tool == "source_add" and arguments.get("bytes_base64") is not None:
        raise Refused("bytes_base64 is off in this server, its content cannot be checked: save the file and give its path")
    check = {"source_add": upload, "studio_download": download}.get(tool)
    if check and arguments.get("path") is not None:
        return {**arguments, "path": str(check(arguments["path"]))}
    return arguments
