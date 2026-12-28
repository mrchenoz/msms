---
title: media-notes spec
status: draft v0.1
date: 2026-12-20
tags: [spec, media-notes, raspberry-pi, uv]
---

# media-notes: spec

A self-contained web app that starts from a directory of media files and Markdown notes, and lets you browse, play, tag, collect and annotate them. Built to run with `uv` on a Raspberry Pi and iterate ad hoc.

> [!note] Working name
> `media-notes` is a placeholder. Rename the repo and the `.media-notes/` folder together if it changes.

## 1. Goals

- Point the app at any folder and get a usable media library in one command.
- Files are the source of truth. Notes, tags and collections are plain Markdown, so the folder also opens as an Obsidian vault.
- One Python file, run with `uv run`, no install step and no database server.
- Light enough for a Raspberry Pi 4 or 5.

## 2. Non-goals

- No transcoding. Video is direct play only.
- No multi-user accounts or permissions.
- No cloud sync, no external metadata scraping (TMDB and similar).
- No mobile app. The web UI must be usable on a phone, nothing more.
- Not exposed to the internet. LAN use only.

## 3. Stack

| Part | Choice | Notes |
|---|---|---|
| Language | Python 3.12+ | |
| Runner | `uv run app.py` | PEP 723 inline dependencies |
| Web | FastHTML (`python-fasthtml`) on uvicorn | HTMX for interaction, no JS build step |
| Index | SQLite via stdlib `sqlite3`, FTS5 for search | Cache only, rebuildable |
| Notes | Markdown with YAML frontmatter | `python-frontmatter`, `markdown-it-py` |
| Thumbnails | Pillow for images, `ffmpeg` for video posters | `ffmpeg` optional, degrade gracefully |
| Front-end assets | Vendored or inlined | No CDN at runtime |

Keep everything in `app.py` until it passes roughly 500 lines, then split into a package with `pyproject.toml`.

## 4. Running

```bash
uv run app.py                      # serve the current directory
uv run app.py /path/to/media-root  # serve another directory
uv run app.py --host 0.0.0.0 --port 8000 --reload
```

- Default bind is `127.0.0.1:8000`. LAN access needs an explicit `--host 0.0.0.0`.
- `--reload` restarts on code changes for iteration on the Pi.
- First run creates `.media-notes/` inside the media root and builds the index.

## 5. Folder layout

```
media-root/
├── holidays/
│   ├── beach.mp4
│   ├── beach.mp4.md          # sidecar note for beach.mp4
│   └── sunset.jpg
├── notes/
│   └── trip-plan.md          # standalone page
├── collections/
│   └── best-of-2026.md       # collection page
└── .media-notes/
    ├── config.yaml           # optional
    ├── settings.yaml         # written by the Settings page: saved filters, defaults
    ├── index.db              # SQLite cache
    └── thumbs/               # generated thumbnails
```

Rules:

- Deleting `.media-notes/` loses nothing except cache and config.
- All stored paths are relative to their source root.
- Hidden files and folders (leading `.`) are never indexed or served.
- `notes/` and `collections/` are conventions, not requirements. Type comes from frontmatter, not location.

## 6. Content model

### 6.1 Media items

| Kind | Extensions |
|---|---|
| Video | `.mp4`, `.m4v`, `.webm`, `.mkv`, `.mov` |
| Image | `.jpg`, `.jpeg`, `.png`, `.gif`, `.webp`, `.avif` |
| Audio | `.mp3`, `.m4a`, `.flac`, `.ogg`, `.wav` |

MKV is listed and served as-is. Show a small "may not play in this browser" hint and always offer a download or "open in VLC" link.

### 6.2 Sidecar notes

`<filename>.<ext>.md` beside a media file attaches metadata to it.

```markdown
---
title: Beach day
tags: [family, beach, 2026]
date: 2026-01-14
rating: 4
---
Free-text note about this clip. Links like [[trip-plan]] work.
```

### 6.3 Pages

Any other `.md` file is a page. Frontmatter is optional.

```markdown
---
title: Trip plan
tags: [travel]
---
Text with embeds: ![[holidays/sunset.jpg]] and ![[beach.mp4]]
```

### 6.4 Collections

A page with `type: collection`. Two ways to fill it, usable together:

```markdown
---
title: Best of 2026
type: collection
query:
  tags: [family]
  kind: video
items:
  - holidays/beach.mp4
  - holidays/sunset.jpg
---
Optional description.
```

- `items` is a hand-picked, ordered list.
- `query` adds everything matching all listed tags and the optional `kind`.
- Added after v0: `query` also takes `name` (words that must appear in the filename, `-word` to exclude), `days` (modified within N days) and `sort` (for example `date-desc`). `kind` may be a list. Query results never include other collections.

### 6.5 Links and embeds

- `[[name]]` links to a page or media item. Resolve by exact relative path first, then by unique filename, with or without extension.
- `![[name]]` embeds: image inline, video and audio as players, page as a link card.
- Unresolved links render visibly as broken, not silently dropped.
- Tags come from frontmatter `tags` and inline `#tag` in the body. Nested tags (`travel/japan`) are supported.

## 7. Index

SQLite at `.media-notes/index.db`. Suggested schema:

```sql
items(id, source, relpath, kind, title, size, mtime, sidecar_relpath, body, meta_json)
  -- kind: video | image | audio | page | collection
tags(item_id, tag)
links(src_id, dst_relpath, dst_id, is_embed)
items_fts(title, body, relpath)   -- FTS5
media_info(source, relpath, sig, width, height, duration, codec)
  -- added after v0; sig = size:mtime, so stale rows are ignored and re-read
```

- On start: walk all sources, upsert rows where `mtime` or `size` changed, delete rows for missing files.
- A "Rescan" button in the UI and `POST /rescan` do the same on demand.
- File watching (`watchfiles`) is a later milestone, not v0. Added in v2: a background thread watches every source recursively (inotify), acts after 10 s of quiet (`--watch-delay`, at least once a minute during non-stop changes), re-indexes just the changed items, and falls back to the stat-only scan when folders change. If watching fails it rescans every 10 minutes. `--no-watch` turns it off.
- On-demand triggers (added in v2): a **Reindex this folder** button on folder pages (`POST /reindex`, scoped to that subtree), `POST /api/reindex[?path=]` returning JSON for scripts, and `--rescan-every MINUTES` for network shares. All wait for in-progress writes and only re-read changed files.
- `index.db` is a persistent cache, updated in place and never deleted by the app. Files and frontmatter remain the source of truth; only media info is unique to the index, and it can be read again.
- Never hash file contents during scan. Large media on a Pi makes that too slow.

## 8. Configuration

Optional `.media-notes/config.yaml`. The app must work with no config file.

```yaml
title: My media
sources:
  - name: main
    path: .
  - name: movies
    path: /mnt/nas/movies
ignore: ["*.tmp", "node_modules"]
follow_symlinks: false
```

- Extra sources let large media stay where it is, without symlinks.
- Items in other sources are referenced as `movies:/film.mkv`.
- Sidecar notes for a read-only source live under `main` at `_sidecars/<source>/<relpath>.md`.

## 9. Web UI

| Route | Page |
|---|---|
| `/` | Home: recent items, tag cloud, collections list, search box |
| `/browse/<path>` | Folder view: breadcrumb, subfolders, thumbnail grid, list toggle |
| `/item/<path>` | Media item: player or image, title, tags, rendered sidecar note, backlinks, collections it belongs to |
| `/page/<path>` | Rendered page with embeds and backlinks |
| `/tags` and `/tag/<tag>` | All tags with counts; items for one tag |
| `/collections` and `/collection/<path>` | Collection list; one collection as a grid |
| `/search?q=` | FTS results across titles, bodies and paths, filterable by kind and tag |
| `/raw/<path>` | The file itself, with HTTP range support |
| `/thumb/<path>` | Cached thumbnail |

UI requirements:

- Server-rendered HTML with HTMX partial updates. No SPA.
- Works on a phone-width screen.
- Keyboard: `/` focuses search, arrow keys move between items in a grid or collection. Player pages (added after v0): `Space`/`K` play/pause, `J`/`L` ±10 s, `0`-`9` jump, `<`/`>` speed, `M` mute, `C` subtitles, `F` full screen. `?` lists the shortcuts on any page.
- Folder pages (added after v0): list view by default with List/Grid toggle; folders as a compact grid above files; a "Filter by name" box and a sort menu (name, modified date, size, tags; both directions); clickable column headings in list view. View and sort are remembered in cookies.
- Search page (added after v0): the same List/Grid views and column sorting as folder pages, best match first by default. Grid pages have −/+ thumbnail size buttons, remembered in a cookie.
- `/settings` (added after v0): saved filters (name words with `-word` exclusions, kinds, tags, size range, modified within N days, include subfolders, sort) shown as one-click buttons on folder pages, plus default view and sort, and autoplay and start-muted switches (also under each video). Stored in `.media-notes/settings.yaml`, written atomically. One file for the whole library, not one per folder, so media folders stay clean.
- `/tools` (added after v0): create "Last N days" and name collections as `query` notes; read media info (Pillow for pictures, `ffprobe` for video and audio) in a background job with progress, shown in list view and on item pages. Media info is cached in `index.db`, never written beside the media.
- Light and dark theme following the system setting.
- Video player is the native `<video controls>` element. Load `.vtt` subtitles sitting beside the file if present.

## 10. Milestones

### v0: browse and play (read-only)

- CLI args, scan, index, rescan.
- Home, browse, item, page, tags, search.
- `/raw` with range requests so video seeking works.
- Image thumbnails. Video poster frames if `ffmpeg` is on the PATH, a generic icon if not.
- Markdown rendering with wikilinks, embeds and backlinks.

### v1: edit in the browser

> [!note] Progress
> Done so far: add and remove tags on any item or page (creating the sidecar on first save), add and remove hand-picked collection items, create a collection, tag autocomplete, atomic writes, body text preserved exactly. Writes refuse cross-site posts (Origin and Sec-Fetch-Site checks). Still to do: editing title and note body, creating, renaming and deleting pages, multi-select "Add to collection" in the grid.

- Edit title, tags and note body for any item. Creates the sidecar file on first save.
- Create, rename and delete pages.
- Create collections; "Add to collection" from an item or from a multi-select in the grid.
- Tag autocomplete.
- All writes are atomic: write a temp file, then rename.
- Preserve unknown frontmatter keys and body text exactly when saving.

### v2: manage and polish

> [!note] Progress
> Done so far: Manage mode on folder pages and "Manage this file" on item pages. Rename and move files and folders, with sidecars and `.vtt` subtitles moving too, and `[[links]]`, embeds and collection `items:` rewritten. Delete goes to the **system trash** via `send2trash` (the user's choice, replacing `.media-notes/trash/`, which is now only the fallback). Never overwrites. Moves are rolled back if one fails part-way. Live rescan with `watchfiles` is done (see section 7). Still to do: upload, shared password, saved searches as collections.

- Upload by drag and drop into the current folder.
- Rename and move media, updating the sidecar and any links that pointed to it.
- Delete moves to `.media-notes/trash/`, never a hard delete.
- Live rescan with `watchfiles`.
- Optional single shared password for LAN use.
- Saved searches as collections.

### Later: tidy names and AI assist (undecided)

Parked until v2 is done. Nothing here is committed to yet.

- Rule-based filename cleaner first, no model: strip `#NN ` prefixes, track numbers, `1080p`, codec tags, `(1)` copies; turn `_` and `.` into spaces; collapse spaces. Preview every change and apply only on approval. Depends on v2 rename.
- Keep the original filename in the sidecar frontmatter so a rename can be undone.
- Optional tag suggestions from a tiny embedding model (about 20–30M parameters), matched against existing tags so the vocabulary stays consistent.
- Optional small LLM for clearer titles and new tags. Candidates: Gemma 3 270M or FunctionGemma 270M fine-tuned on our own messy-to-clean examples; SmolLM2-135M if that's enough; a 1B model as the fallback.
- Run any model as a separate local process, loaded on demand, so the app stays under its memory target and works without it. Localhost only, no outbound calls; the model file is downloaded once for offline use.
- Suggestions only: force a fixed output format, show a preview, never rename or tag automatically.

## 11. Safety

- Resolve every requested path and reject anything outside a configured source root. Cover `..`, absolute paths, encoded separators and symlinks pointing outside.
- With `follow_symlinks: false`, skip symlinks entirely during scan and serving.
- Escape all filenames and note content in HTML. Rendered Markdown must not allow raw HTML or scripts.
- Write operations (v1 onwards) are limited to the `main` source unless a source is marked `writable: true`.
- No outbound network calls at runtime.

## 12. Raspberry Pi constraints

- Target: Pi 4 or 5, 64-bit Raspberry Pi OS, media on SSD or USB drive rather than the SD card.
- Initial scan of 10,000 files should finish in under a minute. Later starts should take a few seconds.
- Generate thumbnails lazily on first request, one or two at a time, and cache them on disk.
- Idle memory target: under 150 MB.
- SQLite in WAL mode. Keep writes small and batched.

## 13. Repo layout

```
media-notes/
├── app.py            # the whole app, PEP 723 header
├── SPEC.md           # this file
├── README.md         # run instructions
├── sample-root/      # small test library, committed
│   ├── clips/        # tiny mp4, a few images
│   ├── notes/
│   └── collections/
└── tests/
    └── test_app.py   # run with: uv run --with pytest pytest
```

## 14. Acceptance checks for v0

- [ ] `uv run app.py sample-root` starts with no other setup and serves the home page.
- [ ] Deleting `sample-root/.media-notes/` and restarting rebuilds everything.
- [ ] An MP4 plays and seeks in Firefox, Chrome and Safari.
- [ ] A page with `![[image]]` and `![[video]]` renders both inline.
- [ ] Tags from frontmatter and inline `#tags` both appear on `/tags`.
- [ ] A collection with both `items` and `query` shows the union, hand-picked items first.
- [ ] Search finds a word that appears only in a sidecar note body.
- [ ] `GET /raw/../../etc/passwd` and its URL-encoded forms return 404.
- [ ] The app starts and runs with `ffmpeg` absent.
- [ ] Tests cover scan, link resolution, collection resolution and path safety.

## 15. Open decisions

| Decision | Default assumed here |
|---|---|
| Web editing or read-only | Read-only in v0, editing in v1 |
| App name | `media-notes` |
| Sidecar naming | `beach.mp4.md` (keeps the extension, avoids clashes) |
| Markdown dialect | Obsidian-style wikilinks and embeds |
| MKV handling | Direct play attempt plus download link, no transcoding |
| Auth | None, localhost by default |
| AI assist | Undecided. Parked after v2; rule-based cleaner before any model |

## 16. Build instructions for the coding agent

1. Build v0 only. Do not start v1 features.
2. Keep it to one `app.py` with a PEP 723 dependency header.
3. Create `sample-root/` with small, freely licensed or generated test files.
4. Write the tests in section 14 first where practical, then make them pass.
5. Confirm FastHTML/Starlette's file response honours `Range` headers in the installed version. If it does not, implement range handling directly.
6. Finish with a `README.md` covering install of `uv`, run commands, and the Pi notes from section 12.
