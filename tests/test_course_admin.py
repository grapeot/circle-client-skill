from __future__ import annotations

import json
from pathlib import Path

import pytest

from circle_client_skill import cli
from circle_client_skill.client import CircleClient
from circle_client_skill.course_admin import (
    ManifestError,
    UploadCache,
    build_parts,
    check_section_name,
    load_manifest,
    manifest_summary,
    media_node,
    parse_chapters,
    strip_empty_edges,
)
from tests.test_course import FakeResponse, FakeSession, _settings


def _manifest(tmp_path: Path, items: list, title: str = "Lesson 1") -> Path:
    (tmp_path / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
    (tmp_path / "clip.mp4").write_bytes(b"mp4")
    path = tmp_path / "01.json"
    path.write_text(json.dumps({"title": title, "items": items}))
    return path


def test_load_manifest_resolves_media_and_counts(tmp_path) -> None:
    path = _manifest(tmp_path, [
        {"html": "<p>hi</p>"},
        {"media": "a.png", "kind": "image", "portrait": True},
        {"media": "clip.mp4", "kind": "video"},
    ])
    m = load_manifest(path)
    assert m["title"] == "Lesson 1"
    assert m["items"][1]["media"] == str((tmp_path / "a.png").resolve())
    assert m["items"][1]["portrait"] is True
    assert manifest_summary(m) == {"html": 1, "images": 1, "videos": 1}


@pytest.mark.parametrize("items, message", [
    ([{"media": "missing.png", "kind": "image"}], "not found"),
    ([{"media": "a.png", "kind": "table"}], "kind"),
    (["oops"], "not an object"),
])
def test_load_manifest_rejects_bad_items(tmp_path, items, message) -> None:
    with pytest.raises(ManifestError, match=message):
        load_manifest(_manifest(tmp_path, items))


@pytest.mark.parametrize("anchor", [
    '<a href="assets/ch05/demo.py">demo</a>',
    '<a href="../assets/x.md">x</a>',
    '<a href="/c/ai/x">x</a>',
    '<a href="">x</a>',
    "<A HREF=assets/x.py>unquoted</A>",
    "<a href='it\"s.py'>quotes</a>",
])
def test_load_manifest_rejects_relative_links(tmp_path, anchor) -> None:
    with pytest.raises(ManifestError, match="relative link"):
        load_manifest(_manifest(tmp_path, [{"html": f"<p>{anchor}</p>"}]))


def test_load_manifest_accepts_absolute_links(tmp_path) -> None:
    html = ('<p><a href="https://assets-v2.circle.so/abc">demo.py</a> <a href="mailto:a@b.c">m</a>'
            ' <a href="#top">t</a></p>')
    assert load_manifest(_manifest(tmp_path, [{"html": html}]))["items"][0]["html"] == html


@pytest.mark.parametrize("html", [
    # Python-Markdown entity-encodes email autolinks: <a@b.com>
    '<p><a href="&#109;&#97;&#105;&#108;&#116;&#111;&#58;&#97;&#64;&#98;&#46;&#99;&#111;&#109;">a@b.com</a></p>',
    # an HTML sample inside code is escaped text, not a link
    '<pre><code>&lt;a href="assets/x"&gt;demo&lt;/a&gt;</code></pre>',
    '<p>set href="foo" in the tag</p>',
])
def test_load_manifest_ignores_non_links(tmp_path, html) -> None:
    load_manifest(_manifest(tmp_path, [{"html": html}]))


def test_load_manifest_requires_title(tmp_path) -> None:
    with pytest.raises(ManifestError, match="title"):
        load_manifest(_manifest(tmp_path, [], title=" "))


def test_media_nodes() -> None:
    blob = {"signed_id": "sid", "url": "https://cdn.example.com/k", "content_type": "image/jpeg"}
    full = media_node("image", blob)
    assert full == {"type": "image", "attrs": {"url": "https://cdn.example.com/k", "signed_id": "sid",
                                               "content_type": "image/jpeg", "width": "100%", "alignment": "left"}}
    assert media_node("image", blob, portrait=True)["attrs"]["width_ratio"] == 0.5
    assert media_node("video", blob) == {"type": "file", "attrs": {"signed_id": "sid"}}


def test_build_parts_keeps_order(tmp_path) -> None:
    m = load_manifest(_manifest(tmp_path, [{"html": "<p>a</p>"}, {"media": "a.png", "kind": "image"},
                                           {"html": "<p>b</p>"}]))
    blobs = {m["items"][1]["media"]: {"signed_id": "s", "url": "u"}}
    parts = build_parts(m, blobs)
    assert parts[0] == "<p>a</p>" and parts[1]["type"] == "image" and parts[2] == "<p>b</p>"


def test_strip_empty_edges() -> None:
    assert strip_empty_edges(["paragraph", "heading", "paragraph", "image", "paragraph"]) == [
        "heading", "paragraph", "image"]
    assert strip_empty_edges(["paragraph"]) == []


def test_section_name_limit() -> None:
    assert check_section_name("  Bonus  ") == "Bonus"
    check_section_name("x" * 100)
    with pytest.raises(ValueError, match="101 characters"):
        check_section_name("x" * 101)


def test_parse_chapters() -> None:
    text = "# comment\n00:00 Opening\n05:01 Experiment 1\n\n1:02:03 Late\n"
    assert parse_chapters(text) == [(0, "Opening"), (301, "Experiment 1"), (3723, "Late")]
    with pytest.raises(ValueError, match="00:00"):
        parse_chapters("00:05 Late start")
    with pytest.raises(ValueError, match="increasing"):
        parse_chapters("00:00 A\n00:00 B")
    with pytest.raises(ValueError, match="line 1"):
        parse_chapters("five minutes in")


def test_upload_cache_reuses_until_content_changes(tmp_path) -> None:
    f = tmp_path / "a.png"
    f.write_bytes(b"one")
    calls = []

    def upload(path):
        calls.append(path)
        return {"signed_id": f"s{len(calls)}", "url": "u", "content_type": "image/png"}

    cache = UploadCache(tmp_path / "cache.json")
    first, uploaded = cache.get_or_upload(f, upload)
    again, uploaded_again = cache.get_or_upload(f, upload)
    assert uploaded and not uploaded_again and first == again
    f.write_bytes(b"two")
    changed, uploaded_changed = cache.get_or_upload(f, upload)
    assert uploaded_changed and changed["signed_id"] == "s2"


def test_client_course_admin_requests() -> None:
    session = FakeSession()
    base = "https://community.example.com/internal_api/courses/9000000/sections"
    session.set_response(f"GET {base}", FakeResponse({"records": [{"id": 1, "lessons": []}]}))
    client = CircleClient(_settings(), session=session)
    assert client.list_course_sections(9000000) == [{"id": 1, "lessons": []}]
    client.create_course_section(9000000, "New")
    client.rename_course_section(9000000, 9000001, "Renamed")
    client.create_course_lesson(9000000, 9000001, "Lesson")
    calls = session.calls[1:]
    assert [c["method"] for c in calls] == ["POST", "PUT", "POST"]
    assert calls[0]["json"] == {"course_section": {"drip_delay": 0, "lesson_order": [], "name": "New"}}
    assert calls[1]["url"].endswith("/sections/9000001")
    assert calls[2]["url"].endswith("/sections/9000001/lessons")
    assert calls[2]["json"]["course_lesson"]["status"] == "draft"


def _run(argv, monkeypatch):
    monkeypatch.setattr(cli, "load_settings", lambda _path: _settings())
    args = cli.build_parser().parse_args(argv)
    args.handler(args)


def test_create_section_dry_run_and_confirmation(monkeypatch, capsys) -> None:
    _run(["create-section", "-s", "9000000", "--name", "Bonus"], monkeypatch)
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    with pytest.raises(ValueError, match="CREATE-SECTION"):
        _run(["create-section", "-s", "9000000", "--name", "Bonus", "--execute"], monkeypatch)
    with pytest.raises(ValueError, match="at most 100"):
        _run(["create-section", "-s", "9000000", "--name", "x" * 101], monkeypatch)


def test_fill_lesson_dry_run_does_not_need_a_browser(tmp_path, monkeypatch, capsys) -> None:
    path = _manifest(tmp_path, [{"html": "<p>a</p>"}, {"media": "a.png", "kind": "image"}])
    _run(["fill-lesson", "-s", "9000000", "--lesson-id", "9000002", "--manifest", str(path)], monkeypatch)
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["images"] == 1 and out["save"] is True


def test_media_settings_needs_something_to_set(monkeypatch) -> None:
    with pytest.raises(ValueError, match="nothing to set"):
        _run(["lesson-media-settings", "-s", "9000000", "--lesson-id", "9000002"], monkeypatch)


def test_course_admin_commands_accept_global_flags_after_subcommand() -> None:
    args = cli.build_parser().parse_args(["course-sections", "-s", "1", "--json"])
    assert args.json is True


# --- lesson-media-settings while the featured video is still processing ---


def test_player_ready() -> None:
    from circle_client_skill.course_admin import player_ready

    assert player_ready(None, 700) == (False, "no video in the dialog yet")
    assert player_ready({"duration": None, "seekable_end": None}, 700)[0] is False
    ok, detail = player_ready({"duration": 10.0, "seekable_end": 10.0}, 700)
    assert not ok and "00:10" in detail and "11:40" in detail
    assert player_ready({"duration": 1070.0, "seekable_end": 300.0}, 700)[0] is False
    assert player_ready({"duration": 1070.0, "seekable_end": None}, 700)[0] is True
    assert player_ready({"duration": 1070.0, "seekable_end": 1070.0}, 700)[0] is True


def test_retry_until_retries_then_succeeds() -> None:
    from circle_client_skill.course_admin import WaitBudget, retry_until

    results = iter([(False, "a"), (False, "b"), (True, "done")])
    waits: list[int] = []
    budget = WaitBudget(60_000)
    assert retry_until(lambda: next(results), budget=budget, wait=waits.append,
                       interval_ms=5000, what="x") == "done"
    assert waits == [5000, 5000]
    assert budget.spent_ms == 10_000


def test_retry_until_gives_up_at_budget_with_rerun_hint() -> None:
    from circle_client_skill.course_admin import MediaNotReadyError, WaitBudget, retry_until

    waits: list[int] = []
    with pytest.raises(MediaNotReadyError) as err:
        retry_until(lambda: (False, "button says 'Add at 00:10'"), budget=WaitBudget(12_000),
                    wait=waits.append, interval_ms=5000, what="seek failed")
    assert waits == [5000, 5000, 2000]  # bounded: never waits past the budget
    message = str(err.value)
    assert "Add at 00:10" in message and "still processing" in message
    assert "nothing was saved" in message and "Rerun" in message


class _Loc:
    def __init__(self, ui: _FakeUI, name: str) -> None:
        self.ui, self.name = ui, name

    first = last = property(lambda self: self)

    def count(self) -> int:
        return 0  # no existing chapters to delete

    def click(self, **_: object) -> None:
        self.ui.actions.append(f"click {self.name}")
        if self.name == "Add at":
            self.ui.chapters_at.append(self.ui.position)

    def fill(self, text: str) -> None:
        self.ui.actions.append(f"fill {text}")

    def press(self, _key: str) -> None:
        pass

    def wait_for(self, **_: object) -> None:
        pass

    def inner_text(self) -> str:
        return f"Add at {self.ui.position // 60:02d}:{self.ui.position % 60:02d}"


class _FakeUI:
    """Page and dialog in one: the preview can only seek up to ``ready_s``, which grows with each wait."""

    def __init__(self, ready_s: int, grow_per_wait_s: int) -> None:
        self.ready_s, self.grow = ready_s, grow_per_wait_s
        self.position = 0
        self.actions: list[str] = []
        self.chapters_at: list[int] = []
        self.waited_ms = 0

    def wait_for_timeout(self, ms: int) -> None:
        self.waited_ms += ms
        if ms >= 2000:  # only the retry waits, not the UI settle waits
            self.ready_s += self.grow

    def evaluate(self, js: str, arg: object = None) -> object:
        from circle_client_skill.course_admin import PLAYER_STATE_JS, SEEK_JS

        if js == PLAYER_STATE_JS:
            return {"duration": 1070.0, "seekable_end": float(self.ready_s)}
        if js == SEEK_JS:
            self.position = min(int(arg), self.ready_s)  # clamped like a still-processing stream
            return self.position
        return []  # tracks / poster readback

    def get_by_role(self, _role: str, name: str = "", **_: object) -> _Loc:
        return _Loc(self, name)

    def get_by_text(self, text: str) -> _Loc:
        return _Loc(self, text)

    def locator(self, selector: str) -> _Loc:
        return _Loc(self, "Add at" if "Add at" in selector else selector)

    def goto(self, _url: str) -> None:
        pass


def _run_media_settings(monkeypatch, ui: _FakeUI) -> dict:
    from circle_client_skill import course_admin

    monkeypatch.setattr(course_admin, "open_editor", lambda *a, **k: None)
    monkeypatch.setattr(course_admin, "open_customize_media", lambda page: ui)
    chapters = [(0, "Intro"), (229, "Two"), (434, "Three"), (700, "Four")]
    return course_admin.set_media_settings(ui, url="https://example.invalid/x", chapters=chapters,
                                           log=lambda _m: None)


def test_media_settings_waits_for_processing_video_then_adds_chapters(monkeypatch) -> None:
    ui = _FakeUI(ready_s=10, grow_per_wait_s=120)
    _run_media_settings(monkeypatch, ui)
    assert ui.chapters_at == [229, 434, 700]
    assert "click Save" in ui.actions


def test_media_settings_not_ready_saves_nothing(monkeypatch) -> None:
    from circle_client_skill.course_admin import MEDIA_READY_BUDGET_MS, MediaNotReadyError

    ui = _FakeUI(ready_s=10, grow_per_wait_s=0)
    with pytest.raises(MediaNotReadyError, match="still processing"):
        _run_media_settings(monkeypatch, ui)
    assert ui.actions == []  # failed before the thumbnail, transcript or chapters were touched
    assert ui.waited_ms <= MEDIA_READY_BUDGET_MS + 10_000


def test_media_settings_seek_retry_is_bounded(monkeypatch) -> None:
    from circle_client_skill import course_admin

    ui = _FakeUI(ready_s=1070, grow_per_wait_s=0)
    # duration looks complete but seeks past 00:10 keep being clamped
    original = ui.evaluate

    def evaluate(js: str, arg: object = None) -> object:
        if js == course_admin.SEEK_JS:
            ui.position = min(int(arg), 10)
            return ui.position
        return original(js, arg)

    ui.evaluate = evaluate  # type: ignore[method-assign]
    with pytest.raises(course_admin.MediaNotReadyError, match="Add at 00:10"):
        _run_media_settings(monkeypatch, ui)
    assert "click Save" not in ui.actions
    assert ui.waited_ms <= course_admin.MEDIA_READY_BUDGET_MS + 400 * 1200


# --- post-media-settings and the transcript pre-check ---

GOOD_VTT = "WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.000\n问答\nQ&amp;A\n"
BAD_VTT = "WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.000\n问答\nQ&A\n"
POST_URL = "https://community.example.com/c/example-videos/example-post"


def _write(tmp_path, name: str, text: str) -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_post_media_settings_dry_run_needs_no_browser(tmp_path, monkeypatch, capsys) -> None:
    vtt = _write(tmp_path, "ok.vtt", GOOD_VTT)
    chapters = _write(tmp_path, "ch.txt", "00:00 Intro\n01:30 Demo\n")
    _run(["post-media-settings", "--url", POST_URL, "--vtt", vtt, "--chapters", chapters], monkeypatch)
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["post_path"] == "/c/example-videos/example-post"
    assert out["chapter_list"] == ["00:00 Intro", "01:30 Demo"]


def test_post_media_settings_rejects_non_post_urls(tmp_path, monkeypatch) -> None:
    vtt = _write(tmp_path, "ok.vtt", GOOD_VTT)
    for url in ["http://community.example.com/c/a/b", "https://community.example.com/settings/x",
                "https://community.example.com/c/only-space"]:
        with pytest.raises(ValueError, match="post URL"):
            _run(["post-media-settings", "--url", url, "--vtt", vtt], monkeypatch)


def test_post_media_settings_needs_confirmation(tmp_path, monkeypatch) -> None:
    vtt = _write(tmp_path, "ok.vtt", GOOD_VTT)
    with pytest.raises(ValueError, match="--confirm POST-MEDIA-SETTINGS"):
        _run(["post-media-settings", "--url", POST_URL, "--vtt", vtt, "--execute"], monkeypatch)


def test_post_media_settings_live_rejects_other_hosts_before_the_browser(tmp_path, monkeypatch) -> None:
    vtt = _write(tmp_path, "ok.vtt", GOOD_VTT)

    def fake_session(_args):
        return (lambda: pytest.fail("entered the browser")), _settings(), "other.example.com"

    monkeypatch.setattr(cli, "_browser_session", fake_session)
    with pytest.raises(ValueError, match="configured community host"):
        _run(["post-media-settings", "--url", POST_URL, "--vtt", vtt, "--execute", "--confirm",
              "POST-MEDIA-SETTINGS"], monkeypatch)


def test_post_path_normalizes_and_rejects() -> None:
    assert cli._post_path(POST_URL + "/") == "/c/example-videos/example-post"
    assert cli._post_path(POST_URL + "?utm_source=x#c1") == "/c/example-videos/example-post"
    with pytest.raises(ValueError):
        cli._post_path("https://community.example.com/c/example-videos/example-post/extra")


def test_check_transcript_accepts_bom_and_rejects_non_vtt(tmp_path) -> None:
    from circle_client_skill.course_admin import check_transcript

    check_transcript(_write(tmp_path, "bom.vtt", "\ufeff" + GOOD_VTT))
    with pytest.raises(ValueError, match="not a WebVTT file"):
        check_transcript(_write(tmp_path, "srt.vtt", "1\n00:00:00,000 --> 00:00:01,000\nhi\n"))


@pytest.mark.parametrize("command", ["post-media-settings", "lesson-media-settings"])
def test_media_settings_refuse_unescaped_transcript(tmp_path, monkeypatch, command) -> None:
    vtt = _write(tmp_path, "bad.vtt", BAD_VTT)
    target = ["--url", POST_URL] if command == "post-media-settings" else ["-s", "9000000", "--lesson-id", "9000002"]
    with pytest.raises(ValueError, match="unescaped &"):
        _run([command, *target, "--vtt", vtt], monkeypatch)


def test_set_media_settings_post_target_uses_post_page(monkeypatch, tmp_path) -> None:
    from circle_client_skill import course_admin

    ui = _FakeUI(ready_s=1070, grow_per_wait_s=0)
    opened: list[str] = []
    monkeypatch.setattr(course_admin, "open_editor", lambda *a, **k: opened.append("editor"))
    monkeypatch.setattr(course_admin, "open_post", lambda page, url, **k: opened.append(f"post {url}"))
    monkeypatch.setattr(course_admin, "open_customize_media", lambda page: opened.append("fixed hover") or ui)
    monkeypatch.setattr(course_admin, "open_customize_media_on_player", lambda page: opened.append("player hover") or ui)
    course_admin.set_media_settings(ui, url=POST_URL, chapters=[(0, "Intro"), (229, "Two")], target="post",
                                    log=lambda _m: None)
    assert opened == [f"post {POST_URL}", "player hover"]
    assert ui.chapters_at == [229] and "click Save" in ui.actions


def test_set_media_settings_checks_transcript_before_opening_anything(monkeypatch, tmp_path) -> None:
    from circle_client_skill import course_admin

    monkeypatch.setattr(course_admin, "open_post", lambda *a, **k: pytest.fail("opened the page"))
    with pytest.raises(ValueError, match="unescaped &"):
        course_admin.set_media_settings(object(), url=POST_URL, vtt=_write(tmp_path, "b.vtt", BAD_VTT), target="post")
    with pytest.raises(ValueError, match="unknown target"):
        course_admin.set_media_settings(object(), url=POST_URL, chapters=[(0, "a")], target="space")


class _ThumbButton:
    def __init__(self, n: int, clicks: list[str], name: str) -> None:
        self.n, self.clicks, self.name = n, clicks, name

    def count(self) -> int:
        return self.n

    def click(self, **_: object) -> None:
        self.clicks.append(self.name)


class _ThumbDialog:
    """``labels`` maps a button name to how many such buttons are rendered; ``appear_after`` delays them."""

    def __init__(self, labels: dict[str, int], appear_after: int = 0) -> None:
        self.labels, self.appear_after = labels, appear_after
        self.clicks: list[str] = []
        self.queries: list[tuple[str, str, bool]] = []
        self.waits: list[int] = []

    def wait(self, ms: int) -> None:
        self.waits.append(ms)

    def get_by_role(self, role: str, name: str = "", exact: bool = False, **_: object) -> _ThumbButton:
        self.queries.append((role, name, exact))
        n = self.labels.get(name, 0) if len(self.waits) >= self.appear_after else 0
        return _ThumbButton(n, self.clicks, name)


@pytest.mark.parametrize("labels, expected", [
    ({"Add image": 1}, "Add image"),  # no custom thumbnail yet
    ({"Replace": 1, "Remove": 1}, "Replace"),  # a custom thumbnail is already set (rerun)
    ({"Add image": 1, "Replace": 1}, "Add image"),  # prefer the empty-slot button when both exist
])
def test_open_thumbnail_chooser_picks_add_or_replace(labels, expected):
    from circle_client_skill.course_admin import open_thumbnail_chooser

    dialog = _ThumbDialog(labels)
    assert open_thumbnail_chooser(dialog, wait=dialog.wait) == expected
    assert dialog.clicks == [expected]
    assert all(role == "button" and exact for role, _name, exact in dialog.queries)


def test_open_thumbnail_chooser_raises_without_either_button():
    from circle_client_skill.course_admin import open_thumbnail_chooser

    dialog = _ThumbDialog({"Remove": 1})
    with pytest.raises(RuntimeError, match="neither 'Add image' nor 'Replace'"):
        open_thumbnail_chooser(dialog, wait=dialog.wait, attempts=3)
    assert dialog.clicks == [] and len(dialog.waits) == 2  # bounded polling, no wait after the last try


def test_open_thumbnail_chooser_refuses_ambiguous_replace():
    from circle_client_skill.course_admin import open_thumbnail_chooser

    dialog = _ThumbDialog({"Replace": 2, "Remove": 1})  # e.g. a transcript Replace as well
    with pytest.raises(RuntimeError, match="2 'Replace' buttons"):
        open_thumbnail_chooser(dialog, wait=dialog.wait)
    assert dialog.clicks == []


def test_open_thumbnail_chooser_waits_for_slow_slot():
    from circle_client_skill.course_admin import open_thumbnail_chooser

    dialog = _ThumbDialog({"Replace": 1}, appear_after=2)
    assert open_thumbnail_chooser(dialog, wait=dialog.wait) == "Replace"
    assert dialog.waits == [500, 500] and dialog.clicks == ["Replace"]


# --- lesson-featured-video: wait for the upload to really start and finish ---


class _UploadPage:
    """``timeline`` holds (progress text, file inputs present) per simulated second; the last entry repeats."""

    def __init__(self, timeline: list[tuple[str, int]]) -> None:
        self.timeline, self.ms = timeline, 0

    def _now(self) -> tuple[str, int]:
        return self.timeline[min(self.ms // 1000, len(self.timeline) - 1)]

    def wait_for_timeout(self, ms: int) -> None:
        self.ms += ms

    def evaluate(self, _js: str) -> str:
        return self._now()[0]

    def locator(self, _selector: str) -> object:
        inputs = self._now()[1]
        return type("L", (), {"count": lambda self: inputs})()


def test_wait_for_upload_survives_slow_hashing_before_progress() -> None:
    from circle_client_skill.course_admin import wait_for_upload

    page = _UploadPage([("", 1)] * 20 + [("Uploading file 40%", 1)] * 30 + [("", 1)] * 12 + [("", 0)])
    logs: list[str] = []
    wait_for_upload(page, timeout_s=600, log=logs.append)
    assert logs == ["Uploading file 40%", "upload finished"]
    assert page.ms >= 50_000


@pytest.mark.parametrize("timeline, timeout_s, message", [
    ([("", 1)], 600, "did not start"),
    ([("Uploading file 10%", 1)] * 5 + [("", 1)], 600, "failed"),
    ([("Uploading file 10%", 1)], 60, "did not finish"),
])
def test_wait_for_upload_raises_instead_of_reporting_success(timeline, timeout_s, message) -> None:
    from circle_client_skill.course_admin import wait_for_upload

    with pytest.raises(RuntimeError, match=message):
        wait_for_upload(_UploadPage(timeline), timeout_s=timeout_s, log=lambda _m: None)


@pytest.mark.parametrize("body, expected", [
    ('{"course_lesson": {"featured_media": "signed-id"}}', True),
    ('{"course_lesson": {"featured_media": null}}', False),
    ('{"course_lesson": {"name": "featured_media"}}', False),
    ("", False),
])
def test_saved_featured_media_needs_a_value(body, expected) -> None:
    from circle_client_skill.course_admin import saved_featured_media

    assert saved_featured_media(body) is expected
