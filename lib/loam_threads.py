"""Read and write Markdown thread records. Opening a thread reads its
record. The member's provider session supplies a turn and can be resumed or replaced.

A thread's frontmatter identifies its default, members and engines::

    default: agent-a
    members: [agent-a, agent-b]
    engines: {agent-a: claude-code, agent-b: codex}

Each message starts with a heading and a metadata comment on the next line::

    ### Agent A · 2030-01-09 17:40
    <!-- loam {"id":"m1","author":"agent-a","at":"2030-01-09T17:40:00Z","kind":"message"} -->

    The message text.

Its text runs to the next heading and metadata pair. Runtime state holds file locations, member
sessions and read positions. Rebuild the index from the records. Keep this
module usable by bin/thread without the broker's environment.
"""

from __future__ import annotations

import errno
import fcntl
import itertools
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import loam_config as lc

import loam_clock
import loam_thread_files as thread_files

VAULT = Path(os.environ.get("LOAM_VAULT") or lc.VAULT)
AI_LABS = Path(os.environ.get("LOAM_AI_LABS") or lc.WORKSPACES)
STATE = Path(os.environ.get("LOAM_THREADS_STATE") or lc.STATE / "threads")
BROWSER_OUTPUT = Path(os.environ.get("LOAM_BROWSER_OUTPUT") or lc.BROWSER_OUTPUT)

CONVERSATIONS = lc.vault_folder("conversations")
STANDING_REGISTRY = "standing-threads.json"

# Limit chains of agent mentions between owner messages. Report the limit in the
# thread.
AGENT_CHAIN_CAP = 3

# The page size of GET /v1/threads/<id>, newest first.
PAGE = 50

# Use is_owner() when comparing authors so older records with legacy owner IDs still
# match.
OWNER = lc.OWNER_ID
is_owner = lc.is_owner
KINDS = ("message", "system", "bulletin")

META_RE = re.compile(r"^<!-- loam (\{.*\}) -->\s*$")
MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z][\w-]*)")
UNSAFE_TITLE = re.compile(r'[\\/:*?"<>|#^\[\]\n\r\t]')


class ThreadError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def roster() -> list[str]:
    """The agents awake: an archived one (lib/loam_agents.py) is no member
    to bring in, no @ to match and no default to give a thread."""
    import loam_agents  # noqa: PLC0415
    try:
        names = sorted(d.name for d in AI_LABS.iterdir()
                       if d.is_dir() and (d / "agent.json").is_file())
    except OSError:
        return []
    return loam_agents.live(names, AI_LABS)


def display(persona: str) -> str:
    if lc.is_owner(persona):
        return lc.OWNER_NAME
    from loam_agents import card, resolve_id
    from loam_profile import display_name
    canonical = resolve_id(persona, AI_LABS)
    return display_name(canonical, card(canonical, AI_LABS))


def mentions(text: str, people: list[str] | None = None) -> list[str]:
    """The personas an ``@Name`` names, in order, each once. A name is
    matched to a persona's id, display name or former id, case-insensitively;
    an ``@`` that names nobody is ordinary text."""
    import loam_agents  # noqa: PLC0415
    people = roster() if people is None else people
    names = {}
    for p in people:
        names[p.lower()] = p
        names[display(p).lower()] = p
        for old in loam_agents.former_ids_of(loam_agents.card(p, AI_LABS)):
            names.setdefault(old, p)
    out: list[str] = []
    for match in MENTION_RE.finditer(text or ""):
        who = names.get(match.group(1).lower())
        if who and who not in out:
            out.append(who)
    return out


# The owner can address every member with @all or @everyone. A persona's mention of
# either is ordinary text.
ALL_WORDS = ("all", "everyone")


def mentions_all(text: str) -> bool:
    """Whether the text says ``@all`` or ``@everyone``, case-insensitively."""
    return any(m.group(1).lower() in ALL_WORDS
               for m in MENTION_RE.finditer(text or ""))


def clean_title(title: str) -> str:
    return " ".join((title or "").split())[:120] or "Untitled thread"


def safe_title(title: str) -> str:
    """The title as a file name: what Obsidian and the filesystem refuse
    taken out."""
    line = " ".join(UNSAFE_TITLE.sub(" ", title or "").split()).strip(" .")
    return line[:80].rstrip() or "Untitled thread"


# -- the record ---------------------------------------------------------------

def _yaml_list(items: list[str]) -> str:
    return "[" + ", ".join(items) + "]"


def _yaml_map(items: dict[str, str]) -> str:
    return "{" + ", ".join(f"{k}: {v}" for k, v in items.items()) + "}"


def _parse_flow(value: str):
    value = value.strip()
    if value.startswith('"'):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value.strip('"')
    if value.startswith("[") and value.endswith("]"):
        return [v.strip() for v in value[1:-1].split(",") if v.strip()]
    if value.startswith("{") and value.endswith("}"):
        out = {}
        for pair in value[1:-1].split(","):
            k, _, v = pair.partition(":")
            if k.strip():
                out[k.strip()] = v.strip()
        return out
    if value in ("true", "false"):
        return value == "true"
    return value


def render_front(meta: dict) -> str:
    """Write an empty default when untagged messages should receive no answer. Emit the
    icon, archive flag and model overrides only when set.
    """
    lines = ["---", "kind: thread", f"id: {meta['id']}",
             f"title: {json.dumps(meta['title'], ensure_ascii=False)}",
             f"default: {meta.get('default') or ''}".rstrip()]
    if meta.get("icon"):
        lines.append(f"icon: {json.dumps(meta['icon'], ensure_ascii=False)}")
    lines.append(f"members: {_yaml_list(meta['members'])}")
    lines.append(f"engines: {_yaml_map(meta['engines'])}")
    models = {p: m for p, m in (meta.get("models") or {}).items()
              if m and p in meta["members"]}
    if models:
        lines.append(f"models: {_yaml_map(models)}")
    efforts = {p: e for p, e in (meta.get("efforts") or {}).items()
               if e and p in meta["members"]}
    if efforts:
        lines.append(f"efforts: {_yaml_map(efforts)}")
    if meta.get("pinned"):
        lines.append("pinned: true")
    if meta.get("archived"):
        lines.append("archived: true")
    # Preserve the imported session ID and original transcript location on imported
    # threads.
    if meta.get("imported_from"):
        lines.append(f"imported_from: {meta['imported_from']}")
    if meta.get("source"):
        lines.append(f"source: {json.dumps(meta['source'], ensure_ascii=False)}")
    # Preserve the source thread, message and starting window on a branch.
    if meta.get("branched_from"):
        lines.append(f"branched_from: {meta['branched_from']}")
        lines.append(f"branched_message: {meta.get('branched_message') or ''}".rstrip())
        lines.append(f"branched_window: {_yaml_list(meta.get('branched_window') or [])}")
    # Mark the starter thread used for the first visit to a blank install.
    if meta.get("hello"):
        lines.append("hello: true")
    lines.append(f"created: {meta['created']}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def split_front(text: str) -> tuple[dict, str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    meta = {}
    for line in text[4:end].splitlines():
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip()] = _parse_flow(value)
    return meta, text[end + 5:]


def parse_messages(body: str) -> list[dict]:
    lines = body.split("\n")
    out: list[dict] = []
    current: dict | None = None
    text: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if (line.startswith("### ") and i + 1 < len(lines)
                and META_RE.match(lines[i + 1])):
            if current is not None:
                current["text"] = "\n".join(text).strip()
                out.append(current)
            try:
                current = json.loads(META_RE.match(lines[i + 1]).group(1))
            except json.JSONDecodeError:
                current = {}
            current.setdefault("kind", "message")
            current.setdefault("did", [])
            text = []
            i += 2
            continue
        if current is not None:
            text.append(line)
        i += 1
    if current is not None:
        current["text"] = "\n".join(text).strip()
        out.append(current)
    return out


# Store reply_to in metadata and a readable quote in the Markdown message.
QUOTE_CHARS = 80
QUOTE_PREFIX = "> ↩ "
# How a persona replies from a turn: its reply opens with `↩ m12` (an ASCII
# `<- m12` too, for an engine that will not write the arrow). The writer
# strips the marker and records `reply_to`.
REPLY_MARK_RE = re.compile(r"^\s*(?:↩|<-)\s*(m\d+)\b[ \t]*[:.,—-]?[ \t]*\n?")
# How much of the referenced message a persona's prompt quotes in full.
PROMPT_QUOTE_CHARS = 4000


def heading_at(at: str) -> str:
    """A message's time as its ``###`` heading writes it."""
    return (at or "").replace("T", " ")[:16]


def quote_line(target: dict) -> str:
    who = display(target["author"]) if target.get("author") != "system" else "Loam"
    said = " ".join((target.get("text") or "").split())
    if len(said) > QUOTE_CHARS:
        said = said[:QUOTE_CHARS].rstrip() + "…"
    return (f"{QUOTE_PREFIX}{who}, {heading_at(target.get('at', ''))} "
            f"({target.get('id')}): {json.dumps(said, ensure_ascii=False)}")


def take_reply_mark(text: str) -> tuple[str, str | None]:
    """A persona's leading ``↩ m12`` marker: the text without it and the id,
    or the text as it came and None."""
    match = REPLY_MARK_RE.match(text or "")
    if not match:
        return text, None
    return text[match.end():].lstrip(), match.group(1)


# Hold a partial reply marker until the stream distinguishes it from ordinary text.
PARTIAL_MARK_RE = re.compile(r"^\s*(?:(?:↩|<-?)\s*(?:m\d*)?[ \t]*[:.,—-]?[ \t]*)?$")


def streamed_opening(draft: str) -> tuple[str | None, str | None]:
    """A reply's opening words as they stream: ``(None, None)`` while they
    may still be a ``↩ m12`` marker, ``(rest, id)`` once a whole marker has
    words after it, else ``(draft, None)``."""
    if PARTIAL_MARK_RE.match(draft or ""):
        return None, None
    rest, target = take_reply_mark(draft)
    return (rest, target) if target else (draft, None)


# Auto-naming (2026-11-27): on the owner's second message, when the thread still
# wears its automatic title, one replying agent is asked to start its reply with
# `<thread-title>3-5 word title</thread-title>`. The runtime strips the tag from
# streaming deltas, the stored reply, and displayed steps, and renames the thread
# once (never overwriting a manual title).
AUTO_TITLE_SOURCES = ("placeholder", "first_message")
AUTO_TITLE_MAX_CHARS = 80
TITLE_TAG_OPEN = "<thread-title>"
TITLE_TAG_CLOSE = "</thread-title>"
TITLE_TAG_RE = re.compile(
    r"<thread-title>\s*([^<]{0,160}?)\s*</thread-title>",
    re.IGNORECASE,
)
AUTO_TITLE_INSTRUCTION = (
    "[Loam: this thread still has its automatic title. Start your reply with "
    "<thread-title>3-5 word title</thread-title> on its own first line "
    "(plain words, no quotes or trailing period), then a blank line, then "
    "your reply. Loam will rename the thread and hide that line from your reply.]"
)


def clean_auto_title(raw: str) -> str | None:
    """Normalize an agent-supplied thread title into plain words, or None if unusable."""
    text = " ".join((raw or "").split()).strip()
    if not text:
        return None
    for left, right in (("**", "**"), ("__", "__"), ("`", "`"),
                        ('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’")):
        if (len(text) > len(left) + len(right)
                and text.startswith(left) and text.endswith(right)):
            text = text[len(left):-len(right)].strip()
    text = text.rstrip(".,;:").strip()
    if not text or len(text) > 100:
        return None
    if len(text) > AUTO_TITLE_MAX_CHARS:
        text = (text[:AUTO_TITLE_MAX_CHARS].rsplit(" ", 1)[0]
                or text[:AUTO_TITLE_MAX_CHARS]).rstrip()
    return clean_title(text)


def take_thread_title(text: str) -> tuple[str, str | None]:
    """Extract and strip a ``<thread-title>...</thread-title>`` tag outside code
    blocks and inline code spans. Returns ``(cleaned_text, raw_title_or_None)``."""
    if not text or "<" not in text:
        return text, None
    masked = _strip_markdown_code(text)
    match = TITLE_TAG_RE.search(masked)
    if not match:
        return text, None
    start, end = match.span()
    raw = text[match.start(1):match.end(1)]
    before = text[:start]
    after = text[end:]
    if not before.strip():
        cleaned = after.lstrip(" \t\r\n")
    elif not after.strip():
        cleaned = before.rstrip(" \t\r\n")
    else:
        left = before.rstrip(" \t")
        right = after.lstrip(" \t")
        if left.endswith("\n") and right.startswith("\n"):
            cleaned = left.rstrip("\n") + "\n\n" + right.lstrip("\n")
        elif left.endswith("\n") or right.startswith("\n"):
            cleaned = left + right
        else:
            cleaned = left + " " + right
    return cleaned, raw


def _trailing_title_hold(text: str) -> int:
    """Index where a trailing partial ``<thread-title>`` opening or unclosed
    ``<thread-title>...`` tag (bounded to 180 chars) begins, else ``len(text)``."""
    if not text or "<" not in text:
        return len(text)
    masked = _strip_markdown_code(text)
    open_at = masked.lower().rfind(TITLE_TAG_OPEN)
    if open_at >= 0:
        after = masked[open_at + len(TITLE_TAG_OPEN):]
        if TITLE_TAG_CLOSE not in after.lower() and len(after) <= 180:
            return open_at
    lt = masked.rfind("<")
    if lt >= 0:
        tail = masked[lt:].lower()
        if len(tail) < len(TITLE_TAG_OPEN) and TITLE_TAG_OPEN.startswith(tail):
            return lt
    return len(text)


def streamed_without_title(draft: str) -> tuple[str, bool]:
    """Strip a complete ``<thread-title>...</thread-title>`` and withhold any
    trailing partial or unclosed tag while streaming. Returns ``(visible, holding)``."""
    cleaned, _ = take_thread_title(draft or "")
    cut = _trailing_title_hold(cleaned)
    if cut < len(cleaned):
        visible = cleaned[:cut]
        if not visible.strip():
            return "", True
        return visible, True
    return cleaned, False


def unmark_steps(entry_steps: list, reply_to: str | None, *,
                 strip_title: bool = False) -> list:
    """Remove a leading reply marker such as ↩ m12 from the displayed steps only when
    reply_to names the same message, and strip a ``<thread-title>...</thread-title>``
    tag when ``strip_title`` is true. Keep the stored record intact.
    """
    if not isinstance(entry_steps, list) or (not reply_to and not strip_title):
        return entry_steps
    out = entry_steps
    if strip_title:
        stripped = []
        changed = False
        taken = False
        for step in out:
            if (not taken and isinstance(step, dict) and step.get("parent") is None
                    and step.get("type") == "text" and isinstance(step.get("text"), str)):
                cleaned, raw = take_thread_title(step["text"])
                if raw is not None:
                    taken = True
                    changed = True
                    if cleaned.strip():
                        stripped.append({**step, "text": cleaned})
                    continue
            stripped.append(step)
        if changed:
            out = stripped
    if not reply_to:
        return out
    for index, step in enumerate(out):
        if not isinstance(step, dict) or step.get("parent") is not None \
                or step.get("type") != "text" or not str(step.get("text") or "").strip():
            continue
        rest, target = take_reply_mark(step["text"])
        if target != reply_to:
            return out
        res = list(out)
        res[index] = {**step, "text": rest}
        return res
    return out


def find(msgs: list[dict], msg_id: str | None) -> dict | None:
    return next((m for m in msgs if msg_id and m.get("id") == msg_id), None)


def check_reply_to(msgs: list[dict], reply_to, thread_id: str) -> dict:
    """The message ``reply_to`` names in this thread, or a 400 / 404."""
    if not isinstance(reply_to, str) or not re.fullmatch(r"m\d+", reply_to):
        raise ThreadError(400, "`reply_to` is a message id like m12")
    target = find(msgs, reply_to)
    if target is None:
        raise ThreadError(404, f"no message {reply_to!r} in {thread_id}")
    return target


# Keep inline image references in the message. The record writer saves copies of
# matching files and keeps the original destinations for placement in the app.
REPLY_IMAGES_MAX = 3
REPLY_IMAGE_BYTES = 40 * 1024 * 1024
REPLY_ATTACHMENTS = Path(lc.vault_folder("attachments")) / "loam-ui"
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".webp": "image/webp", ".gif": "image/gif", ".avif": "image/avif"}
IMAGE_REF_RE = re.compile(r"!\[([^\]\n]{0,300})\]\(\s*(<[^>\n]+>|[^)\n]+?)\s*\)")


def image_size(path: Path) -> tuple[int, int] | None:
    """``(width, height)`` from a PNG, GIF, JPEG or WebP header; None when the
    file does not say (AVIF, a damaged file). Reads the header, never the
    picture: a JPEG is walked marker by marker with seeks."""
    import struct  # noqa: PLC0415
    try:
        with path.open("rb") as f:
            head = f.read(32)
            if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
                w, h = struct.unpack(">II", head[16:24])
            elif head[:6] in (b"GIF87a", b"GIF89a"):
                w, h = struct.unpack("<HH", head[6:10])
            elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                kind = head[12:16]
                if kind == b"VP8X":
                    w = 1 + int.from_bytes(head[24:27], "little")
                    h = 1 + int.from_bytes(head[27:30], "little")
                elif kind == b"VP8 ":
                    f.seek(26)
                    w, h = (v & 0x3FFF for v in struct.unpack("<HH", f.read(4)))
                elif kind == b"VP8L":
                    f.seek(21)
                    b = f.read(4)
                    w = 1 + (((b[1] & 0x3F) << 8) | b[0])
                    h = 1 + (((b[3] & 0xF) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
                else:
                    return None
            elif head[:2] == b"\xff\xd8":
                f.seek(2)
                for _ in range(10_000):
                    marker = f.read(2)
                    while len(marker) == 2 and marker[0] == 0xFF and marker[1] == 0xFF:
                        marker = marker[1:] + f.read(1)       # fill bytes
                    if len(marker) < 2 or marker[0] != 0xFF:
                        return None
                    if marker[1] in (0xD8, 0x01) or 0xD0 <= marker[1] <= 0xD7:
                        continue                                # no length
                    size = f.read(2)
                    if len(size) < 2:
                        return None
                    length = struct.unpack(">H", size)[0]
                    if marker[1] in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                                     0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        sof = f.read(5)
                        h, w = struct.unpack(">HH", sof[1:5])
                        break
                    f.seek(length - 2, 1)
                else:
                    return None
            else:
                return None
    except (OSError, struct.error, ValueError):
        return None
    return (w, h) if 0 < w <= 100_000 and 0 < h <= 100_000 else None


def _image_reference(raw: str) -> Path | None:
    from urllib.parse import unquote  # noqa: PLC0415
    raw = raw.strip()
    if raw.startswith("<") and raw.endswith(">"):
        raw = raw[1:-1].strip()
    elif re.search(r'\s+"[^"]*"$', raw):          # a Markdown title: ![a](p "t")
        raw = re.sub(r'\s+"[^"]*"$', "", raw)
    if re.match(r"^[a-z][a-z0-9+.-]*:", raw, re.I) and not raw.lower().startswith("file:"):
        return None                                 # a web address: not a file here
    raw = unquote(raw[7:] if raw.lower().startswith("file://") else raw)
    return VAULT / raw


def _strip_markdown_code(text: str) -> str:
    """Replace fenced code blocks and inline backtick code spans with spaces so
    examples like `` `![caption](path.png)` `` are not treated as image refs."""
    if "`" not in text and "~" not in text:
        return text
    lines = text.split("\n")
    out_lines: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in lines:
        if fence_char:
            stripped = line.lstrip(" ")
            indent = len(line) - len(stripped)
            if (indent <= 3 and stripped.startswith(fence_char * fence_len)
                    and stripped.rstrip(" \t").strip(fence_char) == ""):
                fence_char = ""
                fence_len = 0
            out_lines.append("")
            continue
        m = re.match(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$", line)
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence_char = m.group(1)[0]
            fence_len = len(m.group(1))
            out_lines.append("")
            continue
        out_lines.append(line)
    masked = "\n".join(out_lines)
    if "`" not in masked:
        return masked
    buf: list[str] = []
    i = 0
    n = len(masked)
    while i < n:
        if masked[i] != "`":
            buf.append(masked[i])
            i += 1
            continue
        j = i
        while j < n and masked[j] == "`":
            j += 1
        ticks = masked[i:j]
        end = masked.find(ticks, j)
        while end != -1 and ((end > 0 and masked[end - 1] == "`")
                             or (end + len(ticks) < n and masked[end + len(ticks)] == "`")):
            end = masked.find(ticks, end + 1)
        if end != -1 and "\n\n" not in masked[j:end]:
            buf.append(" " * (end + len(ticks) - i))
            i = end + len(ticks)
        else:
            buf.append(ticks)
            i = j
    return "".join(buf)


def _image_location_checked(path: Path) -> tuple[tuple[str, Path, list[str]] | None, str | None]:
    """The allowed source for an explicitly posted image, or why it was refused."""
    import loam_files as files  # noqa: PLC0415
    if path.suffix.lower() not in IMAGE_TYPES:
        return None, None
    if path.is_relative_to(VAULT / CONVERSATIONS):
        return None, "inside the conversations folder"
    if path.is_relative_to(VAULT):
        root, base = "vault", VAULT
    elif path.is_relative_to(AI_LABS):
        root, base = "spaces", AI_LABS
    elif path.is_relative_to(BROWSER_OUTPUT):
        root, base = "local", BROWSER_OUTPUT
    elif path.is_relative_to(lc.JOBS):
        job = path.relative_to(lc.JOBS).parts
        if len(job) < 3 or job[1] != "captures":
            return None, "outside the allowed image folders"
        root, base = "local", lc.JOBS
    elif path.is_relative_to("/tmp"):
        root, base = "local", Path("/tmp")
    else:
        return None, "outside the allowed image folders"
    try:
        parts = files.parse_path(str(path.relative_to(base)))
    except files.FilesError:
        return None, "invalid image path"
    if not parts:
        return None, "invalid image path"
    agents = None
    if root == "spaces":
        import loam_agents  # noqa: PLC0415
        agents = set(loam_agents.every(AI_LABS))
    for i, part in enumerate(parts):
        if root == "spaces" and i > 0 and part == "scratch":
            continue
        if base == Path("/tmp"):
            if files.SECRET_NAME.search(part):
                return None, "in a hidden or private path"
            continue
        if not files.visible(root, parts[:i], part, agents):
            return None, "in a hidden or private path"
    return (root, base, parts), None


def _image_location(path: Path) -> tuple[str, Path, list[str]] | None:
    """The allowed sources for an explicitly posted image."""
    return _image_location_checked(path)[0]


def _open_image(path: Path) -> tuple[int, os.stat_result, str, str]:
    import loam_files as files  # noqa: PLC0415
    location, reason = _image_location_checked(path)
    if location is None:
        raise OSError(reason or "image outside the allowed sources")
    root, base, parts = location
    fd, info = files.open_regular_at(base, parts)
    allowed_uids = {os.getuid()}
    if base == BROWSER_OUTPUT:
        try:
            allowed_uids.add(os.stat(base, follow_symlinks=False).st_uid)
        except OSError:
            pass
    if info.st_size > REPLY_IMAGE_BYTES:
        os.close(fd)
        raise OSError("larger than the 40 MB image limit")
    if root == "local" and info.st_uid not in allowed_uids:
        os.close(fd)
        raise OSError("owned by another user")
    return fd, info, root, str(path if root == "local" else path.relative_to(base))


def _describe_image_error(exc: OSError) -> str:
    if isinstance(exc, FileNotFoundError):
        return "file not found"
    if isinstance(exc, (IsADirectoryError, NotADirectoryError)):
        return "not a regular file"
    if isinstance(exc, PermissionError):
        return "permission denied"
    if exc.errno == errno.ELOOP:
        return "symbolic links are not allowed"
    return str(exc) or "could not be read"


def _image_file_checked(raw: str) -> tuple[dict | None, str | None]:
    path = _image_reference(raw)
    if path is None or path.suffix.lower() not in IMAGE_TYPES:
        return None, None
    try:
        fd, info, root, rel = _open_image(path)
    except OSError as exc:
        return None, _describe_image_error(exc)
    os.close(fd)
    out = {"path": rel, "root": root, "name": path.name,
           "type": IMAGE_TYPES[path.suffix.lower()], "size": info.st_size}
    dims = image_size(path)
    if dims:
        out["width"], out["height"] = dims
    return out, None


def _image_file(raw: str) -> dict | None:
    return _image_file_checked(raw)[0]


def reply_images_checked(text: str) -> tuple[str, list[dict], list[dict]]:
    """Like ``reply_images``, plus any local image references that could not be
    kept (within the ``REPLY_IMAGES_MAX`` budget), each with ``ref``, ``path``
    and ``reason``."""
    if not text or "![" not in text:
        return text, [], []
    found: list[dict] = []
    by_file: dict[tuple[str, str], dict] = {}
    unkept: list[dict] = []
    seen_unkept: set[str] = set()
    for m in IMAGE_REF_RE.finditer(_strip_markdown_code(text)):
        ref = m.group(2).strip()
        known = next((f for f in found if ref in f["refs"]), None)
        if known is not None:
            continue
        if len(found) >= REPLY_IMAGES_MAX:
            # A fourth file stays text; one more name for a file already
            # shown is still that file.
            f = _image_file(ref)
            if f is not None and (f["root"], f["path"]) in by_file:
                by_file[(f["root"], f["path"])]["refs"].append(ref)
            continue
        f, reason = _image_file_checked(ref)
        if f is None:
            if reason is not None and ref not in seen_unkept:
                seen_unkept.add(ref)
                resolved = _image_reference(ref)
                unkept.append({"ref": ref, "path": str(resolved) if resolved else ref,
                               "reason": reason})
            continue
        key = (f["root"], f["path"])
        if key in by_file:
            by_file[key]["refs"].append(ref)
            continue
        alt = m.group(1).strip()
        if alt:
            f["alt"] = alt[:200]
        f["refs"] = [ref]
        by_file[key] = f
        found.append(f)
    return text, found, unkept


def reply_images(text: str) -> tuple[str, list[dict]]:
    """The images a reply shows: ``(text, attachments)``. At most
    REPLY_IMAGES_MAX files, each once, every destination that named it in
    its ``refs``. The text comes back as it was: each reference is where
    its image is drawn."""
    text, found, _ = reply_images_checked(text)
    return text, found


def unkept_image_note(msg_id: str, unkept: list[dict]) -> str:
    """Internal note to a persona when one or more images in its reply could not
    be copied into the thread's attachment store."""
    items = "\n".join(f"- {u['ref']} ({u['reason']})" for u in unkept)
    word = "an image" if len(unkept) == 1 else f"{len(unkept)} images"
    return (
        f"[Loam: {word} in your message ({msg_id}) could not be kept and will "
        f"not show for {lc.OWNER_NAME}:\n{items}\n"
        f"Put the image in the vault, your workspace, /tmp, or take a fresh "
        f"browser screenshot (which saves to {BROWSER_OUTPUT}), then share it again.]"
    )


def attachment_path(a: dict) -> str:
    """Where an attachment is on disk, for an agent reading the thread."""
    path = a.get("path") or ""
    if path.startswith("/"):
        return path
    root = a.get("root")
    if root == "spaces":
        base = AI_LABS
    elif root == "large":
        base = lc.LARGE_FILES
    else:
        base = VAULT
    return str(base / path)


def _save_reply_image(attachment: dict, day: str, *, created: list[Path] | None = None) -> dict:
    """Publish a complete, uniquely named copy before the record refers to it."""
    import loam_broker as cfg  # noqa: PLC0415
    source = Path(attachment_path(attachment))
    fd, _, root, rel = _open_image(source)
    if root == "vault" and Path(rel).is_relative_to(REPLY_ATTACHMENTS):
        os.close(fd)
        return {**attachment, "root": root, "path": rel}
    with os.fdopen(fd, "rb") as image:
        data = image.read(REPLY_IMAGE_BYTES + 1)
    if len(data) > REPLY_IMAGE_BYTES:
        raise OSError("image grew past the attachment limit")
    directory = cfg.attachment_dir("loam-ui", day, root=VAULT / REPLY_ATTACHMENTS.parent)
    if directory.resolve() != VAULT.resolve() / directory.relative_to(VAULT):
        raise OSError("the attachment directory contains a link")
    directory.mkdir(parents=True, exist_ok=True)
    name = Path(cfg.sanitise_name(source.name))
    target = directory / f"{name.stem}-{secrets.token_hex(8)}{source.suffix.lower()}"
    with tempfile.NamedTemporaryFile(dir=directory) as tmp:
        tmp.write(data)
        tmp.flush()
        os.link(tmp.name, target)
    if created is not None:
        created.append(target)
    saved = {**attachment, "root": "vault", "path": str(target.relative_to(VAULT)),
             "size": len(data)}
    saved.pop("width", None)
    saved.pop("height", None)
    if dims := image_size(target):
        saved["width"], saved["height"] = dims
    return saved


def render_message(msg: dict, quoted: dict | None = None) -> str:
    at = heading_at(msg["at"])
    who = display(msg["author"]) if msg["author"] != "system" else "Loam"
    head = f"### {who} · {at}"
    if msg.get("kind") == "bulletin":
        head += " · woke"
    meta = {k: msg[k] for k in ("id", "author", "at", "kind") if k in msg}
    if msg.get("reply_to"):
        meta["reply_to"] = msg["reply_to"]
    source = msg.get("reply_source")
    if source:
        meta["reply_source"] = source
        quoted = source
    if msg.get("did"):
        meta["did"] = msg["did"]
    # Preserve ordered text and tool steps in segments. Carry attachments and chosen
    # models, recovered late replies, branch links, insertion anchors, steered message IDs
    # and runtime-authored presets through serialization.
    for key in ("persona", "engine", "model", "effort", "segments", "attachments", "late",
                "link", "after", "steered", "preset", "journal_reply", "submission_id", "submission_hash",
                "occasion", "first_tag", "unaddressed", "answer_for", "error_handoff", "card_receipt",
                "card_reply_to"):
        if msg.get(key):
            meta[key] = msg[key]
    text = (msg.get("text") or "").strip()
    if msg.get("kind") == "system":
        text = f"*{text}*"
    # `-->` inside a string would close the comment for a reader of the
    # markdown; as `--\u003e` it is the same JSON.
    comment = json.dumps(meta, ensure_ascii=False).replace("-->", "--\\u003e")
    if msg.get("reply_to") and quoted is not None:
        line = quote_line(quoted)
        if source:
            line += f" · in {json.dumps(source['title'], ensure_ascii=False)}"
        text = f"{line}\n\n{text}"
    return f"\n{head}\n<!-- loam {comment} -->\n\n{text}\n"


def _strip_system(msg: dict) -> dict:
    if msg.get("reply_to"):
        t = msg.get("text") or ""
        if t.startswith(QUOTE_PREFIX):
            msg["text"] = t.partition("\n")[2].strip()
    if msg.get("kind") == "system":
        t = msg.get("text") or ""
        if len(t) >= 2 and t.startswith("*") and t.endswith("*"):
            msg["text"] = t[1:-1]
    return msg


@contextmanager
def locked(path: Path):
    """One writer at a time per record: the broker and ``bin/thread`` are
    separate processes, and an append is read-modify-write of the counter."""
    STATE.mkdir(parents=True, exist_ok=True)
    lock = STATE / ".lock"
    with open(lock, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


_TMP_SEQ = itertools.count()


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique per write, not per process: the broker is one process with many
    # request threads, and two of them writing the same file under a shared
    # temp name had one's os.replace take the other's temp away (ENOENT).
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{next(_TMP_SEQ)}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


# -- the runtime's cache ------------------------------------------------------

def _state_path(name: str) -> Path:
    return STATE / name


def load_state(name: str) -> dict:
    try:
        return json.loads(_state_path(name).read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(name: str, data: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    _write_atomic(_state_path(name), json.dumps(data, indent=1, sort_keys=True))


def rebuild_index(*, save: bool = True) -> dict:
    """Every thread record in the vault, by id, read off its frontmatter."""
    index = {}
    for path in (VAULT / CONVERSATIONS).glob("*.md"):
        try:
            with open(path, encoding="utf-8") as fh:
                head = fh.read(2048)
        except OSError:
            continue
        if "kind: thread" not in head:
            continue
        meta, _ = split_front(head if "\n---\n" in head[4:] else head + "\n---\n")
        if meta.get("kind") == "thread" and meta.get("id"):
            index[meta["id"]] = path.name
    if save:
        save_state("index.json", index)
    return index


def index() -> dict:
    data = load_state("index.json")
    if not data:
        data = rebuild_index()
    return data


def record_path(thread_id: str, *, save_index: bool = True,
                _index: dict | None = None) -> Path:
    """Find the record. Read-only callers can leave index repair to the broker."""
    name = (_index if _index is not None else load_state("index.json")).get(thread_id)
    path = VAULT / CONVERSATIONS / name if name else None
    if path is None or not path.is_file():
        name = rebuild_index(save=save_index).get(thread_id)
        if not name:
            raise ThreadError(404, f"no thread {thread_id!r}")
        path = VAULT / CONVERSATIONS / name
    return path


# Parsed records, keyed by path and invalidated by (mtime, size): opening a
# thread is a stat and, when it changed, one read of one file.
_CACHE: dict[str, tuple[tuple[int, int, tuple], dict, list[dict]]] = {}


def clear_cache() -> None:
    """Drop cached thread reads (e.g. after renaming an agent)."""
    _CACHE.clear()


def _rekey_map(mapping: dict, aliases: dict[str, str]) -> dict:
    if not isinstance(mapping, dict) or not aliases:
        return mapping
    out: dict = {}
    # Write aliased entries first so any entry already under the canonical id wins.
    for k, v in mapping.items():
        if k in aliases:
            out[aliases[k]] = v
    for k, v in mapping.items():
        if k not in aliases:
            out[k] = v
    return out


def _resolve_record(meta: dict, msgs: list[dict], aliases: dict[str, str]) -> None:
    """Resolve former agent ids in a parsed thread record in memory without
    rewriting the historical vault file on disk."""
    if not aliases:
        return
    if isinstance(meta.get("default"), str) and meta["default"] in aliases:
        meta["default"] = aliases[meta["default"]]
    if isinstance(meta.get("members"), list):
        meta["members"] = list(dict.fromkeys(
            aliases.get(m, m) if isinstance(m, str) else m for m in meta["members"]))
    if isinstance(meta.get("engines"), dict):
        meta["engines"] = _rekey_map(meta["engines"], aliases)
    if isinstance(meta.get("models"), dict):
        meta["models"] = _rekey_map(meta["models"], aliases)
    if isinstance(meta.get("efforts"), dict):
        meta["efforts"] = _rekey_map(meta["efforts"], aliases)
    for m in msgs:
        author = m.get("author")
        if isinstance(author, str) and author != "system" and not lc.is_owner(author):
            if author in aliases:
                m["author"] = aliases[author]
        persona = m.get("persona")
        if isinstance(persona, str) and persona in aliases:
            m["persona"] = aliases[persona]
        rs = m.get("reply_source")
        if isinstance(rs, dict):
            ra = rs.get("author")
            if isinstance(ra, str) and ra != "system" and not lc.is_owner(ra) and ra in aliases:
                m["reply_source"] = {**rs, "author": aliases[ra]}


def read(thread_id: str, *, _index: dict | None = None,
         _aliases: dict[str, str] | None = None,
         _alias_key: tuple | None = None) -> tuple[dict, list[dict], Path]:
    path = record_path(thread_id, _index=_index)
    st = path.stat()
    if _aliases is None:
        import loam_agents  # noqa: PLC0415
        aliases = loam_agents.alias_map(AI_LABS)
    else:
        aliases = _aliases
    alias_key = _alias_key if _alias_key is not None else tuple(sorted(aliases.items()))
    key = (st.st_mtime_ns, st.st_size, alias_key)
    hit = _CACHE.get(str(path))
    if hit and hit[0] == key:
        return _copy_meta(hit[1]), hit[2], path
    meta, body = split_front(path.read_text("utf-8"))
    meta.setdefault("members", [])
    meta.setdefault("engines", {})
    meta["default"] = meta.get("default") or None
    meta["models"] = meta.get("models") if isinstance(meta.get("models"), dict) else {}
    meta["efforts"] = meta.get("efforts") if isinstance(meta.get("efforts"), dict) else {}
    meta["icon"] = meta.get("icon") or None
    meta["archived"] = meta.get("archived") is True
    meta["imported_from"] = meta.get("imported_from") or None
    meta["source"] = meta.get("source") or None
    meta["branched_from"] = meta.get("branched_from") or None
    meta["branched_message"] = meta.get("branched_message") or None
    meta["branched_window"] = (meta.get("branched_window")
                               if isinstance(meta.get("branched_window"), list) else [])
    msgs = [_strip_system(m) for m in parse_messages(body)]
    _resolve_record(meta, msgs, aliases)
    _CACHE[str(path)] = (key, meta, msgs)
    return _copy_meta(meta), msgs, path


def _copy_meta(meta: dict) -> dict:
    """Copy mutable member and engine fields as well as the outer mapping. A pending update
    must never mutate the cached record or the caller's before snapshot.
    """
    out = dict(meta)
    out["members"] = list(meta.get("members") or [])
    out["engines"] = dict(meta.get("engines") or {})
    out["models"] = dict(meta.get("models") or {})
    out["efforts"] = dict(meta.get("efforts") or {})
    out["branched_window"] = list(meta.get("branched_window") or [])
    return out


def _unique_path(title: str, own: Path | None = None) -> Path:
    """A free record name for ``title``; ``own`` (the record being renamed)
    counts as free, so a rename whose file name does not change keeps it."""
    base = safe_title(title)
    path = VAULT / CONVERSATIONS / f"{base}.md"
    n = 2
    while path.exists() and path != own:
        path = VAULT / CONVERSATIONS / f"{base} ({n}).md"
        n += 1
    return path


# Thread members use the broker's available provider engines.
ENGINES = ("claude-code", "codex", "antigravity", "opencode")


def provider_card(persona: str) -> dict:
    try:
        card = json.loads((AI_LABS / persona / "agent.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return card if isinstance(card, dict) else {}


def default_engine(persona: str) -> str | None:
    return persona_defaults(persona)["provider"]


def persona_defaults(persona: str, override: str | None = None) -> dict:
    import loam_provider_defaults as providers  # noqa: PLC0415
    card = provider_card(persona)
    engine = override or providers.configured(card) or providers.automatic()
    return providers.agent_choice(card, engine)


def member_engine(meta: dict, persona: str) -> str | None:
    return meta["engines"].get(persona) or default_engine(persona)


def create(persona: str | None = None, title: str | None = None, *,
           thread_id: str | None = None, members: list[str] | None = None,
           pinned: bool = False, extra: dict | None = None,
           draft: str | None = None,
           draft_reply: dict | None = None) -> dict:
    """Create a thread with optional extra frontmatter, including branch metadata. Without
    a persona it has no members or default. An untagged message is recorded without an
    answer.
    """
    if persona is not None and persona not in roster():
        raise ThreadError(404, f"no persona named {persona!r}")
    thread_id = thread_id or "t-" + secrets.token_hex(4)
    members = members or ([persona] if persona else [])
    placeholder = not title
    title = clean_title(title or (f"New thread with {display(persona)}"
                                  if persona else "New thread"))
    meta = {"id": thread_id, "title": title, "default": persona,
            "icon": None, "archived": False, "models": {}, "efforts": {},
            "members": members,
            "engines": {},
            "pinned": pinned,
            "created": now_iso(), **(extra or {})}
    with locked(VAULT):
        idx = index()
        if thread_id in idx:
            spec = standing_spec(thread_id)
            raise ThreadError(409, f"{spec['title']} exists" if spec else f"Thread {thread_id!r} exists")
        path = _unique_path(title)
        _write_atomic(path, render_front(meta))
        idx[thread_id] = path.name
        save_state("index.json", idx)
        threads_state = load_state("threads.json")
        row = threads_state.setdefault(thread_id, {})
        row["placeholder_title"] = placeholder
        row["title_source"] = "placeholder" if placeholder else "manual"
        if draft and draft.strip():
            row["draft"] = draft
        if draft_reply:
            row["draft_reply"] = draft_reply
        save_state("threads.json", threads_state)
    return meta


def write_imported(meta: dict, msgs: list[dict]) -> Path:
    """Write all messages with their supplied IDs and timestamps. Record the source and
    mark the last imported message as read.
    """
    with locked(VAULT):
        path = _unique_path(meta["title"])
        text = render_front(meta) + "".join(
            render_message(m, find(msgs, m.get("reply_to"))) for m in msgs)
        _write_atomic(path, text)
        idx = index()
        idx[meta["id"]] = path.name
        save_state("index.json", idx)
        data = load_state("threads.json")
        row = data.setdefault(meta["id"], {})
        row["placeholder_title"] = False
        row["title_source"] = "manual"
        row["imported"] = len(msgs)
        if msgs:
            row["seen"] = latest_id(msgs)
        save_state("threads.json", data)
        done = load_state("imported.json")
        done[meta["imported_from"]] = meta["id"]
        save_state("imported.json", done)
    return path


def append_imported(thread_id: str, msgs: list[dict]) -> list[dict] | None:
    """What a classic chat said after it was imported, added to its thread
    with the ids that follow and the times it was said -- only while the
    thread holds exactly what the import wrote: once anyone has written in
    it (the owner continuing it, a system line), it is a thread, and the chat
    it came from is no longer its record. None when it is not appended."""
    with locked(VAULT):
        meta, have, path = read(thread_id)
        row = load_state("threads.json").get(thread_id, {})
        if row.get("imported") != len(have) or not meta.get("archived"):
            return None
        last = max((_num(m.get("id")) for m in have), default=0)
        out = [{**m, "id": f"m{last + i}"} for i, m in enumerate(msgs, 1)]
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("".join(render_message(m, find(have + out, m.get("reply_to")))
                             for m in out))
        _CACHE.pop(str(path), None)
        data = load_state("threads.json")
        data.setdefault(thread_id, {})["imported"] = len(have) + len(out)
        if out and data[thread_id].get("seen") == (latest_id(have) if have else None):
            data[thread_id]["seen"] = latest_id(out)
        save_state("threads.json", data)
    return out


def imported() -> dict[str, str]:
    """Classic session id -> the thread imported from it: the records' own
    frontmatter, over ``state/threads/imported.json``, which the import
    writes too. Either alone would do; both, because a broker older than
    this code rewrites a record's frontmatter without ``imported_from``
    when the thread is changed, and the state file can be lost. A thread
    since deleted is in neither."""
    idx = index()
    out: dict[str, str] = {sid: tid for sid, tid in load_state("imported.json").items()
                           if tid in idx}
    for thread_id, name in idx.items():
        try:
            with open(VAULT / CONVERSATIONS / name, encoding="utf-8") as fh:
                head = fh.read(4096)
        except OSError:
            continue
        if "imported_from:" not in head:
            continue
        meta, _ = split_front(head if "\n---\n" in head[4:] else head + "\n---\n")
        if meta.get("imported_from"):
            out[meta["imported_from"]] = thread_id
    return out


def standing_specs() -> dict[str, dict]:
    """Standing thread declarations currently in force, keyed by thread id."""
    data = load_state(STANDING_REGISTRY)
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}


def standing_spec(thread_id: str) -> dict | None:
    return standing_specs().get(thread_id)


def standing_locks(thread_id: str) -> list[str]:
    """Actions locked on ``thread_id`` by an active standing-thread plugin."""
    spec = standing_spec(thread_id)
    if not spec:
        return []
    locks = [str(v) for v in (spec.get("locked") or []) if isinstance(v, str)]
    if spec.get("pinned") == "always" and "unpin" not in locks:
        locks.append("unpin")
    return locks


def notice_threads() -> list[str]:
    """Standing thread ids that opted in to receive broker system notices."""
    specs = [spec for spec in standing_specs().values() if spec.get("notices")]
    specs.sort(key=lambda s: (int(s.get("order", 0)), str(s.get("id", ""))))
    return [str(s["id"]) for s in specs if s.get("id")]


def configure_standing(plugins: list[dict] | None = None) -> dict[str, dict]:
    """Sync ``standing-threads.json`` from active plugins' ``thread.standing`` contributions."""
    import loam_contributions as contrib  # noqa: PLC0415
    specs = contrib.standing_threads(plugins)
    with locked(VAULT):
        if specs or _state_path(STANDING_REGISTRY).exists():
            save_state(STANDING_REGISTRY, specs)
    return specs


def ensure_standing() -> list[str]:
    """Create any missing standing threads and sync membership for ``all_agents`` specs.

    Returns the ids of threads created or updated. Does nothing when no plugin
    contributes a standing thread.
    """
    specs = sorted(standing_specs().values(),
                   key=lambda s: (int(s.get("order", 0)), str(s.get("id", ""))))
    if not specs:
        return []
    changed: list[str] = []
    for spec in specs:
        tid = spec.get("id")
        if not isinstance(tid, str) or not tid:
            continue
        try:
            record_path(tid)
            meta, _, _ = read(tid)
            if spec.get("all_agents"):
                missing = [p for p in roster() if p not in meta["members"]]
                if missing:
                    update(tid, add=missing)
                    changed.append(tid)
        except ThreadError:
            import loam_agents  # noqa: PLC0415
            people = roster()
            if not people:
                continue
            lead = loam_agents.resolve_id(lc.LEAD_AGENT, AI_LABS)
            default = lead if lead in people else people[0]
            members = people if spec.get("all_agents") else [default]
            pinned = spec.get("pinned") in ("always", "initial")
            create(default, spec.get("title") or tid, thread_id=tid,
                   members=members, pinned=pinned)
            changed.append(tid)
    return changed


def _rewrite(path: Path, meta: dict) -> None:
    _, body = split_front(path.read_text("utf-8"))
    _write_atomic(path, render_front(meta) + body)


def append(thread_id: str, author: str, text: str, kind: str = "message",
           did: list[dict] | None = None, **extra) -> dict:
    return append_once(thread_id, author, text, kind, did, **extra)[0]


def append_once(thread_id: str, author: str, text: str, kind: str = "message",
                did: list[dict] | None = None, *, strict_images: bool = False,
                **extra) -> tuple[dict, bool]:
    """Atomically find or file a keyed message under the thread's existing lock."""
    if kind not in KINDS:
        raise ThreadError(400, f"`kind` is one of {', '.join(KINDS)}")
    if not extra.get("reply_to"):
        extra.pop("reply_to", None)
    with locked(VAULT):
        meta, msgs, path = read(thread_id)
        if extra.get("occasion") and (meta.get("archived") or author not in meta["members"]):
            raise ThreadError(409, "This chat is closed to this occasion.")
        for field in ("journal_reply", "submission_id", "occasion"):
            if extra.get(field):
                existing = next((m for m in msgs if m["author"] == author
                                 and m.get(field) == extra[field]), None)
                if existing is not None:
                    return existing, False
        # Cross-thread quotes are resolved before journaling an opening. Local replies
        # still validate against this record under the append lock.
        if extra.get("reply_source"):
            if any(is_owner(m.get("author")) for m in msgs):
                raise ThreadError(409, "A branch quote belongs on the opening message.")
            quoted = None
        else:
            quoted = (check_reply_to(msgs, extra["reply_to"], thread_id)
                      if "reply_to" in extra else None)
        floor = _num(load_state("threads.json").get(thread_id, {}).get("last_id"))
        last = max([floor, *(int(m["id"][1:]) for m in msgs
                    if str(m.get("id", "")).startswith("m")
                    and m["id"][1:].isdigit())], default=0)
        msg = {"id": f"m{last + 1}", "author": author, "at": now_iso(),
               "kind": kind, "text": text.strip(), "did": did or [], **extra}
        if author != "system" and not is_owner(author) and msg.get("attachments"):
            saved = []
            created: list[Path] = []
            for attachment in msg["attachments"]:
                if not attachment.get("refs"):
                    saved.append(attachment)
                    continue
                try:
                    saved.append(_save_reply_image(attachment, msg["at"][:10], created=created))
                except OSError as exc:
                    if strict_images:
                        for target in created:
                            target.unlink(missing_ok=True)
                        ref = (attachment.get("refs") or [attachment.get("path") or ""])[0]
                        raise ThreadError(
                            400,
                            f"Could not keep image in this post: {ref} "
                            f"({_describe_image_error(exc)})",
                        ) from None
                    saved.append({**attachment, "missing": True})
            msg["attachments"] = saved
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(render_message(msg, quoted))
    if author != "system" and kind != "system" and not extra.get("preset"):
        _record_message_written()
    return msg, True


def _record_message_written() -> None:
    """Increment the numbers-only box usage message counter. Never passes
    message text, thread IDs or author names, and never fails a thread write."""
    try:
        import loam_usage_recorder as _ur  # noqa: PLC0415
        _ur.increment_message_counter()
    except Exception:  # noqa: BLE001
        pass


def replace_message(thread_id: str, msg_id: str, new: list[dict]) -> list[dict]:
    """Replace only the specified message's bytes. The first replacement keeps its ID and
    subsequent entries take free IDs in order. An empty replacement removes it.
    """
    with locked(VAULT):
        _, msgs, path = read(thread_id)
        if not any(m.get("id") == msg_id for m in msgs):
            raise ThreadError(404, f"no message {msg_id!r} in {thread_id}")
        floor = _num(load_state("threads.json").get(thread_id, {}).get("last_id"))
        last = max([floor, *(_num(m.get("id")) for m in msgs)], default=0)
        out = []
        for i, msg in enumerate(new):
            mid = msg_id if i == 0 else f"m{last + i}"
            out.append({"kind": "message", "did": [], **msg, "id": mid})
        raw = path.read_text("utf-8")
        lines = raw.split("\n")
        offsets, at = [], 0
        for line in lines:
            offsets.append(at)
            at += len(line) + 1
        heads = [i for i in range(len(lines) - 1) if lines[i].startswith("### ")
                 and META_RE.match(lines[i + 1])]
        mine = [i for i in heads if json.loads(
            META_RE.match(lines[i + 1]).group(1)).get("id") == msg_id]
        if len(mine) != 1:
            raise ThreadError(409, f"{msg_id} is in {thread_id} {len(mine)} times")
        later = [i for i in heads if i > mine[0]]
        # A block runs from the newline its render opens with to the one the
        # next block opens with (`render_message`).
        start = offsets[mine[0]] - 1
        end = offsets[later[0]] - 1 if later else len(raw)
        text = raw[:start] + "".join(render_message(m, find(msgs, m.get("reply_to")))
                                     for m in out) + raw[end:]
        _write_atomic(path, text)
        # The read cache keys on (mtime, size), and a same-size rewrite in
        # the same clock tick would read as unchanged.
        _CACHE.pop(str(path), None)
    return out


def backfill_reply_images(thread_id: str, *, dry_run: bool = False) -> list[tuple[str, int, int]]:
    """Repair agent attachment metadata under the record writer's lock.

    Only metadata comments change. Return (message id, recoverable, unavailable)
    per affected message, with recoverable meaning written when applying.
    """
    import loam_files as files  # noqa: PLC0415
    changes = []
    created: list[Path] = []
    with locked(VAULT):
        path = record_path(thread_id, save_index=False)
        raw = path.read_bytes().decode("utf-8")
        _, body = split_front(raw)
        messages = {m.get("id"): m for m in parse_messages(body)}
        lines = raw.split("\n")
        for i in range(1, len(lines)):
            match = META_RE.match(lines[i]) if lines[i - 1].startswith("### ") else None
            if not match:
                continue
            try:
                meta = json.loads(match.group(1))
            except json.JSONDecodeError:
                continue
            author, mid = meta.get("author"), meta.get("id")
            if not author or author == "system" or is_owner(author) or mid not in messages:
                continue
            attachments = meta.get("attachments") or []
            refs = {ref for a in attachments if isinstance(a, dict) for ref in a.get("refs") or []}
            segments = [s["text"] for s in meta.get("segments") or []
                        if isinstance(s, dict) and isinstance(s.get("text"), str)]
            _, inline = reply_images("\n\n".join([*segments, messages[mid]["text"]]))
            inline_refs = {(a["root"], a["path"]): a["refs"] for a in inline}
            # Old writers only recognized vault and workspace files. Recover
            # still-present temporary references that never had an attachment.
            local = [a for a in inline if a["root"] == "local" and refs.isdisjoint(a["refs"])]
            candidates = [*attachments, *local[:max(0, REPLY_IMAGES_MAX - len(attachments))]]
            day = str(meta.get("at", ""))[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                day = now_iso()[:10]
            saved, fixed, unavailable = [], 0, 0
            for attachment in candidates:
                if (not isinstance(attachment, dict) or attachment.get("type") not in IMAGE_TYPES.values()
                        or not isinstance(attachment.get("path"), str)):
                    saved.append(attachment)
                    continue
                source = Path(attachment_path(attachment))
                root = attachment.get("root") or "vault"
                base = AI_LABS if root == "spaces" else VAULT
                if root in ("vault", "spaces") and source.is_relative_to(base) and not attachment.get("missing"):
                    try:
                        fd, _, _ = files.download(root, str(source.relative_to(base)))
                        os.close(fd)
                        saved.append(attachment)
                        continue
                    except files.FilesError:
                        pass
                try:
                    if dry_run:
                        fd, _, _, _ = _open_image(source)
                        os.close(fd)
                    else:
                        repaired = _save_reply_image(attachment, day, created=created)
                        if not repaired.get("refs") and (original := inline_refs.get((root, attachment["path"]))):
                            repaired["refs"] = original
                        repaired.pop("missing", None)
                        saved.append(repaired)
                    fixed += 1
                except OSError:
                    if attachment not in local:
                        saved.append(attachment)
                    unavailable += 1
            if fixed:
                meta["attachments"] = saved
                if not dry_run:
                    lines[i] = (lines[i][:match.start(1)] + json.dumps(meta, ensure_ascii=False)
                                + lines[i][match.end(1):])
            if fixed or unavailable:
                changes.append((mid, fixed, unavailable))
        if not dry_run and any(fixed for _, fixed, _ in changes):
            try:
                _write_atomic(path, "\n".join(lines))
            except OSError:
                for target in created:
                    target.unlink(missing_ok=True)
                raise
            _CACHE.pop(str(path), None)
    return changes


def migrate_reply_images() -> dict | None:
    """The thread writer's one-time upgrade of older image references."""
    name = "reply-images-v2.json"
    if _state_path(name).is_file():
        return None
    changed, errors = {}, {}
    for thread_id in sorted(rebuild_index(save=False)):
        try:
            rows = backfill_reply_images(thread_id)
        except (OSError, UnicodeError, ThreadError) as exc:
            errors[thread_id] = str(exc)
            continue
        if rows:
            changed[thread_id] = {mid: {"copied": fixed, "unavailable": missing}
                                  for mid, fixed, missing in rows}
    result = {"threads": changed, "errors": errors}
    if not errors:
        save_state(name, result)
    return result


_UNSET = object()


def title_source(thread_id: str, state: dict | None = None) -> str:
    """How this thread got its current title: ``placeholder``, ``first_message``,
    ``agent`` or ``manual``. Existing records written before this field keep
    their title unless ``placeholder_title`` is still true."""
    if "rename" in standing_locks(thread_id):
        return "manual"
    row = (load_state("threads.json") if state is None else state).get(thread_id, {})
    src = row.get("title_source")
    if src in ("placeholder", "first_message", "agent", "manual"):
        return src
    return "placeholder" if row.get("placeholder_title") else "manual"


def can_auto_title(thread_id: str, meta: dict | None = None,
                   state: dict | None = None) -> bool:
    """True while the thread still wears its automatic title (placeholder or
    truncated first message) and is eligible for one-time agent naming."""
    if "rename" in standing_locks(thread_id):
        return False
    if meta is None:
        try:
            meta = read(thread_id)[0]
        except ThreadError:
            return False
    if meta.get("hello") or meta.get("imported_from"):
        return False
    return title_source(thread_id, state) in AUTO_TITLE_SOURCES


def _apply_title_locked(thread_id: str, meta: dict, path: Path,
                        title: str, source: str) -> bool:
    """Apply ``title`` and record its ``title_source`` while holding ``locked(VAULT)``.
    Returns True if the title text changed."""
    new = clean_title(title)
    changed = new != meta["title"]
    if changed:
        meta["title"] = new
        target = _unique_path(new, own=path)
        _rewrite(path, meta)
        if target != path:
            path.rename(target)
            _CACHE.pop(str(path), None)
        idx = index()
        idx[thread_id] = target.name
        save_state("index.json", idx)
    ts = load_state("threads.json")
    row = ts.setdefault(thread_id, {})
    row["placeholder_title"] = (source == "placeholder")
    row["title_source"] = source
    save_state("threads.json", ts)
    if changed:
        thread_files.renamed(meta)
    return changed


def update(thread_id: str, *, title: str | None = None, default=_UNSET,
           add: list[str] | None = None, remove: list[str] | None = None,
           engines: dict | None = None, models: dict | None = None,
           efforts: dict | None = None,
           icon=_UNSET, pinned: bool | None = None,
           archived: bool | None = None,
           title_source: str = "manual") -> dict:
    """Change the frontmatter. Clearing the default leaves untagged messages unanswered. A
    null member model or effort restores its own default. Standing threads enforce their declared locks.
    """
    people = roster()
    spec = standing_spec(thread_id)
    locks = standing_locks(thread_id)
    label = spec.get("title") or thread_id if spec else "This thread"
    if "rename" in locks and title is not None:
        raise ThreadError(400, f"{label} can't be renamed")
    if "archive" in locks and archived:
        raise ThreadError(400, f"{label} can't be archived")
    if "unpin" in locks and pinned is False:
        raise ThreadError(400, f"{label} is always pinned")
    if "icon" in locks and icon is not _UNSET:
        raise ThreadError(400, f"{label} keeps its default icon")
    with locked(VAULT):
        meta, _, path = read(thread_id)
        for p in (add or []):
            if p not in people:
                raise ThreadError(404, f"no persona named {p!r}")
            if p not in meta["members"]:
                meta["members"].append(p)
        keep = meta["default"] if default is _UNSET else default
        for p in (remove or []):
            if p in meta["members"] and p != keep:
                meta["members"].remove(p)
                meta["engines"].pop(p, None)
                meta["models"].pop(p, None)
                meta["efforts"].pop(p, None)
        if default is not _UNSET:
            if default is not None and default not in people:
                raise ThreadError(404, f"no persona named {default!r}")
            meta["default"] = default
            if default is not None and default not in meta["members"]:
                meta["members"].append(default)
        for p, engine in (engines or {}).items():
            if engine is not None and engine not in ENGINES:
                raise ThreadError(400, f"engine {engine!r}: one of {', '.join(ENGINES)}, or null to inherit")
            if p not in meta["members"]:
                raise ThreadError(400, f"{p} is not a member of this thread")
            if meta["engines"].get(p) != engine:
                # A model and thinking level belong to an engine; a switch goes back to the persona's.
                meta["models"].pop(p, None)
                meta["efforts"].pop(p, None)
            if engine is None:
                meta["engines"].pop(p, None)
            else:
                meta["engines"][p] = engine
        for p, model in (models or {}).items():
            if p not in meta["members"]:
                raise ThreadError(400, f"{p} is not a member of this thread")
            if model is None:
                meta["models"].pop(p, None)
            else:
                # A saved model belongs to the provider it was checked on.
                if p not in meta["engines"]:
                    engine = default_engine(p)
                    if engine is None:
                        from loam_provider_defaults import SETUP  # noqa: PLC0415
                        raise ThreadError(409, SETUP)
                    meta["engines"][p] = engine
                meta["models"][p] = model
            if p not in (efforts or {}) and meta["efforts"].get(p):
                import loam_provider_defaults as providers  # noqa: PLC0415
                eff_engine = member_engine(meta, p)
                eff_model = meta["models"].get(p) or persona_defaults(p, meta["engines"].get(p))["model"]
                if not providers.effort_fits(eff_engine, eff_model, meta["efforts"][p]):
                    meta["efforts"].pop(p, None)
        for p, effort in (efforts or {}).items():
            if p not in meta["members"]:
                raise ThreadError(400, f"{p} is not a member of this thread")
            if effort is None:
                meta["efforts"].pop(p, None)
            else:
                # A saved thinking level belongs to the provider it was checked on.
                if p not in meta["engines"]:
                    engine = default_engine(p)
                    if engine is None:
                        from loam_provider_defaults import SETUP  # noqa: PLC0415
                        raise ThreadError(409, SETUP)
                    meta["engines"][p] = engine
                meta["efforts"][p] = effort
        if icon is not _UNSET:
            if icon is not None and (not isinstance(icon, str) or len(icon) > 16):
                raise ThreadError(400, "`icon` is a short string (an emoji) or null")
            meta["icon"] = icon or None
        if pinned is not None:
            meta["pinned"] = bool(pinned)
        if archived is not None:
            meta["archived"] = bool(archived)
        if title is not None:
            if _apply_title_locked(thread_id, meta, path, title, title_source):
                return meta
        _rewrite(path, meta)
    return meta


def apply_auto_title(thread_id: str, title: str) -> dict | None:
    """Apply an agent-written title once, only while the thread still holds its
    automatic title. Returns updated meta when the title changed, else None."""
    cleaned = clean_auto_title(title)
    if not cleaned or "rename" in standing_locks(thread_id):
        return None
    with locked(VAULT):
        try:
            meta, _, path = read(thread_id)
        except ThreadError:
            return None
        ts = load_state("threads.json")
        if not can_auto_title(thread_id, meta, ts):
            return None
        changed = _apply_title_locked(thread_id, meta, path, cleaned, "agent")
        return meta if changed else None


def delete(thread_id: str, *, only_empty: bool = False) -> dict:
    """Remove the thread, active contributed files and runtime state on the owner's confirmed action.
    Respect standing-thread delete locks and report what was removed.
    """
    if "delete" in standing_locks(thread_id):
        spec = standing_spec(thread_id)
        label = spec.get("title") or thread_id if spec else "This thread"
        raise ThreadError(400, f"{label} can't be deleted")
    with locked(VAULT):
        meta, messages, path = read(thread_id)
        if only_empty:
            if (any(m.get("kind") != "system" for m in messages)
                    or load_state("threads.json").get(thread_id, {}).get("draft")
                    or thread_files.has_content(meta)):
                raise ThreadError(409, "This thread has content and was kept")
        removed = [str(path.relative_to(VAULT))]
        removed.extend(thread_files.removed(thread_id))
        path.unlink()
        _CACHE.pop(str(path), None)
        idx = index()
        idx.pop(thread_id, None)
        save_state("index.json", idx)
        for name in ("threads.json", "sessions.json", "handoffs.json"):
            data = load_state(name)
            if data.pop(thread_id, None) is not None:
                save_state(name, data)
    return {"thread": thread_id, "removed": removed}


def title_from_first(thread_id: str, text: str) -> None:
    """A thread started from a persona is named by its first message."""
    ts = load_state("threads.json").get(thread_id, {})
    if ts.get("placeholder_title") and "rename" not in standing_locks(thread_id):
        line = " ".join((text or "").split())
        if len(line) > 60:
            line = (line[:60].rsplit(" ", 1)[0] or line[:60]) + "…"
        if line:
            update(thread_id, title=line, title_source="first_message")


# Legacy branches carried a window ending at the chosen message: back to the last real pause (a
# gap over BRANCH_PAUSE_S between two messages), or BRANCH_MAX messages,
# whichever comes first, and never fewer than BRANCH_MIN when the thread has
# them. System lines are not part of it.
BRANCH_PAUSE_S = 30 * 60
BRANCH_MAX = 12
BRANCH_MIN = 3


def _when(msg: dict) -> datetime | None:
    try:
        return datetime.strptime(msg.get("at") or "", "%Y-%m-%dT%H:%M:%SZ") \
            .replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def branch_window(msgs: list[dict], msg_id: str, thread_id: str = "") -> list[dict]:
    """The messages a branch at ``msg_id`` carries, in record order, ending
    with it. Walking back from it, a message joins while the window has
    fewer than BRANCH_MAX and either the window has fewer than BRANCH_MIN or
    no gap over BRANCH_PAUSE_S lies between it and the chosen message; a
    pause crossed to reach BRANCH_MIN tops the window up to that minimum and
    no further. Deterministic:
    the record's own times and order, nothing else. A message the thread
    does not hold is a 404, a system line a 400."""
    if not isinstance(msg_id, str) or not re.fullmatch(r"m\d+", msg_id):
        raise ThreadError(400, "`message` is a message id like m12")
    at = next((i for i, m in enumerate(msgs) if m.get("id") == msg_id), None)
    if at is None:
        raise ThreadError(404, f"no message {msg_id!r} in {thread_id or 'this thread'}")
    if msgs[at].get("kind") == "system":
        raise ThreadError(400, "a branch starts from a message, not a system line")
    earlier = [m for m in msgs[:at] if m.get("kind") != "system"]
    out = [msgs[at]]
    paused = False
    for m in reversed(earlier):
        if len(out) >= BRANCH_MAX:
            break
        later, this = _when(out[0]), _when(m)
        paused = paused or (later is not None and this is not None
                            and (later - this).total_seconds() > BRANCH_PAUSE_S)
        # Past a pause, only what the minimum still needs.
        if paused and len(out) >= BRANCH_MIN:
            break
        out.insert(0, m)
    return out


def branch_quote(source_id: str, msg_id: str) -> dict:
    """Resolve a cross-thread reply against the source and snapshot its words."""
    meta, msgs, path = read(source_id)
    target = check_reply_to(msgs, msg_id, source_id)
    if target.get("kind") == "system":
        raise ThreadError(400, "a branch starts from a message")
    return {"thread": meta["id"], "title": meta["title"], "path": str(path),
            "id": target["id"], "author": target["author"], "at": target["at"],
            "text": _said(target, verbatim=True),
            **({"attachments": target["attachments"]} if target.get("attachments") else {})}


def clear_draft_reply(thread_id: str) -> None:
    with locked(VAULT):
        data = load_state("threads.json")
        if data.get(thread_id, {}).pop("draft_reply", None) is not None:
            save_state("threads.json", data)


def draft_reply_for(thread_id: str) -> dict | None:
    return load_state("threads.json").get(thread_id, {}).get("draft_reply")


def set_draft(thread_id: str, text: str | None) -> None:
    with locked(VAULT):
        data = load_state("threads.json")
        row = data.setdefault(thread_id, {})
        if text and text.strip():
            row["draft"] = text
        elif row.pop("draft", None) is None:
            return
        save_state("threads.json", data)


def clear_opening_draft(thread_id: str) -> None:
    with locked(VAULT):
        data = load_state("threads.json")
        row = data.get(thread_id, {})
        draft = row.pop("draft", None)
        reply = row.pop("draft_reply", None)
        if draft is not None or reply is not None:
            save_state("threads.json", data)


def insert_after(thread_id: str, msg_id: str, author: str, text: str,
                 kind: str = "system", **extra) -> dict:
    """A message placed under ``msg_id`` instead of after the last one, its
    id the next free one and ``after: msg_id`` in its comment, touching no
    other message's bytes. Lines already placed under the same message stay
    above it, so two branches from one message read in the order made."""
    if kind not in KINDS:
        raise ThreadError(400, f"`kind` is one of {', '.join(KINDS)}")
    with locked(VAULT):
        _, msgs, path = read(thread_id)
        at = next((i for i, m in enumerate(msgs) if m.get("id") == msg_id), None)
        if at is None:
            raise ThreadError(404, f"no message {msg_id!r} in {thread_id}")
        nxt = at + 1
        while nxt < len(msgs) and msgs[nxt].get("after") == msg_id:
            nxt += 1
        floor = _num(load_state("threads.json").get(thread_id, {}).get("last_id"))
        last = max([floor, *(_num(m.get("id")) for m in msgs)], default=0)
        msg = {"id": f"m{last + 1}", "author": author, "at": now_iso(),
               "kind": kind, "text": text.strip(), "did": [], **extra,
               "after": msg_id}
        raw = path.read_text("utf-8")
        if nxt >= len(msgs):
            out = raw.rstrip("\n") + "\n" + render_message(msg)
        else:
            want = msgs[nxt].get("id")
            lines = raw.split("\n")
            offsets, pos = [], 0
            for line in lines:
                offsets.append(pos)
                pos += len(line) + 1
            heads = [i for i in range(len(lines) - 1) if lines[i].startswith("### ")
                     and META_RE.match(lines[i + 1])
                     and json.loads(META_RE.match(lines[i + 1]).group(1)).get("id") == want]
            if len(heads) != 1:
                raise ThreadError(409, f"{want} is in {thread_id} {len(heads)} times")
            # A block opens with the newline before its heading
            # (`render_message`), so the new one goes in just before it.
            cut = offsets[heads[0]] - 1
            out = raw[:cut] + render_message(msg) + raw[cut:]
        _write_atomic(path, out)
        _CACHE.pop(str(path), None)
        if is_branch_marker(msg):
            data = load_state("threads.json")
            cur_num = _num(data.get(thread_id, {}).get("seen"))
            had_unread = any(
                _num(m.get("id")) > cur_num and counts_as_unread(m)
                for m in msgs
            )
            if cur_num > 0 and not had_unread and _num(msg["id"]) > cur_num:
                data.setdefault(thread_id, {})["seen"] = msg["id"]
                save_state("threads.json", data)
    return msg


def branch(source_id: str, msg_id: str, persona: str | None = None, *,
           title: str | None = None, draft: str | None = None) -> dict:
    """Open a composer with a source quote. The source gains a link after the
    owner sends the opening with the quote still attached."""
    quote = branch_quote(source_id, msg_id)
    if not persona:
        persona = read(source_id)[0].get("default")
    if not persona:
        raise ThreadError(400, "who is the new thread with? pass `persona`")
    return create(persona, title, draft=draft, draft_reply=quote)


def branch_context(meta: dict) -> str:
    """What a persona's fresh session in a branch is handed before the
    branch's own messages: where it came from, the window's messages in
    full, and the source file for anything earlier. Empty for a thread that
    is not a branch."""
    source = meta.get("branched_from")
    if not source:
        return ""
    try:
        smeta, smsgs, spath = read(source)
    except ThreadError:
        return (f"This thread was branched from thread {source} at its message "
                f"{meta.get('branched_message')}, which no longer exists.\n\n")
    ids = set(meta.get("branched_window") or [])
    window = [m for m in smsgs if m.get("id") in ids]
    if not window:
        try:
            window = branch_window(smsgs, meta.get("branched_message") or "", source)
        except ThreadError:
            window = []
    return (f"This thread was branched from the thread \"{smeta['title']}\" "
            f"(id {source}) at its message {meta.get('branched_message')}. The "
            f"exchange it was branched from follows; anything earlier is in "
            f"the thread file {spath}, to read when you need it.\n\n"
            f"{transcript(window, smsgs, str(spath))}\n\n"
            f"This thread so far:\n\n")


# -- sessions and the read mark ------------------------------------------------

def session_for(thread_id: str, persona: str) -> dict | None:
    return load_state("sessions.json").get(thread_id, {}).get(persona)


def remember_session(thread_id: str, persona: str, session_id: str,
                     engine: str, through: str, seq: int | None = None,
                     context: dict | None = None, watch: bool | None = None,
                     summary_due: float | None = None) -> None:
    """Save the last recorded session sequence so the next turn can recover a late reply.
    Keep the last context usage and window for rotation after the session leaves memory.
    """
    with locked(VAULT):
        data = load_state("sessions.json")
        row = {"session_id": session_id, "engine": engine, "through": through}
        if isinstance(seq, int):
            row["seq"] = seq
        if isinstance(context, dict) and isinstance(context.get("used"), int):
            row["context"] = {"used": context["used"], "window": context.get("window")}
        previous = data.get(thread_id, {}).get(persona, {})
        if summary_due is not None:
            row["summary_due"] = summary_due
        elif previous.get("session_id") == session_id and "summary_due" in previous:
            row["summary_due"] = previous["summary_due"]
        if watch or (watch is None and previous.get("watch") and previous.get("session_id") == session_id):
            row["watch"] = True
        data.setdefault(thread_id, {})[persona] = row
        save_state("sessions.json", data)


def finish_watch(thread_id, persona, session_id):
    with locked(VAULT):
        data = load_state("sessions.json")
        kept = data.get(thread_id, {}).get(persona, {})
        if kept.get("session_id") == session_id and kept.pop("watch", False):
            save_state("sessions.json", data)


def mark_seen(thread_id: str, msg_id: str, *, advance_only: bool = False) -> bool:
    with locked(VAULT):
        data = load_state("threads.json")
        cur = data.get(thread_id, {}).get("seen")
        if advance_only and _num(msg_id) <= _num(cur):
            return False
        if cur == msg_id:
            return False
        data.setdefault(thread_id, {})["seen"] = msg_id
        save_state("threads.json", data)
        return True


def mark_all_seen() -> list[str]:
    """Mark every thread with unseen messages as seen through its highest
    message ID (including pinned, grouped, and archived threads). Returns the
    IDs of threads whose seen mark advanced."""
    changed: list[str] = []
    with locked(VAULT):
        data = load_state("threads.json")
        dirty = False
        for thread_id in list(index()):
            try:
                _, msgs, _ = read(thread_id)
            except (ThreadError, OSError, KeyError):
                continue
            if not msgs:
                continue
            last_id = latest_id(msgs)
            if not last_id:
                continue
            cur = data.get(thread_id, {}).get("seen")
            cur_num = _num(cur)
            had_unread = any(
                _num(m.get("id")) > cur_num and counts_as_unread(m)
                for m in msgs
            )
            if had_unread and _num(last_id) > cur_num:
                data.setdefault(thread_id, {})["seen"] = last_id
                changed.append(thread_id)
                dirty = True
        if dirty:
            save_state("threads.json", data)
    return changed


def is_message_id(reason) -> bool:
    """A thread message id (``m12``), as a turn's ``reason`` is when a
    message made it; not ``notification`` or ``job:<id>``."""
    return isinstance(reason, str) and len(reason) > 1 and reason[0] == "m" \
        and reason[1:].isdigit()


def _num(msg_id: str | None) -> int:
    try:
        return int(str(msg_id)[1:])
    except ValueError:
        return 0


def is_branch_marker(msg: dict) -> bool:
    """Whether ``msg`` is an in-place system notice anchored under an earlier
    message (such as a legacy branch link inserted with ``after``)."""
    return msg.get("kind") == "system" and bool(msg.get("after"))


def counts_as_unread(msg: dict) -> bool:
    """Whether ``msg`` can contribute to a thread's unread count."""
    return not lc.is_owner(msg.get("author")) and not is_branch_marker(msg)


def max_id(*msg_ids: str | None) -> str | None:
    """The highest message ID among ``msg_ids`` by numeric ID."""
    best_id: str | None = None
    best_num = 0
    for mid in msg_ids:
        if not isinstance(mid, str) or not mid:
            continue
        n = _num(mid)
        if n > best_num or (best_id is None and n == 0):
            best_num = n
            best_id = mid
    return best_id


def latest_id(msgs: list[dict]) -> str | None:
    """The highest message ID in ``msgs`` by numeric ID, regardless of record
    order. Inserted branch markers (``after``) or mid-record replacements can
    carry a higher ID than ``msgs[-1]``."""
    best_id: str | None = None
    best_num = 0
    for m in msgs:
        mid = m.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        n = _num(mid)
        if n > best_num:
            best_num = n
            best_id = mid
    if best_id is not None:
        return best_id
    return msgs[-1].get("id") if msgs else None


def unread(thread_id: str, msgs: list[dict], *,
           _threads_state: dict | None = None) -> int:
    state = _threads_state if _threads_state is not None else load_state("threads.json")
    seen = _num(state.get(thread_id, {}).get("seen", "m0"))
    return sum(1 for m in msgs if _num(m.get("id")) > seen
               and counts_as_unread(m))


def first_unseen(thread_id: str, msgs: list[dict]) -> str | None:
    """The first unseen countable message ID in record order, or None."""
    seen = _num(load_state("threads.json").get(thread_id, {}).get("seen", "m0"))
    for m in msgs:
        if _num(m.get("id")) > seen and counts_as_unread(m):
            return m.get("id")
    return None


# -- the list -------------------------------------------------------------------

def last_spoke(msgs: list[dict]) -> dict[str, str]:
    """When each author last posted a message or a wake bulletin; a system
    line about a persona (a failed turn, a join) is not that persona
    speaking."""
    out: dict[str, str] = {}
    for m in msgs:
        if m.get("kind") in ("message", "bulletin") and m.get("at"):
            out[m["author"]] = m["at"]
    return out


_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_VISUAL_HEADING = re.compile(r"<(?:h[1-4]|figcaption|title)\b[^>]*>([\s\S]*?)</(?:h[1-4]|figcaption|title)\s*>", re.IGNORECASE)


def _visual_label(info_title: str, body: str) -> str:
    title = " ".join((info_title or "").split())[:100].strip()
    if not title and body:
        m = _VISUAL_HEADING.search(body)
        if m:
            title = " ".join(re.sub(r"<[^>]*>", " ", m.group(1)).split())[:100].strip()
    return f"Visual: {title}" if title else "Visual"


def _snippet(text: str, limit: int = 200) -> str:
    """Short thread-list snippet: replaces inline visual fences with their
    plain label so previews and search never see raw HTML/SVG markup."""
    if not text:
        return ""
    if "```" not in text and "~~~" not in text:
        return text[:limit]
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        m = _FENCE_OPEN.match(lines[i])
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            ch, length = m.group(1)[0], len(m.group(1))
            info = m.group(2).strip()
            lang = (info.split(None, 1)[0] if info else "").lower()
            close_re = re.compile(rf"^ {{0,3}}{re.escape(ch)}{{{length},}}\s*$")
            if lang in ("visual", "card"):
                body: list[str] = []
                i += 1
                while i < len(lines) and not close_re.match(lines[i]):
                    body.append(lines[i])
                    i += 1
                if i < len(lines):
                    i += 1
                if lang == "visual":
                    out.append(_visual_label(info[6:].strip(), "\n".join(body)))
                else:
                    import loam_cards  # noqa: PLC0415
                    out.append(loam_cards.card_fallback_line(info, "\n".join(body)))
                continue
            out.append(lines[i])
            i += 1
            while i < len(lines) and not close_re.match(lines[i]):
                out.append(lines[i])
                i += 1
            if i < len(lines):
                out.append(lines[i])
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out).strip()[:limit]


def _locks_for_spec(spec: dict | None) -> list[str]:
    if not spec:
        return []
    locks = [str(v) for v in (spec.get("locked") or []) if isinstance(v, str)]
    if spec.get("pinned") == "always" and "unpin" not in locks:
        locks.append("unpin")
    return locks


def summary(thread_id: str, running=None, *,
            _index: dict | None = None,
            _aliases: dict[str, str] | None = None,
            _alias_key: tuple | None = None,
            _threads_state: dict | None = None,
            _specs: dict[str, dict] | None = None,
            _defaults: dict[tuple[str, str | None], dict] | None = None,
            _skip_archived: bool = False) -> dict | None:
    """Build a thread row with each member's last_spoke_at and running state. Parallel
    turns may put more than one member in the running field.
    """
    meta, msgs, _ = read(thread_id, _index=_index, _aliases=_aliases, _alias_key=_alias_key)
    spec = (_specs.get(meta["id"]) if _specs is not None else standing_spec(meta["id"]))
    locks = _locks_for_spec(spec)
    is_archived = bool(meta.get("archived")) and "archive" not in locks
    if _skip_archived and is_archived:
        return None
    live = {running} if isinstance(running, str) else set(running or ())
    shown = [m for m in msgs if m.get("kind") != "system"] or msgs
    last = shown[-1] if shown else None
    spoke = last_spoke(msgs)
    opening = next((m for m in msgs if is_owner(m.get("author"))), {})
    source = opening.get("reply_source")
    state = _threads_state if _threads_state is not None else load_state("threads.json")
    draft = state.get(thread_id, {})
    members = []
    for p in meta["members"]:
        engine_override = meta["engines"].get(p)
        if _defaults is not None:
            dkey = (p, engine_override)
            choice = _defaults.get(dkey)
            if choice is None:
                choice = persona_defaults(p, engine_override)
                _defaults[dkey] = choice
        else:
            choice = persona_defaults(p, engine_override)
        members.append({
            "persona": p,
            "engine": choice["provider"],
            "engine_override": engine_override,
            "model": (meta.get("models") or {}).get(p),
            "effort": (meta.get("efforts") or {}).get(p),
            "default_model": choice["model"],
            "default_effort": choice["effort"],
            "last_spoke_at": spoke.get(p),
            "running": p in live,
            "busy": p in live,
        })
    return {
        "id": meta["id"], "title": meta["title"], "default": meta["default"],
        "icon": None if "icon" in locks else meta.get("icon"),
        # A null model or effort uses the persona's default. The app reads busy as an alias for running.
        "members": members,
        "last": ({"author": last["author"], "text": _snippet(last["text"] or ""),
                  "at": last["at"]} if last else None),
        "unread": unread(thread_id, msgs, _threads_state=state),
        "pinned": (spec.get("pinned") == "always" if spec else False) or bool(meta.get("pinned")),
        "archived": is_archived,
        "locked": locks,
        "pin_first": bool(spec.get("pin_first")) if spec else False,
        "created": meta.get("created"),
        # Return the source session and transcript for an imported thread.
        "imported_from": meta.get("imported_from"),
        "source": meta.get("source"),
        "branched_from": ({"thread": source["thread"], "message": opening["reply_to"],
                           "reply": True} if source else
                          {"thread": meta["branched_from"], "message": meta.get("branched_message")}
                          if meta.get("branched_from") else None),
        "draft": draft.get("draft"),
        # Identify the starter thread used for the first visit.
        "hello": bool(meta.get("hello")),
    }


_DEFAULT_SUMMARY = summary


def listing(running: dict | None = None,
            archived: bool = False) -> list[dict]:
    """Every thread's row; ``running`` maps a thread id to the member (or
    the list of members) whose turn is in flight there. Archived threads only with ``archived``
    (`?archived=1`), and then beside the rest, as the sessions list does."""
    import loam_agents  # noqa: PLC0415
    # Read shared state files once per call (no cross-request cache) instead of
    # re-reading index/threads/standing/agent files for every thread row.
    idx = index()
    specs = standing_specs()
    fast = summary is _DEFAULT_SUMMARY
    if fast:
        threads_state = load_state("threads.json")
        aliases = loam_agents.alias_map(AI_LABS)
        alias_key = tuple(sorted(aliases.items()))
        defaults: dict[tuple[str, str | None], dict] = {}
    rows = []
    for thread_id in list(idx):
        try:
            if fast:
                row = summary(
                    thread_id,
                    (running or {}).get(thread_id),
                    _index=idx,
                    _aliases=aliases,
                    _alias_key=alias_key,
                    _threads_state=threads_state,
                    _specs=specs,
                    _defaults=defaults,
                    _skip_archived=not archived,
                )
            else:
                row = summary(thread_id, (running or {}).get(thread_id))
        except (ThreadError, OSError, KeyError):
            continue
        if row is None or (row["archived"] and not archived):
            continue
        rows.append(row)
    rows.sort(key=lambda r: (r["last"] or {}).get("at") or r.get("created") or "",
              reverse=True)
    rows.sort(key=lambda r: (
        not r["pinned"],
        not (r["pinned"] and r.get("pin_first")),
        int(specs[r["id"]].get("order", 0)) if r["pinned"] and r.get("pin_first") and r["id"] in specs else 0,
    ))
    return rows


def page(thread_id: str, before: str | None = None, limit: int = PAGE) -> dict:
    """Page back from the position of before in record order. A recovered m17 can precede
    m11. Use the numeric fallback only when the record lacks the requested ID.
    """
    meta, all_msgs, _ = read(thread_id)
    msgs = all_msgs
    if before:
        at = next((i for i, m in enumerate(msgs) if m.get("id") == before), None)
        if at is not None:
            msgs = msgs[:at]
        else:
            cut = _num(before)
            msgs = [m for m in msgs if _num(m.get("id")) < cut]
    window = msgs[-limit:] if limit else msgs
    return {"meta": meta, "messages": window,
            "has_more": len(msgs) > len(window),
            "latest_id": latest_id(all_msgs),
            "first_unseen_id": first_unseen(thread_id, all_msgs)}


# Render the current time in the install's time zone.
PACIFIC = loam_clock.PACIFIC
local_stamp = loam_clock.local_stamp


def clock_line(now: datetime | None = None) -> str:
    """The sentence every thread turn opens with: the weekday, the date and
    the time in America/Los_Angeles."""
    return (f"{loam_clock.sentence(now)} Message times below are in the "
            f"same zone.")


def _said(m: dict, *, verbatim: bool = False) -> str:
    # Include earlier text segments as well as the reply's closing words.
    said = [seg["text"] if verbatim else seg["text"].strip() for seg in (m.get("segments") or [])
            if isinstance(seg, dict) and isinstance(seg.get("text"), str)
            and seg["text"].strip()]
    return "\n\n".join(said + [m["text"]]) if said else m["text"]


def replied_block(m: dict, record: list[dict] | None,
                  record_file: str | None = None) -> str:
    """Quote the referenced message above the reply, even outside the prompt window.
    Include its author, time, ID and text, with a pointer to the rest of a long quote.
    """
    if not m.get("reply_to"):
        return ""
    who = display(m["author"])
    source = m.get("reply_source")
    if source:
        try:
            meta, _, path = read(source["thread"])
            title, path = meta["title"], str(path)
        except (ThreadError, OSError):
            title, path = source["title"], source["path"]
        quoted = "\n".join("> " + line if line else ">" for line in source["text"].split("\n"))
        return (f'{who} is replying to {display(source["author"])}\'s message '
                f'{source["id"]} of [{local_stamp(source["at"])}] in the thread '
                f'"{title}" (id {source["thread"]}). You may read earlier messages '
                f'in the source thread file {path} if you need them.\n'
                f"{quoted}\n{who}'s words in reply:\n")
    target = find(record or [], m["reply_to"])
    if target is None:
        return (f"{who} is replying to message {m['reply_to']}, which is no "
                f"longer in the thread.\n")
    by = "Loam" if target.get("author") == "system" else display(target["author"])
    full = _said(target) or ""
    shown = full
    if len(full) > PROMPT_QUOTE_CHARS:
        where = f"the thread file {record_file}" if record_file else "the thread file"
        shown = (full[:PROMPT_QUOTE_CHARS].rstrip() + "\n[… cut at "
                 f"{PROMPT_QUOTE_CHARS} of {len(full)} characters; the full "
                 f"text is in {where} at id {target.get('id')}]")
    quoted = "\n".join("> " + line if line else ">" for line in shown.split("\n"))
    return (f"{who} is replying to this earlier message, {by}'s "
            f"{target.get('id')} of [{local_stamp(target.get('at', ''))}]:\n"
            f"{quoted}\n"
            f"{who}'s words in reply:\n")


_SECRET_QUERY_KEY_RE = re.compile(
    r"(?:^|[_-])(?:token|code|key|secret|password|passwd|state|sig|signature|auth|cookie|session|credential|apikey)(?:$|[_-])",
    re.IGNORECASE,
)
_CTRL_INLINE_RE = re.compile(r"[\x00-\x1f\x7f]+")
_CTRL_BLOCK_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_ISO_FRAC_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?Z$")


def _clean_inline(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(_CTRL_INLINE_RE.sub(" ", value).split()).strip()
    return cleaned[:limit]


def _clean_block(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _CTRL_BLOCK_RE.sub("", value.replace("\r\n", "\n").replace("\r", "\n")).strip()
    return cleaned[:limit]


def _normalize_iso(value) -> str:
    text = _clean_inline(value, 64)
    if not text:
        return ""
    match = _ISO_FRAC_RE.match(text)
    if match:
        return match.group(1) + "Z"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return text


def _redact_request_path(raw: str, limit: int = 400) -> str:
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit  # noqa: PLC0415
    text = _clean_inline(raw, limit * 2)
    if not text:
        return ""
    parts = urlsplit(text)
    # Strip any origin/credentials if a full URL slipped in.
    path_only = parts.path or "/"
    query = ""
    if parts.query:
        redacted = []
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            redacted.append((k, "[redacted]" if _SECRET_QUERY_KEY_RE.search(k) else v[:200]))
        query = urlencode(redacted, doseq=True)
    return urlunsplit(("", "", path_only, query, ""))[:limit]


def running_loam_version() -> str | None:
    """Best-effort Loam release version from manifest.json."""
    try:
        value = json.loads((lc.ROOT / "manifest.json").read_text(encoding="utf-8")).get("version")
        return value.strip() if isinstance(value, str) and value.strip() else None
    except (OSError, ValueError):
        return None


def normalize_error_handoff(raw, *, default_version: str | None = None) -> dict:
    """Validate and bound a client-submitted app error handoff payload.

    Carries only what the owner saw on screen, where they were, the triggering
    action or failed request metadata (with secret query params redacted),
    timestamps, Loam version, and session repeat count.
    """
    if not isinstance(raw, dict):
        raise ThreadError(400, "`error_handoff` must be an object.")
    message = _clean_block(raw.get("message"), 1500)
    if not message:
        raise ThreadError(400, "`error_handoff.message` is required.")
    out: dict = {"message": message}
    for key, limit in (("page", 300), ("surface", 80), ("route", 300), ("action", 240)):
        val = _clean_inline(raw.get(key), limit)
        if val:
            out[key] = val
    req = raw.get("request")
    if isinstance(req, dict):
        req_out: dict = {}
        method = _clean_inline(req.get("method"), 16).upper()
        if method:
            req_out["method"] = method
        req_path = _redact_request_path(req.get("path") or "", 400)
        if req_path:
            req_out["path"] = req_path
        status = req.get("status")
        if isinstance(status, int) and not isinstance(status, bool) and 0 <= status <= 599:
            req_out["status"] = status
        if req_out:
            out["request"] = req_out
    occurred_at = _normalize_iso(raw.get("occurred_at")) or now_iso()
    out["occurred_at"] = occurred_at
    first_seen_at = _normalize_iso(raw.get("first_seen_at"))
    if first_seen_at:
        out["first_seen_at"] = first_seen_at
    version = _clean_inline(raw.get("version"), 64) or (
        _clean_inline(default_version, 64) if default_version else ""
    ) or (running_loam_version() or "")
    if version:
        out["version"] = version
    count = raw.get("session_count")
    if isinstance(count, int) and not isinstance(count, bool) and count >= 1:
        out["session_count"] = min(count, 10000)
    else:
        out["session_count"] = 1
    agent = _clean_inline(raw.get("agent"), 64).lower()
    if agent:
        import loam_agents  # noqa: PLC0415
        out["agent"] = loam_agents.resolve_id(agent)
    detail = _clean_block(raw.get("detail"), 1500)
    if detail:
        out["detail"] = detail
    return out


def error_handoff_block(handoff: dict) -> str:
    """Format an app error handoff as plain context for the answering agent."""
    agent_id = handoff.get("agent")
    who = display(agent_id) if isinstance(agent_id, str) and agent_id else "your agent"
    lines = [
        "[App error handed over by the owner]",
        f'The owner tapped "Ask {who} about this" on an error shown in the Loam app.',
    ]
    msg = str(handoff.get("message") or "").strip()
    if "\n" in msg:
        indented = "\n".join(f"  {ln}" for ln in msg.splitlines())
        lines.append(f"- Shown to owner:\n{indented}")
    elif msg:
        lines.append(f"- Shown to owner: {msg}")
    page_label = handoff.get("page") or ""
    route = handoff.get("route") or ""
    if page_label and route and route not in page_label:
        lines.append(f"- Page: {page_label} ({route})")
    elif page_label or route:
        lines.append(f"- Page: {page_label or route}")
    if handoff.get("surface"):
        lines.append(f"- Surface: {handoff['surface']}")
    if handoff.get("action"):
        lines.append(f"- Action: {handoff['action']}")
    req = handoff.get("request")
    if isinstance(req, dict):
        bits = [req.get("method"), req.get("path")]
        req_text = " ".join(b for b in bits if b)
        status = req.get("status")
        if status is not None:
            req_text = f"{req_text} (status {status})".strip()
        if req_text:
            lines.append(f"- Failed request: {req_text}")
    occurred = handoff.get("occurred_at") or ""
    if occurred:
        stamp = local_stamp(occurred)
        lines.append(f"- When: {stamp} ({occurred})" if stamp != occurred else f"- When: {occurred}")
    lines.append(f"- Loam version: {handoff.get('version') or 'unknown'}")
    count = handoff.get("session_count")
    if isinstance(count, int) and count > 1:
        first = handoff.get("first_seen_at") or ""
        if first and first != occurred:
            lines.append(
                f"- In this session: repeated {count} times "
                f"(first at {local_stamp(first)}, latest at {local_stamp(occurred)})"
            )
        else:
            lines.append(f"- In this session: repeated {count} times")
    else:
        lines.append("- In this session: first time in this session")
    detail = str(handoff.get("detail") or "").strip()
    if detail:
        if "\n" in detail:
            indented = "\n".join(f"  {ln}" for ln in detail.splitlines())
            lines.append(f"- Detail:\n{indented}")
        else:
            lines.append(f"- Detail: {detail}")
    import loam_feedback as fb  # noqa: PLC0415
    if fb.is_maker():
        lines.append(
            "Address the owner's actual concern first (whether anything was lost and "
            "how to carry on), then use your judgment: explain, or fix it here via the "
            "engineer. (This is the maker's install — do not draft or offer an upstream "
            "report unless the owner asks.)"
        )
    else:
        lines.append(
            "Address the owner's actual concern first (whether anything was lost and "
            "how to carry on), then use your judgment: explain, fix it here via the "
            "engineer, offer a scrubbed report to Loam's makers with the ready report "
            "card (loam-filing-a-bug-or-feature), or both."
        )
    return "\n".join(lines)


def transcript(msgs: list[dict], record: list[dict] | None = None,
               record_file: str | None = None,
               thread_id: str | None = None) -> str:
    """Format the member's next prompt window with message IDs. Resolve reply targets
    against the full record when available.
    """
    record = msgs if record is None else record
    out = []
    for m in msgs:
        who = "Loam" if m["author"] == "system" else display(m["author"])
        tag = " (wake bulletin)" if m.get("kind") == "bulletin" else ""
        if m.get("preset"):
            # Posted by Loam in this agent's name before any turn (the hello
            # thread's opening, lib/loam_starter.py): said as its own, written
            # by nobody's model.
            tag += (" (preset: Loam posted this opening in your name before "
                    "your first turn; carry on from it as yours)")
        # The files a message carried are named by path, which is what a
        # persona can read.
        body = _said(m)
        if isinstance(m.get("error_handoff"), dict):
            handoff_text = error_handoff_block(m["error_handoff"])
            body = f"{body}\n\n{handoff_text}" if body else handoff_text
        receipt = m.get("card_receipt")
        if isinstance(receipt, dict):
            rkind = receipt.get("kind")
            if rkind == "submit" and thread_id and m.get("id"):
                import loam_cards  # noqa: PLC0415
                submitted = loam_cards.read_submission_data(thread_id, m["id"])
                if submitted is not None:
                    dumped = json.dumps(submitted.get("data"), ensure_ascii=False, indent=2)
                    cid = submitted.get("card_id") or receipt.get("card_id") or "card"
                    body += f"\n[Card data from {cid}, not printed in the thread:]\n```json\n{dumped}\n```"
            elif rkind == "save_key":
                key_id = receipt.get("key_id") or ""
                field_name = receipt.get("field") or ""
                if key_id:
                    fld = f" (field {field_name})" if field_name else ""
                    body += (f"\n[Saved to Loam's key store under \"{key_id}\"{fld} "
                             f"in Settings › Connections › API keys. The secret value "
                             f"is private and not included in the thread or prompt.]")
            if thread_id and m.get("id"):
                import loam_cards  # noqa: PLC0415
                note_doc = loam_cards.read_card_note(thread_id, m["id"])
                if note_doc and isinstance(note_doc.get("note"), str) and note_doc["note"].strip():
                    body += f"\n[Loam card continuation, not printed in the thread:]\n{note_doc['note'].strip()}"
        files = [f"- {attachment_path(a)}" for a in (m.get("attachments") or [])
                 if isinstance(a, dict) and a.get("path")]
        if files:
            body += "\nAttached (files on disk):\n" + "\n".join(files)
        ident = f" ({m['id']})" if m.get("id") else ""
        out.append(f"[{local_stamp(m['at'])}] {who}{ident}{tag}:\n"
                   f"{replied_block(m, record, record_file)}{body}")
    return "\n\n".join(out)


# Give the member its own summary, recent exchange, quoted reply targets and the
# thread file path.

# The recent exchange: from the newest message back to the last real pause --
# a gap of more than PAUSE_S between two consecutive messages in the record --
# or WINDOW_MAX messages, whichever comes first. Deterministic: a pure
# function of the record. (Not `branch_window`: that one ends at a chosen
# message, skips system lines and keeps a minimum; this one ends at the
# record's newest and is a turn's.) A gap that cannot be read (a time missing, or a
# recovered late reply out of time order) is not a pause.
PAUSE_S = 30 * 60
WINDOW_MAX = 20
# A summary longer than this is shown cut, with where the rest is: it is
# meant to be a few lines, and a runaway one must not become the long
# history this replaces.
SUMMARY_CHARS = 8000


def recent_window(msgs: list[dict], pause_s: int = PAUSE_S,
                  cap: int = WINDOW_MAX) -> list[dict]:
    """The newest messages of ``msgs`` back to the last pause of more than
    ``pause_s`` seconds, at most ``cap`` of them. The newest is always in."""
    if not msgs:
        return []
    start = len(msgs) - 1
    while start > 0 and len(msgs) - start < cap:
        later, earlier = _when(msgs[start]), _when(msgs[start - 1])
        if later and earlier and (later - earlier).total_seconds() > pause_s:
            break
        start -= 1
    return msgs[start:]


def summary_path(persona: str, thread_id: str) -> Path:
    """Where a persona keeps its own summary of a thread: in its own
    workspace, written by the persona and only ever read by the runtime."""
    return AI_LABS / persona / "threads" / f"{thread_id}.md"


def read_summary(persona: str, thread_id: str) -> str | None:
    """The persona's summary of the thread, or None when it has none yet (or
    it is empty). Read only: nothing here creates the file or its folder."""
    try:
        text = summary_path(persona, thread_id).read_text("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def turn_prompt(meta: dict, persona: str, msgs: list[dict], fresh: bool,
                now: datetime | None = None,
                record: list[dict] | None = None,
                summary: str | None = None,
                unshown: int = 0, summary_through: str | None = None,
                auto_title: bool = False) -> str:
    """One turn's input. ``msgs`` is the window the engine chose (the recent
    exchange on a fresh session; on a resumed one, what in it is new to this
    persona); ``record`` the whole thread, where a ``reply_to`` is looked up;
    ``summary`` the persona's own summary, given on a fresh session only (a
    resumed session has it already, and keeps it itself); ``unshown`` how
    many messages new to a resumed session fell outside the window."""
    names = ", ".join(display(p) for p in meta["members"])
    answers = (f"{display(meta['default'])} answers when nobody is tagged"
               if meta.get("default") else
               "nobody answers when nobody is tagged; you were tagged")
    try:
        record_file = str(record_path(meta["id"]))
    except (ThreadError, KeyError, OSError):
        record_file = None
    mine = summary_path(persona, meta["id"])
    try:
        files = thread_files.locations(meta)
    except (ThreadError, KeyError, OSError) as exc:
        print(f"threads: {meta['id']}: skipping thread file locations in turn prompt: {exc}",
              file=sys.stderr, flush=True)
        files = {}
    file_lines = [f"The {f['label']} is {f['path']}." for f in files.values()]
    head = (f"[Loam thread \"{meta['title']}\" (id {meta['id']}). Members: {names}; "
            f"{answers}.{' ' if file_lines else ''}{' '.join(file_lines)}]\n"
            f"[{clock_line(now)}]\n")
    if fresh:
        head += ("This turn opens a new session of yours in this thread. What it "
                 "carries is small on purpose: your own summary of the thread, the "
                 "recent exchange, and where the rest is.\n\n")
        if summary is not None:
            shown = summary
            if len(shown) > SUMMARY_CHARS:
                shown = shown[:SUMMARY_CHARS].rstrip() + f"\n[… the rest is in {mine}]"
            source = (f"through {summary_through}" if summary_through else
                      f"as you last wrote it in {mine}")
            head += (f"Your summary of this thread, {source}:\n"
                     f"<your-summary>\n{shown}\n</your-summary>\n"
                     "Later messages may change this account. Use the recent exchange "
                     "below and read the thread file for any intervening messages.\n\n")
        else:
            head += "You have no summary of this thread yet.\n\n"
        # Older branches keep the source-window context they were created with.
        branched = branch_context(meta)
        head += branched or (
            "The recent exchange (back to the last pause of more than "
            f"{PAUSE_S // 60} minutes, at most {WINDOW_MAX} messages):\n\n")
    else:
        head += "New in the thread since your last turn:\n\n"
        if unshown:
            head += (f"[{unshown} earlier message{'s' if unshown != 1 else ''} new "
                     f"to you {'are' if unshown != 1 else 'is'} not shown here: "
                     f"{'they are' if unshown != 1 else 'it is'} in the thread "
                     f"file.]\n\n")
    where = record_file or f"the thread's file in {lc.vault_folder('conversations')}"
    pointer = (f"\n\n[Earlier history is in the thread file, {where}: every "
               f"message under its id. Read it when you need something from "
               f"before what is shown here.]")
    tail = ("\n\nWrite your reply to the thread. All your words around tool calls "
            "are part of that reply. Finish when you have answered. "
            "Mention a peer with @Name only when you are sure it adds a lot. "
            "To show an image (at most three), put ![a few words](its path) "
            "on a line of its own where you want it: a file in the vault or "
            "the workspaces, and it shows there in your message, its words "
            "as a caption. "
            "To reply to one earlier message, begin with ↩ and its id "
            "(\"↩ m12\"); otherwise just write. Loam turns that opening into a "
            "quote of the message's own words and hides the id. Message ids "
            "are Loam's bookkeeping, never words for the reader: do not write "
            "one anywhere else in your reply. Name an earlier message by who "
            "said it and what it said (\"your point about subtlety\"), not by "
            "its id.")
    if auto_title:
        tail += "\n\n" + AUTO_TITLE_INSTRUCTION
    return head + transcript(msgs, record, record_file, thread_id=meta.get("id")) + pointer + tail


def steer_prompt(meta: dict, persona: str, msgs: list[dict],
                 now: datetime | None = None,
                 record: list[dict] | None = None,
                 auto_title: bool = False) -> str:
    """Deliver only the new messages and identify their thread to a member already
    mid-turn. Its eventual response still belongs to the same turn.
    """
    try:
        record_file = str(record_path(meta["id"]))
    except (ThreadError, KeyError, OSError):
        record_file = None
    head = (f"[Loam thread \"{meta['title']}\" (id {meta['id']}): new while you "
            f"were working, delivered at this step. Take it into account "
            f"before your next step: change course if it asks you to, and "
            f"answer it in the reply this turn is writing.]\n"
            f"[{clock_line(now)}]\n\n")
    body = head + transcript(msgs, record, record_file, thread_id=meta.get("id"))
    if auto_title:
        body += "\n\n" + AUTO_TITLE_INSTRUCTION
    return body
