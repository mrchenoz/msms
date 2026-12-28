# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "python-fasthtml>=0.15,<0.16",
#   "starlette>=0.39",
#   "uvicorn>=0.30",
#   "python-frontmatter>=1.1",
#   "markdown-it-py>=3",
#   "pillow>=10",
#   "pyyaml>=6",
#   "send2trash>=1.8",
#   "watchfiles>=0.21",
# ]
# ///
"""media-notes: browse, play and annotate a folder of media and Markdown notes.

Run with `uv run app.py [ROOT] [--host H] [--port P] [--reload]`. See SPEC.md.
"""
from __future__ import annotations

import argparse
import asyncio
import fnmatch
import hashlib
import html
import json
import mimetypes
import os
import re
import shutil
import sys
import sqlite3
import subprocess
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlencode, urlparse

import frontmatter
import yaml
from fasthtml.common import (A, Button, Datalist, Details, Dialog, Kbd, Progress, Summary, Fieldset, Label, Legend, cookie, Div, Figure, Form, H1, H2, Header, Img, Input, Li, Link,
                             Main, Meta, Nav, NotStr, Option, P, Script, Section, Select, Small,
                             Span, Style, Title, Ul, FastHTML)
from markdown_it import MarkdownIt
from starlette.responses import FileResponse, RedirectResponse, Response, JSONResponse

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = ".media-notes"
SIDECAR_DIR = "_sidecars"
KINDS = {
    "video": {".mp4", ".m4v", ".webm", ".mkv", ".mov"},
    "image": {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif"},
    "audio": {".mp3", ".m4a", ".flac", ".ogg", ".wav"},
}
EXT_KIND = {ext: kind for kind, exts in KINDS.items() for ext in exts}
MEDIA_KINDS = ("video", "image", "audio")
ALL_KINDS = MEDIA_KINDS + ("page", "collection")
THUMB_SIZE = (360, 360)
for ext, mime in {".vtt": "text/vtt", ".mkv": "video/x-matroska", ".m4v": "video/mp4",
                  ".webp": "image/webp", ".avif": "image/avif", ".flac": "audio/flac",
                  ".m4a": "audio/mp4", ".md": "text/markdown"}.items():
    mimetypes.add_type(mime, ext)


# ---------------------------------------------------------------- config

@dataclass
class Source:
    name: str
    path: Path
    writable: bool = False


@dataclass
class Config:
    root: Path
    title: str = "media-notes"
    sources: dict[str, Source] = field(default_factory=dict)
    ignore: list[str] = field(default_factory=list)
    follow_symlinks: bool = False

    @property
    def data_dir(self) -> Path:
        return self.root / DATA_DIR


def load_config(root: str | Path) -> Config:
    root = Path(root).expanduser().resolve()
    raw: dict = {}
    cfg_file = root / DATA_DIR / "config.yaml"
    if cfg_file.is_file():
        raw = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
    cfg = Config(root=root, title=str(raw.get("title") or root.name or "media-notes"),
                 ignore=[str(p) for p in raw.get("ignore") or []],
                 follow_symlinks=bool(raw.get("follow_symlinks", False)))
    for s in raw.get("sources") or []:
        name = str(s.get("name", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            continue
        path = Path(str(s.get("path", "."))).expanduser()
        path = (root / path if not path.is_absolute() else path).resolve()
        cfg.sources[name] = Source(name, path, bool(s.get("writable", name == "main")))
    # The media root is always the `main` source; config may not move it.
    cfg.sources["main"] = Source("main", root, True)
    cfg.sources = {"main": cfg.sources.pop("main"), **cfg.sources}
    return cfg


# ---------------------------------------------------------------- keys and path safety

def make_key(source: str, rel: str) -> str:
    return rel if source == "main" else f"{source}:{rel}"


def split_key(cfg: Config, key: str) -> tuple[str, str]:
    prefix, sep, rest = key.partition(":")
    if sep and prefix != "main" and prefix in cfg.sources:
        return prefix, rest
    return "main", key


def is_ignored(cfg: Config, rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(rel, p) for p in cfg.ignore)


def safe_path(cfg: Config, key: str, want: str = "file") -> tuple[str, str, Path] | None:
    """Map a URL key to (source, relpath, abspath), or None if it is unsafe or missing.

    Rejects `..`, `.`, empty segments, absolute paths, backslashes, NUL, hidden
    segments, ignored paths, symlinks (unless follow_symlinks) and anything whose
    real path lands outside the source root.
    """
    if not isinstance(key, str) or "\x00" in key or "\\" in key:
        return None
    source, rel = split_key(cfg, key)
    if rel.startswith("/"):
        return None
    parts = rel.split("/") if rel else []
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return None
    if rel and is_ignored(cfg, rel):
        return None
    root = cfg.sources[source].path
    path = root.joinpath(*parts)
    if not cfg.follow_symlinks:
        cur = root
        for p in parts:
            cur = cur / p
            if cur.is_symlink():
                return None
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not real.is_relative_to(root.resolve()):
        return None
    if (want == "file" and not real.is_file()) or (want == "dir" and not real.is_dir()):
        return None
    return source, rel, path


# ---------------------------------------------------------------- markdown

WIKI_RE = re.compile(r"^(?P<target>[^|#\]]*)(?:#(?P<anchor>[^|\]]*))?(?:\|(?P<alias>[^\]]*))?$")
TAG_RE = re.compile(r"#([\w][\w/-]*)")


def wikilink_rule(state, silent):
    src, pos = state.src, state.pos
    embed = src.startswith("![[", pos)
    if not embed and not src.startswith("[[", pos):
        return False
    start = pos + (3 if embed else 2)
    end = src.find("]]", start)
    if end < 0:
        return False
    inner = src[start:end]
    if not inner.strip() or "\n" in inner or "[[" in inner:
        return False
    if not silent:
        tok = state.push("wikilink", "", 0)
        tok.meta = {"embed": embed, "inner": inner}
    state.pos = end + 2
    return True


def hashtag_rule(state, silent):
    src, pos = state.src, state.pos
    if src[pos] != "#" or (pos > 0 and not (src[pos - 1].isspace() or src[pos - 1] in "([,")):
        return False
    m = TAG_RE.match(src, pos)
    if not m:
        return False
    tag = m.group(1).rstrip("/-")
    if not tag or tag.replace("/", "").isdigit():
        return False
    if not silent:
        tok = state.push("hashtag", "", 0)
        tok.meta = {"tag": tag}
    state.pos = pos + 1 + len(tag)
    return True


def make_md() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
    md.inline.ruler.before("link", "wikilink", wikilink_rule)
    md.inline.ruler.before("link", "hashtag", hashtag_rule)
    md.add_render_rule("wikilink", lambda self, toks, i, opts, env: env["render_wikilink"](toks[i].meta))
    md.add_render_rule("hashtag", lambda self, toks, i, opts, env: (
        f'<a class="tag" href="{tag_url(toks[i].meta["tag"])}">#{html.escape(toks[i].meta["tag"])}</a>'))
    return md


MD = make_md()


def extract_refs(body: str) -> tuple[list[tuple[str, bool]], list[str]]:
    """Return ([(target, is_embed)], [inline tags]) found outside code."""
    links, tags = [], []

    def walk(tokens):
        for t in tokens:
            if t.type == "wikilink":
                m = WIKI_RE.match(t.meta["inner"])
                target = m.group("target") if m else t.meta["inner"]
                if target and target.strip():
                    links.append((target.strip(), t.meta["embed"]))
            elif t.type == "hashtag":
                tags.append(t.meta["tag"])
            if t.children:
                walk(t.children)

    walk(MD.parse(body))
    return links, tags


def norm_tags(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = re.split(r"[,\s]+", value)
    out = []
    for v in value if isinstance(value, (list, tuple)) else [value]:
        t = str(v).strip().lstrip("#").strip("/").lower()
        if t:
            out.append(t)
    return out


def tag_url(tag: str) -> str:
    return "/tag/" + quote(tag.lower(), safe="/")


# ---------------------------------------------------------------- link resolution

@dataclass
class Entry:
    id: int
    key: str
    kind: str
    title: str


class Resolver:
    """Resolves wikilink targets: exact path, path relative to the linking note,
    unique path suffix, then unique filename with or without extension."""

    def __init__(self, entries: list[Entry]):
        self.by_key = {e.key: e for e in entries}
        self.by_lower = defaultdict(list)
        self.by_name = defaultdict(list)
        self.by_stem = defaultdict(list)
        for e in entries:
            self.by_lower[e.key.lower()].append(e.key)
            name = e.key.rsplit("/", 1)[-1].split(":", 1)[-1].lower()
            self.by_name[name].append(e.key)
            stem = name.rsplit(".", 1)[0] if "." in name else name
            if stem != name:
                self.by_stem[stem].append(e.key)

    def resolve(self, target: str, from_key: str | None = None) -> str | None:
        t = target.strip().strip("/")
        if not t:
            return None
        cands = [t, t + ".md"]
        if from_key and "/" in from_key and ":" not in t:
            base = from_key.rsplit("/", 1)[0]
            cands += [f"{base}/{t}", f"{base}/{t}.md"]
        for c in cands:
            if c in self.by_key:
                return c
        for c in cands:
            hits = self.by_lower.get(c.lower(), [])
            if len(hits) == 1:
                return hits[0]
        if "/" in t:
            suffix = "/" + t.lower()
            hits = [k for k in self.by_key if k.lower().endswith(suffix) or k.lower().endswith(suffix + ".md")]
            return hits[0] if len(hits) == 1 else None
        name = t.lower()
        for table, n in ((self.by_name, name), (self.by_name, name + ".md"), (self.by_stem, name)):
            hits = table.get(n, [])
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                return None  # ambiguous: render as broken rather than guess
        return None

    def get(self, key: str | None) -> Entry | None:
        return self.by_key.get(key) if key else None


# ---------------------------------------------------------------- sorting, filters, settings

SORTS = {"name-asc": "Name A→Z", "name-desc": "Name Z→A", "date-desc": "Newest first", "date-asc": "Oldest first",
         "size-desc": "Largest first", "size-asc": "Smallest first", "type-asc": "Type A→Z", "type-desc": "Type Z→A",
         "tags-asc": "Tags A→Z", "tags-desc": "Tags Z→A"}
FIRST_DIR = {"name": "asc", "type": "asc", "tags": "asc", "size": "desc", "date": "desc"}  # first click on a column
TYPE_LABEL = {"video": "Video", "image": "Picture", "audio": "Audio", "page": "Doc", "collection": "Collection"}


def file_format(row) -> str:
    """MP4, JPG, MD …: the extension in capitals."""
    ext = PurePosixPath(row["relpath"]).suffix.lstrip(".")
    return ext.upper() if ext else ""
MAX_ROWS = 2000
MAX_HITS = 500  # shown on the search page; it redraws as you type


def natural_key(s: str) -> list:
    """Sort key where IMG_2 comes before IMG_10."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s.lower())]


def basename(row) -> str:
    return row["relpath"].rsplit("/", 1)[-1]


def sort_rows(rows: list, sort: str) -> list:
    """Sort rows (dicts with a `tags` list). Ties fall back to name; untagged rows always go last for tags."""
    field, _, direction = (sort if sort in SORTS else "name-asc").partition("-")
    rev = direction == "desc"
    rows = sorted(rows, key=lambda r: natural_key(basename(r)))
    if field == "name":
        return rows[::-1] if rev else rows
    if field == "tags":
        tagged = [r for r in rows if r["tags"]]
        tagged.sort(key=lambda r: natural_key(" ".join(r["tags"])), reverse=rev)
        return tagged + [r for r in rows if not r["tags"]]
    if field == "type":  # by type, then format, then name
        return sorted(rows, key=lambda r: (TYPE_LABEL.get(r["kind"], r["kind"]), file_format(r)), reverse=rev)
    col = "size" if field == "size" else "mtime"
    return sorted(rows, key=lambda r: r[col] or 0, reverse=rev)


def text_matches(text: str, *fields: str) -> bool:
    """All words must appear (case-insensitive); a word starting with - must not."""
    hay = " ".join(f or "" for f in fields).lower()
    for w in text.lower().split():
        if w.startswith("-") and len(w) > 1:
            if w[1:] in hay:
                return False
        elif w not in hay:
            return False
    return True


@dataclass
class SavedFilter:
    id: str
    name: str
    text: str = ""
    kinds: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    min_mb: float | None = None
    max_mb: float | None = None
    days: int | None = None
    recursive: bool = False
    sort: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "SavedFilter | None":
        if not isinstance(d, dict) or not str(d.get("name", "")).strip():
            return None

        def num(v, cast=float):
            try:
                return cast(v) if v not in (None, "") and cast(v) >= 0 else None
            except (TypeError, ValueError):
                return None
        kinds = d.get("kinds") or []
        return cls(id=slugify(str(d.get("id") or d["name"])), name=str(d["name"]).strip()[:60],
                   text=str(d.get("text") or "").strip()[:200],
                   kinds=[k for k in (kinds if isinstance(kinds, list) else [kinds]) if k in ALL_KINDS],
                   tags=norm_tags(d.get("tags")), min_mb=num(d.get("min_mb")), max_mb=num(d.get("max_mb")),
                   days=num(d.get("days"), int), recursive=bool(d.get("recursive")),
                   sort=d.get("sort") if d.get("sort") in SORTS else "")

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in (None, "", [], False)}

    def matches(self, row, now: float | None = None) -> bool:
        if self.text and not text_matches(self.text, basename(row), row["title"]):
            return False
        if self.kinds and row["kind"] not in self.kinds:
            return False
        for t in self.tags:
            if not any(rt == t or rt.startswith(t + "/") for rt in row["tags"]):
                return False
        size_mb = (row["size"] or 0) / 1_000_000
        if self.min_mb is not None and size_mb < self.min_mb:
            return False
        if self.max_mb is not None and size_mb > self.max_mb:
            return False
        if self.days is not None and (row["mtime"] or 0) < (now or time.time()) - self.days * 86400:
            return False
        return True

    def summary(self) -> str:
        parts = []
        if self.text:
            parts.append(f'name has "{self.text}"')
        if self.kinds:
            parts.append(" or ".join(TYPE_LABEL.get(k, k) for k in self.kinds))
        if self.tags:
            parts.append("tags " + ", ".join("#" + t for t in self.tags))
        if self.min_mb is not None:
            parts.append(f"≥ {self.min_mb:g} MB")
        if self.max_mb is not None:
            parts.append(f"≤ {self.max_mb:g} MB")
        if self.days is not None:
            parts.append(f"modified in the last {self.days} days")
        if self.recursive:
            parts.append("includes subfolders")
        if self.sort:
            parts.append(SORTS[self.sort])
        return " · ".join(parts) or "everything"


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "filter"


@dataclass
class Settings:
    default_view: str = "list"
    default_sort: str = "name-asc"
    autoplay: bool = False
    start_muted: bool = False
    filters: list[SavedFilter] = field(default_factory=list)

    def filter(self, fid: str) -> SavedFilter | None:
        return next((f for f in self.filters if f.id == fid), None)


SETTINGS_HEADER = "# Written by the media-notes Settings page. Safe to edit by hand while the app is stopped.\n"


def load_settings(cfg: Config) -> Settings:
    path = cfg.data_dir / "settings.yaml"
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    st = Settings(default_view=raw.get("default_view") if raw.get("default_view") in ("list", "grid") else "list",
                  default_sort=raw.get("default_sort") if raw.get("default_sort") in SORTS else "name-asc",
                  autoplay=raw.get("autoplay") is True, start_muted=raw.get("start_muted") is True)
    seen = set()
    for d in raw.get("filters") or []:
        f = SavedFilter.from_dict(d)
        if f and f.id not in seen:
            seen.add(f.id)
            st.filters.append(f)
    return st


def save_settings(cfg: Config, st: Settings):
    """Atomic write: temp file in the same folder, then rename."""
    data = {"default_view": st.default_view, "default_sort": st.default_sort,
            "autoplay": st.autoplay, "start_muted": st.start_muted, "filters": [f.to_dict() for f in st.filters]}
    path = cfg.data_dir / "settings.yaml"
    tmp = path.with_name(f".settings.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(SETTINGS_HEADER + yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- writing notes

FM_RE = re.compile(r"\A---[ \t]*\r?\n(.*?\r?\n)?---[ \t]*(?:\r?\n|\Z)", re.S)
TAG_OK = re.compile(r"[\w][\w/-]*")


class WriteError(Exception):
    """A write was refused; the message is shown to the user."""


def atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="")
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def edit_frontmatter(path: Path, change) -> bool:
    """Apply change(meta) to a note's YAML frontmatter and save atomically.

    The body after the frontmatter is kept byte for byte, and keys the change
    doesn't touch keep their order. Comments inside the frontmatter are lost.
    Returns False if nothing changed. Raises WriteError for unreadable YAML.
    """
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    m = FM_RE.match(text)
    if m:
        try:
            meta = yaml.safe_load(m.group(1) or "") or {}
        except yaml.YAMLError:
            raise WriteError(f"{path.name} has frontmatter that isn't valid YAML, so it wasn't changed.")
        if not isinstance(meta, dict):
            raise WriteError(f"{path.name} has frontmatter that isn't a list of keys, so it wasn't changed.")
        body = text[m.end():]
    else:
        meta, body = {}, text
    before = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
    change(meta)
    after = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
    if after == before:
        return False
    fm = f"---\n{after}---\n" if meta else ""
    atomic_write(path, fm + body)
    return True


def raw_list(value) -> list:
    """A frontmatter value as a list, without normalising the entries."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [v for v in re.split(r"[,\s]+", value) if v]
    return list(value) if isinstance(value, (list, tuple)) else [value]


def clean_tag(tag: str) -> str:
    t = re.sub(r"\s+", "-", str(tag).strip().lstrip("#").strip("/")).lower()
    if not t or not TAG_OK.fullmatch(t) or t.replace("/", "").isdigit() or len(t) > 60:
        raise WriteError("Tags use letters, numbers, - and _, with / for nesting (travel/nsw), "
                         "and can't be only numbers.")
    return t


def subtitle_files(media: Path) -> list[Path]:
    """beach.vtt and beach.en.vtt for beach.mp4, but not beach-2.vtt."""
    stem = media.name.rsplit(".", 1)[0]
    pat = re.compile(re.escape(stem) + r"(\.[A-Za-z0-9_-]{1,12})?\.vtt", re.I)
    try:
        return sorted(p for p in media.parent.iterdir() if pat.fullmatch(p.name) and p.is_file())
    except OSError:
        return []


def check_name(name: str) -> str:
    """A single file or folder name typed by the user."""
    name = str(name).strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise WriteError("A name can't be empty or contain / or \\.")
    if name.startswith("."):
        raise WriteError("A name can't start with a dot; those files are hidden from the library.")
    if len(name.encode()) > 255:
        raise WriteError("That name is too long.")
    return name


def check_folder(rel: str) -> str:
    """A destination folder typed by the user, relative to the source root ('' is the top)."""
    rel = str(rel).strip().strip("/")
    if not rel:
        return ""
    for part in rel.split("/"):
        check_name(part)
    if rel.split("/")[0] in (DATA_DIR, SIDECAR_DIR):
        raise WriteError("That folder is reserved for the app.")
    return rel


def move_path(src: Path, dst: Path):
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(src, dst)
    except OSError:
        shutil.move(str(src), str(dst))  # across filesystems


# ---------------------------------------------------------------- index

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY, source TEXT NOT NULL, relpath TEXT NOT NULL, dir TEXT NOT NULL,
  kind TEXT NOT NULL, title TEXT, size INTEGER, mtime REAL, sig TEXT,
  sidecar_relpath TEXT, body TEXT, meta_json TEXT, UNIQUE(source, relpath));
CREATE INDEX IF NOT EXISTS items_dir ON items(source, dir);
CREATE INDEX IF NOT EXISTS items_mtime ON items(mtime);
CREATE TABLE IF NOT EXISTS tags(item_id INTEGER NOT NULL, tag TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS tags_tag ON tags(tag);
CREATE INDEX IF NOT EXISTS tags_item ON tags(item_id);
CREATE TABLE IF NOT EXISTS links(src_id INTEGER NOT NULL, dst_relpath TEXT NOT NULL,
  dst_id INTEGER, is_embed INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS links_src ON links(src_id);
CREATE INDEX IF NOT EXISTS links_dst ON links(dst_id);
CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(title, body, relpath);
CREATE TABLE IF NOT EXISTS media_info(source TEXT NOT NULL, relpath TEXT NOT NULL, sig TEXT NOT NULL,
  width INTEGER, height INTEGER, duration REAL, codec TEXT, PRIMARY KEY(source, relpath));
"""


def read_note(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        post = frontmatter.loads(text)
        meta = post.metadata if isinstance(post.metadata, dict) else {}
        return meta, post.content
    except Exception:  # malformed YAML: keep the whole file as body
        return {}, text


def first_heading(body: str) -> str | None:
    m = re.search(r"^#\s+(.+?)\s*#*\s*$", body, re.M)
    return m.group(1).strip() if m else None


class Library:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        cfg.data_dir.mkdir(exist_ok=True)
        self.thumb_dir = cfg.data_dir / "thumbs"
        self.thumb_dir.mkdir(exist_ok=True)
        self.db_path = cfg.data_dir / "index.db"
        self.ffmpeg = shutil.which("ffmpeg")
        self.ffprobe = shutil.which("ffprobe")
        self.info_job: dict = {"running": False, "done": 0, "total": 0, "failed": 0, "stop": False}
        self._local = threading.local()
        self._scan_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self.resolver = Resolver([])
        self.last_scan: dict = {}
        self.watch: dict = {"state": "off"}
        with self.conn() as c:
            c.executescript(SCHEMA)

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.db_path, timeout=30)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
        return c

    # -- walking

    def walk(self, src: Source, start: str = ""):
        """Yield (rel, path, stat) for indexable-looking files in a source, or just under `start`."""
        cfg, root = self.cfg, src.path
        root_real = root.resolve()
        seen: set[str] = set()
        for dirpath, dirnames, filenames in os.walk(root / start if start else root, followlinks=cfg.follow_symlinks):
            d = Path(dirpath)
            real = os.path.realpath(d)
            if real in seen or not Path(real).is_relative_to(root_real):
                dirnames[:] = []
                continue
            seen.add(real)
            reldir = d.relative_to(root).as_posix()
            reldir = "" if reldir == "." else reldir

            def keep(name: str) -> bool:
                rel = f"{reldir}/{name}" if reldir else name
                return not name.startswith(".") and not is_ignored(cfg, rel) and \
                    (cfg.follow_symlinks or not (d / name).is_symlink())

            dirnames[:] = sorted(n for n in dirnames if keep(n))
            for name in filenames:
                if not keep(name):
                    continue
                p = d / name
                try:
                    if cfg.follow_symlinks and p.is_symlink() and not p.resolve().is_relative_to(root_real):
                        continue
                    st = p.stat()
                except OSError:
                    continue
                yield (f"{reldir}/{name}" if reldir else name), p, st

    # -- scanning

    def scan(self) -> dict:
        if not self._scan_lock.acquire(blocking=False):
            return {"busy": True}
        try:
            return self._scan()
        finally:
            self._scan_lock.release()

    def _scan(self, scope: tuple[str, str] | None = None) -> dict:
        """Walk the sources (or one folder, `scope` = (source, reldir)) and update changed rows only."""
        t0 = time.monotonic()
        files: dict[tuple[str, str], tuple[Path, os.stat_result]] = {}
        walks = [(src, "") for src in self.cfg.sources.values()]
        if scope:
            walks = [(self.cfg.sources[scope[0]], scope[1])]
            side = self.cfg.sources["main"].path / SIDECAR_DIR / scope[0] / scope[1]
            if scope[0] != "main" and side.is_dir():  # an extra source's sidecars live in the main folder
                walks.append((self.cfg.sources["main"], f"{SIDECAR_DIR}/{scope[0]}" + (f"/{scope[1]}" if scope[1] else "")))
        for src, start in walks:
            for rel, path, st in self.walk(src, start):
                files[(src.name, rel)] = (path, st)

        def sidecar_for(source: str, rel: str):
            cands = [(source, rel + ".md")]
            if source != "main":
                cands.append(("main", f"{SIDECAR_DIR}/{source}/{rel}.md"))
            return next((c for c in cands if c in files), None)

        wanted: dict[tuple[str, str], dict] = {}
        consumed: set[tuple[str, str]] = set()
        for (source, rel), (path, st) in files.items():
            kind = EXT_KIND.get(PurePosixPath(rel).suffix.lower())
            if kind:
                sc = sidecar_for(source, rel)
                sig = f"{st.st_size}:{st.st_mtime_ns}"
                if sc:
                    consumed.add(sc)
                    sst = files[sc][1]
                    sig += f"|{sst.st_size}:{sst.st_mtime_ns}"
                wanted[(source, rel)] = dict(kind=kind, path=path, st=st, sidecar=sc, sig=sig)
        for (source, rel), (path, st) in files.items():
            if not rel.lower().endswith(".md") or (source, rel) in consumed:
                continue
            if source == "main" and rel.startswith(SIDECAR_DIR + "/"):
                continue
            wanted[(source, rel)] = dict(kind="page", path=path, st=st, sidecar=None,
                                         sig=f"{st.st_size}:{st.st_mtime_ns}")

        c = self.conn()
        existing = {(r["source"], r["relpath"]): (r["id"], r["sig"])
                    for r in c.execute("SELECT id, source, relpath, sig FROM items")}
        if scope and scope[1]:
            prefix = scope[1] + "/"
            existing = {k: v for k, v in existing.items() if k[0] == scope[0] and k[1].startswith(prefix)}
        elif scope:
            existing = {k: v for k, v in existing.items() if k[0] == scope[0]}
        added = updated = removed = 0
        with c:
            for k, (item_id, _) in existing.items():
                if k not in wanted:
                    self._delete(c, item_id)
                    removed += 1
            for k, info in wanted.items():
                old = existing.get(k)
                if old and old[1] == info["sig"]:
                    continue
                self._upsert(c, k[0], k[1], info, old[0] if old else None)
                added += old is None
                updated += old is not None
        self._resolve_links()
        result = dict(added=added, updated=updated, removed=removed,
                      total=len(wanted), seconds=round(time.monotonic() - t0, 2))
        if scope:
            result.update(total=c.execute("SELECT COUNT(*) FROM items").fetchone()[0], folder=make_key(*scope))
        else:
            self.last_scan = result
        return result

    def reindex(self, key: str = "") -> dict:
        """Re-index everything, one folder or one file, on request (a script, cron, a sync tool...).

        Waits for any rename, move or scan in progress. A path that no longer exists re-indexes the
        nearest folder above it that does, which drops what was removed. Raises WriteError for a bad path.
        """
        key = key.strip().strip("/")
        if not key:
            with self._write_lock, self._scan_lock:
                return dict(self._scan(), folder="")
        source, rel = split_key(self.cfg, key)
        if any(p in (".", "..") or p.startswith(".") for p in rel.split("/") if p):
            raise WriteError(f"Not a library path: {key}")
        hit = safe_path(self.cfg, key, want="any") if rel else (source, "", self.cfg.sources[source].path)
        while hit is None:
            rel = rel.rsplit("/", 1)[0] if "/" in rel else ""
            hit = safe_path(self.cfg, make_key(source, rel), want="dir") if rel else \
                (source, "", self.cfg.sources[source].path)
        _, rel, path = hit
        if path.is_dir():
            with self._write_lock, self._scan_lock:
                return self._scan((source, rel))
        before = self.item(key)
        self.apply_changes([str(path)])
        return dict(added=int(before is None and self.item(key) is not None), updated=int(before is not None),
                    removed=0, folder=key)

    def _info(self, source: str, rel: str) -> dict | None:
        """What a scan would record for one file, or None if it's gone or isn't an item."""
        path = self.cfg.sources[source].path / rel
        try:
            st = path.stat()
        except OSError:
            return None
        kind = EXT_KIND.get(PurePosixPath(rel).suffix.lower())
        if kind:
            sig, sc = f"{st.st_size}:{st.st_mtime_ns}", None
            cands = [(source, rel + ".md")] + ([("main", f"{SIDECAR_DIR}/{source}/{rel}.md")] if source != "main" else [])
            for c_src, c_rel in cands:
                try:
                    sst = (self.cfg.sources[c_src].path / c_rel).stat()
                except OSError:
                    continue
                sc, sig = (c_src, c_rel), sig + f"|{sst.st_size}:{sst.st_mtime_ns}"
                break
            return dict(kind=kind, path=path, st=st, sidecar=sc, sig=sig)
        if rel.lower().endswith(".md"):
            return dict(kind="page", path=path, st=st, sidecar=None, sig=f"{st.st_size}:{st.st_mtime_ns}")
        return None

    def refresh(self, keys: list[str]):
        """Re-index just these items after the app wrote to them (no full walk)."""
        with self._scan_lock:
            c = self.conn()
            with c:
                for key in keys:
                    source, rel = split_key(self.cfg, key)
                    info = self._info(source, rel)
                    row = c.execute("SELECT id FROM items WHERE source=? AND relpath=?", (source, rel)).fetchone()
                    if info is None:
                        if row:
                            self._delete(c, row["id"])
                    else:
                        self._upsert(c, source, rel, info, row["id"] if row else None)
            self._resolve_links()

    # -- watching for changes made outside the app

    def _locate(self, path: str) -> tuple[str, str] | None:
        """(source, rel) for an absolute path in a source; None if outside, hidden or ignored."""
        p, best = Path(path), None
        for src in self.cfg.sources.values():
            if p.is_relative_to(src.path) and (best is None or len(src.path.parts) > len(best.path.parts)):
                best = src
        if best is None:
            return None
        parts = p.relative_to(best.path).parts
        if not parts or any(s.startswith(".") for s in parts) or \
                any(is_ignored(self.cfg, "/".join(parts[:i + 1])) for i in range(len(parts))):
            return None
        return best.name, "/".join(parts)

    def changed_keys(self, paths) -> list[str] | None:
        """Keys to re-index for these changed paths, or None when a (stat-only) scan is the safer choice."""
        if len(paths) > 300:
            return None
        keys: set[str] = set()
        c = self.conn()
        for path in paths:
            loc = self._locate(path)
            if loc is None:
                continue
            source, rel = loc
            p = Path(path)
            if p.is_dir():
                return None  # a folder appeared or was moved in: its files sent no events
            suffix = PurePosixPath(rel).suffix.lower()
            if suffix == ".md" and not (source == "main" and rel.startswith(SIDECAR_DIR + "/")):
                base = rel[:-3]
                if PurePosixPath(base).suffix.lower() in EXT_KIND:  # a sidecar: re-index its media
                    if not (self.cfg.sources[source].path / base).exists():
                        return None  # orphaned sidecar becomes a page; let the scan sort it out
                    keys.add(make_key(source, base))
                else:
                    keys.add(make_key(source, rel))
            elif suffix in EXT_KIND:
                if not p.exists() and Path(path + ".md").exists():
                    return None  # media gone, its sidecar is now a page
                keys.add(make_key(source, rel))
            elif not p.exists():
                prefix = rel + "/"
                if c.execute("SELECT 1 FROM items WHERE source=? AND substr(relpath, 1, ?)=? LIMIT 1",
                             (source, len(prefix), prefix)).fetchone():
                    return None  # an indexed folder was removed or renamed
            elif source == "main" and rel.startswith(SIDECAR_DIR + "/"):
                return None
        return sorted(keys)

    def apply_changes(self, paths) -> dict:
        """Bring the index up to date after files changed on disk."""
        with self._write_lock:  # wait for any rename or move the app is doing
            keys = self.changed_keys(paths)
            if keys is None:
                with self._scan_lock:
                    s = self._scan()
                result = dict(mode="scan", count=s["added"] + s["updated"] + s["removed"])
            else:
                if keys:
                    self.refresh(keys)
                result = dict(mode="files", count=len(keys))
        self.watch["last"] = dict(result, at=time.time())
        return result

    def start_watcher(self, delay: float = 10, fallback_minutes: int = 10):
        """Watch every source in a background thread (inotify on Linux, so idle costs nothing).

        Changes are handled once nothing has changed for `delay` seconds, so a long copy is
        indexed once at the end, not file by file; during non-stop changes, at least every minute.
        """
        self.watch["delay"] = delay
        stop = self.watch.setdefault("stop", threading.Event())

        def run():
            roots = [s.path for s in self.cfg.sources.values() if s.path.is_dir()]
            roots = [str(r) for r in roots if not any(o != r and r.is_relative_to(o) for o in roots)]
            try:
                import watchfiles
                self.watch["state"] = "watching"
                for changes in watchfiles.watch(*roots, watch_filter=lambda _c, p: self._locate(p) is not None,
                                                step=int(delay * 1000), debounce=max(60_000, int(delay * 6000)),
                                                stop_event=stop, raise_interrupt=False):
                    try:
                        self.apply_changes({p for _, p in changes})
                    except Exception as e:  # keep watching; the next scan will catch up
                        print(f"media-notes: couldn't apply changes: {e}", file=sys.stderr)
                if stop.is_set():
                    return
            except Exception as e:
                print(f"media-notes: file watching unavailable ({e}); "
                      f"rescanning every {fallback_minutes} min instead", file=sys.stderr)
            self.watch["state"] = "polling"
            while not stop.wait(fallback_minutes * 60):
                try:
                    with self._write_lock, self._scan_lock:
                        s = self._scan()
                    self.watch["last"] = dict(mode="scan", count=s["added"] + s["updated"] + s["removed"],
                                              at=time.time())
                except Exception as e:
                    print(f"media-notes: rescan failed: {e}", file=sys.stderr)

        threading.Thread(target=run, daemon=True, name="watcher").start()

    def start_timer(self, minutes: float):
        """Re-index everything every so often: for network shares, whose changes inotify can't see."""
        stop = self.watch.setdefault("stop", threading.Event())
        self.watch["every"] = minutes

        def run():
            while not stop.wait(minutes * 60):
                try:
                    r = self.reindex()
                    self.watch["last"] = dict(mode="timer", count=r["added"] + r["updated"] + r["removed"],
                                              at=time.time())
                except Exception as e:
                    print(f"media-notes: timed rescan failed: {e}", file=sys.stderr)
        threading.Thread(target=run, daemon=True, name="rescan-timer").start()

    def stop_watcher(self):
        if self.watch.get("stop"):
            self.watch["stop"].set()

    def _delete(self, c, item_id: int):
        for sql in ("DELETE FROM items WHERE id=?", "DELETE FROM tags WHERE item_id=?",
                    "DELETE FROM links WHERE src_id=?", "DELETE FROM items_fts WHERE rowid=?"):
            c.execute(sql, (item_id,))

    def _upsert(self, c, source: str, rel: str, info: dict, item_id: int | None):
        meta, body = {}, ""
        note_path = None
        if info["kind"] == "page":
            note_path = info["path"]
        elif info["sidecar"]:
            note_path = self.cfg.sources[info["sidecar"][0]].path / info["sidecar"][1]
        if note_path:
            try:
                meta, body = read_note(note_path)
            except OSError:
                pass
        kind = info["kind"]
        if kind == "page" and str(meta.get("type", "")).lower() == "collection":
            kind = "collection"
        name = rel.rsplit("/", 1)[-1]
        stem = name[:-3] if kind in ("page", "collection") else name.rsplit(".", 1)[0]
        title = str(meta.get("title") or (first_heading(body) if kind in ("page", "collection") else None) or stem)
        links, inline_tags = extract_refs(body)
        tags = sorted(set(norm_tags(meta.get("tags")) + norm_tags(inline_tags)))
        sidecar = make_key(*info["sidecar"]) if info["sidecar"] else None
        st = info["st"]
        row = (source, rel, rel.rsplit("/", 1)[0] if "/" in rel else "", kind, title, st.st_size,
               st.st_mtime, info["sig"], sidecar, body, json.dumps(meta, default=str))
        if item_id is None:
            item_id = c.execute("INSERT INTO items(source, relpath, dir, kind, title, size, mtime, sig,"
                                " sidecar_relpath, body, meta_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)", row).lastrowid
        else:
            c.execute("UPDATE items SET source=?, relpath=?, dir=?, kind=?, title=?, size=?, mtime=?, sig=?,"
                      " sidecar_relpath=?, body=?, meta_json=? WHERE id=?", row + (item_id,))
            for sql in ("DELETE FROM tags WHERE item_id=?", "DELETE FROM links WHERE src_id=?",
                        "DELETE FROM items_fts WHERE rowid=?"):
                c.execute(sql, (item_id,))
        c.executemany("INSERT INTO tags(item_id, tag) VALUES (?,?)", [(item_id, t) for t in tags])
        c.executemany("INSERT INTO links(src_id, dst_relpath, is_embed) VALUES (?,?,?)",
                      [(item_id, tgt, int(emb)) for tgt, emb in links])
        c.execute("INSERT INTO items_fts(rowid, title, body, relpath) VALUES (?,?,?,?)",
                  (item_id, title, body, make_key(source, rel)))

    def _resolve_links(self):
        c = self.conn()
        entries = [Entry(r["id"], make_key(r["source"], r["relpath"]), r["kind"], r["title"])
                   for r in c.execute("SELECT id, source, relpath, kind, title FROM items")]
        res = Resolver(entries)
        by_id = {e.id: e.key for e in entries}
        rows = c.execute("SELECT rowid, src_id, dst_relpath, dst_id FROM links").fetchall()
        updates = []
        for r in rows:
            dst = res.get(res.resolve(r["dst_relpath"], by_id.get(r["src_id"])))
            new = dst.id if dst else None
            if new != r["dst_id"]:
                updates.append((new, r["rowid"]))
        with c:
            c.executemany("UPDATE links SET dst_id=? WHERE rowid=?", updates)
        self.resolver = res

    # -- media info (resolution, duration, codec)

    def media_info(self, row) -> dict | None:
        """Stored info for an item, only if the file hasn't changed since it was read (SQLite builds the sig)."""
        r = self.conn().execute(
            "SELECT m.* FROM media_info m JOIN items i ON m.source=i.source AND m.relpath=i.relpath"
            " AND m.sig = i.size || ':' || i.mtime WHERE i.source=? AND i.relpath=?",
            (row["source"], row["relpath"])).fetchone()
        return dict(r) if r else None

    def read_media_info(self, row) -> dict | None:
        """Stored info for one item, reading it from the file now (header only) if it isn't stored yet."""
        mi = self.media_info(row)
        if mi or row["kind"] not in MEDIA_KINDS or (row["kind"] != "image" and not self.ffprobe):
            return mi
        sp = safe_path(self.cfg, make_key(row["source"], row["relpath"]))
        if not sp:
            return None
        try:  # a short limit: the page is waiting. A slow or locked file is tried again next time.
            info = (probe_image(sp[2]) if row["kind"] == "image" else probe_av(self.ffprobe, sp[2], timeout=5)) or {}
            c = self.conn()
            with c:
                c.execute("INSERT OR REPLACE INTO media_info SELECT source, relpath, size || ':' || mtime, ?, ?, ?, ?"
                          " FROM items WHERE source=? AND relpath=?",
                          (info.get("width"), info.get("height"), info.get("duration"), info.get("codec"),
                           row["source"], row["relpath"]))
        except Exception:
            return None
        return self.media_info(row)

    def info_counts(self) -> tuple[int, int]:
        c = self.conn()
        total = c.execute("SELECT COUNT(*) FROM items WHERE kind IN ('video','image','audio')").fetchone()[0]
        have = c.execute("SELECT COUNT(*) FROM items i JOIN media_info m ON m.source=i.source AND m.relpath=i.relpath"
                         " AND m.sig = i.size || ':' || i.mtime WHERE i.kind IN ('video','image','audio')").fetchone()[0]
        return have, total

    def start_info_job(self) -> bool:
        """Read resolution and duration for media that has none yet, in a background thread."""
        if self.info_job["running"]:
            return False
        self.info_job.update(running=True, done=0, total=0, failed=0, stop=False)
        threading.Thread(target=self.extract_media_info, daemon=True, name="media-info").start()
        return True

    def extract_media_info(self):
        job = self.info_job
        job["running"] = True
        try:
            c = self.conn()
            todo = [dict(r) for r in c.execute(
                "SELECT i.source, i.relpath, i.kind, i.size || ':' || i.mtime AS msig FROM items i LEFT JOIN media_info m"
                " ON m.source=i.source AND m.relpath=i.relpath WHERE i.kind IN ('video','image','audio')"
                " AND (m.sig IS NULL OR m.sig != i.size || ':' || i.mtime) ORDER BY i.mtime DESC")]
            if not self.ffprobe:
                todo = [r for r in todo if r["kind"] == "image"]
            job["total"], batch = len(todo), []
            for r in todo:
                if job["stop"]:
                    break
                sp = safe_path(self.cfg, make_key(r["source"], r["relpath"]))
                info = None
                if sp:
                    try:
                        info = probe_image(sp[2]) if r["kind"] == "image" else probe_av(self.ffprobe, sp[2])
                    except Exception:
                        info = None
                if info is None:
                    job["failed"] += 1
                    info = {}
                batch.append((r["source"], r["relpath"], r["msig"], info.get("width"), info.get("height"),
                              info.get("duration"), info.get("codec")))
                job["done"] += 1
                if len(batch) >= 25:
                    with c:
                        c.executemany("INSERT OR REPLACE INTO media_info VALUES (?,?,?,?,?,?,?)", batch)
                    batch = []
            if batch:
                with c:
                    c.executemany("INSERT OR REPLACE INTO media_info VALUES (?,?,?,?,?,?,?)", batch)
        finally:
            job["running"] = False

    # -- manage: rename, move, trash

    def _writable_target(self, key: str, is_dir: bool) -> tuple[str, str, Path]:
        sp = safe_path(self.cfg, key, want="dir" if is_dir else "file")
        if not sp:
            raise WriteError(f"{key or 'That item'} no longer exists. Try Rescan.")
        source, rel, path = sp
        if not self.cfg.sources[source].writable:
            raise WriteError(f"The {source} source is read-only.")
        if not rel:
            raise WriteError("The top folder can't be renamed, moved or deleted.")
        if source == "main" and rel.split("/")[0] == SIDECAR_DIR:
            raise WriteError("The _sidecars folder is managed by the app.")
        return source, rel, path

    def _companions(self, source: str, rel: str, path: Path) -> list[tuple[Path, str]]:
        """Files that travel with a media file: (path, suffix after the media name or stem)."""
        if EXT_KIND.get(PurePosixPath(rel).suffix.lower()) is None:
            return []
        out = []
        sc = path.with_name(path.name + ".md")
        if sc.is_file():
            out.append((sc, "@sidecar"))
        if source != "main":
            ext = self.cfg.root / SIDECAR_DIR / source / (rel + ".md")
            if ext.is_file():
                out.append((ext, "@extsidecar"))
        stem = path.name.rsplit(".", 1)[0]
        out += [(p, p.name[len(stem):]) for p in subtitle_files(path)]
        return out

    def _items_under(self, source: str, rel: str) -> list:
        pat = rel.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"
        return self.conn().execute("SELECT * FROM items WHERE source=? AND relpath LIKE ? ESCAPE '\\'",
                                   (source, pat)).fetchall()

    def _plan(self, entries: list[tuple[str, bool]], new_rel_for) -> tuple[list[tuple[Path, Path]], dict[str, str]]:
        """File moves and the key mapping for a rename or move. new_rel_for(source, rel, is_dir) -> new rel."""
        moves, mapping = [], {}
        for key, is_dir in entries:
            source, rel, path = self._writable_target(key, is_dir)
            new_rel = new_rel_for(source, rel, is_dir)
            if new_rel == rel:
                continue
            root = self.cfg.sources[source].path
            dst = root / new_rel
            if is_dir and (new_rel + "/").startswith(rel + "/"):
                raise WriteError(f"Can't move the folder {rel} into itself.")
            moves.append((path, dst))
            if is_dir:
                for r in self._items_under(source, rel):
                    mapping[row_key(r)] = make_key(source, new_rel + r["relpath"][len(rel):])
                if source != "main":
                    ext = self.cfg.root / SIDECAR_DIR / source / rel
                    if ext.is_dir():
                        moves.append((ext, self.cfg.root / SIDECAR_DIR / source / new_rel))
            else:
                if self.item(key):
                    mapping[key] = make_key(source, new_rel)
                new_path = root / new_rel
                new_stem = new_path.name.rsplit(".", 1)[0]
                for comp, suffix in self._companions(source, rel, path):
                    if suffix == "@sidecar":
                        moves.append((comp, new_path.with_name(new_path.name + ".md")))
                    elif suffix == "@extsidecar":
                        moves.append((comp, self.cfg.root / SIDECAR_DIR / source / (new_rel + ".md")))
                    else:
                        moves.append((comp, new_path.with_name(new_stem + suffix)))
        srcs = {m[0] for m in moves}
        for src, dst in moves:
            if dst.exists() and dst not in srcs and not (src.exists() and dst.exists() and os.path.samefile(src, dst)):
                raise WriteError(f"{dst.name} already exists there. Nothing was changed.")
        if len({d for _, d in moves}) != len(moves):
            raise WriteError("Two of the selected items would end up with the same name. Nothing was changed.")
        return moves, mapping

    def _link_edits(self, mapping: dict[str, str]) -> tuple[dict[str, list[tuple[str, str]]], dict[str, list]]:
        """Before moving: which notes need [[link]] text changed, and which collections need items changed."""
        if not mapping:
            return {}, {}
        c = self.conn()
        entries = [Entry(r["id"], row_key(r), r["kind"], r["title"])
                   for r in c.execute("SELECT id, source, relpath, kind, title FROM items")]
        ids = {e.id: e.key for e in entries if e.key in mapping}
        after = Resolver([Entry(e.id, mapping.get(e.key, e.key), e.kind, e.title) for e in entries])
        by_id = {e.id: e.key for e in entries}

        def new_target(old_target: str, old_key: str, new_key: str, from_key: str) -> str:
            t = old_target.strip()
            drop_md = new_key.endswith(".md") and not t.lower().endswith(".md")
            full = new_key[:-3] if drop_md else new_key
            if "/" not in t and ":" not in t:
                name = full.rsplit("/", 1)[-1].split(":", 1)[-1]
                if "." not in t and EXT_KIND.get(PurePosixPath(name).suffix.lower()):
                    name = name.rsplit(".", 1)[0]  # it was written as a bare stem
                if after.resolve(name, from_key) == new_key:
                    return name
            return full

        notes: dict[str, list[tuple[str, str]]] = defaultdict(list)
        if ids:
            q = f"SELECT src_id, dst_relpath, dst_id FROM links WHERE dst_id IN ({','.join('?' * len(ids))})"
            for r in c.execute(q, list(ids)):
                src_key = by_id.get(r["src_id"])
                if src_key is None:
                    continue
                old_key = ids[r["dst_id"]]
                new = new_target(r["dst_relpath"], old_key, mapping[old_key], mapping.get(src_key, src_key))
                if new != r["dst_relpath"]:
                    notes[src_key].append((r["dst_relpath"], new))
        cols: dict[str, list] = {}
        for col in self.query(kinds=["collection"]):
            meta = json.loads(col["meta_json"] or "{}")
            items, changed = raw_list(meta.get("items")), False
            for i, e in enumerate(items):
                k = self.resolver.resolve(str(e).strip().removeprefix("[[").removesuffix("]]"), row_key(col))
                if k in mapping:
                    items[i], changed = mapping[k], True
            if changed and self.cfg.sources[col["source"]].writable:
                cols[row_key(col)] = items
        return notes, cols

    def _apply_link_edits(self, notes, cols, mapping) -> list[str]:
        touched = []
        for src_key, pairs in notes.items():
            key = mapping.get(src_key, src_key)
            row = self.item(key) or self._row_after_move(key)
            if row is None:
                continue
            try:
                path, _ = self.note_target(row)
            except WriteError:
                continue
            if not path.exists():
                continue
            text = path.read_text(encoding="utf-8")
            m = FM_RE.match(text)
            head, body = (text[:m.end()], text[m.end():]) if m else ("", text)
            for old, new in pairs:
                body = re.sub(r"(!?\[\[\s*)" + re.escape(old) + r"(\s*)(?=[\]|#])",
                              lambda mm: mm.group(1) + new + mm.group(2), body)
            if head + body != text:
                atomic_write(path, head + body)
                touched.append(key)
        for col_key, items in cols.items():
            key = mapping.get(col_key, col_key)
            source, rel = split_key(self.cfg, key)
            path = self.cfg.sources[source].path / rel
            try:
                edit_frontmatter(path, lambda meta: meta.__setitem__("items", items))
                touched.append(key)
            except (WriteError, OSError):
                pass
        return touched

    def _row_after_move(self, key: str):
        """A minimal row for a note that moved but isn't re-indexed yet."""
        source, rel = split_key(self.cfg, key)
        kind = "page" if rel.lower().endswith(".md") else EXT_KIND.get(PurePosixPath(rel).suffix.lower())
        if kind is None:
            return None
        sc = rel + ".md" if kind != "page" and (self.cfg.sources[source].path / (rel + ".md")).exists() else None
        return {"source": source, "relpath": rel, "kind": kind, "sidecar_relpath": make_key(source, sc) if sc else None}

    def _do_moves(self, moves: list[tuple[Path, Path]]):
        done = []
        try:
            for src, dst in moves:
                move_path(src, dst)
                done.append((src, dst))
        except OSError as e:
            for src, dst in reversed(done):  # put back what already moved
                try:
                    move_path(dst, src)
                except OSError:
                    pass
            raise WriteError(f"Couldn't move {src.name}: {e.strerror or e}. Nothing was changed.")

    def relocate(self, entries: list[tuple[str, bool]], new_rel_for) -> dict[str, str]:
        """Rename or move files and folders with their companions, then fix links. Returns the key mapping."""
        with self._write_lock:
            moves, mapping = self._plan(entries, new_rel_for)
            if not moves:
                return {}
            notes, cols = self._link_edits(mapping)
            self._do_moves(moves)
            self._apply_link_edits(notes, cols, mapping)
            with self.conn() as c:  # extracted media info follows the file
                for old, new in mapping.items():
                    (os_, orel), (ns, nrel) = split_key(self.cfg, old), split_key(self.cfg, new)
                    c.execute("UPDATE OR REPLACE media_info SET source=?, relpath=? WHERE source=? AND relpath=?",
                              (ns, nrel, os_, orel))
        if any(is_dir for _, is_dir in entries):
            self.scan()
        else:
            touched = [k for k in mapping] + list(mapping.values()) + list(notes) + list(cols)
            self.refresh(sorted(set(touched) | {mapping.get(k, k) for k in list(notes) + list(cols)}))
        return mapping

    def rename(self, key: str, is_dir: bool, new_name: str) -> str:
        new_name = check_name(new_name)

        def new_rel(source, rel, d):
            name = new_name
            if not d:
                old_ext = PurePosixPath(rel).suffix
                if old_ext and PurePosixPath(name).suffix.lower() != old_ext.lower():
                    name += old_ext  # keep the extension if it was left off or changed
            parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
            return f"{parent}/{name}" if parent else name
        mapping = self.relocate([(key, is_dir)], new_rel)
        source, rel = split_key(self.cfg, key)
        return make_key(source, new_rel(source, rel, is_dir))

    def move(self, entries: list[tuple[str, bool]], dest: str) -> str:
        dest = check_folder(dest)

        def new_rel(source, rel, d):
            name = rel.rsplit("/", 1)[-1]
            return f"{dest}/{name}" if dest else name
        self.relocate(entries, new_rel)
        return dest

    def trash(self, entries: list[tuple[str, bool]]) -> str:
        """Send to the system trash (with companions); fall back to .media-notes/trash/. Returns where."""
        from send2trash import send2trash
        paths = []
        with self._write_lock:
            for key, is_dir in entries:
                source, rel, path = self._writable_target(key, is_dir)
                paths.append((source, rel, path))
                if not is_dir:
                    paths += [(source, None, p) for p, _ in self._companions(source, rel, path)]
            where = "system"
            stamp = time.strftime("%Y%m%d-%H%M%S")
            for source, rel, path in paths:
                if not path.exists():
                    continue
                try:
                    send2trash(str(path))
                except Exception:
                    where = "app"
                    rel_here = path.relative_to(self.cfg.sources[source].path).as_posix() \
                        if path.is_relative_to(self.cfg.sources[source].path) else path.name
                    dst = self.cfg.data_dir / "trash" / stamp / source / rel_here
                    n = 2
                    while dst.exists():
                        dst = dst.with_name(f"{dst.name}.{n}")
                        n += 1
                    move_path(path, dst)
        if any(d for _, d in entries):
            self.scan()
        else:
            self.refresh([k for k, _ in entries])
        return where

    # -- writes (tags and collections)

    def note_target(self, row) -> tuple[Path, str]:
        """(file to write, key to re-index) for an item's tags: the page itself or the media's sidecar."""
        src = self.cfg.sources[row["source"]]
        if row["kind"] in ("page", "collection"):
            if not src.writable:
                raise WriteError(f"The {src.name} source is read-only.")
            return src.path / row["relpath"], row_key(row)
        if row["sidecar_relpath"]:
            sc_src, sc_rel = split_key(self.cfg, row["sidecar_relpath"])
        elif src.writable:
            sc_src, sc_rel = row["source"], row["relpath"] + ".md"
        else:
            sc_src, sc_rel = "main", f"{SIDECAR_DIR}/{row['source']}/{row['relpath']}.md"
        return self.cfg.sources[sc_src].path / sc_rel, row_key(row)

    def _must(self, key: str):
        row = self.item(key)
        if row is None or not safe_path(self.cfg, key):
            raise WriteError("That item no longer exists. Try Rescan.")
        return row

    def set_tag(self, key: str, tag: str, add: bool):
        row = self._must(key)
        tag = clean_tag(tag)
        path, refresh_key = self.note_target(row)

        def change(meta):
            tags = raw_list(meta.get("tags"))
            keep = [t for t in tags if norm_tags([t]) != [tag]]
            if add and len(keep) == len(tags):
                meta["tags"] = tags + [tag]
            elif not add and len(keep) != len(tags):
                if keep:
                    meta["tags"] = keep
                else:
                    meta.pop("tags", None)
        with self._write_lock:
            edit_frontmatter(path, change)
            self.refresh([refresh_key])

    def picked_in(self, col_row, key: str) -> bool:
        meta = json.loads(col_row["meta_json"] or "{}")
        own = row_key(col_row)
        return any(self.resolver.resolve(str(e).strip().removeprefix("[[").removesuffix("]]"), own) == key
                   for e in raw_list(meta.get("items")))

    def set_in_collection(self, key: str, col_key: str, add: bool):
        self._must(key)
        col = self.item(col_key)
        if col is None or col["kind"] != "collection":
            raise WriteError("That collection no longer exists.")
        if not self.cfg.sources[col["source"]].writable:
            raise WriteError(f"The {col['source']} source is read-only.")
        own = row_key(col)

        def change(meta):
            items = raw_list(meta.get("items"))
            keep = [e for e in items if self.resolver.resolve(
                str(e).strip().removeprefix("[[").removesuffix("]]"), own) != key]
            if add and len(keep) == len(items):
                meta["items"] = items + [key]
            elif not add and len(keep) != len(items):
                meta["items"] = keep
        with self._write_lock:
            edit_frontmatter(self.cfg.sources[col["source"]].path / col["relpath"], change)
            self.refresh([own])

    def create_collection(self, name: str, query: dict | None = None, body: str = "") -> str:
        name = re.sub(r"\s+", " ", str(name)).strip()[:80]
        if not name:
            raise WriteError("Give the new collection a name.")
        base = slugify(name)
        with self._write_lock:
            n, rel = 1, f"collections/{base}.md"
            while (self.cfg.root / rel).exists():
                n += 1
                rel = f"collections/{base}-{n}.md"
            meta = {"title": name, "type": "collection"}
            meta.update({"query": query} if query else {"items": []})
            atomic_write(self.cfg.root / rel, "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
                         + "---\n" + body)
            self.refresh([rel])
        return rel

    # -- queries

    def item(self, key: str):
        source, rel = split_key(self.cfg, key)
        return self.conn().execute("SELECT * FROM items WHERE source=? AND relpath=?", (source, rel)).fetchone()

    def items_by_ids(self, ids: list[int]) -> list:
        if not ids:
            return []
        rows = self.conn().execute(f"SELECT * FROM items WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        by_id = {r["id"]: r for r in rows}
        return [by_id[i] for i in ids if i in by_id]

    def tags_of(self, item_id: int) -> list[str]:
        return [r[0] for r in self.conn().execute("SELECT tag FROM tags WHERE item_id=? ORDER BY tag", (item_id,))]

    def backlinks(self, item_id: int) -> list:
        return self.conn().execute(
            "SELECT DISTINCT i.* FROM links l JOIN items i ON i.id=l.src_id WHERE l.dst_id=? AND l.src_id!=?"
            " ORDER BY i.title", (item_id, item_id)).fetchall()

    def tag_filter_sql(self, tags: list[str]) -> tuple[str, list]:
        sql, args = "", []
        for t in tags:
            sql += " AND i.id IN (SELECT item_id FROM tags WHERE tag=? OR tag LIKE ? ESCAPE '\\')"
            args += [t, t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"]
        return sql, args

    def query(self, tags: list[str] = (), kinds: list[str] = (), limit: int | None = None,
              order: str = "i.source, i.relpath") -> list:
        sql, args = self.tag_filter_sql(list(tags))
        if kinds:
            sql += f" AND i.kind IN ({','.join('?' * len(kinds))})"
            args += list(kinds)
        sql = f"SELECT i.* FROM items i WHERE 1=1{sql} ORDER BY {order}"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return self.conn().execute(sql, args).fetchall()

    def collection_members(self, row) -> list[tuple[object, str]]:
        """Hand-picked `items` in order, then `query` matches. Returns [(row|None, label)]."""
        meta = json.loads(row["meta_json"] or "{}")
        own_key = make_key(row["source"], row["relpath"])
        out, seen = [], {row["id"]}
        picked = meta.get("items") or []
        for entry in picked if isinstance(picked, list) else [picked]:
            label = str(entry).strip().removeprefix("[[").removesuffix("]]")
            hit = self.resolver.get(self.resolver.resolve(label, own_key))
            if hit is None:
                out.append((None, label))
            elif hit.id not in seen:
                seen.add(hit.id)
                out.append((hit.id, label))
        q = meta.get("query")
        if isinstance(q, dict):
            tags = norm_tags(q.get("tags"))
            kinds = q.get("kind") or []
            kinds = [str(k).lower() for k in (kinds if isinstance(kinds, list) else [kinds])]
            name = str(q.get("name") or "").strip()
            try:
                days = float(q["days"]) if q.get("days") not in (None, "") else None
            except (TypeError, ValueError):
                days = None
            if tags or kinds or name or days is not None:
                since = time.time() - days * 86400 if days is not None else None
                hits = [r for r in self.query(tags, kinds)
                        if r["kind"] != "collection"
                        and (not name or text_matches(name, basename(r), r["title"]))
                        and (since is None or (r["mtime"] or 0) >= since)]
                sort = q.get("sort") if q.get("sort") in SORTS else ""
                if sort:
                    hits = [dict(r) for r in hits]
                    if sort.startswith("tags"):
                        for h in hits:
                            h["tags"] = self.tags_of(h["id"])
                    hits = sort_rows(hits, sort)
                for r in hits:
                    if r["id"] not in seen:
                        seen.add(r["id"])
                        out.append((r["id"], r["title"]))
        rows = {r["id"]: r for r in self.items_by_ids([i for i, _ in out if i is not None])}
        return [(rows.get(i) if i is not None else None, label) for i, label in out]

    def collections_containing(self, item_id: int) -> list:
        return [c for c in self.query(kinds=["collection"], order="i.title")
                if any(r is not None and r["id"] == item_id for r, _ in self.collection_members(c))]

    def search(self, q: str, kind: str = "", tag: str = "", limit: int = 200) -> list[dict]:
        """Best matches first, as dicts with `tags`, media info (m_*) and a text snippet (`snip`)."""
        words = re.findall(r"\w+", q)
        tsql, targs = self.tag_filter_sql(norm_tags(tag))
        ksql, kargs = (" AND i.kind=?", [kind]) if kind in ALL_KINDS else ("", [])
        cols = ("i.*, (SELECT group_concat(tag, char(31)) FROM tags t WHERE t.item_id=i.id) AS tagstr,"
                " m.width AS m_width, m.height AS m_height, m.duration AS m_duration")
        info = (" LEFT JOIN media_info m ON m.source=i.source AND m.relpath=i.relpath"
                " AND m.sig = i.size || ':' || i.mtime")
        if words:
            match = " ".join('"' + w.replace('"', '""') + '"*' for w in words)
            found = self.conn().execute(
                f"SELECT {cols}, snippet(items_fts, 1, char(2), char(3), '…', 14) AS snip FROM items_fts f"
                f" JOIN items i ON i.id=f.rowid{info} WHERE items_fts MATCH ?{tsql}{ksql}"
                f" ORDER BY bm25(items_fts, 5.0, 1.0, 2.0) LIMIT {limit}", [match] + targs + kargs)
        elif tsql or ksql:
            found = self.conn().execute(f"SELECT {cols}, '' AS snip FROM items i{info} WHERE 1=1{tsql}{ksql}"
                                        f" ORDER BY i.title LIMIT {limit}", targs + kargs)
        else:
            return []
        out = []
        for r in found:
            d = dict(r)
            d["tags"] = sorted(d.pop("tagstr").split("\x1f")) if d["tagstr"] else []
            out.append(d)
        return out

    # -- thumbnails

    def thumbnail(self, key: str) -> Path | None:
        """Return a cached JPEG thumbnail path, generating it if needed. None means use an icon."""
        sp = safe_path(self.cfg, key)
        if not sp:
            return None
        kind = EXT_KIND.get(PurePosixPath(sp[1]).suffix.lower())
        if kind not in ("image", "video") or (kind == "video" and not self.ffmpeg):
            return None
        st = sp[2].stat()
        name = hashlib.sha1(f"{key}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()
        out, fail = self.thumb_dir / f"{name}.jpg", self.thumb_dir / f"{name}.fail"
        if out.exists():
            return out
        if fail.exists():
            return None
        tmp = self.thumb_dir / f"{name}.{os.getpid()}.{threading.get_ident()}.tmp.jpg"
        try:
            if kind == "image":
                make_image_thumb(sp[2], tmp)
            else:
                make_video_thumb(self.ffmpeg, sp[2], tmp)
            os.replace(tmp, out)
            return out
        except Exception:
            tmp.unlink(missing_ok=True)
            fail.touch()
            return None


def make_image_thumb(src: Path, dst: Path):
    from PIL import Image, ImageOps
    with Image.open(src) as im:
        im.draft("RGB", (THUMB_SIZE[0] * 2, THUMB_SIZE[1] * 2))  # fast JPEG decode on the Pi
        im = ImageOps.exif_transpose(im)
        im.thumbnail(THUMB_SIZE)
        if im.mode not in ("RGB", "L"):
            bg = Image.new("RGB", im.size, (128, 128, 128))
            im = im.convert("RGBA")
            bg.paste(im, mask=im.split()[-1])
            im = bg
        im.save(dst, "JPEG", quality=80)


def probe_image(path: Path) -> dict:
    """Width and height from the file header, swapped if EXIF says the photo is turned on its side."""
    from PIL import Image
    with Image.open(path) as im:
        w, h = im.size
        try:
            if im.getexif().get(274) in (5, 6, 7, 8):
                w, h = h, w
        except Exception:
            pass
        return {"width": w, "height": h, "codec": (im.format or "").lower() or None}


def probe_av(ffprobe: str, path: Path, timeout: float = 60) -> dict | None:
    """Width, height, duration and codec via ffprobe; None if it can't read the file."""
    out = subprocess.run([ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                         capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, check=False)
    if out.returncode != 0:
        return None
    data = json.loads(out.stdout or b"{}")
    streams = data.get("streams") or []
    v = next((st for st in streams if st.get("codec_type") == "video"
              and not (st.get("disposition") or {}).get("attached_pic")), None)
    a = next((st for st in streams if st.get("codec_type") == "audio"), None)
    info: dict = {}
    try:
        info["duration"] = round(float((data.get("format") or {}).get("duration")), 2)
    except (TypeError, ValueError):
        pass
    if v:
        w, h = v.get("width"), v.get("height")
        rot = (v.get("tags") or {}).get("rotate") or next(
            (sd.get("rotation") for sd in v.get("side_data_list") or [] if "rotation" in sd), 0)
        try:
            if w and h and abs(int(float(rot))) % 180 == 90:
                w, h = h, w
        except (TypeError, ValueError):
            pass
        info.update(width=w, height=h, codec=v.get("codec_name"))
    elif a:
        info["codec"] = a.get("codec_name")
    return info


def res_label(width, height) -> str:
    """4K, 1080p, 720p … from the shorter side, so portrait phone videos read the same."""
    if not width or not height:
        return ""
    short = min(width, height)
    return "4K" if short >= 2000 else "1440p" if short >= 1400 else f"{short}p"


def duration_label(sec) -> str:
    if not sec:
        return ""
    sec = int(round(sec))
    h, rest = divmod(sec, 3600)
    m, s_ = divmod(rest, 60)
    return f"{h}:{m:02d}:{s_:02d}" if h else f"{m}:{s_:02d}"


def make_video_thumb(ffmpeg: str, src: Path, dst: Path):
    for seek in ("2", "0"):
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", seek, "-i", str(src),
                        "-frames:v", "1", "-vf", f"scale={THUMB_SIZE[0]}:-2", "-f", "image2", str(dst)],
                       check=False, timeout=60, stdin=subprocess.DEVNULL, capture_output=True)
        if dst.exists() and dst.stat().st_size > 0:
            return
    raise RuntimeError("ffmpeg produced no frame")


# ---------------------------------------------------------------- UI helpers

ICONS = {
    "video": '<path d="M4 6h11v12H4z"/><path d="M15 10l5-3v10l-5-3z"/>',
    "image": '<rect x="3" y="5" width="18" height="14" rx="2"/><circle cx="9" cy="10" r="2"/><path d="M21 17l-6-6-8 8"/>',
    "audio": '<path d="M9 18V6l10-2v12"/><circle cx="7" cy="18" r="2"/><circle cx="17" cy="16" r="2"/>',
    "page": '<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4M9 12h6M9 16h6"/>',
    "collection": '<rect x="3" y="3" width="8" height="8"/><rect x="13" y="3" width="8" height="8"/>'
                  '<rect x="3" y="13" width="8" height="8"/><rect x="13" y="13" width="8" height="8"/>',
    "folder": '<path d="M3 6h6l2 2h10v11H3z"/>',
}


def icon_svg(kind: str) -> str:
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#888"'
            f' stroke-width="1.5" stroke-linejoin="round">{ICONS.get(kind, ICONS["page"])}</svg>')


def qk(key: str) -> str:
    return quote(key, safe="/:")


def row_key(row) -> str:
    return make_key(row["source"], row["relpath"])


def href_for(key: str, kind: str) -> str:
    prefix = {"page": "/page/", "collection": "/collection/"}.get(kind, "/item/")
    return prefix + qk(key)


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


CSS = """
:root{color-scheme:light dark;--bg:#fafafa;--fg:#1d1d1f;--mut:#6b6b70;--card:#fff;--bd:#ddd;--acc:#0a66c2;--bad:#c0392b}
@media (prefers-color-scheme:dark){:root{--bg:#121214;--fg:#e8e8ea;--mut:#9a9aa2;--card:#1d1d21;--bd:#333;--acc:#6cb4ff;--bad:#ff7b6b}}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
header{padding:.6rem 0;border-bottom:1px solid var(--bd);background:var(--card);position:sticky;top:0;z-index:5}
header .hwrap{max-width:1100px;margin:0 auto;padding:0 1rem;display:flex;flex-wrap:wrap;gap:.5rem 1.2rem;align-items:center}
header .brand{font-weight:700;color:var(--fg)}header nav{display:flex;gap:.9rem;flex-wrap:wrap}
.searchbtn{margin-left:auto;display:inline-flex;align-items:center;gap:.5rem;padding:.3rem .7rem;border:1px solid var(--bd);border-radius:6px;background:var(--bg);color:var(--mut);min-width:9rem;justify-content:space-between}
.searchbtn:hover{text-decoration:none;border-color:var(--acc)}
kbd{font:.75rem ui-monospace,monospace;padding:.05rem .35rem;border:1px solid var(--bd);border-bottom-width:2px;border-radius:4px;background:var(--card);color:var(--mut)}
dialog#palette{width:min(42rem,94vw);max-height:80vh;margin:10vh auto auto;padding:0;border:1px solid var(--bd);border-radius:10px;background:var(--card);color:var(--fg);box-shadow:0 20px 50px rgba(0,0,0,.35);display:none;flex-direction:column}
dialog#palette[open]{display:flex}dialog#palette::backdrop{background:rgba(0,0,0,.45)}
#palette form{border-bottom:1px solid var(--bd)}#palette input{width:100%;border:0;border-radius:0;padding:.9rem 1rem;font-size:1.1rem;background:transparent;outline:none}
#pres{overflow:auto}#pres ul{list-style:none;margin:0;padding:.3rem}#pres p{margin:.6rem 1rem}
#pres a.hit{display:block;padding:.45rem .7rem;border-radius:6px;color:var(--fg)}#pres a.hit:hover,#pres a.hit.act{background:var(--bg);text-decoration:none;outline:2px solid var(--acc)}
#pres a.hit small{color:var(--mut)}#pres .sn{font-size:.85rem;color:var(--mut);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#pres a.all{display:block;padding:.5rem 1rem;border-top:1px solid var(--bd)}
#palette .keys{display:flex;gap:1rem;padding:.4rem 1rem;border-top:1px solid var(--bd);font-size:.8rem;color:var(--mut)}
@media (max-width:620px){#palette .keys{display:none}dialog#palette{margin-top:4vh}.searchbtn{min-width:0}}
input[type=search],select{font:inherit;padding:.35rem .6rem;border:1px solid var(--bd);border-radius:6px;background:var(--bg);color:var(--fg)}
input[type=search]{width:min(16rem,100%)}
main{max-width:1100px;margin:0 auto;padding:1rem}h1{font-size:1.6rem;margin:.3rem 0 .8rem;overflow-wrap:anywhere}h2{font-size:1.15rem;margin:1.5rem 0 .6rem}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:.8rem;padding:0;margin:0;list-style:none}
.card{display:block;background:var(--card);border:1px solid var(--bd);border-radius:8px;overflow:hidden;color:var(--fg)}
.card:focus{outline:3px solid var(--acc);outline-offset:1px}.card:hover{text-decoration:none;border-color:var(--acc)}
.card .th{aspect-ratio:16/10;background:var(--bg);display:flex;align-items:center;justify-content:center}
.card .th img{width:100%;height:100%;object-fit:cover}.card .th img.icon{width:40%;height:40%;object-fit:contain}
.card .cap{padding:.35rem .5rem;font-size:.85rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.card.broken{border-style:dashed;color:var(--bad)}
.titlebar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.5rem}
.seg{display:inline-flex;border:1px solid var(--bd);border-radius:6px;overflow:hidden}
.seg a{padding:.25rem .8rem;color:var(--fg);background:var(--card)}.seg a+a{border-left:1px solid var(--bd)}
.seg a.on{background:var(--acc);color:var(--bg)}.seg a:hover{text-decoration:none}
.folders{display:grid;grid-template-columns:repeat(auto-fill,minmax(155px,1fr));gap:.4rem;padding:0;margin:0;list-style:none}
.folders a{display:flex;align-items:center;gap:.5rem;padding:.4rem .6rem;border:1px solid var(--bd);border-radius:6px;background:var(--card);color:var(--fg);min-width:0}
.folders a span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.folders img{width:20px;height:20px;flex:none}
.folders a:hover,.rows a:hover{text-decoration:none;border-color:var(--acc)}.folders a:focus,.rows a:focus{outline:3px solid var(--acc);outline-offset:1px}
.files.grid{grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:.6rem}
.grid.sized{grid-template-columns:repeat(auto-fill,minmax(min(var(--thumb,130px),100%),1fr))}
.seg button{font:inherit;min-width:2.4rem;padding:.25rem .7rem;border:0;background:var(--card);color:var(--fg);cursor:pointer}
.seg button+button{border-left:1px solid var(--bd)}.seg button:disabled{color:var(--mut);opacity:.45;cursor:default}
.bar>p{margin:0}.media{position:relative}
dialog#help{width:min(44rem,94vw);padding:0;border:1px solid var(--bd);border-radius:10px;background:var(--card);color:var(--fg);box-shadow:0 20px 50px rgba(0,0,0,.35)}dialog#help::backdrop{background:rgba(0,0,0,.45)}
#help .inner{padding:1rem 1.3rem 1.3rem}#help h2{margin:0}#help .cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(17rem,100%),1fr));gap:1rem 2rem;margin-top:.8rem}#help section h2{font-size:1rem;color:var(--mut)}
#help ul{list-style:none;margin:.4rem 0 0;padding:0}#help li{display:grid;grid-template-columns:7rem 1fr;gap:.6rem;padding:.25rem 0}#help kbd{font-size:.85rem;margin-right:.25rem}
.pnote{position:absolute;top:1rem;left:50%;transform:translateX(-50%);padding:.3rem .9rem;border-radius:999px;background:rgba(0,0,0,.75);color:#fff;font-weight:600;pointer-events:none;opacity:0;transition:opacity .2s}.pnote.show{opacity:1}
.switch{display:inline-flex;gap:.4rem;align-items:center;min-height:2rem;cursor:pointer}.switch input{width:1.1rem;height:1.1rem;accent-color:var(--acc)}
.rows{list-style:none;padding:0;margin:0;border:1px solid var(--bd);border-radius:8px;overflow:hidden;background:var(--card)}
.rows li+li{border-top:1px solid var(--bd)}
.rows a,.rows .head{display:grid;grid-template-columns:56px minmax(0,1fr) 7.5rem minmax(0,10rem) 5.5rem 6.5rem;gap:.7rem;align-items:center;padding:.3rem .6rem;color:var(--fg);border:1px solid transparent}
.rows .head{padding-top:.4rem;padding-bottom:.4rem;background:var(--bg);font-size:.85rem}.rows .head a{display:inline;padding:0;border:0;color:var(--acc)}
.rows .head .on{font-weight:600}.rows .num{text-align:right}.rows .ty{font-size:.85rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.rows .ty small{font-size:.72rem;letter-spacing:.02em}.rows .tg{font-size:.8rem;color:var(--acc);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.rows .sub{display:block;font-size:.75rem;color:var(--mut);overflow:hidden;text-overflow:ellipsis}
.tools{display:flex;flex-wrap:wrap;gap:.5rem;align-items:center;margin:.2rem 0 .6rem}.tools input[type=search]{flex:1 1 14rem;width:auto}
.bar{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center;justify-content:space-between;margin-bottom:.4rem}
.chips{display:flex;flex-wrap:wrap;gap:.35rem;align-items:center}.chip{padding:.1rem .65rem;border:1px solid var(--bd);border-radius:999px;background:var(--card);color:var(--fg);font-size:.85rem}
.chip.on{background:var(--acc);color:var(--bg);border-color:var(--acc)}.chip:hover{text-decoration:none;border-color:var(--acc)}
.form{display:grid;gap:.7rem;max-width:40rem}.form label{display:grid;gap:.2rem}.form input:not([type=checkbox]),.form select{font:inherit;padding:.35rem .6rem;border:1px solid var(--bd);border-radius:6px;background:var(--bg);color:var(--fg)}
.form fieldset{border:1px solid var(--bd);border-radius:6px;display:flex;flex-wrap:wrap;gap:.3rem 1rem}.form .inline{display:flex;gap:.4rem;align-items:center}
.form .pair{display:grid;grid-template-columns:1fr 1fr;gap:.7rem}.saved{list-style:none;padding:0}.saved li{display:flex;flex-wrap:wrap;gap:.3rem 1rem;align-items:baseline;padding:.5rem 0;border-bottom:1px solid var(--bd)}
.saved form{display:inline}.linkbtn{font:inherit;background:none;border:0;color:var(--bad);cursor:pointer;padding:0}
.rows .th{width:56px;aspect-ratio:16/10;background:var(--bg);border-radius:4px;overflow:hidden;display:flex;align-items:center;justify-content:center}
.rows .th img{width:100%;height:100%;object-fit:cover}.rows .th img.icon{width:60%;height:60%;object-fit:contain}
.rows .name{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.rows .meta{font-size:.8rem;color:var(--mut);white-space:nowrap}
@media (max-width:620px){.rows .tg,.rows .ty,.rows .num,.rows .head .c{display:none}.rows a,.rows .head{grid-template-columns:56px minmax(0,1fr)}}
.panel{margin:.8rem 0;display:grid;gap:.5rem}.panel h2{margin:.2rem 0 0;font-size:1rem}
.edit{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center;padding:0;margin:0;list-style:none}
.edit li{display:inline-flex;align-items:center;border:1px solid var(--bd);border-radius:999px;background:var(--card);overflow:hidden}
.edit li a{padding:.2rem .3rem .2rem .7rem}.edit li span.q{padding:.2rem .7rem .2rem .3rem;font-size:.75rem;color:var(--mut)}
.edit li button{font:inherit;border:0;background:none;color:var(--mut);cursor:pointer;padding:.2rem .6rem .2rem .35rem;font-size:1rem;line-height:1}
.edit li button:hover{color:var(--bad)}.edit li.solo a{padding-right:.7rem}
.addform{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center}.addform input,.addform select{font:inherit;padding:.3rem .6rem;border:1px solid var(--bd);border-radius:6px;background:var(--bg);color:var(--fg)}
.addform input{width:12rem}.err{color:var(--bad);margin:0}.ok{color:var(--mut);margin:0;font-size:.85rem}
.btn.on{background:var(--acc);color:var(--bg);border-color:var(--acc)}a.btn:hover{text-decoration:none}
.btn.danger{color:var(--bad);border-color:var(--bad)}.btn:disabled{opacity:.45;cursor:not-allowed}
.flash{padding:.5rem .8rem;border-radius:6px;background:var(--card);border:1px solid var(--bd);margin:.3rem 0 .8rem}
.flash.err{border-left:4px solid var(--bad)}.flash.ok{border-left:4px solid #2e9d5b;color:var(--fg);font-size:1rem}
.managebar{position:fixed;left:0;right:0;bottom:0;z-index:6;background:var(--card);border-top:1px solid var(--bd);box-shadow:0 -6px 20px rgba(0,0,0,.12);
  display:flex;flex-wrap:wrap;gap:.5rem .9rem;align-items:center;justify-content:center;padding:.6rem 1rem}
.managebar .count{font-weight:600;min-width:7rem}.managebar .grp,.manage1 .grp{display:flex;gap:.3rem}
.managebar input,.manage1 input{font:inherit;font-size:1rem;min-height:2.5rem;padding:.4rem .7rem;border:1px solid var(--bd);border-radius:6px;background:var(--bg);color:var(--fg);flex:1;min-width:0}
.managebar .grp,.manage1 .grp{flex:1 1 12rem;max-width:20rem}.managebar .grp.ren{flex:5 1 30rem;max-width:60rem}.manage1 .grp.ren{flex-basis:100%;max-width:none}
.managebar .grp .btn,.manage1 .grp .btn{flex:none}
@media (max-width:640px){.managebar .grp,.manage1 .grp{flex-basis:100%;max-width:none}}
body:has(.managebar) main{padding-bottom:8rem}
.manage1{display:flex;flex-wrap:wrap;gap:.5rem .9rem;align-items:center}
details.manage{margin:1.5rem 0;border:1px solid var(--bd);border-radius:8px;padding:.5rem .9rem;background:var(--card)}
details.manage summary{cursor:pointer;font-weight:600}
.pickbox{display:flex;align-items:center;justify-content:center;cursor:pointer;min-height:2.2rem}.pickbox input{width:1.1rem;height:1.1rem;cursor:pointer}
.rows.picking li{display:grid;grid-template-columns:2.4rem minmax(0,1fr);align-items:center}
.folders.picking li{display:flex;align-items:center;gap:.2rem}.folders.picking li a{flex:1}
li:has(input.pick:checked) > a{background:color-mix(in srgb,var(--acc) 12%,var(--card))}
progress{width:min(30rem,100%);height:.8rem}
.mut,small{color:var(--mut)}.crumbs{display:flex;flex-wrap:wrap;align-items:center;gap:.25rem .15rem;margin:.2rem 0 .8rem;font-size:1.05rem;line-height:1.3}
.crumbs a,.crumbs .cur{display:inline-flex;align-items:center;min-height:2.5rem;padding:.35rem .75rem;border-radius:8px;overflow-wrap:anywhere}
.crumbs a{color:var(--acc);font-weight:500}.crumbs a:hover{background:var(--card);text-decoration:none;box-shadow:inset 0 0 0 1px var(--bd)}
.crumbs .cur{font-weight:650;color:var(--fg)}.crumbs .sep{color:var(--mut);font-size:1.2rem;padding:0 .1rem}
.crumbrow{display:flex;flex-wrap:wrap;align-items:flex-start;justify-content:space-between;gap:.4rem}.crumbrow .crumbs{flex:1 1 auto}
.reidx{margin:.2rem 0 .8rem}.reidx .btn{min-height:2.5rem}
.crumbs a.up{border:1px solid var(--bd);background:var(--card);color:var(--fg);margin-right:.4rem}.crumbs a.up:hover{border-color:var(--acc)}
.tags{display:flex;flex-wrap:wrap;gap:.35rem;padding:0;margin:.4rem 0;list-style:none}
a.tag{display:inline-block;padding:.05rem .5rem;border-radius:999px;border:1px solid var(--bd);font-size:.85rem;background:var(--card)}
.cloud a.tag{margin:.15rem}
.media{background:#000;border-radius:8px;overflow:hidden;text-align:center}.media video,.media img{max-width:100%;max-height:75vh;display:block;margin:0 auto}
.media audio{width:100%;background:var(--card)}
.note{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:.2rem 1rem;margin-top:1rem;overflow-wrap:anywhere}
.note img,.note video{display:block;max-width:100%;max-height:60vh;margin:.5rem 0;border-radius:6px}.note audio{width:100%}
.note pre{overflow:auto;background:var(--bg);padding:.6rem;border-radius:6px}.note table{border-collapse:collapse}.note td,.note th{border:1px solid var(--bd);padding:.2rem .5rem}
.broken{color:var(--bad);text-decoration:line-through dotted;cursor:help}
a.linkcard{display:block;border:1px solid var(--bd);border-left:4px solid var(--acc);border-radius:6px;padding:.4rem .7rem;margin:.4rem 0;color:var(--fg);background:var(--bg)}
.hint{background:var(--card);border:1px solid var(--bd);border-left:4px solid #e0a000;padding:.4rem .7rem;border-radius:6px;margin:.6rem 0}
.row{display:flex;flex-wrap:wrap;gap:.6rem;align-items:center}.btn{font:inherit;padding:.3rem .8rem;border:1px solid var(--bd);border-radius:6px;background:var(--card);color:var(--fg);cursor:pointer}
mark{background:#ffe066;color:#000;border-radius:2px}
.pager{display:flex;justify-content:space-between;margin:.6rem 0}
"""

JS = """
const SIZES = [90, 130, 180, 240, 320];  // smallest thumbnail width per step; the default is step 1
function thumbSize(change) {
  const saved = document.cookie.match(/(?:^|; )mn_thumb=(\\d)/);
  let i = Math.min(saved ? +saved[1] : 1, SIZES.length - 1);
  if (change) {
    i = Math.max(0, Math.min(SIZES.length - 1, i + change));
    document.cookie = 'mn_thumb=' + i + '; path=/; max-age=31536000; samesite=lax';
  }
  document.documentElement.style.setProperty('--thumb', SIZES[i] + 'px');
  document.querySelectorAll('[data-size]').forEach(b => { b.disabled = +b.dataset.size < 0 ? i === 0 : i === SIZES.length - 1; });
}
thumbSize(0);  // runs in the head, so the grid never draws at the wrong size first
document.addEventListener('DOMContentLoaded', () => thumbSize(0));
document.addEventListener('htmx:afterSettle', () => thumbSize(0));
document.addEventListener('click', e => {
  const b = e.target.closest && e.target.closest('[data-size]');
  if (b) thumbSize(+b.dataset.size);
});
function manageUpdate() {
  const f = document.getElementById('manage'); if (!f) return;
  const picked = [...document.querySelectorAll('input.pick:checked')], n = picked.length;
  const c = f.querySelector('[data-count]'); if (c) c.textContent = n ? n + ' selected' : 'Nothing selected';
  f.querySelectorAll('[data-needs]').forEach(b => { b.disabled = b.dataset.needs === '1' ? n !== 1 : n < 1; });
  const name = f.querySelector('input.mname');
  if (name && !name.dataset.touched) name.value = n === 1 ? picked[0].dataset.name : '';
  const all = document.getElementById('pickall');
  if (all) all.checked = n > 0 && n === document.querySelectorAll('input.pick').length;
}
document.addEventListener('change', e => {
  if (e.target.id === 'pickall') document.querySelectorAll('input.pick').forEach(b => { b.checked = e.target.checked; });
  if (e.target.matches('input.pick, #pickall')) manageUpdate();
});
document.addEventListener('input', e => { if (e.target.matches('input.mname')) e.target.dataset.touched = '1'; });
document.addEventListener('DOMContentLoaded', () => {  // resolution and length from the player, if the server had none
  const out = document.getElementById('playerinfo'), v = document.querySelector('.media video');
  if (!out || !v) return;
  const show = () => {
    const w = v.videoWidth, h = v.videoHeight, short = Math.min(w, h);
    if (!w || !h) return;
    const bits = [w + '×' + h, short >= 2000 ? '4K' : short >= 1400 ? '1440p' : short + 'p'];
    if (isFinite(v.duration)) {
      const t = Math.round(v.duration), hh = Math.floor(t / 3600), mm = Math.floor(t % 3600 / 60), ss = String(t % 60).padStart(2, '0');
      bits.push(hh ? hh + ':' + String(mm).padStart(2, '0') + ':' + ss : mm + ':' + ss);
    }
    out.textContent = bits.join(' · ') + ' · ';
  };
  v.readyState >= 1 ? show() : v.addEventListener('loadedmetadata', show);
});
document.addEventListener('DOMContentLoaded', () => {  // autoplay, if it's on in Settings
  const v = document.querySelector('.media video[data-autoplay]');
  if (v) v.play().catch(err => {
    // browsers may refuse sound until you've clicked something on the site: start muted instead
    if (err.name === 'NotAllowedError') { v.muted = true; v.play().catch(() => {}); }
  });
});
document.addEventListener('change', e => {  // "Start muted" also applies to the video you're watching
  const v = document.querySelector('.media video');
  if (v && e.target.name === 'start_muted') { v.muted = e.target.checked; playerNote(v.muted ? 'Muted' : 'Sound on'); }
});
const SPEEDS = [0.25, 0.5, 0.75, 1, 1.25, 1.5, 1.75, 2];
function playerNote(text) {  // a brief label over the player
  const box = document.querySelector('.media'); if (!box) return;
  let n = box.querySelector('.pnote');
  if (!n) { n = document.createElement('div'); n.className = 'pnote'; n.setAttribute('role', 'status'); box.append(n); }
  n.textContent = text; n.classList.add('show');
  clearTimeout(playerNote.t); playerNote.t = setTimeout(() => n.classList.remove('show'), 900);
}
function toggleFullscreen(v) {
  if (document.fullscreenElement) document.exitFullscreen();
  else if (v.requestFullscreen) v.requestFullscreen().catch(() => {});
  else if (v.webkitEnterFullscreen) v.webkitEnterFullscreen();  // iPhone and iPad
}
function toggleSubtitles(v) {
  const all = [...v.textTracks], on = all.find(t => t.mode === 'showing');
  if (!all.length) { playerNote('No subtitles'); return; }
  if (on) { v.lastTrack = on; on.mode = 'disabled'; } else (v.lastTrack || all[0]).mode = 'showing';
  playerNote(on ? 'Subtitles off' : 'Subtitles on');
}
document.addEventListener('keydown', e => {  // player keys, and ? for the list of shortcuts
  const v = document.querySelector('.media video, .media audio'), t = e.target, help = document.getElementById('help');
  if (e.altKey || e.ctrlKey || e.metaKey) return;
  if (t.matches && t.matches('input:not([type=checkbox]),textarea,select,[contenteditable]')) return;
  if (e.key === '?' && help) {
    e.preventDefault();
    if (help.open) help.close(); else if (!document.querySelector('dialog[open]')) help.showModal();
    return;
  }
  if (!v || document.querySelector('dialog[open]')) return;
  const k = e.key.toLowerCase(), film = v.tagName === 'VIDEO';
  if (k === ' ' || k === 'k') {
    // a focused button, tick box or the player itself already does something with Space
    if (k === ' ' && t.matches && t.matches('button,input,summary,video,audio')) return;
    if (!e.repeat) { if (v.paused) v.play().catch(() => {}); else v.pause(); }
  } else if (k === 'j' || k === 'l') {
    const by = k === 'j' ? -10 : 10, end = isFinite(v.duration) ? v.duration : Infinity;
    v.currentTime = Math.max(0, Math.min(end, v.currentTime + by));
    playerNote(by < 0 ? '− 10 s' : '+ 10 s');
  } else if (k === 'm') {
    if (!e.repeat) { v.muted = !v.muted; playerNote(v.muted ? 'Muted' : 'Sound on'); }
  } else if (k === 'f' && film) {
    if (!e.repeat) toggleFullscreen(v);
  } else if (k === 'c' && film) {
    if (!e.repeat) toggleSubtitles(v);
  } else if (/^[0-9]$/.test(k)) {
    if (isFinite(v.duration)) { v.currentTime = v.duration * k / 10; playerNote(k * 10 + '%'); }
  } else if (k === '<' || k === '>') {
    const next = k === '>' ? SPEEDS.find(x => x > v.playbackRate) : SPEEDS.filter(x => x < v.playbackRate).pop();
    if (next) v.playbackRate = next;
    playerNote(v.playbackRate + '×');
  } else return;
  e.preventDefault();
});
document.addEventListener('focusin', e => {  // select the name but not the extension, like a file manager
  const t = e.target;
  if (!t.matches || !t.matches('input.mname') || t.dataset.touched) return;
  const dot = t.value.lastIndexOf('.');
  setTimeout(() => t.setSelectionRange(0, dot > 0 ? dot : t.value.length), 0);
});
document.addEventListener('submit', e => {
  const b = e.submitter;
  if (b && b.value === 'delete') {
    const n = e.target.id === 'manage' ? document.querySelectorAll('input.pick:checked').length : 1;
    if (!confirm('Move ' + n + ' item' + (n === 1 ? '' : 's') + ' to the trash? You can restore them from the trash.')) e.preventDefault();
  }
});
document.addEventListener('DOMContentLoaded', manageUpdate);
document.addEventListener('htmx:afterSettle', manageUpdate);
function openPalette() {
  const d = document.getElementById('palette'), q = document.getElementById('pq');
  if (!d || d.open) return;
  d.showModal(); q.focus(); q.select();
}
document.addEventListener('click', e => {
  const b = e.target.closest && e.target.closest('#searchbtn');
  if (b) { e.preventDefault(); openPalette(); return; }
  const d = document.getElementById('palette');
  if (d && e.target === d) d.close();  // click on the backdrop
  const h = document.getElementById('help');
  if (h && (e.target === h || e.target.closest('#help .close'))) h.close();
});
document.addEventListener('keydown', e => {
  const d = document.getElementById('palette');
  if (d && d.open && e.target.id === 'pq') {
    const hits = [...d.querySelectorAll('#pres a.hit')], i = hits.findIndex(a => a.classList.contains('act'));
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (!hits.length) return;
      const j = e.key === 'ArrowDown' ? Math.min(i + 1, hits.length - 1) : Math.max(i - 1, -1);
      hits.forEach(a => a.classList.remove('act'));
      if (j >= 0) { hits[j].classList.add('act'); hits[j].scrollIntoView({block: 'nearest'}); }
    } else if (e.key === 'Enter' && i >= 0) { e.preventDefault(); location.href = hits[i].href; }
    return;
  }
  if (document.querySelector('#help[open]')) return;
  const t = e.target, typing = t.matches && t.matches('input,textarea,select,[contenteditable]');
  if ((e.key === '/' && !typing) || (e.key === 'k' && (e.ctrlKey || e.metaKey))) {
    const q = document.getElementById('q');  // the search page has its own box
    e.preventDefault();
    if (q) { q.focus(); q.select(); } else openPalette();
    return;
  }
  if (typing || e.altKey || e.ctrlKey || e.metaKey || (t.matches && t.matches('video,audio'))) return;
  if (!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(e.key)) return;
  const cards = [...document.querySelectorAll('.grid > li > a.card, .folders > li > a, .rows > li > a')];
  const i = cards.indexOf(document.activeElement);
  if (i >= 0 || (cards.length && !document.querySelector('a[rel=prev],a[rel=next]'))) {
    e.preventDefault();
    if (i < 0) { cards[0].focus(); return; }
    if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
      const c = cards[i + (e.key === 'ArrowRight' ? 1 : -1)]; if (c) c.focus(); return;
    }
    // Up/down: the nearest card in the next row above or below, closest horizontally.
    const r = cards[i].getBoundingClientRect(), down = e.key === 'ArrowDown';
    let best = null, bd = Infinity;
    for (const c of cards) {
      const q = c.getBoundingClientRect(), dy = down ? q.top - r.bottom : r.top - q.bottom;
      if (dy < -2) continue;
      const d = dy * 10000 + Math.abs(q.left - r.left);
      if (d < bd) { bd = d; best = c; }
    }
    if (best) { best.focus(); best.scrollIntoView({block: 'nearest'}); }
    return;
  }
  const rel = {ArrowLeft: 'prev', ArrowRight: 'next'}[e.key];
  const a = rel && document.querySelector('a[rel=' + rel + ']');
  if (a) { e.preventDefault(); location.href = a.href; }
});
"""


# ---------------------------------------------------------------- app

def create_app(root: str | Path, scan: bool = True, watch: bool = False, watch_delay: float = 10,
               rescan_every: float = 0) -> FastHTML:
    cfg = load_config(root)
    lib = Library(cfg)
    if scan:
        lib.scan()
    if watch:
        lib.start_watcher(watch_delay)
    if rescan_every:
        lib.start_timer(rescan_every)
    app = FastHTML(default_hdrs=False, sess_cls=None, secret_key="unused", canonical=False, title=cfg.title,
                   hdrs=(Meta(charset="utf-8"), Meta(name="viewport", content="width=device-width, initial-scale=1"),
                         Style(CSS), Script(src="/static/htmx.min.js", defer=True), Script(NotStr(JS))))
    app.state.lib = lib
    get = lambda path: app.route(path, methods=["GET"])  # noqa: E731
    not_found = lambda: Response("Not found", status_code=404, media_type="text/plain")  # noqa: E731

    def layout(title: str, *content, header_search: bool = True):
        return (Title(f"{title} · {cfg.title}"),
                Header(Div(A(cfg.title, href="/", cls="brand"),
                       Nav(A("Browse", href="/browse/"), A("Tags", href="/tags"), A("Collections", href="/collections"),
                           A("Tools", href="/tools"), A("Settings", href="/settings")),
                       A("Search ", Kbd("/"), href="/search", cls="searchbtn", id="searchbtn",
                         aria_label="Search everything (shortcut /)", aria_haspopup="dialog") if header_search else "",
                           cls="hwrap")),
                Main(*content),
                Dialog(Form(Input(type="search", name="q", id="pq", placeholder="Search titles, notes and paths",
                                  aria_label="Search everything", autocomplete="off", hx_get="/search",
                                  hx_trigger="input changed delay:200ms, search", hx_target="#pres",
                                  hx_swap="innerHTML", hx_sync="this:replace"),
                            action="/search", method="get", role="search"),
                       Div(id="pres", role="listbox", aria_label="Results"),
                       Div(Span(Kbd("↑"), Kbd("↓"), " move"), Span(Kbd("Enter"), " open"),
                           Span(Kbd("Esc"), " close"), cls="keys"),
                       id="palette", aria_label="Search"),
                help_dialog())

    def help_dialog() -> object:
        def table(title: str, rows):
            return Section(H2(title), Ul(*[Li(Span(*[Kbd(k) for k in keys]), Span(what)) for keys, what in rows]))
        return Dialog(Div(
            Div(H2("Keyboard shortcuts"), Button("Close", type="button", cls="btn close"), cls="titlebar"),
            Div(table("Video and audio", [
                    (["Space", "K"], "Play or pause"), (["J", "L"], "Back or forward 10 seconds"),
                    (["0 – 9"], "Jump to 0% – 90%"), (["<", ">"], "Slower or faster"), (["M"], "Mute"),
                    (["C"], "Subtitles"), (["F"], "Full screen")]),
                table("Everywhere", [
                    (["/"], "Search"), (["←", "→"], "Previous or next file"), (["↑", "↓", "←", "→"], "Move around a folder"),
                    (["Enter"], "Open"), (["Esc"], "Close a window"), (["?"], "Show or hide this list")]), cls="cols"),
            cls="inner"), id="help", aria_label="Keyboard shortcuts")

    def thumb(row) -> object:
        key = row_key(row)
        if row["kind"] in ("image", "video"):
            return Img(src=f"/thumb/{qk(key)}", alt="", loading="lazy")
        return Img(src=f"/icon/{row['kind']}.svg", alt="", cls="icon")

    def card(row, extra: str = "") -> object:
        key = row_key(row)
        return Li(A(Div(thumb(row), cls="th"), Div(row["title"], cls="cap", title=key),
                    href=href_for(key, row["kind"]) + extra, cls="card", data_kind=row["kind"]))

    def grid(rows, extra: str = "") -> object:
        return Ul(*[card(r, extra) for r in rows], cls="grid") if rows else P("Nothing here yet.", cls="mut")

    def size_buttons() -> object:
        """Smaller / larger thumbnails. The browser does it (see JS) and remembers it in the mn_thumb cookie."""
        return Div(Button("−", type="button", data_size="-1", aria_label="Smaller thumbnails", title="Smaller thumbnails"),
                   Button("+", type="button", data_size="1", aria_label="Larger thumbnails", title="Larger thumbnails"),
                   cls="seg size", role="group", aria_label="Thumbnail size")

    def view_toggle(view: str, url, swap: dict) -> object:
        return Div(*[A(v.title(), href=url(view=v), hx_get=url(view=v), cls="on" if v == view else "",
                       aria_current="true" if v == view else None, **swap) for v in ("list", "grid")],
                   cls="seg", role="group", aria_label="View")

    def list_head(sort: str, url, swap: dict) -> object:
        """The list view's heading row; click a heading to sort by it, again to reverse."""
        def link(fld: str, label: str, cls: str = ""):
            cur, _, d = sort.partition("-")
            nxt = f"{fld}-{('asc' if d == 'desc' else 'desc') if cur == fld else FIRST_DIR[fld]}"
            arrow = (" ↑" if d == "asc" else " ↓") if cur == fld else ""
            return Span(A(label + arrow, href=url(sort=nxt), hx_get=url(sort=nxt), cls="on" if cur == fld else "",
                          **swap), cls=cls)
        return Div(Span(), link("name", "Name"), link("type", "Type", "c"), link("tags", "Tags", "c"),
                   link("size", "Size", "c num"), link("date", "Modified", "c num"), cls="head")

    def tag_list(tags):
        return Ul(*[Li(A(f"#{t}", href=tag_url(t), cls="tag")) for t in tags], cls="tags") if tags else ""

    def render_md(body: str, from_key: str) -> NotStr:
        res = lib.resolver

        def render_wikilink(meta: dict) -> str:
            m = WIKI_RE.match(meta["inner"])
            target = (m.group("target") if m else meta["inner"]).strip()
            alias = (m.group("alias") if m else None) or None
            hit = res.get(res.resolve(target, from_key)) if target else None
            label = html.escape(alias or (hit.title if hit and not meta["embed"] else target) or meta["inner"])
            if hit is None:
                raw = ("!" if meta["embed"] else "") + f"[[{meta['inner']}]]"
                return f'<span class="broken" title="Unresolved link">{html.escape(raw)}</span>'
            href, src = href_for(hit.key, hit.kind), "/raw/" + qk(hit.key)
            if not meta["embed"]:
                return f'<a class="wl" href="{href}">{label}</a>'
            if hit.kind == "image":
                width = f' width="{int(alias)}"' if alias and alias.isdigit() else ""
                return f'<a href="{href}"><img src="{src}" alt="{html.escape(hit.title)}" loading="lazy"{width}></a>'
            if hit.kind == "video":
                return f'<video controls preload="metadata" src="{src}"></video>'
            if hit.kind == "audio":
                return f'<audio controls preload="metadata" src="{src}"></audio>'
            return f'<a class="linkcard" href="{href}"><strong>{html.escape(hit.title)}</strong><br><small>{html.escape(hit.key)}</small></a>'

        return NotStr(MD.render(body, {"render_wikilink": render_wikilink}))

    def cross_site(req) -> Response | None:
        """Refuse writes posted from another website (a page elsewhere can't change your notes)."""
        origin, host = req.headers.get("origin"), req.headers.get("host", "")
        site = req.headers.get("sec-fetch-site")
        if (origin and origin != "null" and urlparse(origin).netloc != host) or site not in (None, "same-origin", "none"):
            return Response("Cross-site request refused", status_code=403, media_type="text/plain")
        return None

    def done(req, panel_fn, key: str, err: str = ""):
        """HTMX gets the re-rendered panel; a plain form post goes back to the item."""
        row = lib.item(key)
        if req.headers.get("HX-Request") and row is not None:
            return panel_fn(row, err=err)
        if row is None:
            return RedirectResponse("/", status_code=303)
        return RedirectResponse(href_for(key, row["kind"]), status_code=303)

    def tag_panel(row, err: str = ""):
        key = row_key(row)
        own = set(norm_tags(json.loads(row["meta_json"] or "{}").get("tags")))
        have = lib.tags_of(row["id"])
        chips = []
        for t in have:
            if t in own:
                chips.append(Li(A(f"#{t}", href=tag_url(t)),
                                Form(Input(type="hidden", name="key", value=key), Input(type="hidden", name="tag", value=t),
                                     Button("×", type="submit", title=f"Remove #{t}", aria_label=f"Remove tag {t}"),
                                     method="post", action="/api/tags/remove", hx_post="/api/tags/remove",
                                     hx_target="#tagpanel", hx_swap="outerHTML")))
            else:
                chips.append(Li(A(f"#{t}", href=tag_url(t)), Span("in text", cls="q"),
                                title="Written as #tag in the note text. Edit the note to remove it."))
        known = [r[0] for r in lib.conn().execute("SELECT DISTINCT tag FROM tags ORDER BY tag")]
        return Section(
            H2("Tags"),
            Ul(*chips, cls="edit") if chips else P("No tags yet.", cls="mut"),
            Form(Input(type="hidden", name="key", value=key),
                 Input(name="tag", id="newtag", placeholder="Add a tag", list="alltags", required=True,
                       autocomplete="off", aria_label="New tag", maxlength=60),
                 Button("Add tag", cls="btn", type="submit"),
                 method="post", action="/api/tags/add", hx_post="/api/tags/add", hx_target="#tagpanel",
                 hx_swap="outerHTML", cls="addform"),
            Datalist(*[Option(value=t) for t in known if t not in have], id="alltags"),
            P(err, cls="err", role="alert") if err else "",
            id="tagpanel", cls="panel")

    def collection_panel(row, err: str = ""):
        key = row_key(row)
        member, others = [], []
        for c in lib.query(kinds=["collection"], order="i.title"):
            if c["id"] == row["id"]:
                continue
            if any(r is not None and r["id"] == row["id"] for r, _ in lib.collection_members(c)):
                member.append((c, lib.picked_in(c, key)))
            elif cfg.sources[c["source"]].writable:
                others.append(c)
        chips = []
        for c, picked in member:
            ck = row_key(c)
            if picked:
                chips.append(Li(A(c["title"], href=href_for(ck, "collection")),
                                Form(Input(type="hidden", name="key", value=key),
                                     Input(type="hidden", name="collection", value=ck),
                                     Button("×", type="submit", title=f"Remove from {c['title']}",
                                            aria_label=f"Remove from collection {c['title']}"),
                                     method="post", action="/api/collections/remove",
                                     hx_post="/api/collections/remove", hx_target="#colpanel", hx_swap="outerHTML")))
            else:
                chips.append(Li(A(c["title"], href=href_for(ck, "collection")), Span("by its query", cls="q"),
                                title="Included by the collection's query (tags or kind), not picked by hand."))
        return Section(
            H2("Collections"),
            Ul(*chips, cls="edit") if chips else P("Not in any collection yet.", cls="mut"),
            Form(Input(type="hidden", name="key", value=key),
                 Select(Option("Add to collection…", value=""), *[Option(c["title"], value=row_key(c)) for c in others],
                        name="collection", aria_label="Collection") if others else "",
                 Input(name="new", placeholder="or a new collection" if others else "New collection name",
                       autocomplete="off", aria_label="New collection name", maxlength=80),
                 Button("Add", cls="btn", type="submit"),
                 method="post", action="/api/collections/add", hx_post="/api/collections/add",
                 hx_target="#colpanel", hx_swap="outerHTML", cls="addform"),
            P(err, cls="err", role="alert") if err else "",
            id="colpanel", cls="panel")

    def flash_of(req):
        qp = req.query_params
        return (P(qp.get("err")[:300], cls="err flash", role="alert") if qp.get("err") else
                P(qp.get("msg")[:300], cls="ok flash", role="status") if qp.get("msg") else "")

    def manage_section(row, req):
        if not cfg.sources[row["source"]].writable:
            return ""
        key = row_key(row)
        return Details(Summary("Manage this file"),
                       P("Rename, move, or send to the trash. The sidecar note and subtitles go with it, "
                         "and links in other notes are updated.", cls="mut"),
                       manage_tools(row["source"], [key], str(req.url.path), basename(row)),
                       cls="manage", open=bool(req.query_params.get("err")))

    def backlink_section(row):
        rows = lib.backlinks(row["id"])
        return Section(H2("Backlinks"), grid(rows)) if rows else ""

    def crumbs(source: str, rel: str, last_is_file: bool = False):
        """Breadcrumb as large tap-friendly buttons. The last part is the current page, not a link."""
        parts = rel.split("/") if rel else []
        root_href = "/browse/" + ("" if source == "main" else qk(source + ":"))
        trail = [("Home folder" if source == "main" else source, root_href)]
        for i, p in enumerate(parts):
            trail.append((p, "/browse/" + qk(make_key(source, "/".join(parts[: i + 1])))))
        out = []
        if len(trail) > 1:
            out.append(A("↑ Up", href=trail[-2][1], cls="up", title="Up one level"))
        for i, (label, href) in enumerate(trail):
            if i:
                out.append(Span("›", cls="sep", aria_hidden="true"))
            last = i == len(trail) - 1
            out.append(Span(label, cls="cur", aria_current="page") if last else A(label, href=href))
        return Nav(*out, cls="crumbs", aria_label="Folder path")

    # -- routes

    @get("/static/htmx.min.js")
    def htmx_js():
        return FileResponse(APP_DIR / "static" / "htmx.min.js", media_type="text/javascript",
                            headers={"Cache-Control": "public, max-age=604800"})

    @get("/icon/{kind}.svg")
    def icon(kind: str):
        return Response(icon_svg(kind), media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

    @get("/")
    def home():
        c = lib.conn()
        recent = lib.query(kinds=list(MEDIA_KINDS), limit=24, order="i.mtime DESC")
        tags = c.execute("SELECT tag, COUNT(*) n FROM tags GROUP BY tag ORDER BY n DESC, tag LIMIT 60").fetchall()
        cols = lib.query(kinds=["collection"], order="i.title")
        s = lib.last_scan
        return layout(cfg.title,
                      H1(cfg.title),
                      Form(Input(type="search", name="q", placeholder="Search titles, notes and paths",
                                 aria_label="Search", style="width:100%"), action="/search", method="get"),
                      Div(Button("Rescan", cls="btn", hx_post="/rescan", hx_target="#scan", hx_swap="innerHTML"),
                          Span(f"{s.get('total', 0)} items indexed" + (f" in {s['seconds']}s" if s else ""),
                               id="scan", cls="mut"),
                          Span({"watching": "· watching for changes", "polling": "· rescanning every 10 min"}
                               .get(lib.watch["state"], ""), cls="mut"),
                          Span(f"· full rescan every {lib.watch['every']:g} min" if lib.watch.get("every") else "",
                               cls="mut"),
                          Span("· ffmpeg not found: video posters off" if not lib.ffmpeg else "", cls="mut"),
                          cls="row", style="margin:.6rem 0"),
                      H2("Recent"), grid(recent),
                      H2("Tags"), Div(*[A(f"#{r['tag']} ", Small(r["n"]), href=tag_url(r["tag"]), cls="tag") for r in tags],
                                      cls="cloud") if tags else P("No tags yet.", cls="mut"),
                      H2("Collections"), grid(cols))

    @app.route("/api/tags/{op}", methods=["POST"])
    async def api_tags(req, op: str):
        if (bad := cross_site(req)) or op not in ("add", "remove"):
            return bad or not_found()
        form = await req.form()
        key, err = str(form.get("key", "")), ""
        try:
            await asyncio.to_thread(lib.set_tag, key, str(form.get("tag", "")), op == "add")
        except WriteError as e:
            err = str(e)
        return done(req, tag_panel, key, err)

    @app.route("/api/collections/{op}", methods=["POST"])
    async def api_collections(req, op: str):
        if (bad := cross_site(req)) or op not in ("add", "remove"):
            return bad or not_found()
        form = await req.form()
        key, col, new = (str(form.get(k, "")).strip() for k in ("key", "collection", "new"))
        err = ""
        try:
            if op == "add" and new:
                col = await asyncio.to_thread(lib.create_collection, new)
            if not col:
                raise WriteError("Pick a collection or type a name for a new one.")
            await asyncio.to_thread(lib.set_in_collection, key, col, op == "add")
        except WriteError as e:
            err = str(e)
        return done(req, collection_panel, key, err)

    def with_params(back: str, **params) -> str:
        """Add query params to a same-site path from a form; anything else becomes the home page."""
        if not back.startswith("/") or back.startswith("//") or "\\" in back:
            back = "/"
        path_part, _, query = back.partition("?")
        old = {k: v for k, v in (kv.split("=", 1) if "=" in kv else (kv, "") for kv in query.split("&") if kv)
               if k not in ("msg", "err")}
        from urllib.parse import unquote_plus
        merged = {k: unquote_plus(v) for k, v in old.items()} | {k: v for k, v in params.items() if v}
        return path_part + ("?" + urlencode(merged) if merged else "")

    @app.route("/api/manage", methods=["POST"])
    async def api_manage(req):
        if bad := cross_site(req):
            return bad
        form = await req.form()
        op = form.get("op", "")
        files, dirs = [str(k) for k in form.getlist("sel")], [str(k) for k in form.getlist("dirs")]
        entries = [(k, False) for k in files] + [(k, True) for k in dirs]
        back, single = str(form.get("back", "/")), form.get("single") == "1"
        n = len(entries)
        try:
            if not entries:
                raise WriteError("Tick at least one file or folder first.")
            if op == "rename":
                if n != 1:
                    raise WriteError("Rename works on one item at a time.")
                new_key = await asyncio.to_thread(lib.rename, entries[0][0], entries[0][1], str(form.get("name", "")))
                if single:
                    row = lib.item(new_key)
                    return RedirectResponse(with_params(href_for(new_key, row["kind"] if row else "image"),
                                                        msg="Renamed."), status_code=303)
                msg = f"Renamed to {new_key.rsplit('/', 1)[-1].split(':', 1)[-1]}."
            elif op == "move":
                dest = await asyncio.to_thread(lib.move, entries, str(form.get("dest", "")))
                if single:
                    source, rel = split_key(cfg, entries[0][0])
                    new_key = make_key(source, (f"{dest}/" if dest else "") + rel.rsplit("/", 1)[-1])
                    row = lib.item(new_key)
                    return RedirectResponse(with_params(href_for(new_key, row["kind"] if row else "image"),
                                                        msg=f"Moved to {dest or 'the home folder'}."), status_code=303)
                msg = f"Moved {n} item{'s' if n != 1 else ''} to {dest or 'the home folder'}."
            elif op == "delete":
                where = await asyncio.to_thread(lib.trash, entries)
                place = "the system trash" if where == "system" else "the app's trash folder (.media-notes/trash)"
                msg = f"Moved {n} item{'s' if n != 1 else ''} to {place}."
                if single:
                    source, rel = split_key(cfg, entries[0][0])
                    folder = make_key(source, rel.rsplit("/", 1)[0] if "/" in rel else "")
                    return RedirectResponse(with_params("/browse/" + qk(folder), msg=msg), status_code=303)
            else:
                raise WriteError("Unknown action.")
        except WriteError as e:
            return RedirectResponse(with_params(back, err=str(e)), status_code=303)
        return RedirectResponse(with_params(back, msg=msg), status_code=303)

    @app.route("/rescan", methods=["POST"])
    def rescan(req):
        if bad := cross_site(req):
            return bad
        s = lib.scan()
        msg = ("A scan is already running." if s.get("busy") else
               f"{s['total']} items · {s['added']} added, {s['updated']} updated, {s['removed']} removed in {s['seconds']}s")
        if req.headers.get("HX-Request"):
            return Span(msg)
        return RedirectResponse("/", status_code=303)

    @app.route("/api/reindex", methods=["POST"])
    async def api_reindex(req):
        """For scripts: `curl -X POST host:8000/api/reindex` (everything) or `...?path=photos/2026`."""
        if bad := cross_site(req):
            return bad
        path = req.query_params.get("path")
        if path is None and "form" in req.headers.get("content-type", ""):
            path = (await req.form()).get("path")
        try:
            r = await asyncio.to_thread(lib.reindex, str(path or ""))
        except WriteError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        return JSONResponse({"ok": True, **r})

    @app.route("/reindex", methods=["POST"])
    async def reindex_folder(req):
        """The folder page's Reindex button: re-check that folder, then go back to it with a summary."""
        if bad := cross_site(req):
            return bad
        path = str((await req.form()).get("path") or "")
        back = "/browse/" + qk(path)
        try:
            r = await asyncio.to_thread(lib.reindex, path)
        except WriteError as e:
            return RedirectResponse(back + "?" + urlencode({"err": str(e)}), status_code=303)
        n = r["added"] + r["updated"] + r["removed"]
        msg = (f"Reindexed: {r['added']} added, {r['updated']} updated, {r['removed']} removed." if n
               else "Reindexed: everything was already up to date.")
        if r.get("folder", path) != path and lib.item(r.get("folder", "")) is None:
            back = "/browse/" + qk(r["folder"])  # the folder itself is gone: show the one above
        return RedirectResponse(back + "?" + urlencode({"msg": msg}), status_code=303)

    @get("/browse")
    def browse_root():
        return RedirectResponse("/browse/", status_code=307)

    def pick(name: str, value: str, label: str):
        return Label(Input(type="checkbox", cls="pick", name=name, value=value, form="manage", data_name=label),
                     cls="pickbox", title=f"Select {label}")

    def file_row(row, show_dir: bool = False, picking: bool = False, note=None) -> object:
        key, name = row_key(row), basename(row)
        sub = []
        if row["title"] != name.rsplit(".", 1)[0] and row["title"] != name:
            sub.append(name)
        if show_dir and row["dir"]:
            sub.append(row["dir"] + "/")
        return Li(pick("sel", key, name) if picking else "",
                  A(Div(thumb(row), cls="th"),
                    Span(row["title"], Small(" · ".join(sub), cls="sub") if sub else "",
                         Small(note, cls="sub") if note else "", cls="name"),
                    Span(TYPE_LABEL.get(row["kind"], row["kind"]),
                         Small(" " + " · ".join(x for x in (file_format(row),
                                                            res_label(row.get("m_width"), row.get("m_height"))
                                                            if row["kind"] == "video" else "",
                                                            duration_label(row.get("m_duration"))
                                                            if row["kind"] == "audio" else "") if x))
                         if file_format(row) else "",
                         cls="ty", title=f"{TYPE_LABEL.get(row['kind'], row['kind'])}, {file_format(row) or 'no'} file"),
                    Span(" ".join("#" + t for t in row["tags"]), cls="tg"),
                    Span(human_size(row["size"] or 0) if row["kind"] in MEDIA_KINDS else "", cls="num meta"),
                    Span(time.strftime("%Y-%m-%d", time.localtime(row["mtime"] or 0)), cls="num meta"),
                    href=href_for(key, row["kind"]), title=key))

    def all_folders(source: str, limit: int = 3000) -> list[str]:
        out = []
        for dirpath, dirnames, _ in os.walk(cfg.sources[source].path):
            d = Path(dirpath)
            reldir = d.relative_to(cfg.sources[source].path).as_posix()
            reldir = "" if reldir == "." else reldir
            dirnames[:] = sorted((n for n in dirnames if not n.startswith(".") and not d.joinpath(n).is_symlink()
                                  and not is_ignored(cfg, f"{reldir}/{n}" if reldir else n)
                                  and not (source == "main" and not reldir and n == SIDECAR_DIR)), key=natural_key)
            if reldir:
                out.append(reldir)
            if len(out) >= limit:
                break
        return out

    def manage_tools(source: str, keys: list[str] | None, back: str, single_name: str = ""):
        """The rename / move / delete controls. keys=None means 'the boxes ticked on this page'."""
        hidden = [Input(type="hidden", name="sel", value=k) for k in keys] if keys else []
        return Form(
            *hidden, Input(type="hidden", name="back", value=back),
            Input(type="hidden", name="single", value="1") if keys else "",
            Span("Nothing selected" if keys is None else "", cls="count", data_count="1") if keys is None else "",
            Div(Input(name="name", value=single_name, placeholder="New name", aria_label="New name", autocomplete="off",
                      cls="mname"),
                Button("Rename", type="submit", name="op", value="rename", cls="btn", data_needs="1"), cls="grp ren"),
            Div(Input(name="dest", placeholder="Folder, e.g. Holidays/2024", list="allfolders", aria_label="Move to folder",
                      autocomplete="off"),
                Button("Move", type="submit", name="op", value="move", cls="btn", data_needs="1+"), cls="grp"),
            Datalist(*[Option(value=f) for f in all_folders(source)], id="allfolders"),
            Button("Move to trash", type="submit", name="op", value="delete", cls="btn danger", data_needs="1+"),
            method="post", action="/api/manage", id="manage" if keys is None else "manage1",
            cls="managebar" if keys is None else "manage1")

    def browse_rows(source: str, rel: str, recursive: bool) -> list[dict]:
        sql = ("SELECT i.*, (SELECT group_concat(tag, char(31)) FROM tags t WHERE t.item_id=i.id) AS tagstr,"
               " m.width AS m_width, m.height AS m_height, m.duration AS m_duration FROM items i"
               " LEFT JOIN media_info m ON m.source=i.source AND m.relpath=i.relpath AND m.sig = i.size || ':' || i.mtime"
               " WHERE i.source=?")
        args: list = [source]
        if not recursive:
            sql += " AND i.dir=?"
            args.append(rel)
        elif rel:
            sql += " AND (i.dir=? OR i.dir LIKE ? ESCAPE '\\')"
            args += [rel, rel.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"]
        out = []
        for r in lib.conn().execute(sql, args):
            d = dict(r)
            d["tags"] = sorted(d.pop("tagstr").split("\x1f")) if d["tagstr"] else []
            out.append(d)
        return out

    @get("/browse/{path:path}")
    def browse(path: str, req):
        sp = safe_path(cfg, path, want="dir")
        if not sp:
            return not_found()
        source, rel, abspath = sp
        st = load_settings(cfg)
        qp = req.query_params
        q = qp.get("q", "").strip()[:200]
        managing = qp.get("manage") == "1" and cfg.sources[source].writable
        flt = st.filter(qp.get("f", ""))
        # Explicit ?view= / ?sort= win and are remembered in cookies; then the saved filter's sort; then defaults.
        asked_view, asked_sort = qp.get("view", ""), qp.get("sort", "")
        view = asked_view if asked_view in ("grid", "list") else req.cookies.get("mn_view", st.default_view)
        view = view if view in ("grid", "list") else "list"
        if managing:
            view = "list"  # ticking boxes works best in rows
        sort = (asked_sort if asked_sort in SORTS else (flt.sort if flt and flt.sort else
                req.cookies.get("mn_sort", st.default_sort)))
        sort = sort if sort in SORTS else "name-asc"

        def url(**change) -> str:
            params = {"q": q, "f": flt.id if flt else "", "sort": asked_sort if asked_sort in SORTS else "",
                      "manage": "1" if managing else ""}
            params.update(change)
            params = {k: v for k, v in params.items() if v}
            return "?" + urlencode(params) if params else "?"

        dirs = []
        if not (flt and (flt.recursive or flt.kinds or flt.tags or flt.min_mb is not None
                         or flt.max_mb is not None or flt.days is not None)):
            try:
                for e in os.scandir(abspath):
                    sub = f"{rel}/{e.name}" if rel else e.name
                    if (e.name.startswith(".") or is_ignored(cfg, sub) or (not cfg.follow_symlinks and e.is_symlink())
                            or not e.is_dir() or (source == "main" and sub == SIDECAR_DIR)):
                        continue
                    if text_matches(q, e.name) and (not flt or text_matches(flt.text, e.name)):
                        dirs.append(e.name)
            except OSError:
                pass
            dirs.sort(key=natural_key, reverse=sort == "name-desc")
        now = time.time()
        rows = [r for r in browse_rows(source, rel, bool(flt and flt.recursive))
                if text_matches(q, basename(r), r["title"]) and (not flt or flt.matches(r, now))]
        rows = sort_rows(rows, sort)
        total, rows = len(rows), rows[:MAX_ROWS]

        here = "/browse/" + qk(path)
        swap = dict(hx_target="main", hx_select="main", hx_swap="outerHTML", hx_push_url="true")
        toggle = view_toggle(view, url, swap)
        if view == "grid":
            toggle = Div(size_buttons(), toggle, cls="row")
        if managing:
            toggle = Div(A("Done", href=url(manage=""), cls="btn on", **swap), cls="row")
        elif cfg.sources[source].writable:
            toggle = Div(A("Manage", href=url(manage="1"), cls="btn", title="Rename, move or delete", **swap), toggle,
                         cls="row")
        chips = Div(A("All", href=url(f=""), hx_get=url(f=""), cls="chip" + (" on" if not flt else ""), **swap),
                    *[A(f.name, href=url(f=f.id), hx_get=url(f=f.id), title=f.summary(),
                        cls="chip" + (" on" if flt and flt.id == f.id else ""), **swap) for f in st.filters],
                    A("+ filter", href="/settings#new", cls="mut", style="font-size:.85rem"),
                    cls="chips", aria_label="Saved filters")
        tools = Form(
            Input(type="search", name="q", id="filter", value=q, placeholder="Filter by name", aria_label="Filter by name",
                  autocomplete="off", hx_get=here, hx_trigger="input changed delay:250ms, search", hx_target="#listing",
                  hx_select="#listing", hx_swap="outerHTML", hx_include="[name=f],[name=manage]", hx_push_url="true"),
            Select(*[Option(label, value=k, selected=k == sort) for k, label in SORTS.items()], name="sort",
                   aria_label="Sort", hx_get=here, hx_trigger="change", hx_include="closest form", **swap),
            Input(type="hidden", name="f", value=flt.id) if flt else "",
            Input(type="hidden", name="manage", value="1") if managing else "",
            method="get", cls="tools", role="search")

        recursive = bool(flt and flt.recursive)
        if view == "grid":
            files = Ul(*[card(r) for r in rows], cls="grid files sized")
        else:
            head = Li(list_head(sort, url, swap))
            if managing:
                head = Li(Label(Input(type="checkbox", id="pickall", aria_label="Select all"), cls="pickbox",
                                title="Select all"), head.children[0])
            files = Ul(head, *[file_row(r, recursive, managing) for r in rows], cls="rows" + (" picking" if managing else ""))
        title = rel.rsplit("/", 1)[-1] if rel else ("Home folder" if source == "main" else source)
        others = [Li(A(f"Source: {s}", href="/browse/" + qk(s + ":"))) for s in cfg.sources if s != "main"]
        folders = Ul(*[Li(pick("dirs", make_key(source, f"{rel}/{d}" if rel else d), d) if managing else "",
                          A(Img(src="/icon/folder.svg", alt=""), Span(d),
                            href="/browse/" + qk(make_key(source, f"{rel}/{d}" if rel else d)), title=d))
                       for d in dirs], cls="folders" + (" picking" if managing else ""))
        filtered = bool(q or flt)
        listing = Div(
            Div(chips, toggle, cls="bar"),
            Div(crumbs(source, rel),
                Form(Input(type="hidden", name="path", value=make_key(source, rel) if rel else
                           ("" if source == "main" else source + ":")),
                     Button("↻ Reindex this folder", cls="btn", type="submit",
                            title="Check this folder and everything under it for added, changed or removed files"),
                     action="/reindex", method="post", cls="reidx"),
                cls="crumbrow"),
            Section(H2(f"Folders ({len(dirs)})"), folders) if dirs else "",
            Section(H2(f"Files ({total})" + (" matching" if filtered else "") +
                       (" in this folder and below" if recursive else "")),
                    P(f"Showing the first {MAX_ROWS}.", cls="mut") if total > MAX_ROWS else "", files) if rows else "",
            P("Nothing matches." if filtered else "This folder is empty.", cls="mut") if not (dirs or rows) else "",
            id="listing")
        flash = (P(qp.get("err")[:300], cls="err flash", role="alert") if qp.get("err") else
                 P(qp.get("msg")[:300], cls="ok flash", role="status") if qp.get("msg") else "")
        bar = manage_tools(source, None, f"/browse/{qk(path)}?manage=1") if managing else ""
        page = layout(title, H1(title), flash, bar,
                      Ul(*others) if (others and not rel and source == "main") else "", tools, listing)
        year = 365 * 24 * 3600
        if asked_view in ("grid", "list"):
            page += (cookie("mn_view", asked_view, max_age=year),)
        if asked_sort in SORTS:
            page += (cookie("mn_sort", asked_sort, max_age=year),)
        return page

    # -- tools

    def info_status():
        have, total = lib.info_counts()
        job = lib.info_job
        tools_missing = "" if lib.ffprobe else "ffprobe wasn't found, so only pictures can be read. Install ffmpeg to read videos and audio."
        if job["running"]:
            pct = int(100 * job["done"] / job["total"]) if job["total"] else 0
            body = Div(P(f"Reading… {job['done']} of {job['total']} ({pct}%)"),
                       Progress(value=str(job["done"]), max=str(job["total"] or 1)),
                       Form(Button("Stop", cls="btn", type="submit"), method="post", action="/tools/media-info/stop"),
                       hx_get="/tools/media-info/status", hx_trigger="every 2s", hx_swap="outerHTML", id="infostatus")
            return body
        msg = f"{have} of {total} media files have resolution info."
        if job["total"]:
            msg += f" Last run read {job['done']} file{'s' if job['done'] != 1 else ''}" + \
                (f"; {job['failed']} couldn't be read." if job["failed"] else ".")
        return Div(P(msg), P(tools_missing, cls="err") if tools_missing else "",
                   Form(Button("Read media info" if have < total else "Check again", cls="btn", type="submit"),
                        method="post", action="/tools/media-info/start", hx_post="/tools/media-info/start",
                        hx_target="#infostatus", hx_swap="outerHTML"),
                   id="infostatus")

    def type_select(name="kind"):
        return Select(Option("Videos, pictures and audio", value="media"),
                      *[Option(TYPE_LABEL[k] + "s" if k != "audio" else "Audio", value=k)
                        for k in ("video", "image", "audio", "page")], Option("Everything", value=""),
                      name=name, aria_label="Types")

    @get("/tools")
    def tools(req):
        recent = Form(
            P("Files modified in the last few days. The collection updates itself, so it always shows the latest.",
              cls="mut"),
            Div(*[Button(f"Last {d} days", cls="btn", type="submit", name="days", value=str(d)) for d in (7, 14, 30)],
                cls="row"),
            Div(Label("Or the last ", Input(type="number", name="custom_days", min="1", max="3650", step="1",
                                            style="width:5rem"), " days", cls="inline"),
                type_select(), Button("Create", cls="btn", type="submit", name="days", value="custom"), cls="row"),
            Input(type="hidden", name="mode", value="recent"),
            method="post", action="/tools/collection", cls="form")
        named = Form(
            P("Files whose name contains some words, such as a person or place. Put - before a word to exclude it.",
              cls="mut"),
            Div(Input(name="name", placeholder="e.g. emma  or  bondi -draft", required=True, maxlength=100,
                      aria_label="Name contains", style="flex:1 1 14rem"),
                type_select(), cls="row"),
            Div(Input(name="title", placeholder="Collection title (optional)", maxlength=80, aria_label="Title",
                      style="flex:1 1 14rem"),
                Button("Create collection", cls="btn", type="submit"), cls="row"),
            Input(type="hidden", name="mode", value="named"),
            method="post", action="/tools/collection", cls="form")
        return layout("Tools", H1("Tools"), flash_of(req),
                      H2("Recent files collection"), recent,
                      H2("Name collection"), named,
                      P("New collections go in ", Span("collections/", style="font-family:monospace"),
                        " as ordinary notes with a ", Span("query:", style="font-family:monospace"),
                        ". Open one in Obsidian to change it, or delete it like any other file.", cls="mut"),
                      H2("Media info"),
                      P("Reads each picture's size, and each video's resolution, length and codec, so they show on "
                        "file pages and in List view. Stored in .media-notes/index.db; files are only read again "
                        "after they change.", cls="mut"),
                      info_status())

    @app.route("/tools/collection", methods=["POST"])
    async def tools_collection(req):
        if bad := cross_site(req):
            return bad
        form = await req.form()
        kind = str(form.get("kind", "media"))
        kinds = list(MEDIA_KINDS) if kind == "media" else [kind] if kind in ALL_KINDS else []
        what = {"video": "videos", "image": "pictures", "audio": "audio", "page": "docs"}.get(kind, "")
        query: dict = {"kind": kinds} if kinds else {}
        try:
            if form.get("mode") == "recent":
                days_raw = form.get("custom_days") if form.get("days") == "custom" else form.get("days")
                try:
                    days = int(str(days_raw))
                    assert 1 <= days <= 3650
                except (TypeError, ValueError, AssertionError):
                    raise WriteError("Enter a number of days from 1 to 3650.")
                query.update(days=days, sort="date-desc")
                title = f"Last {days} days" + (f" ({what})" if what and kind != "media" else "")
                body = f"Everything modified in the last {days} days, newest first. Updates itself.\n"
            elif form.get("mode") == "named":
                name = re.sub(r"\s+", " ", str(form.get("name", ""))).strip()[:100]
                if not any(not w.startswith("-") for w in name.split()):
                    raise WriteError("Type at least one word the names should contain.")
                query.update(name=name, sort="name-asc")
                title = str(form.get("title") or "").strip() or f"Named “{name}”"
                body = f"Files whose name contains: {name}. Updates itself.\n"
            else:
                raise WriteError("Unknown tool.")
            for col in lib.query(kinds=["collection"]):  # same query already exists: open it, don't duplicate
                if json.loads(col["meta_json"] or "{}").get("query") == query:
                    return RedirectResponse(with_params(href_for(row_key(col), "collection"),
                                                        msg="That collection already exists."), status_code=303)
            key = await asyncio.to_thread(lib.create_collection, title, query, body)
        except WriteError as e:
            return RedirectResponse(with_params("/tools", err=str(e)), status_code=303)
        return RedirectResponse(href_for(key, "collection"), status_code=303)

    @app.route("/tools/media-info/{op}", methods=["POST"])
    def tools_media_info(req, op: str):
        if bad := cross_site(req):
            return bad
        if op == "start":
            lib.start_info_job()
        elif op == "stop":
            lib.info_job["stop"] = True
        else:
            return not_found()
        if req.headers.get("HX-Request"):
            return info_status()
        return RedirectResponse("/tools", status_code=303)

    @get("/tools/media-info/status")
    def tools_media_info_status():
        return info_status()

    # -- settings

    settings_lock = threading.Lock()

    def filter_form(f: SavedFilter | None, all_tags: list[str]):
        f = f or SavedFilter(id="", name="")
        return Form(
            Input(type="hidden", name="id", value=f.id),
            Label("Name", Input(name="name", value=f.name, required=True, maxlength=60, placeholder="e.g. Big videos")),
            Label("Name contains", Input(name="text", value=f.text, placeholder="words to match; -word to exclude")),
            Fieldset(Legend("Types (none ticked means any)"),
                     *[Label(Input(type="checkbox", name="kinds", value=k, checked=k in f.kinds), TYPE_LABEL[k], cls="inline")
                       for k in ALL_KINDS]),
            Label("Tags (all must match; nested tags count)",
                  Input(name="tags", value=", ".join(f.tags), list="taglist", placeholder="family, travel/nsw")),
            Datalist(*[Option(value=t) for t in all_tags], id="taglist"),
            Div(Label("At least (MB)", Input(type="number", name="min_mb", min="0", step="any",
                                             value="" if f.min_mb is None else f"{f.min_mb:g}")),
                Label("At most (MB)", Input(type="number", name="max_mb", min="0", step="any",
                                            value="" if f.max_mb is None else f"{f.max_mb:g}")), cls="pair"),
            Label("Modified in the last … days", Input(type="number", name="days", min="0", step="1",
                                                       value="" if f.days is None else str(f.days))),
            Label(Input(type="checkbox", name="recursive", value="1", checked=f.recursive),
                  "Include subfolders", cls="inline"),
            Label("Sort", Select(Option("Keep current sort", value=""),
                                 *[Option(label, value=k, selected=k == f.sort) for k, label in SORTS.items()],
                                 name="sort")),
            Div(Button("Save filter", cls="btn", type="submit"),
                A("Cancel", href="/settings") if f.id else "", cls="row"),
            method="post", action="/settings/filter", cls="form", id="new")

    SWITCHES = ("autoplay", "start_muted")

    def switch(name: str, on: bool, label: str) -> object:
        """A setting that saves as soon as it's clicked. Used on Settings and under each video."""
        return Label(Input(type="checkbox", name=name, value="1", checked=on, autocomplete="off",
                           hx_post=f"/settings/switch/{name}", hx_trigger="change", hx_swap="none"), label, cls="switch")

    @app.route("/settings/switch/{name}", methods=["POST"])
    async def save_switch(req, name: str):
        if bad := cross_site(req):
            return bad
        if name not in SWITCHES:
            return not_found()
        on = (await req.form()).get(name) == "1"
        with settings_lock:
            st = load_settings(cfg)
            setattr(st, name, on)
            save_settings(cfg, st)
        return Response(status_code=204)

    @get("/settings")
    def settings_page(edit: str = ""):
        st = load_settings(cfg)
        all_tags = [r[0] for r in lib.conn().execute("SELECT DISTINCT tag FROM tags ORDER BY tag")]
        editing = st.filter(edit)
        saved = Ul(*[Li(A(f.name, href=f"/browse/?f={quote(f.id)}"), Span(f.summary(), cls="mut"),
                        A("Edit", href=f"/settings?edit={quote(f.id)}#new"),
                        Form(Input(type="hidden", name="id", value=f.id),
                             Button("Delete", cls="linkbtn", type="submit"),
                             method="post", action="/settings/filter/delete",
                             onsubmit=f"return confirm('Delete the filter {html.escape(f.name, quote=True)}?')"))
                     for f in st.filters], cls="saved") if st.filters else P("No saved filters yet.", cls="mut")
        defaults = Form(
            Div(Label("Default view", Select(*[Option(v.title(), value=v, selected=v == st.default_view)
                                               for v in ("list", "grid")], name="default_view")),
                Label("Default sort", Select(*[Option(label, value=k, selected=k == st.default_sort)
                                               for k, label in SORTS.items()], name="default_sort")), cls="pair"),
            P("Choosing List or Grid, or a sort, on a folder page overrides these in this browser.", cls="mut"),
            Div(Button("Save defaults", cls="btn", type="submit"), cls="row"),
            method="post", action="/settings/defaults", cls="form")
        return layout("Settings", H1("Settings"),
                      H2("Saved filters"),
                      P("Saved filters appear as buttons above every folder. They're stored in ",
                        Span(".media-notes/settings.yaml", style="font-family:monospace"), " in your media folder.",
                        cls="mut"),
                      saved,
                      H2(f"Edit “{editing.name}”" if editing else "New filter"), filter_form(editing, all_tags),
                      H2("Defaults"), defaults,
                      H2("Playback"),
                      Div(switch("autoplay", st.autoplay, "Play videos automatically when I open them")),
                      Div(switch("start_muted", st.start_muted, "Start videos muted")),
                      P("Saved straight away. The same switches are under every video.", cls="mut"))

    def back_to_settings():
        return RedirectResponse("/settings", status_code=303)

    @app.route("/settings/filter", methods=["POST"])
    async def save_filter(req):
        if bad := cross_site(req):
            return bad
        form = await req.form()
        data = {k: form.get(k) for k in ("id", "name", "text", "tags", "min_mb", "max_mb", "days", "sort")}
        data["kinds"] = form.getlist("kinds")
        data["recursive"] = form.get("recursive") == "1"
        old_id = (form.get("id") or "").strip()
        data["id"] = old_id or data.get("name") or ""
        f = SavedFilter.from_dict(data)
        if f is None:
            return back_to_settings()
        with settings_lock:
            st = load_settings(cfg)
            idx = next((i for i, x in enumerate(st.filters) if x.id == old_id), None) if old_id else None
            if idx is None:  # new: make the id unique
                base, n = f.id, 2
                while st.filter(f.id):
                    f.id, n = f"{base}-{n}", n + 1
                st.filters.append(f)
            else:
                f.id = old_id
                st.filters[idx] = f
            save_settings(cfg, st)
        return back_to_settings()

    @app.route("/settings/filter/delete", methods=["POST"])
    async def delete_filter(req):
        if bad := cross_site(req):
            return bad
        fid = (await req.form()).get("id", "")
        with settings_lock:
            st = load_settings(cfg)
            st.filters = [f for f in st.filters if f.id != fid]
            save_settings(cfg, st)
        return back_to_settings()

    @app.route("/settings/defaults", methods=["POST"])
    async def save_defaults(req):
        if bad := cross_site(req):
            return bad
        form = await req.form()
        with settings_lock:
            st = load_settings(cfg)
            if form.get("default_view") in ("list", "grid"):
                st.default_view = form.get("default_view")
            if form.get("default_sort") in SORTS:
                st.default_sort = form.get("default_sort")
            save_settings(cfg, st)
        return back_to_settings()

    def neighbours(row, in_key: str):
        """(prev, next, suffix) within a collection (?in=) or else the item's folder."""
        seq, suffix = None, ""
        if in_key:
            col = lib.item(in_key)
            if col and col["kind"] == "collection":
                seq = [r for r, _ in lib.collection_members(col) if r is not None]
                suffix = "?" + urlencode({"in": in_key})
        if seq is None:
            seq = lib.conn().execute("SELECT * FROM items WHERE source=? AND dir=? AND kind IN"
                                     " ('video','image','audio') ORDER BY lower(relpath)",
                                     (row["source"], row["dir"])).fetchall()
        ids = [r["id"] for r in seq]
        if row["id"] not in ids:
            return None, None, suffix
        i = ids.index(row["id"])
        return (seq[i - 1] if i > 0 else None), (seq[i + 1] if i + 1 < len(seq) else None), suffix

    @get("/item/{path:path}")
    def item(path: str, req):
        row = lib.item(path)
        if not row or not safe_path(cfg, path):
            return not_found()
        if row["kind"] in ("page", "collection"):
            return RedirectResponse(href_for(path, row["kind"]), status_code=307)
        in_key = req.query_params.get("in", "")
        key, src = path, "/raw/" + qk(path)
        if row["kind"] == "video":
            tracks = []
            sp = safe_path(cfg, path)
            stem = sp[2].name.rsplit(".", 1)[0]
            for f in subtitle_files(sp[2]):
                lang = f.name[len(stem):-4].strip(".") or "en"
                rel = f"{row['dir']}/{f.name}" if row["dir"] else f.name
                tracks.append(f'<track kind="subtitles" src="/raw/{qk(make_key(row["source"], rel))}"'
                              f' srclang="{html.escape(lang[:8])}" label="{html.escape(lang)}"'
                              f'{" default" if not tracks else ""}>')
            st = load_settings(cfg)
            flags = (" data-autoplay" if st.autoplay else "") + (" muted" if st.start_muted else "")
            player = NotStr(f'<video controls preload="metadata" playsinline{flags} src="{src}">{"".join(tracks)}</video>')
        elif row["kind"] == "audio":
            player = NotStr(f'<audio controls preload="metadata" src="{src}"></audio>')
        else:
            player = A(Img(src=src, alt=row["title"]), href=src)
        ext = PurePosixPath(row["relpath"]).suffix.lower()
        absurl = str(req.base_url).rstrip("/") + src
        hint = Div("This format (", ext, ") may not play in this browser. Download it or open it in VLC.",
                   cls="hint") if ext in (".mkv", ".avi") else ""
        prev, nxt, suffix = neighbours(row, in_key)
        meta = json.loads(row["meta_json"] or "{}")
        facts = [f"{human_size(row['size'])}", time.strftime("%Y-%m-%d", time.localtime(row["mtime"]))]
        mi = lib.read_media_info(row)
        if mi:
            facts = [x for x in (f"{mi['width']}×{mi['height']}" if mi.get("width") else "",
                                 res_label(mi.get("width"), mi.get("height")) if row["kind"] == "video" else "",
                                 duration_label(mi.get("duration")), (mi.get("codec") or "").upper()) if x] + facts
        # without ffprobe, the browser's player fills in the resolution and length (see JS)
        ask_player = row["kind"] == "video" and not (mi and mi.get("width"))
        if meta.get("date"):
            facts.insert(0, f"date {meta['date']}")
        if meta.get("rating"):
            facts.insert(1, "★" * min(int(meta["rating"]), 5) if str(meta["rating"]).isdigit() else str(meta["rating"]))
        return layout(row["title"],
                      crumbs(row["source"], row["relpath"], last_is_file=True), flash_of(req),
                      Div(A("← prev", href=href_for(row_key(prev), prev["kind"]) + suffix, rel="prev") if prev else Span(),
                          A("next →", href=href_for(row_key(nxt), nxt["kind"]) + suffix, rel="next") if nxt else Span(),
                          cls="pager"),
                      Figure(player, cls="media", style="margin:0"), hint,
                      H1(row["title"]),
                      Div(Span(Span(id="playerinfo") if ask_player else "", " · ".join(facts), cls="mut"), A("Download", href=src + "?dl=1"),
                          A("Open in VLC", href="vlc://" + absurl) if row["kind"] != "image" else "",
                          switch("autoplay", st.autoplay, "Autoplay") if row["kind"] == "video" else "",
                          switch("start_muted", st.start_muted, "Start muted") if row["kind"] == "video" else "", cls="row"),
                      tag_panel(row), collection_panel(row),
                      Div(render_md(row["body"], key), cls="note") if (row["body"] or "").strip() else "",
                      backlink_section(row), manage_section(row, req))

    @get("/page/{path:path}")
    def page(path: str, req):
        row = lib.item(path)
        if not row or row["kind"] not in ("page", "collection") or not safe_path(cfg, path):
            return not_found()
        return layout(row["title"], crumbs(row["source"], row["relpath"], last_is_file=True), flash_of(req),
                      H1(row["title"]) if not re.match(r"\s*#\s", row["body"] or "") else "",
                      tag_panel(row), collection_panel(row),
                      Div(render_md(row["body"] or "", path), cls="note"),
                      backlink_section(row), manage_section(row, req))

    @get("/tags")
    def tags():
        rows = lib.conn().execute("SELECT tag, COUNT(*) n FROM tags GROUP BY tag ORDER BY tag").fetchall()
        return layout("Tags", H1("Tags"),
                      Ul(*[Li(A(f"#{r['tag']}", href=tag_url(r["tag"]), cls="tag"), Small(f" {r['n']}"),
                              style=f"margin-left:{r['tag'].count('/') * 1.2}rem") for r in rows],
                         style="list-style:none;padding:0") if rows else P("No tags yet.", cls="mut"))

    @get("/tag/{tag:path}")
    def tag(tag: str):
        t = norm_tags(tag)
        if not t:
            return not_found()
        rows = lib.query([t[0]], order="i.title")
        nested = lib.conn().execute("SELECT DISTINCT tag FROM tags WHERE tag LIKE ? ESCAPE '\\' ORDER BY tag",
                                    (t[0].replace("%", "\\%").replace("_", "\\_") + "/%",)).fetchall()
        return layout(f"#{t[0]}", H1(f"#{t[0]}"), tag_list([r[0] for r in nested]),
                      Div(P(f"{len(rows)} items, including nested tags.", cls="mut"), size_buttons(), cls="titlebar"),
                      Ul(*[card(r) for r in rows], cls="grid sized"))

    @get("/collections")
    def collections():
        return layout("Collections", H1("Collections"), grid(lib.query(kinds=["collection"], order="i.title")))

    @get("/collection/{path:path}")
    def collection(path: str, req):
        row = lib.item(path)
        if not row or row["kind"] != "collection" or not safe_path(cfg, path):
            return not_found()
        members = lib.collection_members(row)
        extra = "?" + urlencode({"in": path})
        cards = [card(r, extra) if r is not None else
                 Li(Span(Div(Img(src="/icon/page.svg", alt="", cls="icon"), cls="th"),
                         Div(f"Missing: {label}", cls="cap"), cls="card broken", title="Unresolved item"))
                 for r, label in members]
        return layout(row["title"], crumbs(row["source"], row["relpath"], last_is_file=True), flash_of(req),
                      H1(row["title"]), tag_panel(row),
                      Div(render_md(row["body"], path), cls="note") if (row["body"] or "").strip() else "",
                      Div(H2(f"{sum(r is not None for r, _ in members)} items"), size_buttons() if cards else "",
                          cls="titlebar"),
                      Ul(*cards, cls="grid sized") if cards else P("Empty collection.", cls="mut"),
                      backlink_section(row), manage_section(row, req))

    @get("/search")
    def search(req, q: str = "", kind: str = "", tag: str = ""):
        qp = req.query_params
        target = req.headers.get("HX-Target") if req.headers.get("HX-Request") else None

        def snip(s: str):
            return NotStr(html.escape(s or "").replace("\x02", "<mark>").replace("\x03", "</mark>"))

        if target == "pres":  # the "/" palette
            if not q.strip():
                return P("Type to search titles, notes and paths.", cls="mut")
            rows = lib.search(q, kind, tag)
            top = rows[:12]
            return (Ul(*[Li(A(Span(r["title"]), Small(f"  {r['kind']} · {row_key(r)}"),
                              Div(snip(r["snip"]), cls="sn") if r["snip"] else "",
                              href=href_for(row_key(r), r["kind"]), cls="hit", role="option")) for r in top])
                    if top else P("No results.", cls="mut"),
                    A("See all results" if len(rows) >= 200 else f"See all {len(rows)} results"
                      if len(rows) > len(top) else "Open the search page",
                      href="/search?" + urlencode({"q": q}), cls="all"))

        # The view is shared with folder pages; the sort isn't, because best match first suits a new search.
        asked_view, sort = qp.get("view", ""), qp.get("sort", "")
        view = asked_view if asked_view in ("grid", "list") else req.cookies.get("mn_view", load_settings(cfg).default_view)
        view = view if view in ("grid", "list") else "list"
        sort = sort if sort in SORTS else ""
        rows = lib.search(q, kind, tag, limit=MAX_ROWS)
        total = len(rows)
        rows = (sort_rows(rows, sort) if sort else rows)[:MAX_HITS]

        def url(**change) -> str:
            params = {"q": q, "kind": kind, "tag": tag, "sort": sort, **change}
            return "/search?" + urlencode({k: v for k, v in params.items() if v})

        swap = dict(hx_target="main", hx_select="main", hx_swap="outerHTML", hx_push_url="true")
        if not rows:
            found = ""
        elif view == "grid":
            found = Ul(*[card(r) for r in rows], cls="grid files sized")
        else:
            found = Ul(Li(list_head(sort, url, swap)),
                       *[file_row(r, show_dir=True, note=snip(r["snip"]) if "\x02" in (r["snip"] or "") else None)
                         for r in rows], cls="rows")
        count = f"{total}{'+' if total == MAX_ROWS else ''} result{'' if total == 1 else 's'}"
        if total > MAX_HITS:
            count += f", showing the first {MAX_HITS}"
        results = Div(
            Div(P(count if (q or kind or tag) else "Type to search.", cls="mut"),
                Div(size_buttons() if view == "grid" else "", view_toggle(view, url, swap), cls="row") if rows else "",
                cls="bar"),
            found, id="results")
        if target == "results":
            return results
        all_tags = [r[0] for r in lib.conn().execute("SELECT DISTINCT tag FROM tags ORDER BY tag")]
        live = dict(hx_get="/search", hx_target="#results", hx_swap="outerHTML", hx_include="closest form",
                    hx_push_url="true")
        form = Form(
            Input(type="search", name="q", id="q", value=q, placeholder="Search", aria_label="Search", autofocus=True,
                  hx_trigger="input changed delay:300ms, search", **live),
            Select(Option("Any type", value=""), *[Option(TYPE_LABEL[k], value=k, selected=(k == kind)) for k in ALL_KINDS],
                   name="kind", aria_label="Type", **live),
            Select(Option("Any tag", value=""), *[Option(t, value=t, selected=(t == tag)) for t in all_tags],
                   name="tag", aria_label="Tag", **live),
            Select(Option("Best match", value=""), *[Option(label, value=k, selected=k == sort) for k, label in SORTS.items()],
                   name="sort", aria_label="Sort", **live),
            Button("Search", cls="btn"), action="/search", method="get", cls="tools", role="search")
        page = layout(f"Search: {q}" if q else "Search", H1("Search"), form, results, header_search=False)
        if asked_view in ("grid", "list"):
            page += (cookie("mn_view", asked_view, max_age=365 * 24 * 3600),)
        return page

    @get("/raw/{path:path}")
    def raw(path: str, dl: str = ""):
        sp = safe_path(cfg, path)
        if not sp:
            return not_found()
        headers = {"Cache-Control": "private, max-age=3600"}
        name = sp[2].name
        if dl:
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(name)}"
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if mime.startswith("text/") and mime != "text/vtt":
            mime = "text/plain; charset=utf-8"  # never let a served file run as HTML
        headers["X-Content-Type-Options"] = "nosniff"
        return FileResponse(sp[2], media_type=mime, headers=headers)

    thumb_sem = asyncio.Semaphore(2)

    @get("/thumb/{path:path}")
    async def thumb_route(path: str):
        if not safe_path(cfg, path):
            return not_found()
        async with thumb_sem:
            out = await asyncio.to_thread(lib.thumbnail, path)
        if out is None:
            kind = EXT_KIND.get(PurePosixPath(path).suffix.lower(), "page")
            return Response(icon_svg(kind), media_type="image/svg+xml", headers={"Cache-Control": "no-cache"})
        return FileResponse(out, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    return app


def glob_escape(s: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", s)


def app_factory() -> FastHTML:
    """Entry point for `--reload`, which re-imports this module in a subprocess."""
    return create_app(os.environ.get("MEDIA_NOTES_ROOT", "."), watch=os.environ.get("MEDIA_NOTES_WATCH") == "1",
                      watch_delay=float(os.environ.get("MEDIA_NOTES_WATCH_DELAY", "10")),
                      rescan_every=float(os.environ.get("MEDIA_NOTES_RESCAN_EVERY", "0")))


def main():
    ap = argparse.ArgumentParser(description="Browse and play a folder of media and Markdown notes.")
    ap.add_argument("root", nargs="?", default=".", help="media root (default: current directory)")
    ap.add_argument("--host", default="127.0.0.1", help="bind address; use 0.0.0.0 for LAN access")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--reload", action="store_true", help="restart when app.py changes")
    ap.add_argument("--no-watch", action="store_true", help="don't watch the media folders for changes")
    ap.add_argument("--rescan-every", type=float, default=0, metavar="MINUTES",
                    help="also re-index everything this often, e.g. for a network share (default off)")
    ap.add_argument("--watch-delay", type=float, default=10, metavar="SECONDS",
                    help="update the index once files have been quiet this long (default 10)")
    args = ap.parse_args()
    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        ap.error(f"not a directory: {root}")
    if not 0.1 <= args.watch_delay <= 600:
        ap.error("--watch-delay must be between 0.1 and 600 seconds")
    if args.rescan_every and not 1 <= args.rescan_every <= 10080:
        ap.error("--rescan-every must be between 1 and 10080 minutes (a week)")
    import uvicorn
    print(f"media-notes: serving {root} on http://{args.host}:{args.port}")
    if args.reload:
        os.environ["MEDIA_NOTES_ROOT"] = str(root)
        os.environ["MEDIA_NOTES_WATCH"] = "0" if args.no_watch else "1"
        os.environ["MEDIA_NOTES_WATCH_DELAY"] = str(args.watch_delay)
        os.environ["MEDIA_NOTES_RESCAN_EVERY"] = str(args.rescan_every)
        uvicorn.run("app:app_factory", factory=True, host=args.host, port=args.port, reload=True,
                    reload_dirs=[str(APP_DIR)], reload_includes=["app.py"], app_dir=str(APP_DIR))
    else:
        uvicorn.run(create_app(root, watch=not args.no_watch, watch_delay=args.watch_delay,
                               rescan_every=args.rescan_every),
                    host=args.host, port=args.port)


if __name__ == "__main__":
    main()
