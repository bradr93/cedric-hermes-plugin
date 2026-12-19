"""The Made log on its own: what the hooks pick out of tool results and replies, and the log."""
from __future__ import annotations

import json

import pytest

from conftest import plugin_module

made = plugin_module("made")


# MARK: reading tool results


def test_write_file_logs_the_path_hermes_reports():
    result = json.dumps({"bytes_written": 12, "resolved_path": "/home/h/trip/Leeds trip plan.pdf",
                         "files_modified": ["/home/h/trip/Leeds trip plan.pdf"]})
    found = made.from_tool("write_file", {"path": "trip/Leeds trip plan.pdf"}, result, "ok")
    assert found == [made.Found(kind="pdf", name="Leeds trip plan.pdf", path="/home/h/trip/Leeds trip plan.pdf")]


def test_a_failed_write_logs_nothing():
    assert made.from_tool("write_file", {"path": "/a.md"}, json.dumps({"error": "refused"}), "error") == []
    assert made.from_tool("write_file", {"path": "/a.md"}, json.dumps({"error": "refused"}), None) == []


def test_patch_without_files_modified_falls_back_to_args():
    found = made.from_tool("patch", {"path": "/home/h/notes/packing.md", "old_string": "a", "new_string": "b"},
                           "--- a\n+++ b\n", "ok")
    assert [f.path for f in found] == ["/home/h/notes/packing.md"]
    assert found[0].kind == "note"


def test_a_v4a_patch_logs_each_file_it_touches():
    body = "*** Begin Patch\n*** Add File: /w/a.py\n+x\n*** Update File: /w/b.csv\n@@\n-a\n+b\n" \
           "*** Move File: /w/c.txt -> /w/d.txt\n*** Delete File: /w/e.txt\n*** End Patch"
    found = made.from_tool("patch", {"patch": body}, "ok", "ok")
    assert [(f.path, f.kind) for f in found] == [("/w/a.py", "code"), ("/w/b.csv", "table"), ("/w/d.txt", "note")]


def test_relative_paths_are_skipped():
    assert made.from_tool("write_file", {"path": "notes.md"}, "{}", "ok") == []


def test_media_lines_in_any_tool_count():
    result = "Saved the map.\nMEDIA:/home/h/.hermes/cache/Malham walk map.png\n[[audio_as_voice]]"
    found = made.from_tool("image_generate", {}, result, "ok")
    assert found == [made.Found(kind="image", name="Malham walk map.png", path="/home/h/.hermes/cache/Malham walk map.png")]


def test_tools_that_make_nothing_are_ignored():
    assert made.from_tool("read_file", {"path": "/a.md"}, "contents", "ok") == []
    assert made.from_tool("terminal", {}, "MEDIA: is a word here, not at a line start", "ok") == []


# MARK: reading replies


def test_a_reply_gives_links_images_and_media():
    reply = ("Here are hotels: [Hotels near Leeds station](https://www.booking.com/leeds) and "
             "https://www.nationalrail.co.uk/journey. ![map](https://maps.example/m.png)\n"
             "MEDIA:/home/h/out/plan.pdf")
    found = made.from_reply(reply)
    assert [(f.kind, f.name) for f in found] == [
        ("pdf", "plan.pdf"),
        ("link", "Hotels near Leeds station"),
        ("image", "map"),
        ("link", "nationalrail.co.uk/journey"),
    ]


def test_a_link_shows_once_per_reply():
    found = made.from_reply("[a](https://x.io/p) and again [b](https://x.io/p)")
    assert len(found) == 1


@pytest.mark.parametrize("path,kind", [
    ("/a/B.PNG", "image"), ("/a/b.pdf", "pdf"), ("/a/b.md", "note"), ("/a/b.csv", "table"),
    ("/a/b.docx", "document"), ("/a/b.m4a", "audio"), ("/a/b.mov", "video"), ("/a/b.html", "web"),
    ("/a/b.swift", "code"), ("/a/b.bin", "file"), ("/a/Makefile", "file"),
])
def test_kinds(path, kind):
    assert made.kind_for(path) == kind


# MARK: the log


class Clock:
    def __init__(self, now=1_700_000_000):
        self.now = now

    def __call__(self):
        return self.now


def test_newest_first_and_a_rewrite_moves_to_the_top(tmp_path):
    clock = Clock()
    log = made.MadeLog(tmp_path, clock=clock)
    first, second = tmp_path / "a.md", tmp_path / "b.pdf"
    first.write_text("hello")
    second.write_text("x")
    log.record([made.Found("note", "a.md", path=str(first))], session_id="s1", tool="write_file")
    clock.now += 10
    log.record([made.Found("pdf", "b.pdf", path=str(second))], session_id="s2", tool="write_file")
    items, cursor = log.page()
    assert [i["name"] for i in items] == ["b.pdf", "a.md"] and cursor is None
    assert items[1]["size"] == 5 and items[1]["session_id"] == "s1"
    clock.now += 10
    log.record([made.Found("note", "a.md", path=str(first))], session_id="", tool="patch")
    items, _ = log.page()
    assert [i["name"] for i in items] == ["a.md", "b.pdf"]
    # A later write with no session keeps the chat it came from; made_at stays the first time.
    assert items[0]["session_id"] == "s1"
    assert items[0]["made_at"] == 1_700_000_000 and items[0]["updated_at"] == 1_700_000_020
    assert log.count() == 2


def test_the_cap_drops_the_oldest(tmp_path):
    clock = Clock()
    log = made.MadeLog(tmp_path, clock=clock, max_items=3)
    for n in range(5):
        clock.now += 1
        log.record([made.Found("link", f"l{n}", url=f"https://x.io/{n}")])
    items, _ = log.page()
    assert [i["name"] for i in items] == ["l4", "l3", "l2"]


def test_pages_hold_together_when_a_row_moves_up(tmp_path):
    clock = Clock()
    log = made.MadeLog(tmp_path, clock=clock)
    for n in range(5):
        clock.now += 1
        log.record([made.Found("link", f"l{n}", url=f"https://x.io/{n}")])
    page1, cursor = log.page(limit=2)
    assert [i["name"] for i in page1] == ["l4", "l3"] and cursor
    clock.now += 1
    log.record([made.Found("link", "l0", url="https://x.io/0")])  # l0 jumps to the top
    page2, cursor = log.page(cursor=cursor, limit=2)
    # l0 left this page's range when it moved up, so the list ends here; a fresh read shows it first.
    assert [i["name"] for i in page2] == ["l2", "l1"] and cursor is None
    assert log.page(limit=1)[0][0]["name"] == "l0"


def test_a_bad_cursor_is_refused(tmp_path):
    with pytest.raises(ValueError):
        made.MadeLog(tmp_path).page(cursor="nope")


def test_page_size_is_clamped(tmp_path):
    clock = Clock()
    log = made.MadeLog(tmp_path, clock=clock)
    for n in range(made.MAX_PAGE + 5):
        clock.now += 1
        log.record([made.Found("link", f"l{n}", url=f"https://x.io/{n}")])
    items, cursor = log.page(limit=10_000)
    assert len(items) == made.MAX_PAGE and cursor


def test_remove(tmp_path):
    log = made.MadeLog(tmp_path)
    log.record([made.Found("link", "l", url="https://x.io")])
    (item,), _ = log.page()
    assert log.remove(item["id"]) is True
    assert log.remove(item["id"]) is False
    assert log.page() == ([], None)


def test_hermes_own_folders_are_skipped(tmp_path):
    home = tmp_path / "home"
    log = made.MadeLog(tmp_path / "data", skip_under=[home / "skills", home / "config.yaml"])
    written = log.record([
        made.Found("note", "SKILL.md", path=str(home / "skills" / "trains" / "SKILL.md")),
        made.Found("code", "config.yaml", path=str(home / "config.yaml")),
        made.Found("note", "skills-list.md", path=str(home / "skills-list.md")),
    ])
    assert written == 1
    assert [i["name"] for i in log.page()[0]] == ["skills-list.md"]


def test_open_existing_makes_no_file(tmp_path):
    assert made.MadeLog.open_existing(tmp_path / "nothing") is None
    assert not (tmp_path / "nothing").exists()
