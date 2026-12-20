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
- The first run creates `.media-notes/` inside the media folder (index, thumbnails, optional config). Delete it whenever you like: the next start rebuilds it.
- Press **Rescan** on the home page (or `POST /rescan`) after adding files.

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

## Keyboard

- `/` focuses search.
- Arrow keys move between cards in a grid.
- On an item page, `←` and `→` go to the previous and next item in the folder, or in the collection you opened it from.

## Raspberry Pi notes

- Target a Pi 4 or 5 on 64-bit Raspberry Pi OS (Bookworm or later, which ships Python 3.11; `uv` downloads 3.12+ for you).
- Keep media on an SSD or USB drive, not the SD card. The index and thumbnails live beside the media in `.media-notes/`, so they land on the faster drive too.
- Scans never read file contents. They only look at names, sizes and modification times. On a laptop, 10,000 files index in under a second on the first run and about a third of a second after that, using about 70 MB. Expect a Pi to be several times slower but well inside the one-minute target.
- Thumbnails are made on first view, two at a time, and cached in `.media-notes/thumbs/`. The first visit to a big folder fills in gradually.
- No transcoding: browsers play what they can. MP4 (H.264/AAC) and WebM play everywhere. MKV often won't, so its page offers **Download** and **Open in VLC**.
- To start on boot, a user service is enough. Adjust the paths and save this as `~/.config/systemd/user/msms.service`:

  ```ini
  [Unit]
  Description=msms media server

  [Service]
  WorkingDirectory=%h/msms
  ExecStart=%h/.local/bin/uv run app.py /media/usb/library --host 0.0.0.0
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
SPEC.md             the design spec
static/htmx.min.js  vendored HTMX 2.0.7 (0BSD licence, see static/htmx.LICENSE)
sample-root/        a tiny generated test library
tests/test_app.py   tests
```
