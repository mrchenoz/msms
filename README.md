# msms: my simple media server

A small web app that turns a folder of videos, photos, audio and Markdown notes into a browsable library. Notes, tags and collections are plain Markdown files, so the same folder also opens as an Obsidian vault. Built to run with `uv` on a Raspberry Pi.

The working name in the code and spec is `media-notes`. See [SPEC.md](SPEC.md) for the full design. This is **v0: browse and play (read-only)**.

## Install `uv`

On Raspberry Pi OS, Linux or macOS:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Then open a new shell, or run `source $HOME/.local/bin/env`. There's no other install step: `uv run` reads the dependency list at the top of `app.py` and sets up an environment the first time.

`ffmpeg` is optional. With it, videos get poster-frame thumbnails; without it, they show an icon.

```bash
sudo apt install ffmpeg
```

## Get the code

Install `git` if it isn't already there (Raspberry Pi OS Lite doesn't include it):

```bash
sudo apt install git
```

Clone the repo into your home folder, then move into it:

```bash
git clone https://github.com/mrchenoz/msms.git ~/msms
```

```bash
cd ~/msms
```

All the commands below run from this folder.

## Update

Pull the latest version:

```bash
cd ~/msms && git pull
```

Then, while still online, refresh uv's cache in case the dependencies changed:

```bash
uv run app.py --help
```

If it runs as a service (see "Raspberry Pi notes" below), restart it to load the new code:

```bash
systemctl --user restart msms
```

Your library is safe during an update. `git pull` only changes files in `~/msms`. Your media, notes and the `.media-notes/` index stay in the media folder. If the index format ever changes, delete that folder's `.media-notes/` and the next start rebuilds it.

If `git pull` complains about local changes, you've edited a tracked file such as `app.py`. Run `git stash` to set your edits aside, `git pull`, then `git stash pop` to bring them back.

## Run

```bash
uv run app.py sample-root
```

Then open <http://127.0.0.1:8000>.

```bash
uv run app.py                                       # serve the current folder
uv run app.py /media/usb/library                    # serve another folder
uv run app.py /media/usb/library --host 0.0.0.0     # reachable from other devices on the LAN
uv run app.py sample-root --port 8080 --reload      # restart when app.py changes
```

- The default bind is `127.0.0.1:8000`. Other devices can only connect with `--host 0.0.0.0`. There's no login, so keep it on your home network and never forward the port to the internet.
- The first run creates `.media-notes/` inside the media folder (index, thumbnails, settings, optional config). It's kept between runs and only changed files are re-read, so start-up stays quick. Deleting it is safe, since the next start rebuilds the index and thumbnails, but you lose your saved filters (`settings.yaml`) and need to run **Read media info** again.
- Changes you make outside the app (copying, renaming or deleting files in a file manager, editing notes in Obsidian) show up by themselves about 10 seconds after they finish. See [Watching for changes](#watching-for-changes).

## Watching for changes

While the app runs, it watches every folder under the media root, all the way down, and keeps the index up to date.

- **Cheap:** it uses the operating system's change notifications (inotify on Linux, the Pi included), so nothing is polled and an idle server uses next to no CPU.
- **Waits for quiet:** the index is updated once nothing has changed for 10 seconds. A long copy (a folder of photos, a big video) is indexed once at the end, not file by file or while a video is half-copied. If changes never stop, it still updates at least once a minute. Change the wait with `--watch-delay 3` (seconds) if you'd rather see new files sooner.
- **Light:** on a laptop with 10,000 files, one update takes about 25 ms and a folder rename about a quarter of a second. Expect a Pi to be 5 to 10 times slower, which is still well under the 10-second wait.
- **Targeted:** a changed file, note or sidecar re-indexes just that item. A folder added, renamed or deleted triggers the normal scan, which only looks at names, sizes and dates and re-reads only what changed.
- **Never rebuilt from scratch:** `.media-notes/index.db` is updated in place, never deleted.
- **Rescan** on the home page is still there if you ever want to force a check. The home page says "watching for changes" when the watcher is running.
- **Not seen:** changes made by *another computer* to a network share (SMB or NFS) mounted on the Pi. inotify only sees local changes. Local disks and USB drives are fine. For a network share, use **Reindex this folder**, a script, or `--rescan-every` (see below).
- If the system can't watch (see the Pi note on watch limits), the app falls back to a rescan every 10 minutes and the home page says so. Start with `--no-watch` to turn watching off.

### Reindex on demand

You don't have to wait for the watcher. Each of these re-checks files straight away, and only reads what changed:

- **Renames, moves, deletes, tags and collections done in the app** update the index immediately, by themselves.
- **↻ Reindex this folder**, at the right of the folder path on every folder page, re-checks that folder and everything under it. Click it after importing photos from a phone or camera. On the Home folder it checks the whole library. A message tells you how many files were added, updated or removed.
- **Rescan** on the home page re-checks everything.
- **From a script**, for example at the end of an import or sync script, or from cron:

  ```bash
  curl -X POST http://raspberrypi.local:8000/api/reindex
  ```

  ```bash
  curl -X POST "http://raspberrypi.local:8000/api/reindex?path=photos/2026"
  ```

  It answers with JSON such as `{"ok": true, "added": 12, "updated": 0, "removed": 1, ...}`. `path` can be a folder or a single file; a path that no longer exists re-checks the nearest folder above it.
- **On a timer**: `--rescan-every 30` re-checks everything every 30 minutes, which suits a network share that the watcher can't see.

> [!note] Why SQLite and not JSON
> The index is a cache you can always rebuild; the real data is your files, the Markdown notes and their YAML frontmatter, which stay plain text for Obsidian. SQLite suits the cache: it updates one row at a time instead of rewriting a whole file on every change, gives full-text search (FTS5) and fast sorting without loading everything into memory, and won't corrupt if the Pi loses power mid-write. Changing fields are already stored as JSON inside it (each note's frontmatter), so new properties need no schema change.

## Running without the internet

The app makes no network calls at runtime: HTMX is bundled in `static/`, there are no web fonts or CDN links, and a test checks that pages contain no external URLs. Only `uv` needs the internet, and only once, to download Python and the packages.

1. While online, do the one-off setup from the repo folder. Do it again after a `git pull` that adds a package (the Manage feature added `send2trash`). The second command downloads the exact package versions pinned in `app.py.lock` and caches them. `--help` just exits once that's done.

   ```bash
   uv python install 3.12
   ```

   ```bash
   uv run app.py --help
   ```

   To run the tests offline later, cache their extras now as well:

   ```bash
   uv run --with pytest --with-requirements app.py pytest
   ```

2. From then on, run with `--offline`. This makes `uv` use only its cache and never wait on the network:

   ```bash
   uv run --offline app.py /media/usb/library
   ```

   Or set it once for the shell, or in your `~/.bashrc`:

   ```bash
   export UV_OFFLINE=1
   ```

Without `--offline`, a run with no network usually still works from the cache, but `uv` may try the network first and pause. With an empty cache, `--offline` stops straight away with "Network connectivity is disabled", rather than hanging.

Things that need the internet again:

- `uv cache clean` empties the cache, and `uv cache prune` can remove entries this app needs. Avoid both on an offline Pi.
- Editing the dependency list at the top of `app.py`. Afterwards, run `uv lock --script app.py` while online, then step 1 again.
- Moving to a new machine. The cache lives in `~/.cache/uv`, so do step 1 there too. `app.py.lock` already covers 64-bit ARM, so a Pi gets the right packages.

## Folder conventions

| File | Becomes |
|---|---|
| `clips/beach.mp4` | a media item (video, image or audio by extension) |
| `clips/beach.mp4.md` | the sidecar note for `beach.mp4`: title, tags, date, rating, free text |
| `clips/beach.en.vtt` | subtitles for `beach.mp4` |
| any other `.md` | a page |
| a `.md` with `type: collection` | a collection: hand-picked `items` plus a `query` by tags and kind |

Links use Obsidian syntax: `[[trip-plan]]` links, `![[sunset.jpg]]` embeds. Tags come from frontmatter `tags:` and inline `#tags`, including nested ones like `#travel/nsw`.

### Optional config

`.media-notes/config.yaml`:

```yaml
title: Home movies
sources:
  - name: movies
    path: /mnt/nas/movies       # extra read-only folder, items appear as movies:film.mkv
ignore: ["*.tmp", "node_modules"]
follow_symlinks: false
```

Notes for files in an extra source go in the main folder at `_sidecars/<source>/<path>.md`, for example `_sidecars/movies/film.mkv.md`.

## Tags and collections from the browser

Every video, photo, audio file and note page has **Tags** and **Collections** panels under the title.

- **Add a tag:** type it and press Enter. Suggestions come from tags you already use. Spaces become `-` and capitals become lower case, so "Road Trip" becomes `#road-trip`. Use `/` for nesting: `travel/nsw`.
- **Remove a tag:** click its **×**. Tags written as `#tag` inside the note text show "in text" and have no ×; edit the note to remove those.
- **Add to a collection:** pick one from the list, or type a name to create a new collection in `collections/`.
- **Remove from a collection:** click **×**. Items a collection includes through its `query` (tags or kind) show "by its query" instead; change the collection's query or the item's tags to remove those.

Where the changes go:

- A media file's tags go in its sidecar note, `photo.jpg.md` beside it, created on first use. For a read-only extra source they go to `_sidecars/<source>/` in the main folder.
- A page's tags go in the page's own frontmatter.
- A collection's hand-picked list is its `items:` frontmatter.

Every write goes to a temporary file first and is then renamed into place, so a crash can't leave a half-written note. The note text after the frontmatter is kept exactly as it was. The frontmatter itself is rewritten tidily, so its keys stay in order, but any YAML comments inside it are lost, and short lists like `[a, b]` become one item per line. A note with frontmatter that isn't valid YAML is never changed; you'll see an error instead.

Changes can only be made from the app's own pages. A web page on another site can't post changes to your notes.

## Rename, move and delete

On a folder page, click **Manage** (next to List and Grid). Each folder and file gets a tick box, and an action bar appears at the bottom of the screen:

- **Rename:** tick one item, type the new name, then click Rename. Leave off the extension and it's kept for you, so `my video` becomes `my video.mp4`.
- **Move:** tick one or more items, type or pick a folder (`Holidays/2024`; it's created if it doesn't exist; leave it empty for the home folder), then click Move.
- **Move to trash:** tick one or more items, click it, and confirm.
- The box in the heading row ticks everything shown. The filter and sort still work, so you can filter to `IMG_` and tick all.
- Click **Done** to leave Manage mode.

Each file's page also has a **Manage this file** section at the bottom for doing the same to just that file, handy right after watching it.

What comes along:

- A media file's sidecar note (`clip.mp4.md`) and subtitles (`clip.vtt`, `clip.en.vtt`) are renamed, moved or deleted with it.
- `[[links]]` and `![[embeds]]` in other notes, and collection `items:` lists, are updated to the new name or place. A link written as a bare name stays a bare name when that's still unique; otherwise it gets the full path.
- Nothing is ever overwritten: if the new name or destination already exists, nothing changes and you'll see why.

**Delete never deletes outright.** Files go to the system trash, where you can restore them:

- On a desktop, use the file manager's Trash.
- On a Pi without a desktop, files on the main drive go to `~/.local/share/Trash/files/`, and files on a USB drive go to a hidden `.Trash-1000/files/` folder at the top of that drive. Move a file back from there to restore it, then press **Rescan**.
- If the system trash can't be used, files go to `.media-notes/trash/<date-time>/` in your media folder instead, and the message says so.

Manage mode isn't offered for read-only extra sources, and the top folder and the `_sidecars` folder can't be changed.

## Sort and filter folders

Each folder page has a **Filter by name** box and a **sort** menu at the top, above the files.

- **Filter by name** narrows the folders and files as you type. Every word must appear; put `-` in front of a word to exclude it (`beach -manly`).
- **Sort** by name, type, modified date, size or tags, either way round. Names sort naturally, so `IMG_2` comes before `IMG_10`. Files with no tags always go last when sorting by tags.
- **Type** shows Video, Picture, Audio, Doc (a Markdown note) or Collection, with the file format beside it (MP4, MKV, JPG …). Sorting by type groups them, then by format.
- In **List** view, click a column heading (Name, Type, Tags, Size, Modified) to sort by it, and click again to reverse.
- Your List or Grid choice and your sort are remembered in this browser as you move between folders.
- In **Grid** view, **−** and **+** make the thumbnails smaller or larger, in five steps. Tag and collection pages have the same buttons, and the size is remembered in this browser.
- The **search page** has the same List and Grid views. List adds the folder and the matching text under each name. Results start with the best match; use the sort menu or click a column heading to change that.

### Autoplay

Turn on **Autoplay** under any video, or in **Settings → Playback**, to start videos as soon as you open them. It's off by default and applies to every device that uses this library. If the browser won't allow sound yet, the video starts muted; use the player's speaker button to turn the sound on.

**Start muted**, beside it, opens every video with the sound off. Ticking it also mutes the video you're watching. Press `M` to turn the sound on for one video.

### Saved filters

**Settings** (top menu) lets you save combinations, such as "videos over 500 MB, newest first, including subfolders". Each saved filter appears as a button above every folder; click it to apply, and **All** to clear it. A filter can combine:

- words the name must contain or exclude
- kinds (video, image, audio, page, collection)
- tags, all of which must match (nested tags count, so `travel` matches `travel/nsw`)
- minimum and maximum size in MB
- modified in the last N days
- whether to include subfolders
- a sort to switch to

Settings also sets the default view and sort. Everything is saved in one file, `.media-notes/settings.yaml` in your media folder, written safely so it's never half-saved. It's plain YAML, so you can edit it by hand while the app is stopped. Back it up with your media if you care about your filters; deleting `.media-notes/` resets them.

## Tools

**Tools** (top menu) has a few one-click helpers.

- **Recent files collection**: *Last 7 days*, *Last 14 days*, *Last 30 days*, or any number of days, for videos, pictures and audio (or one type, or everything). It uses each file's modified date, newest first.
- **Name collection**: every file whose name contains some words, such as a person or a place (`emma`, or `bondi -draft` to leave drafts out). Sorted by name.
- **Media info**: reads each picture's size and each video's resolution, length and codec. List view then shows `MP4 · 1080p` in the Type column, and file pages show `1920×1080 · 1080p · 2:14 · h264`. Click **Read media info**; it runs in the background with a progress bar, and you can keep browsing. Only new or changed files are read next time, and the info follows files you rename or move.

New collections are ordinary notes in `collections/` with a `query:`, so they update themselves as files come and go. Open one in Obsidian to tweak it, or delete it like any other file. Making the same collection twice takes you to the existing one.

```markdown
---
title: Last 7 days
type: collection
query:
  kind: [video, image, audio]
  days: 7
  sort: date-desc
---
```

Collection `query:` keys: `tags`, `kind` (one or a list), `name` (words, `-word` to exclude), `days` (modified within) and `sort` (`name-asc`, `date-desc`, `size-desc` and so on).

> [!note] Where media info lives
> Media info is kept in `.media-notes/index.db`, not in your media folders. Video and audio need `ffprobe`, which comes with `ffmpeg` (`sudo apt install ffmpeg`). Without it only pictures are read. Opening a file's page reads its info on the spot if it isn't stored yet, so the button is only needed to fill in List view for the whole library. Without `ffprobe`, a video's page still shows its resolution and length, taken from the browser's player. If you delete `.media-notes/`, run **Read media info** again.

## Keyboard

- `/` (or `Ctrl+K`, `⌘K` on a Mac) opens search in the middle of the screen, from any page. Results appear as you type; `↑` `↓` pick one, `Enter` opens it, and `Enter` with nothing picked opens the full search page with kind and tag filters. `Esc` closes it. On a phone, tap **Search** in the top bar.
- Arrow keys move between cards in a grid.
- On a video or audio page:

  | Key | Action |
  |---|---|
  | `Space` or `K` | Play or pause |
  | `J` / `L` | Back or forward 10 seconds |
  | `0` to `9` | Jump to 0% to 90% |
  | `<` / `>` | Slower or faster (0.25× to 2×) |
  | `M` | Mute or unmute |
  | `C` | Subtitles on or off (video) |
  | `F` | Full screen (video) |

- `?` shows the list of shortcuts on any page.

- On an item page, `←` and `→` go to the previous and next item in the folder, or in the collection you opened it from.

## Raspberry Pi notes

- Target a Pi 4 or 5 on 64-bit Raspberry Pi OS (Bookworm or later, which ships Python 3.11; `uv` downloads 3.12+ for you).
- Keep media on an SSD or USB drive, not the SD card. The index and thumbnails live beside the media in `.media-notes/`, so they land on the faster drive too.
- Scans never read file contents. They only look at names, sizes and modification times. On a laptop, 10,000 files index in under a second on the first run and about a third of a second after that, using about 70 MB. Expect a Pi to be several times slower but well inside the one-minute target.
- Watching uses one inotify watch per folder. Recent Raspberry Pi OS kernels set the limit from the RAM, and never below 8,192, which covers most libraries. Check it with `cat /proc/sys/fs/inotify/max_user_watches`. If you have more folders than that, raise it:

  ```bash
  echo fs.inotify.max_user_watches=131072 | sudo tee /etc/sysctl.d/90-inotify.conf && sudo sysctl --system
  ```

- Thumbnails are made on first view, two at a time, and cached in `.media-notes/thumbs/`. The first visit to a big folder fills in gradually.
- No transcoding: browsers play what they can. MP4 (H.264/AAC) and WebM play everywhere. MKV often won't, so its page offers **Download** and **Open in VLC**.
- To start on boot, a user service is enough. `--offline` stops start-up stalling if the network isn't up yet; do the one-off setup above first. Adjust the paths and save this as `~/.config/systemd/user/msms.service`:

  ```ini
  [Unit]
  Description=msms media server

  [Service]
  WorkingDirectory=%h/msms
  ExecStart=%h/.local/bin/uv run --offline app.py /media/usb/library --host 0.0.0.0
  Restart=on-failure

  [Install]
  WantedBy=default.target
  ```

  Then enable it, and let it run without you logged in:

  ```bash
  systemctl --user enable --now msms
  ```

  ```bash
  sudo loginctl enable-linger $USER
  ```

## Tests

```bash
uv run --with pytest --with-requirements app.py pytest
```

`--with-requirements app.py` pulls in the app's own dependencies from its PEP 723 header. The spec's shorter `uv run --with pytest pytest` can't, because there's no `pyproject.toml` yet.

## Repo layout

```
app.py              the whole app, with a PEP 723 dependency header
app.py.lock         exact package versions for app.py (uv lock --script app.py)
SPEC.md             the design spec
static/htmx.min.js  vendored HTMX 2.0.7 (0BSD licence, see static/htmx.LICENSE)
sample-root/        a tiny generated test library
tests/test_app.py   tests
```
