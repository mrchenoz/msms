"""Tests for media-notes v0. Run from the repo root:

    uv run --with pytest --with-requirements app.py pytest
"""
import importlib.util
import os
import re
import shutil
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("app", ROOT / "app.py")
app_mod = importlib.util.module_from_spec(spec)
sys.modules["app"] = app_mod
spec.loader.exec_module(app_mod)


@pytest.fixture
def lib_root(tmp_path):
    dst = tmp_path / "lib"
    shutil.copytree(ROOT / "sample-root", dst, ignore=shutil.ignore_patterns(".media-notes"))
    return dst


@pytest.fixture
def client(lib_root):
    return TestClient(app_mod.create_app(lib_root))


def keys(lib, kind=None):
    return {app_mod.row_key(r) for r in lib.query(kinds=[kind] if kind else [])}


# ---------------------------------------------------------------- scan

def test_scan_indexes_media_pages_and_collections(lib_root):
    lib = app_mod.Library(app_mod.load_config(lib_root))
    lib.scan()
    assert "clips/bondi-beach.mp4" in keys(lib, "video")
    assert "photos/sunset.jpg" in keys(lib, "image")
    assert "audio/kookaburra-tone.mp3" in keys(lib, "audio")
    assert "notes/trip-plan.md" in keys(lib, "page")
    assert "collections/best-of-2026.md" in keys(lib, "collection")
    # sidecars and subtitles are not items of their own
    assert "clips/bondi-beach.mp4.md" not in keys(lib)
    assert not any(k.endswith(".vtt") for k in keys(lib))
    row = lib.item("clips/bondi-beach.mp4")
    assert row["title"] == "Bondi beach day"
    assert row["sidecar_relpath"] == "clips/bondi-beach.mp4.md"


def test_scan_skips_hidden_and_ignored(lib_root):
    (lib_root / ".secret").mkdir()
    (lib_root / ".secret" / "x.jpg").write_bytes(b"x")
    (lib_root / ".hidden.mp4").write_bytes(b"x")
    (lib_root / "junk.tmp.md").write_text("tmp")
    (lib_root / ".media-notes").mkdir(exist_ok=True)
    (lib_root / ".media-notes" / "config.yaml").write_text('ignore: ["*.tmp.md"]\n')
    lib = app_mod.Library(app_mod.load_config(lib_root))
    lib.scan()
    ks = keys(lib)
    assert not any(k.startswith(".") or "/." in k for k in ks)
    assert "junk.tmp.md" not in ks


def test_rescan_picks_up_changes_and_deletions(lib_root):
    lib = app_mod.Library(app_mod.load_config(lib_root))
    first = lib.scan()
    assert first["added"] == first["total"]
    again = lib.scan()
    assert again["added"] == again["updated"] == again["removed"] == 0
    (lib_root / "notes" / "new.md").write_text("# Fresh page\n#newtag")
    (lib_root / "audio" / "kookaburra-tone.mp3").unlink()
    note = lib_root / "photos" / "sunset.jpg.md"
    note.write_text(note.read_text() + "\nedited\n")
    os.utime(note, ns=(1, 1))  # force a different mtime
    s = lib.scan()
    assert (s["added"], s["removed"], s["updated"]) == (1, 1, 1)
    assert lib.item("notes/new.md")["title"] == "Fresh page"
    assert lib.item("audio/kookaburra-tone.mp3") is None


def test_deleting_data_dir_rebuilds(lib_root):
    lib = app_mod.Library(app_mod.load_config(lib_root))
    total = lib.scan()["total"]
    shutil.rmtree(lib_root / ".media-notes")
    lib2 = app_mod.Library(app_mod.load_config(lib_root))
    assert lib2.scan()["total"] == total


def test_tags_from_frontmatter_and_inline(client):
    html = client.get("/tags").text
    assert "#family" in html            # frontmatter
    assert "#golden-hour" in html       # inline in a sidecar
    assert "#travel/nsw" in html        # nested inline tag
    nested = client.get("/tag/travel").text
    assert "Trip plan" in nested and "Sunset over the harbour" in nested  # travel/sydney counts


def test_inline_tags_ignore_code_and_numbers(lib_root):
    (lib_root / "notes" / "code.md").write_text("`#notatag` and issue #42 and #real\n\n```\n#nope\n```\n")
    lib = app_mod.Library(app_mod.load_config(lib_root))
    lib.scan()
    assert lib.tags_of(lib.item("notes/code.md")["id"]) == ["real"]


# ---------------------------------------------------------------- links

def make_resolver(*ks):
    return app_mod.Resolver([app_mod.Entry(i, k, "page", k) for i, k in enumerate(ks)])


def test_link_resolution_order():
    r = make_resolver("notes/trip-plan.md", "clips/beach.mp4", "a/dup.md", "b/dup.md", "a/x.png", "b/x.jpg")
    assert r.resolve("notes/trip-plan.md") == "notes/trip-plan.md"   # exact path
    assert r.resolve("notes/trip-plan") == "notes/trip-plan.md"      # path without .md
    assert r.resolve("trip-plan") == "notes/trip-plan.md"            # unique filename, no ext
    assert r.resolve("beach.mp4") == "clips/beach.mp4"               # unique filename with ext
    assert r.resolve("beach") == "clips/beach.mp4"                   # unique stem
    assert r.resolve("dup") is None                                  # ambiguous
    assert r.resolve("dup", from_key="b/other.md") == "b/dup.md"     # relative to linking note
    assert r.resolve("x") is None                                    # ambiguous stem
    assert r.resolve("missing") is None


def test_page_renders_embeds_links_and_broken(client):
    html = client.get("/page/notes/trip-plan.md").text
    assert '<video controls preload="metadata" src="/raw/clips/bondi-beach.mp4">' in html
    assert '<img src="/raw/photos/sunset.jpg"' in html
    assert '<img src="/raw/photos/blue-mountains.png"' in html
    assert 'href="/page/notes/packing-list.md"' in html
    assert 'class="broken"' in html and "[[uluru-someday]]" in html


def test_backlinks(client):
    html = client.get("/item/clips/bondi-beach.mp4").text
    assert "Backlinks" in html and "/page/notes/trip-plan.md" in html
    html = client.get("/page/notes/trip-plan.md").text  # sidecar links back to the plan
    assert "/item/clips/bondi-beach.mp4" in html and "/page/notes/packing-list.md" in html


def test_markdown_has_no_raw_html(lib_root):
    (lib_root / "notes" / "evil.md").write_text('<script>alert(1)</script>\n\n[x](javascript:alert(1))\n\n[[<b>bad</b>]]')
    c = TestClient(app_mod.create_app(lib_root))
    html = c.get("/page/notes/evil.md").text
    assert "<script>alert" not in html and 'href="javascript' not in html and "<b>bad" not in html


def test_filenames_are_escaped(lib_root):
    shutil.copy(lib_root / "photos" / "sunset.jpg", lib_root / "photos" / "<img onerror=x>.jpg")
    c = TestClient(app_mod.create_app(lib_root))
    assert "<img onerror=x>" not in c.get("/browse/photos").text


# ---------------------------------------------------------------- collections

def test_collection_union_handpicked_first(lib_root):
    lib = app_mod.Library(app_mod.load_config(lib_root))
    lib.scan()
    members = lib.collection_members(lib.item("collections/best-of-2026.md"))
    order = [app_mod.row_key(r) for r, _ in members if r is not None]
    assert order[:2] == ["photos/sunset.jpg", "photos/blue-mountains.png"]  # hand-picked, in order
    assert "clips/bondi-beach.mp4" in order[2:]                              # from query
    assert len(order) == len(set(order))
    assert "clips/fractal.webm" not in order                                 # video but not tagged family


def test_collection_query_only_and_broken_items(lib_root):
    (lib_root / "collections" / "mixed.md").write_text(
        "---\ntype: collection\nitems: [nope.jpg, sunset.jpg]\nquery: {kind: image}\n---\n")
    lib = app_mod.Library(app_mod.load_config(lib_root))
    lib.scan()
    members = lib.collection_members(lib.item("collections/mixed.md"))
    assert members[0][0] is None and members[0][1] == "nope.jpg"
    assert app_mod.row_key(members[1][0]) == "photos/sunset.jpg"
    imgs = {app_mod.row_key(r) for r, _ in members[1:]}
    assert imgs == {"photos/sunset.jpg", "photos/blue-mountains.png", "photos/uluru.webp"}
    assert "In collections" in TestClient(app_mod.create_app(lib_root)).get("/item/photos/uluru.webp").text


# ---------------------------------------------------------------- search

def test_search_finds_word_only_in_sidecar(client):
    html = client.get("/search", params={"q": "wobbegong"}).text
    assert "Bondi beach day" in html and "<mark>wobbegong</mark>" in html
    assert "0 results" in client.get("/search", params={"q": "zzzqqq"}).text


def test_search_filters(client):
    html = client.get("/search", params={"q": "", "kind": "image"}).text
    assert "Sunset over the harbour" in html and "Bondi beach day" not in html
    html = client.get("/search", params={"q": "", "tag": "family"}).text
    assert "Bondi beach day" in html and "Trip plan" not in html


def test_search_tolerates_fts_syntax(client):
    for q in ['"', "AND OR NOT", "foo*", "(", "a:b", "NEAR("]:
        assert client.get("/search", params={"q": q}).status_code == 200


# ---------------------------------------------------------------- raw, range, path safety

def test_raw_supports_range(client):
    r = client.get("/raw/clips/bondi-beach.mp4", headers={"Range": "bytes=10-19"})
    assert r.status_code == 206 and len(r.content) == 10
    assert r.headers["content-range"].startswith("bytes 10-19/")
    assert r.headers["content-type"] == "video/mp4"


@pytest.mark.parametrize("path", [
    "/raw/../../etc/passwd",
    "/raw/%2e%2e/%2e%2e/etc/passwd",
    "/raw/..%2f..%2fetc%2fpasswd",
    "/raw/%2E%2E%2F%2E%2E%2Fetc%2Fpasswd",
    "/raw//etc/passwd",
    "/raw/%2Fetc%2Fpasswd",
    "/raw/clips/..%5c..%5cetc%5cpasswd",
    "/raw/.media-notes/index.db",
    "/raw/clips/%00bondi-beach.mp4",
    "/thumb/../../etc/passwd",
    "/item/../../etc/passwd",
])
def test_path_traversal_is_404(client, path):
    assert client.get(path).status_code == 404


def test_raw_path_as_is_over_asgi(lib_root):
    """Send un-normalised paths straight to the ASGI app, as a raw HTTP client could."""
    import asyncio
    app = app_mod.create_app(lib_root)

    async def status(path):
        sent = []
        scope = {"type": "http", "method": "GET", "path": path, "raw_path": path.encode(), "query_string": b"",
                 "headers": [], "scheme": "http", "server": ("t", 80), "client": ("c", 1), "root_path": "",
                 "http_version": "1.1", "app": app}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            sent.append(msg)
        await app(scope, receive, send)
        return sent[0]["status"]

    for p in ("/raw/../../etc/passwd", "/raw/clips/../../../etc/passwd", "/raw/./clips/bondi-beach.mp4",
              "/browse/../..", "/item/../../etc/passwd", "/thumb/clips/../../x.jpg"):
        assert asyncio.run(status(p)) == 404


def test_symlinks_outside_root_rejected(lib_root, tmp_path):
    secret = tmp_path / "secret.jpg"
    shutil.copy(lib_root / "photos" / "sunset.jpg", secret)
    (lib_root / "photos" / "link.jpg").symlink_to(secret)
    (lib_root / "outside").symlink_to(tmp_path, target_is_directory=True)
    cfg = app_mod.load_config(lib_root)
    assert app_mod.safe_path(cfg, "photos/link.jpg") is None
    assert app_mod.safe_path(cfg, "outside/secret.jpg") is None
    lib = app_mod.Library(cfg)
    lib.scan()
    assert "photos/link.jpg" not in keys(lib)
    c = TestClient(app_mod.create_app(lib_root))
    assert c.get("/raw/photos/link.jpg").status_code == 404
    assert c.get("/raw/outside/secret.jpg").status_code == 404
    # follow_symlinks only allows links that stay inside the root
    (lib_root / ".media-notes" / "config.yaml").write_text("follow_symlinks: true\n")
    (lib_root / "photos" / "inside.jpg").symlink_to(lib_root / "photos" / "sunset.jpg")
    cfg = app_mod.load_config(lib_root)
    assert app_mod.safe_path(cfg, "photos/inside.jpg") is not None
    assert app_mod.safe_path(cfg, "photos/link.jpg") is None


def test_extra_source_and_read_only_sidecar(lib_root, tmp_path):
    movies = tmp_path / "movies"
    movies.mkdir()
    shutil.copy(lib_root / "clips" / "fractal.webm", movies / "film.webm")
    (lib_root / ".media-notes").mkdir(exist_ok=True)
    (lib_root / ".media-notes" / "config.yaml").write_text(
        f"title: Test\nsources:\n  - name: movies\n    path: {movies}\n")
    side = lib_root / "_sidecars" / "movies"
    side.mkdir(parents=True)
    (side / "film.webm.md").write_text("---\ntitle: A film\ntags: [cinema]\n---\nNotes.")
    c = TestClient(app_mod.create_app(lib_root))
    lib = c.app.state.lib
    row = lib.item("movies:film.webm")
    assert row["title"] == "A film" and lib.tags_of(row["id"]) == ["cinema"]
    assert "_sidecars/movies/film.webm.md" not in keys(lib)
    assert c.get("/item/movies:film.webm").status_code == 200
    assert c.get("/raw/movies:film.webm", headers={"Range": "bytes=0-3"}).status_code == 206
    assert c.get("/raw/movies:../lib/photos/sunset.jpg").status_code == 404


# ---------------------------------------------------------------- pages and degraded mode

def test_all_pages_render(client):
    for url in ["/", "/browse/", "/browse/clips", "/item/clips/bondi-beach.mp4", "/item/clips/test-bars.mkv",
                "/item/audio/kookaburra-tone.mp3", "/item/photos/sunset.jpg", "/page/notes/trip-plan.md",
                "/tags", "/tag/family", "/collections", "/collection/collections/best-of-2026.md",
                "/search?q=beach", "/thumb/photos/sunset.jpg", "/static/htmx.min.js"]:
        assert client.get(url).status_code == 200, url
    assert "may not play in this browser" in client.get("/item/clips/test-bars.mkv").text
    assert 'kind="subtitles"' in client.get("/item/clips/bondi-beach.mp4").text
    assert client.post("/rescan").status_code == 200


def test_no_cdn_or_external_urls(client):
    for url in ["/", "/item/clips/bondi-beach.mp4", "/search?q=x"]:
        html = client.get(url).text
        assert "https://" not in html and "cdn" not in html.lower()


def test_runs_without_ffmpeg(lib_root, monkeypatch):
    monkeypatch.setattr(app_mod.shutil, "which", lambda name: None)
    c = TestClient(app_mod.create_app(lib_root))
    assert c.app.state.lib.ffmpeg is None
    r = c.get("/thumb/clips/bondi-beach.mp4")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert c.get("/thumb/photos/sunset.jpg").headers["content-type"] == "image/jpeg"
    assert c.get("/item/clips/bondi-beach.mp4").status_code == 200


# ---------------------------------------------------------------- browse view

def test_browse_defaults_to_list_and_remembers_choice(client):
    html = client.get("/browse/").text
    assert 'class="folders"' in html and 'class="rows"' not in html  # root has only folders
    html = client.get("/browse/clips").text
    assert 'class="rows"' in html and "grid files" not in html       # list is the default
    r = client.get("/browse/clips", params={"view": "grid"})
    assert "grid files" in r.text and "mn_view=grid" in r.headers.get("set-cookie", "")
    assert "grid files" in client.get("/browse/photos").text          # cookie carries to other folders
    client.get("/browse/clips", params={"view": "list"})
    assert 'class="rows"' in client.get("/browse/photos").text


def test_browse_lists_folders_before_files(lib_root):
    (lib_root / "photos" / "2026 Cairns").mkdir()
    html = TestClient(app_mod.create_app(lib_root)).get("/browse/photos").text
    assert "Folders (1)" in html and "Files (3)" in html
    assert html.index("2026 Cairns") < html.index("Sunset over the harbour")


# ---------------------------------------------------------------- sort, filter, settings

def fake(name, size=0, mtime=0, tags=(), kind="image", title=None):
    return {"relpath": f"d/{name}", "title": title or name.rsplit(".", 1)[0], "size": size, "mtime": mtime,
            "tags": list(tags), "kind": kind, "dir": "d"}


def names(rows):
    return [r["relpath"][2:] for r in rows]


def test_sort_rows():
    rows = [fake("IMG_10.jpg", 5, 3, ["b"]), fake("IMG_2.jpg", 9, 1), fake("a.jpg", 1, 2, ["a"])]
    assert names(app_mod.sort_rows(rows, "name-asc")) == ["a.jpg", "IMG_2.jpg", "IMG_10.jpg"]  # natural order
    assert names(app_mod.sort_rows(rows, "name-desc")) == ["IMG_10.jpg", "IMG_2.jpg", "a.jpg"]
    assert names(app_mod.sort_rows(rows, "size-desc")) == ["IMG_2.jpg", "IMG_10.jpg", "a.jpg"]
    assert names(app_mod.sort_rows(rows, "date-asc")) == ["IMG_2.jpg", "a.jpg", "IMG_10.jpg"]
    assert names(app_mod.sort_rows(rows, "tags-asc")) == ["a.jpg", "IMG_10.jpg", "IMG_2.jpg"]
    assert names(app_mod.sort_rows(rows, "tags-desc")) == ["IMG_10.jpg", "a.jpg", "IMG_2.jpg"]  # untagged last
    assert names(app_mod.sort_rows(rows, "bogus")) == ["a.jpg", "IMG_2.jpg", "IMG_10.jpg"]


def test_text_matches():
    assert app_mod.text_matches("", "anything")
    assert app_mod.text_matches("bondi BEACH", "bondi-beach.mp4")
    assert not app_mod.text_matches("bondi coogee", "bondi-beach.mp4")
    assert not app_mod.text_matches("beach -bondi", "bondi-beach.mp4")
    assert app_mod.text_matches("beach -manly", "bondi-beach.mp4")


def test_saved_filter_matching_and_cleaning():
    f = app_mod.SavedFilter.from_dict({"name": "Big videos!", "kinds": ["video", "nope"], "tags": "#Travel",
                                       "min_mb": "1", "max_mb": "-3", "days": "x", "sort": "evil", "recursive": 1})
    assert (f.id, f.kinds, f.tags, f.min_mb, f.max_mb, f.days, f.sort, f.recursive) == \
        ("big-videos", ["video"], ["travel"], 1.0, None, None, "", True)
    vid = fake("a.mp4", 2_000_000, tags=["travel/nsw"], kind="video")
    assert f.matches(vid)
    assert not f.matches(fake("b.mp4", 500_000, tags=["travel"], kind="video"))  # too small
    assert not f.matches(fake("c.jpg", 2_000_000, tags=["travel"]))               # wrong kind
    assert not f.matches(fake("d.mp4", 2_000_000, kind="video"))                  # untagged
    recent = app_mod.SavedFilter(id="r", name="r", days=7)
    assert recent.matches(fake("e.jpg", mtime=1_000_000), now=1_000_000 + 86400)
    assert not recent.matches(fake("e.jpg", mtime=1_000_000), now=1_000_000 + 8 * 86400)
    assert app_mod.SavedFilter.from_dict({"name": "  "}) is None


def test_settings_round_trip(lib_root):
    cfg = app_mod.load_config(lib_root)
    cfg.data_dir.mkdir(exist_ok=True)
    assert app_mod.load_settings(cfg).filters == []  # no file yet
    st = app_mod.Settings(default_view="grid", default_sort="size-desc",
                          filters=[app_mod.SavedFilter(id="x", name="X", kinds=["video"], recursive=True)])
    app_mod.save_settings(cfg, st)
    again = app_mod.load_settings(cfg)
    assert again == st
    assert not list(cfg.data_dir.glob("*.tmp"))
    (cfg.data_dir / "settings.yaml").write_text("filters: [{name: [broken}")  # bad YAML falls back to defaults
    assert app_mod.load_settings(cfg) == app_mod.Settings()


def test_browse_quick_filter_and_sort(client):
    html = client.get("/browse/photos", params={"q": "sun"}).text
    assert "Sunset over the harbour" in html and "blue-mountains" not in html and "Files (1) matching" in html
    r = client.get("/browse/photos", params={"sort": "size-desc"})
    assert "mn_sort=size-desc" in r.headers.get("set-cookie", "")
    html = client.get("/browse/photos").text                      # sort remembered
    assert '<option value="size-desc" selected>' in html
    assert html.index("Sunset over the harbour") < html.index("uluru")  # 15 KB before 1.5 KB
    assert "Nothing matches." in client.get("/browse/photos", params={"q": "zzz"}).text


def test_settings_create_apply_edit_delete(client):
    r = client.post("/settings/filter", data={"name": "Family videos", "kinds": ["video"], "tags": "family",
                                              "recursive": "1", "sort": "name-desc"}, follow_redirects=False)
    assert r.status_code == 303
    html = client.get("/settings").text
    assert "Family videos" in html and "includes subfolders" in html
    root = client.get("/browse/").text
    assert 'href="?f=family-videos"' in root
    html = client.get("/browse/", params={"f": "family-videos"}).text
    assert "Bondi beach day" in html and "clips/" in html and "Folders (" not in html
    assert "Sunset over the harbour" not in html and "fractal" not in html
    client.post("/settings/filter", data={"name": "Family videos"})  # same name again gets a new id
    assert "family-videos-2" in client.get("/settings").text
    client.post("/settings/filter", data={"id": "family-videos", "name": "Renamed", "kinds": ["image"]})
    html = client.get("/settings").text
    assert "Renamed" in html and "edit=family-videos" in html
    client.post("/settings/filter/delete", data={"id": "family-videos"})
    client.post("/settings/filter/delete", data={"id": "family-videos-2"})
    assert "No saved filters yet." in client.get("/settings").text


def test_settings_defaults_apply(client):
    client.post("/settings/defaults", data={"default_view": "grid", "default_sort": "date-desc"})
    html = client.get("/browse/photos").text
    assert "grid files" in html and '<option value="date-desc" selected>' in html
    client.post("/settings/defaults", data={"default_view": "nonsense"})
    assert "grid files" in client.get("/browse/photos").text  # invalid value ignored


# ---------------------------------------------------------------- search palette

def test_search_palette(client):
    html = client.get("/browse/").text
    assert 'id="searchbtn"' in html and '<dialog' in html and 'id="palette"' in html and not re.search(r'<input[^>]*id="q"', html)
    hx = {"HX-Request": "true", "HX-Target": "pres"}
    frag = client.get("/search", params={"q": "wobbegong"}, headers=hx).text
    assert 'class="hit"' in frag and "/item/clips/bondi-beach.mp4" in frag and "<html" not in frag
    assert "No results." in client.get("/search", params={"q": "zzzqqq"}, headers=hx).text
    assert "Type to search" in client.get("/search", params={"q": ""}, headers=hx).text
    assert re.search(r'<input[^>]*id="q"', client.get("/search").text)  # the full page keeps its own box


def test_breadcrumb_sits_above_folders_and_files(lib_root):
    (lib_root / "photos" / "2026 Cairns").mkdir()
    html = TestClient(app_mod.create_app(lib_root)).get("/browse/photos").text
    nav = html.index('aria-label="Folder path"')
    assert html.index('id="filter"') < nav < html.index("Folders (1)") < html.index("Files (3)")
    assert 'href="/browse/"' in html[nav:nav + 600] and "↑ Up" in html[nav:nav + 600]
    assert re.search(r'<span[^>]*aria-current="page"[^>]*>photos</span>', html)  # current folder isn't a link
    assert "↑ Up" not in TestClient(app_mod.create_app(lib_root)).get("/browse/").text  # nothing above the root
