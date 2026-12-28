"""Tests for media-notes v0. Run from the repo root:

    uv run --with pytest --with-requirements app.py pytest
"""
import importlib.util
import os
import re
import shutil
import time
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
    html = TestClient(app_mod.create_app(lib_root)).get("/item/photos/uluru.webp").text
    assert 'id="colpanel"' in html and "by its query" in html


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



# ---------------------------------------------------------------- editing tags and collections

def test_edit_frontmatter_keeps_body_and_other_keys(tmp_path):
    p = tmp_path / "n.md"
    body = "Body line one.\n\n  indented [[link]] #inline\n\n---\nnot frontmatter\n"
    p.write_text("---\ntitle: Keep me\nrating: 4\ntags: [a]\ncustom: {x: 1}\n---\n" + body)
    assert app_mod.edit_frontmatter(p, lambda m: m.__setitem__("tags", ["a", "b"]))
    text = p.read_text()
    assert text.endswith("---\n" + body)
    assert text.index("title:") < text.index("rating:") < text.index("tags:") < text.index("custom:")
    assert not app_mod.edit_frontmatter(p, lambda m: None)                     # no change, no write
    q = tmp_path / "plain.md"
    q.write_text("# Just text\n")
    app_mod.edit_frontmatter(q, lambda m: m.__setitem__("tags", ["x"]))
    assert q.read_text() == "---\ntags:\n- x\n---\n# Just text\n"
    bad = tmp_path / "bad.md"
    bad.write_text("---\ntags: [unclosed\n---\nbody\n")
    with pytest.raises(app_mod.WriteError):
        app_mod.edit_frontmatter(bad, lambda m: m.__setitem__("tags", ["x"]))
    assert bad.read_text() == "---\ntags: [unclosed\n---\nbody\n"             # untouched
    assert not list(tmp_path.glob(".*.tmp"))


def test_clean_tag():
    assert app_mod.clean_tag("  #Road Trip ") == "road-trip"
    assert app_mod.clean_tag("travel/NSW/") == "travel/nsw"
    for bad in ["", "#", "2026", "a b<c", "x" * 61]:
        with pytest.raises(app_mod.WriteError):
            app_mod.clean_tag(bad)


def test_add_and_remove_tag_on_media_creates_sidecar(client, lib_root):
    assert not (lib_root / "photos" / "uluru.webp.md").exists()
    r = client.post("/api/tags/add", data={"key": "photos/uluru.webp", "tag": "Red Centre"},
                    headers={"HX-Request": "true"})
    assert 'id="tagpanel"' in r.text and "#red-centre" in r.text and "<html" not in r.text
    assert "tags:\n- red-centre\n" in (lib_root / "photos" / "uluru.webp.md").read_text()
    assert "Uluru" in client.get("/tag/red-centre").text or "uluru" in client.get("/tag/red-centre").text
    client.post("/api/tags/add", data={"key": "photos/uluru.webp", "tag": "red-centre"})  # duplicate ignored
    assert (lib_root / "photos" / "uluru.webp.md").read_text().count("red-centre") == 1
    r = client.post("/api/tags/remove", data={"key": "photos/uluru.webp", "tag": "red-centre"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/item/photos/uluru.webp"
    assert "red-centre" not in (lib_root / "photos" / "uluru.webp.md").read_text()
    assert "uluru" not in client.get("/tag/red-centre").text


def test_tag_edit_keeps_existing_sidecar_text(client, lib_root):
    sc = lib_root / "clips" / "bondi-beach.mp4.md"
    body_before = sc.read_text().split("---\n", 2)[2]
    client.post("/api/tags/add", data={"key": "clips/bondi-beach.mp4", "tag": "surf"})
    text = sc.read_text()
    assert text.split("---\n", 2)[2] == body_before and "rating: 4" in text and "- surf" in text
    html = client.get("/item/clips/bondi-beach.mp4").text
    assert "Remove tag surf" in html


def test_inline_tags_are_not_removable(client):
    html = client.get("/item/photos/sunset.jpg").text   # #golden-hour is written in the note text
    assert "Remove tag golden-hour" not in html and "in text" in html and "Remove tag family" in html


def test_bad_tag_shows_error(client):
    r = client.post("/api/tags/add", data={"key": "photos/uluru.webp", "tag": "1234"}, headers={"HX-Request": "true"})
    assert 'class="err"' in r.text


def test_tag_a_page(client, lib_root):
    client.post("/api/tags/add", data={"key": "notes/packing-list.md", "tag": "checklist"})
    text = (lib_root / "notes" / "packing-list.md").read_text()
    assert text.startswith("---\ntags:\n- checklist\n---\n# Packing list\n")
    assert "#checklist" in client.get("/page/notes/packing-list.md").text


def test_add_to_existing_and_new_collection(client, lib_root):
    col = lib_root / "collections" / "best-of-2026.md"
    client.post("/api/collections/add", data={"key": "photos/uluru.webp", "collection": "collections/best-of-2026.md"})
    assert "- photos/uluru.webp" in col.read_text() and "Hand-picked photos first" in col.read_text()
    lib = client.app.state.lib
    members = [app_mod.row_key(r) for r, _ in lib.collection_members(lib.item("collections/best-of-2026.md")) if r]
    assert members[:3] == ["photos/sunset.jpg", "photos/blue-mountains.png", "photos/uluru.webp"]
    client.post("/api/collections/remove", data={"key": "photos/uluru.webp", "collection": "collections/best-of-2026.md"})
    assert "uluru" not in col.read_text()
    # removing a hand-picked item written in short form also works
    client.post("/api/collections/remove", data={"key": "photos/sunset.jpg", "collection": "collections/best-of-2026.md"})
    assert "sunset" not in col.read_text()
    r = client.post("/api/collections/add", data={"key": "clips/fractal.webm", "new": "Road Trip 2027"},
                    headers={"HX-Request": "true"})
    assert "Road Trip 2027" in r.text
    new = lib_root / "collections" / "road-trip-2027.md"
    assert "type: collection" in new.read_text() and "- clips/fractal.webm" in new.read_text()
    assert "Fractal" in client.get("/collection/collections/road-trip-2027.md").text or \
        "fractal" in client.get("/collection/collections/road-trip-2027.md").text
    client.post("/api/collections/add", data={"key": "clips/fractal.webm", "new": "Road Trip 2027"})
    assert (lib_root / "collections" / "road-trip-2027-2.md").exists()          # never overwrites


def test_query_members_cannot_be_removed_by_hand(client):
    html = client.get("/item/clips/bondi-beach.mp4").text   # in Best of 2026 by its family+video query
    assert "by its query" in html and "Remove from collection Best of 2026" not in html


def test_read_only_source_tags_go_to_main_sidecars(lib_root, tmp_path):
    movies = tmp_path / "movies"
    movies.mkdir()
    shutil.copy(lib_root / "clips" / "fractal.webm", movies / "film.webm")
    (lib_root / ".media-notes").mkdir(exist_ok=True)
    (lib_root / ".media-notes" / "config.yaml").write_text(f"sources:\n  - name: movies\n    path: {movies}\n")
    c = TestClient(app_mod.create_app(lib_root))
    c.post("/api/tags/add", data={"key": "movies:film.webm", "tag": "cinema"})
    assert "cinema" in (lib_root / "_sidecars" / "movies" / "film.webm.md").read_text()
    assert not (movies / "film.webm.md").exists()
    assert c.app.state.lib.tags_of(c.app.state.lib.item("movies:film.webm")["id"]) == ["cinema"]


def test_writes_refuse_other_websites(client, lib_root):
    for url, data in [("/api/tags/add", {"key": "photos/uluru.webp", "tag": "x"}),
                      ("/api/collections/add", {"key": "photos/uluru.webp", "new": "Evil"}),
                      ("/settings/filter", {"name": "Evil"}), ("/rescan", {})]:
        assert client.post(url, data=data, headers={"Origin": "https://evil.example"}).status_code == 403
        assert client.post(url, data=data, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert not (lib_root / "photos" / "uluru.webp.md").exists()
    ok = client.post("/api/tags/add", data={"key": "photos/uluru.webp", "tag": "fine"},
                     headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"})
    assert ok.status_code in (200, 303) and (lib_root / "photos" / "uluru.webp.md").exists()


def test_write_to_missing_item_is_refused(client):
    r = client.post("/api/tags/add", data={"key": "../../etc/passwd", "tag": "x"}, follow_redirects=False)
    assert r.status_code == 303


# ---------------------------------------------------------------- manage: rename, move, trash

@pytest.fixture
def fake_trash(monkeypatch):
    import send2trash
    sent = []

    def fake(path):
        sent.append(Path(path).name)
        p = Path(path)
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    monkeypatch.setattr(send2trash, "send2trash", fake)
    return sent


def manage(client, op, sel=(), dirs=(), **form):
    data = {"op": op, "sel": list(sel), "dirs": list(dirs), "back": "/browse/?manage=1", **form}
    return client.post("/api/manage", data=data, follow_redirects=False)


def test_rename_media_moves_companions_and_fixes_links(client, lib_root):
    r = manage(client, "rename", ["clips/bondi-beach.mp4"], name="Bondi swim")  # extension kept automatically
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    clips = lib_root / "clips"
    assert (clips / "Bondi swim.mp4").exists() and not (clips / "bondi-beach.mp4").exists()
    assert (clips / "Bondi swim.mp4.md").exists() and (clips / "Bondi swim.en.vtt").exists()
    assert "![[Bondi swim.mp4]]" in (lib_root / "notes" / "trip-plan.md").read_text()
    lib = client.app.state.lib
    row = lib.item("clips/Bondi swim.mp4")
    assert row["title"] == "Bondi beach day" and "family" in lib.tags_of(row["id"])
    assert lib.item("clips/bondi-beach.mp4") is None
    html = client.get("/page/notes/trip-plan.md").text
    assert "/raw/clips/Bondi%20swim.mp4" in html and "[[bondi-beach" not in html
    best = [app_mod.row_key(r) for r, _ in lib.collection_members(lib.item("collections/best-of-2026.md")) if r]
    assert "clips/Bondi swim.mp4" in best


def test_rename_refusals(client, lib_root):
    for name in ["", "a/b", ".hidden", ".."]:
        r = manage(client, "rename", ["photos/uluru.webp"], name=name)
        assert "err=" in r.headers["location"]
    r = manage(client, "rename", ["photos/uluru.webp"], name="sunset.jpg")  # different extension: kept as .webp
    assert (lib_root / "photos" / "sunset.jpg.webp").exists()
    r = manage(client, "rename", ["photos/sunset.jpg.webp"], name="blue-mountains.png")
    assert (lib_root / "photos" / "blue-mountains.png.webp").exists()
    (lib_root / "photos" / "taken.webp").write_bytes(b"x")
    r = manage(client, "rename", ["photos/blue-mountains.png.webp"], name="taken")
    assert "already+exists" in r.headers["location"] and (lib_root / "photos" / "blue-mountains.png.webp").exists()
    r = manage(client, "rename", ["photos/sunset.jpg", "photos/taken.webp"], name="x")
    assert "one+item" in r.headers["location"]


def test_move_files_to_new_folder_updates_paths(client, lib_root):
    r = manage(client, "move", ["photos/sunset.jpg", "photos/blue-mountains.png"], dest="Trips/Sydney")
    assert "Moved+2+items" in r.headers["location"]
    new = lib_root / "Trips" / "Sydney"
    assert (new / "sunset.jpg").exists() and (new / "sunset.jpg.md").exists() and (new / "blue-mountains.png").exists()
    plan = (lib_root / "notes" / "trip-plan.md").read_text()
    assert "![[Trips/Sydney/sunset.jpg]]" in plan       # written with a path: gets the new path
    assert "![[blue-mountains.png]]" in plan              # bare name still unique: left alone
    col = (lib_root / "collections" / "best-of-2026.md").read_text()
    assert "- Trips/Sydney/sunset.jpg" in col and "- Trips/Sydney/blue-mountains.png" in col
    assert "Hand-picked photos first" in col


def test_move_folder_and_refuse_into_itself(client, lib_root):
    r = manage(client, "move", dirs=["photos"], dest="photos/inner")
    assert "into+itself" in r.headers["location"] and (lib_root / "photos" / "sunset.jpg").exists()
    manage(client, "move", dirs=["photos"], dest="archive")
    assert (lib_root / "archive" / "photos" / "uluru.webp").exists() and not (lib_root / "photos").exists()
    assert "![[archive/photos/sunset.jpg]]" in (lib_root / "notes" / "trip-plan.md").read_text()
    lib = client.app.state.lib
    assert lib.item("archive/photos/sunset.jpg")["title"] == "Sunset over the harbour"
    assert lib.item("photos/sunset.jpg") is None


def test_rename_page_updates_wikilinks(client, lib_root):
    manage(client, "rename", ["notes/packing-list.md"], name="What to pack")
    assert (lib_root / "notes" / "What to pack.md").exists()
    assert "[[What to pack]]" in (lib_root / "notes" / "trip-plan.md").read_text()
    assert "[[packing-list]]" not in (lib_root / "notes" / "trip-plan.md").read_text()
    # the moved page's own outgoing links still work
    assert "/page/notes/trip-plan.md" in client.get("/page/notes/What%20to%20pack.md").text


def test_trash_goes_to_system_trash_with_companions(client, lib_root, fake_trash):
    r = manage(client, "delete", ["clips/bondi-beach.mp4"])
    assert "system+trash" in r.headers["location"]
    assert sorted(fake_trash) == ["bondi-beach.en.vtt", "bondi-beach.mp4", "bondi-beach.mp4.md"]
    assert client.app.state.lib.item("clips/bondi-beach.mp4") is None
    assert 'class="broken"' in client.get("/page/notes/trip-plan.md").text  # link now shows as broken
    manage(client, "delete", dirs=["audio"])
    assert "audio" in fake_trash and not (lib_root / "audio").exists()
    assert client.app.state.lib.item("audio/kookaburra-tone.mp3") is None


def test_trash_falls_back_to_app_folder(client, lib_root, monkeypatch):
    import send2trash

    def broken(path):
        raise OSError("no trash here")
    monkeypatch.setattr(send2trash, "send2trash", broken)
    r = manage(client, "delete", ["photos/uluru.webp"])
    assert "app%27s+trash" in r.headers["location"] or "app's+trash" in r.headers["location"]
    kept = list((lib_root / ".media-notes" / "trash").rglob("uluru.webp"))
    assert len(kept) == 1 and not (lib_root / "photos" / "uluru.webp").exists()


def test_manage_refusals(client, lib_root, tmp_path):
    assert "err=" in manage(client, "delete")                      .headers["location"]  # nothing ticked
    assert "err=" in manage(client, "delete", dirs=[""])           .headers["location"]  # top folder
    assert "err=" in manage(client, "delete", ["../../etc/passwd"]).headers["location"]
    assert "err=" in manage(client, "move", ["photos/uluru.webp"], dest="../out").headers["location"]
    assert "err=" in manage(client, "move", ["photos/uluru.webp"], dest=".media-notes").headers["location"]
    assert (lib_root / "photos" / "uluru.webp").exists()
    r = client.post("/api/manage", data={"op": "delete", "sel": ["photos/uluru.webp"]},
                    headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and (lib_root / "photos" / "uluru.webp").exists()
    r = client.post("/api/manage", data={"op": "delete", "sel": ["photos/uluru.webp"], "back": "https://evil.example/"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/")                    # never redirects off-site


def test_read_only_source_cannot_be_managed(lib_root, tmp_path):
    movies = tmp_path / "movies"
    movies.mkdir()
    shutil.copy(lib_root / "clips" / "fractal.webm", movies / "film.webm")
    (lib_root / ".media-notes").mkdir(exist_ok=True)
    (lib_root / ".media-notes" / "config.yaml").write_text(f"sources:\n  - name: movies\n    path: {movies}\n")
    c = TestClient(app_mod.create_app(lib_root))
    r = c.post("/api/manage", data={"op": "delete", "sel": ["movies:film.webm"], "back": "/"}, follow_redirects=False)
    assert "read-only" in r.headers["location"] and (movies / "film.webm").exists()
    assert "Manage" not in c.get("/browse/movies:").text.split("</header>")[1]


def test_manage_mode_ui(client):
    html = client.get("/browse/photos").text
    assert 'class="pick"' not in html and ">Manage<" in html
    html = client.get("/browse/photos", params={"manage": "1", "view": "grid"}).text
    assert 'class="rows picking"' in html and 'id="manage"' in html and 'value="photos/sunset.jpg"' in html
    assert 'id="pickall"' in html and ">Done<" in html
    html = client.get("/browse/", params={"manage": "1"}).text
    assert 'name="dirs"' in html and 'value="photos"' in html
    item = client.get("/item/photos/uluru.webp").text
    assert "Manage this file" in item and 'value="uluru.webp"' in item


def test_single_item_rename_redirects_to_new_page(client):
    r = client.post("/api/manage", data={"op": "rename", "sel": "photos/uluru.webp", "single": "1",
                                         "name": "Uluru at dusk", "back": "/item/photos/uluru.webp"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/item/photos/Uluru%20at%20dusk.webp")
    assert "Renamed." in client.get(r.headers["location"]).text


def test_list_view_type_column(client):
    html = client.get("/browse/clips").text
    assert ">Type<" in html and re.search(r'class="ty"[^>]*>Video<small> MP4</small>', html)
    assert re.search(r'>Video<small> MKV</small>', html)
    rows = [fake("b.mp4", kind="video"), fake("a.md", kind="page"), fake("c.jpg"), fake("a.jpg")]
    assert names(app_mod.sort_rows(rows, "type-asc")) == ["a.md", "a.jpg", "c.jpg", "b.mp4"]  # Doc, Picture, Video
    assert names(app_mod.sort_rows(rows, "type-desc"))[0] == "b.mp4"
    html = client.get("/browse/", params={"q": "", "sort": "type-asc"}).text
    assert '<option value="type-asc" selected>' in html
    assert ">Picture<" in client.get("/search").text  # friendly names on the search page too


# ---------------------------------------------------------------- tools: quick collections, media info

def age(lib_root, rel, days):
    t = time.time() - days * 86400
    os.utime(lib_root / rel, (t, t))


def test_collection_query_days_name_sort(lib_root):
    age(lib_root, "photos/uluru.webp", 3)
    age(lib_root, "photos/blue-mountains.png", 10)
    age(lib_root, "photos/sunset.jpg", 40)
    (lib_root / "collections" / "recent.md").write_text(
        "---\ntype: collection\nquery: {kind: image, days: 14, sort: date-desc}\n---\n")
    (lib_root / "collections" / "named.md").write_text(
        "---\ntype: collection\nquery: {name: 'bondi -zzz', sort: name-asc}\n---\n")
    lib = app_mod.Library(app_mod.load_config(lib_root))
    lib.scan()
    rec = [app_mod.row_key(r) for r, _ in lib.collection_members(lib.item("collections/recent.md"))]
    assert rec == ["photos/uluru.webp", "photos/blue-mountains.png"]            # newest first, 40-day-old left out
    named = [app_mod.row_key(r) for r, _ in lib.collection_members(lib.item("collections/named.md"))]
    assert named == ["clips/bondi-beach.mp4"]


def test_tools_create_recent_and_named_collections(client, lib_root):
    assert ">Tools<" in client.get("/").text and "Recent files collection" in client.get("/tools").text
    r = client.post("/tools/collection", data={"mode": "recent", "days": "7", "kind": "media"}, follow_redirects=False)
    assert r.headers["location"] == "/collection/collections/last-7-days.md"
    text = (lib_root / "collections" / "last-7-days.md").read_text()
    assert "type: collection" in text and "days: 7" in text and "sort: date-desc" in text and "- video" in text
    r = client.post("/tools/collection", data={"mode": "recent", "days": "7", "kind": "media"}, follow_redirects=False)
    assert "already+exists" in r.headers["location"]                            # no duplicate
    assert not (lib_root / "collections" / "last-7-days-2.md").exists()
    r = client.post("/tools/collection", data={"mode": "recent", "days": "custom", "custom_days": "45", "kind": "video"},
                    follow_redirects=False)
    assert "last-45-days-videos" in r.headers["location"]
    r = client.post("/tools/collection", data={"mode": "named", "name": "Bondi", "kind": "", "title": ""},
                    follow_redirects=False)
    html = client.get(r.headers["location"]).text
    assert "Bondi beach day" in html and "Sunset" not in html
    for bad in [{"mode": "recent", "days": "custom", "custom_days": "0"}, {"mode": "named", "name": "-only"}]:
        assert "err=" in client.post("/tools/collection", data=bad, follow_redirects=False).headers["location"]
    assert client.post("/tools/collection", data={"mode": "named", "name": "x"},
                       headers={"Origin": "https://evil.example"}).status_code == 403


def test_media_info_extraction(client, lib_root):
    lib = client.app.state.lib
    assert lib.info_counts()[0] == 0
    lib.extract_media_info()  # what the background thread runs
    assert lib.media_info(lib.item("photos/sunset.jpg"))["width"] == 800
    assert lib.media_info(lib.item("photos/sunset.jpg"))["height"] == 500
    if lib.ffprobe:
        v = lib.media_info(lib.item("clips/bondi-beach.mp4"))
        assert (v["width"], v["height"], v["codec"]) == (320, 180, "h264") and 5.5 < v["duration"] < 6.5
        a = lib.media_info(lib.item("audio/kookaburra-tone.mp3"))
        assert a["width"] is None and 3.5 < a["duration"] < 4.5
        html = client.get("/item/clips/bondi-beach.mp4").text
        assert "320×180" in html and "180p" in html and "0:06" in html
        assert "MP4 · 180p" in client.get("/browse/clips").text
        have, total = lib.info_counts()
        assert have == total
    assert "800×500" in client.get("/item/photos/sunset.jpg").text
    # a changed file counts as missing again; a renamed one keeps its info
    os.utime(lib_root / "photos" / "uluru.webp", (1, 1))
    lib.scan()
    assert lib.media_info(lib.item("photos/uluru.webp")) is None
    client.post("/api/manage", data={"op": "rename", "sel": "photos/sunset.jpg", "name": "harbour", "back": "/"})
    assert lib.media_info(lib.item("photos/harbour.jpg"))["width"] == 800


def test_media_info_without_ffprobe(lib_root, monkeypatch):
    monkeypatch.setattr(app_mod.shutil, "which", lambda name: None)
    c = TestClient(app_mod.create_app(lib_root))
    lib = c.app.state.lib
    lib.extract_media_info()
    assert lib.media_info(lib.item("photos/uluru.webp"))["width"] == 400
    assert lib.media_info(lib.item("clips/bondi-beach.mp4")) is None
    assert "ffprobe wasn" in c.get("/tools").text


def test_media_info_job_runs_in_background(client):
    r = client.post("/tools/media-info/start", headers={"HX-Request": "true"})
    assert 'id="infostatus"' in r.text
    lib = client.app.state.lib
    for _ in range(100):
        if not lib.info_job["running"]:
            break
        time.sleep(0.05)
    assert lib.info_job["done"] == lib.info_job["total"] > 0
    assert "media files have resolution info" in client.get("/tools/media-info/status").text


def test_res_and_duration_labels():
    assert app_mod.res_label(3840, 2160) == "4K" and app_mod.res_label(1080, 1920) == "1080p"
    assert app_mod.res_label(1280, 720) == "720p" and app_mod.res_label(None, 5) == ""
    assert app_mod.duration_label(6.2) == "0:06" and app_mod.duration_label(3725) == "1:02:05"


# ---------------------------------------------------------------- watching

def test_changed_keys_maps_paths(lib_root):
    lib = app_mod.Library(app_mod.load_config(lib_root))
    lib.scan()
    ck = lambda *rels: lib.changed_keys([str(lib_root / r) for r in rels])  # noqa: E731
    # media, pages and sidecars map to the item they belong to
    assert ck("clips/bondi-beach.mp4", "notes/trip-plan.md") == ["clips/bondi-beach.mp4", "notes/trip-plan.md"]
    assert ck("clips/bondi-beach.mp4.md") == ["clips/bondi-beach.mp4"]
    # hidden, the app's own data folder, subtitles and other files are ignored
    assert ck(".media-notes/index.db", "clips/.x.mp4.swp", "clips/bondi-beach.en.vtt", "notes/todo.txt") == []
    # folders, and a removed indexed folder, need a scan
    assert ck("photos") is None
    shutil.rmtree(lib_root / "audio")
    assert ck("audio") is None
    # a deleted file that was never indexed doesn't
    assert ck("gone.txt") == []
    # media removed while its sidecar stays: the sidecar becomes a page, so scan
    (lib_root / "clips/bondi-beach.mp4").unlink()
    assert ck("clips/bondi-beach.mp4") is None


def test_apply_changes_updates_index(lib_root):
    lib = app_mod.Library(app_mod.load_config(lib_root))
    lib.scan()
    shutil.copy(lib_root / "photos/uluru.webp", lib_root / "photos/kata-tjuta.webp")
    (lib_root / "notes/trip-plan.md").write_text("# Trip\n\nSee [[kata-tjuta]] #nt\n")
    assert lib.apply_changes([str(lib_root / "photos/kata-tjuta.webp"),
                              str(lib_root / "notes/trip-plan.md")])["mode"] == "files"
    assert lib.item("photos/kata-tjuta.webp")["kind"] == "image"
    assert lib.backlinks(lib.item("photos/kata-tjuta.webp")["id"])
    shutil.move(lib_root / "photos", lib_root / "pictures")
    assert lib.apply_changes([str(lib_root / "photos"), str(lib_root / "pictures")])["mode"] == "scan"
    assert lib.item("pictures/uluru.webp") and not lib.item("photos/uluru.webp")


def test_watcher_picks_up_new_files(lib_root):
    pytest.importorskip("watchfiles")
    lib = app_mod.Library(app_mod.load_config(lib_root))
    lib.scan()
    lib.start_watcher(delay=0.5)
    try:
        time.sleep(0.5)  # let inotify set up
        (lib_root / "clips/deep/er").mkdir(parents=True)
        time.sleep(2.5)
        shutil.copy(lib_root / "photos/uluru.webp", lib_root / "clips/deep/er/rock.webp")
        for _ in range(100):
            if lib.item("clips/deep/er/rock.webp"):
                break
            time.sleep(0.1)
        assert lib.item("clips/deep/er/rock.webp"), lib.watch
        (lib_root / "clips/deep/er/rock.webp").unlink()
        for _ in range(100):
            if not lib.item("clips/deep/er/rock.webp"):
                break
            time.sleep(0.1)
        assert not lib.item("clips/deep/er/rock.webp")
        assert lib.watch["state"] == "watching"
    finally:
        lib.stop_watcher()


# ---------------------------------------------------------------- triggers

def test_reindex_scopes(lib_root):
    lib = app_mod.Library(app_mod.load_config(lib_root))
    lib.scan()
    shutil.copy(lib_root / "photos/uluru.webp", lib_root / "photos/kata-tjuta.webp")
    shutil.copy(lib_root / "photos/uluru.webp", lib_root / "notes/rock.webp")
    # a folder scope only looks inside that folder
    r = lib.reindex("photos")
    assert r["added"] == 1 and r["removed"] == 0 and r["folder"] == "photos"
    assert lib.item("photos/kata-tjuta.webp") and not lib.item("notes/rock.webp")
    # a scoped scan never removes items outside its folder
    assert lib.item("clips/bondi-beach.mp4") and lib.item("notes/trip-plan.md")
    # one file
    assert lib.reindex("notes/rock.webp")["added"] == 1 and lib.item("notes/rock.webp")
    # a removed folder re-indexes the nearest folder above that still exists
    shutil.rmtree(lib_root / "clips")
    r = lib.reindex("clips/bondi-beach.mp4")
    assert r["folder"] == "" and r["removed"] >= 3 and not lib.item("clips/bondi-beach.mp4")
    # everything
    (lib_root / "audio/kookaburra-tone.mp3").unlink()
    assert lib.reindex("")["removed"] == 1
    with pytest.raises(app_mod.WriteError):
        lib.reindex("../etc")
    with pytest.raises(app_mod.WriteError):
        lib.reindex(".media-notes")


def test_reindex_endpoint(client, lib_root):
    shutil.copy(lib_root / "photos/uluru.webp", lib_root / "photos/kata-tjuta.webp")
    r = client.post("/api/reindex?path=photos")
    assert r.status_code == 200 and r.json()["ok"] and r.json()["added"] == 1
    r = client.post("/api/reindex", data={"path": "photos/kata-tjuta.webp"})
    assert r.json()["updated"] == 1
    assert client.post("/api/reindex").json()["folder"] == ""
    assert client.post("/api/reindex?path=.secret").status_code == 400
    assert client.get("/api/reindex").status_code in (404, 405)
    r = client.post("/api/reindex", headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403


def test_rescan_timer(lib_root):
    lib = app_mod.Library(app_mod.load_config(lib_root))
    lib.scan()
    lib.start_timer(0.01)  # every 0.6 s
    try:
        shutil.copy(lib_root / "photos/uluru.webp", lib_root / "photos/kata-tjuta.webp")
        for _ in range(40):
            if lib.item("photos/kata-tjuta.webp"):
                break
            time.sleep(0.1)
        assert lib.item("photos/kata-tjuta.webp") and lib.watch["last"]["mode"] == "timer"
    finally:
        lib.stop_watcher()


def test_reindex_button_on_folder_pages(client, lib_root):
    page = client.get("/browse/photos").text
    assert 'action="/reindex"' in page and 'value="photos"' in page and "Reindex this folder" in page
    shutil.copy(lib_root / "photos/uluru.webp", lib_root / "photos/kata-tjuta.webp")
    r = client.post("/reindex", data={"path": "photos"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/browse/photos?msg=")
    page = client.get(r.headers["location"]).text
    assert "1 added" in page and "kata-tjuta" in page
    r = client.post("/reindex", data={"path": "photos"}, follow_redirects=False)
    assert "already+up+to+date" in r.headers["location"]
    shutil.rmtree(lib_root / "clips")
    r = client.post("/reindex", data={"path": "clips"}, follow_redirects=False)
    assert r.headers["location"].startswith("/browse/?msg=")
    assert client.post("/reindex", data={"path": "photos"},
                       headers={"Origin": "http://evil.example"}).status_code == 403


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="needs ffprobe")
def test_item_page_reads_media_info_on_first_view(client):
    lib = client.app.state.lib
    assert lib.media_info(lib.item("clips/bondi-beach.mp4")) is None
    page = client.get("/item/clips/bondi-beach.mp4").text
    assert "320×180 · 180p · 0:06" in page and 'id="playerinfo"' not in page
    assert lib.media_info(lib.item("clips/bondi-beach.mp4"))["width"] == 320  # stored for next time
    assert "800×500" in client.get("/item/photos/sunset.jpg").text


def test_item_page_without_ffprobe_asks_the_player(client):
    client.app.state.lib.ffprobe = None
    assert 'id="playerinfo"' in client.get("/item/clips/bondi-beach.mp4").text


# ---------------------------------------------------------------- search views, thumbnail size

def test_search_list_and_grid_views(client):
    page = client.get("/search", params={"q": "beach"}).text  # list by default
    assert 'class="rows"' in page and 'class="head"' in page and "clips/" in page
    assert ">Video<" in page and "<mark>" in page and "data-size=" not in page
    page = client.get("/search", params={"q": "beach", "view": "grid"}).text
    assert 'class="grid files sized"' in page and 'class="rows"' not in page and "data-size=" in page
    assert 'class="grid files sized"' in client.get("/search", params={"q": "beach"}).text  # remembered
    # live typing gets only the results, in the same view
    frag = client.get("/search", params={"q": "beach"}, headers={"HX-Request": "true", "HX-Target": "results"}).text
    assert frag.lstrip().startswith("<div") and "sized" in frag and "<form" not in frag


def test_search_sorting(client):
    def order(sort):
        page = client.get("/search", params={"kind": "image", "sort": sort, "view": "list"}).text
        return [m for m in re.findall(r'href="/item/photos/([\w.-]+)"', page)]
    assert order("name-asc") == ["blue-mountains.png", "sunset.jpg", "uluru.webp"]
    assert order("name-desc") == ["uluru.webp", "sunset.jpg", "blue-mountains.png"]
    assert order("size-desc")[0] == "sunset.jpg"
    # headings keep the query and filters
    page = client.get("/search", params={"q": "sunset", "kind": "image", "sort": "name-asc"}).text
    assert "q=sunset&amp;kind=image&amp;sort=name-desc" in page
    assert client.get("/search", params={"q": "a", "sort": "nonsense"}).status_code == 200


def test_grid_pages_have_size_buttons(client):
    for url in ["/browse/photos?view=grid", "/tag/family", "/collection/collections/all-photos.md"]:
        page = client.get(url).text
        assert "data-size=" in page and "sized" in page, url
    assert "data-size=" not in client.get("/browse/photos?view=list").text


def test_home_shows_24_recent(client, lib_root):
    for i in range(30):
        shutil.copy(lib_root / "photos/uluru.webp", lib_root / f"photos/extra{i}.webp")
    client.app.state.lib.scan()
    recent = client.get("/").text.split("Recent</h2>")[1].split("Tags</h2>")[0]
    assert recent.count('class="card"') == 24


def test_autoplay_setting(client, lib_root):
    url = "/item/clips/bondi-beach.mp4"
    tag = lambda: re.search(r"<video[^>]*>", client.get(url).text).group(0)  # noqa: E731
    assert "data-autoplay" not in tag()  # off by default
    client.post("/settings/defaults", data={"default_view": "grid"})
    assert client.post("/settings/switch/autoplay", data={"autoplay": "1"}).status_code == 204
    assert "data-autoplay" in tag()
    assert app_mod.load_settings(app_mod.load_config(lib_root)).default_view == "grid"  # others kept
    client.post("/settings/defaults", data={"default_view": "list"})
    assert "data-autoplay" in tag()  # saving defaults doesn't turn it off
    assert client.post("/settings/switch/autoplay", data={}, headers={"Origin": "http://evil.example"}).status_code == 403
    client.post("/settings/switch/autoplay", data={})  # an unticked box sends nothing
    assert "data-autoplay" not in tag()
    assert 'name="autoplay"' in client.get("/settings").text
    assert 'name="autoplay"' not in client.get("/item/photos/sunset.jpg").text


def test_shortcut_list_on_every_page(client):
    for url in ["/", "/browse/photos", "/search", "/item/clips/bondi-beach.mp4"]:
        page = client.get(url).text
        assert page.count('id="help"') == 1 and "Keyboard shortcuts" in page, url


def test_start_muted_setting(client):
    url = "/item/clips/bondi-beach.mp4"
    tag = lambda: re.search(r"<video[^>]*>", client.get(url).text).group(0)  # noqa: E731
    assert " muted" not in tag()
    client.post("/settings/switch/autoplay", data={"autoplay": "1"})
    assert client.post("/settings/switch/start_muted", data={"start_muted": "1"}).status_code == 204
    assert " muted" in tag() and "data-autoplay" in tag()  # the two are independent
    client.post("/settings/switch/start_muted", data={})
    assert " muted" not in tag() and "data-autoplay" in tag()
    assert client.post("/settings/switch/filters", data={"filters": "1"}).status_code == 404
