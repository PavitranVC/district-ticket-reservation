"""[Multi 10] picker page: real server, catalog and watchlist in a temp folder, headless Firefox."""

from __future__ import annotations

import dataclasses
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest

from src.picker_server import PickerServer, run_picker
from src.watchlist import load_watchlist, save_watchlist
from tests.test_picker_server import NEW_LINK, PALAZZO, SAT, SUN, Rig, _show

sync_api = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")
expect = sync_api.expect

MON = "2026-12-28"
EVIL = "<img src=x onerror=alert(1)> Cinema"
THEATRES = [PALAZZO, "Galaxy Cinema", "INOX Phoenix", "SPI Sathyam", "AGS Villivakkam",
            "Rohini Silver Screens", "Kamala Cinemas", "Luxe Velachery", EVIL]
FORMATS = ["IMAX 2D", "2D", "4DX", "Dolby Atmos", ""]
SHOTS = Path(tempfile.gettempdir())


def _shows() -> list[dict[str, Any]]:
    shows = []
    for d, day in enumerate((SAT, SUN, MON)):
        for t, theatre in enumerate(THEATRES):
            for n, at in enumerate(("10:15", "21:45")):
                shows.append(_show(f"k{d}-{t}-{n}", theatre, day, at, FORMATS[(t + n) % len(FORMATS)]))
    shows[3]["is_available"] = False  # k0-1-1 is sold out
    shows.append(_show("started", PALAZZO, "2026-12-24", "06:00"))
    shows.append(_show("vanishes", "Galaxy Cinema", SUN, "13:00", "2D"))
    return shows


class PageRig(Rig):
    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        shows = _shows()
        with self.catalog() as catalog:
            self.save_listing(catalog, shows)
            self.save_listing(catalog, [s for s in shows if s["show_key"] != "vanishes"])
        entry = dataclasses.replace(self.entry, picks=("vanishes", "lost-key"), follows=())
        save_watchlist([entry], self.paths.watchlist_path)

    def saved(self):
        return load_watchlist(self.paths.watchlist_path)[0]


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as pw:
        try:
            instance = pw.firefox.launch()
        except sync_api.Error as exc:
            pytest.skip(f"Playwright Firefox is not installed: {str(exc).splitlines()[0]}")
        yield instance
        instance.close()


@pytest.fixture
def rig(tmp_path: Path) -> PageRig:
    return PageRig(tmp_path)


@pytest.fixture
def server(rig: PageRig):
    srv = PickerServer(rig.service)
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    yield srv
    rig.gate.set()
    rig.service.wait_idle(5)
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def page(browser, server: PickerServer):
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    context.set_default_timeout(6000)
    tab = context.new_page()
    problems: list[str] = []
    outside: list[str] = []
    tab.on("console", lambda m: m.type == "error" and "status of 4" not in m.text and problems.append(m.text))
    tab.on("pageerror", lambda e: problems.append(str(e)))
    context.on("request", lambda r: r.url.startswith(("http://127.0.0.1:", "data:")) or outside.append(r.url))
    tab.problems = problems
    tab.goto(f"http://127.0.0.1:{server.server_address[1]}/#{server.token}")
    expect(tab.locator("#theatres .theatre").first).to_be_visible()
    yield tab
    context.close()
    assert problems == []
    assert outside == []


def time_btn(page, key: str):
    return page.locator(f'button.time[data-key="{key}"]')


def star_btn(page, key: str):
    return page.locator(f'button.star[data-key="{key}"]')


def pressed(locator, value: bool) -> None:
    expect(locator).to_have_attribute("aria-pressed", "true" if value else "false")


def save(page) -> None:
    page.click("#save")
    expect(page.locator("#save-state")).to_have_text("Saved")


def test_every_theatre_is_visible_and_text_stays_text(page) -> None:
    assert "#" not in page.url
    expect(page.locator("#theatres .theatre")).to_have_count(len(THEATRES))
    expect(page.locator("#theatres h2", has_text=EVIL)).to_have_count(1)
    expect(page.locator("#theatres img")).to_have_count(0)
    expect(page.locator(".format-name", has_text="Format not shown").first).to_be_visible()
    expect(time_btn(page, "k0-1-1")).to_contain_text("Sold out")
    expect(time_btn(page, "k0-1-1")).to_be_enabled()
    expect(page.locator("#gone")).to_contain_text("lost-key")
    page.locator('#gone button', has_text="Remove").click()
    expect(page.locator("#gone")).to_be_hidden()
    page.click('#date-tabs [data-day="2026-12-24"]')
    expect(time_btn(page, "started")).to_be_disabled()
    expect(time_btn(page, "started")).to_contain_text("Started")
    page.click(f'#date-tabs [data-day="{SUN}"]')
    expect(time_btn(page, "vanishes")).to_contain_text("Not listed now")
    page.reload()  # the token survives a reload without being in the address
    expect(page.locator("#theatres .theatre").first).to_be_visible()


def test_any_order_and_filters_never_change_choices(page, rig: PageRig) -> None:
    before = rig.saved()
    page.fill("#search", "inox")
    page.click('#format-chips [data-name="4DX"]')
    page.click(f'#date-tabs [data-day="{MON}"]')
    page.click('#time-chips [data-name="Morning"]')
    expect(page.locator("#theatres .theatre h2")).to_have_text(["INOX Phoenix"])
    expect(page.locator("#theatres .show")).to_have_count(1)
    page.fill("#search", "zzz")
    expect(page.locator("#empty")).to_contain_text("filters hide every show")
    page.click("#clear-filters")
    expect(page.locator("#theatres .theatre")).to_have_count(len(THEATRES))
    page.locator(f'#date-tabs [data-day="{MON}"]').focus()
    page.keyboard.press("ArrowLeft")
    expect(page.locator(f'#date-tabs [data-day="{SUN}"]')).to_be_focused()
    expect(page.locator(f'#date-tabs [data-day="{SUN}"]')).to_have_attribute("aria-selected", "true")
    expect(page.locator("#save-state")).not_to_have_text("Unsaved changes")
    assert rig.saved() == before


def test_tap_follow_skip_and_star_survive_save_and_reopen(page, server, rig: PageRig) -> None:
    target = time_btn(page, "k0-7-0")
    target.scroll_into_view_if_needed()
    target.focus()
    scroll = page.evaluate("scrollY")
    page.keyboard.press("Enter")
    pressed(target, True)
    expect(target).to_be_focused()
    expect(page.locator("#plan")).to_contain_text("Plan:")
    assert page.evaluate("scrollY") == scroll
    target.click()  # picked only -> removed
    pressed(target, False)
    target.click()

    page.click(f'button[aria-label="Follow theatre {PALAZZO}"]')
    page.click("#follow-submit")
    pressed(time_btn(page, "k0-0-0"), True)
    expect(time_btn(page, "k0-0-0")).to_contain_text("Following")
    time_btn(page, "k0-0-0").click()  # followed -> skip
    expect(time_btn(page, "k0-0-0")).to_contain_text("Skipped")
    time_btn(page, "k0-0-0").click()  # skipped -> follow again
    expect(time_btn(page, "k0-0-0")).to_contain_text("Following")
    time_btn(page, "k0-0-0").click()

    star_btn(page, "k0-0-1").click()  # followed and starred, then picked as well
    pressed(star_btn(page, "k0-0-1"), True)
    star_btn(page, "k0-2-0").click()  # starring an untracked show tracks it; both stay starred
    pressed(star_btn(page, "k0-2-0"), True)
    pressed(time_btn(page, "k0-2-0"), True)
    pressed(star_btn(page, "k0-0-1"), True)
    expect(page.locator("#plan")).to_contain_text("\u2605 about every")
    save(page)
    saved = rig.saved()
    assert set(saved.picks) >= {"k0-7-0", "k0-2-0"}
    assert saved.skips == ("k0-0-0",)
    assert saved.stars == ("k0-0-1", "k0-2-0")
    assert saved.follows[0].theatres == (PALAZZO,)

    page.goto("about:blank")
    page.goto(f"http://127.0.0.1:{server.server_address[1]}/#{server.token}")
    expect(time_btn(page, "k0-0-0")).to_contain_text("Skipped")
    pressed(time_btn(page, "k0-7-0"), True)
    pressed(star_btn(page, "k0-2-0"), True)
    pressed(star_btn(page, "k0-0-1"), True)
    expect(page.locator("#follow-list li")).to_have_count(1)

    page.click("#follow-summary")
    page.locator("#follow-list button", has_text="Delete").click()  # only the picked star may stay
    expect(page.locator("#notice")).to_contain_text("star was removed")
    pressed(star_btn(page, "k0-0-1"), False)
    pressed(star_btn(page, "k0-2-0"), True)
    for key in ("k0-3-0", "k0-4-0", "k0-5-0"):
        star_btn(page, key).click()
        pressed(star_btn(page, key), True)
    star_btn(page, "k0-6-0").click()
    expect(page.locator("#notice")).to_contain_text("up to 4")
    pressed(star_btn(page, "k0-6-0"), False)
    save(page)
    assert rig.saved().stars == ("k0-2-0", "k0-3-0", "k0-4-0", "k0-5-0")


def test_picked_and_followed_untracks_and_rule_change_clears_the_star(page, rig: PageRig) -> None:
    key = "k0-0-0"
    time_btn(page, key).click()  # pick
    page.click(f'button[aria-label="Follow theatre {PALAZZO}"]')
    page.click("#follow-submit")
    time_btn(page, key).click()  # both -> pick removed and skip added
    pressed(time_btn(page, key), False)
    save(page)
    assert key not in rig.saved().picks and key in rig.saved().skips

    star_btn(page, "k0-0-1").click()
    pressed(star_btn(page, "k0-0-1"), True)
    page.locator("#follow-list button", has_text="Delete").click()
    expect(page.locator("#notice")).to_contain_text("star was removed")
    pressed(star_btn(page, "k0-0-1"), False)
    expect(page.locator("#plan")).to_contain_text("Plan:")
    save(page)
    assert rig.saved().must_have_show is None

    page.select_option("#any-format", "4DX")
    page.click("#any-format-add")
    expect(page.locator("#follow-list li")).to_contain_text("Any theatre")
    page.locator("#follow-list button", has_text="Edit").click()
    page.check('#f-weekdays input[value="Sun"]')
    page.click("#follow-submit")
    expect(page.locator("#follow-list li")).to_contain_text("Sun")
    page.click("#seats-panel summary")
    page.fill("#s-together", "3")
    save(page)
    assert rig.saved().follows[0].weekdays == ("Sun",)
    assert rig.saved().seats_together == 3


def test_conflict_keeps_the_draft_and_unsaved_changes_warn(page, rig: PageRig) -> None:
    leaving = "(() => { const e = new Event('beforeunload', {cancelable: true}); " \
              "window.dispatchEvent(e); return e.defaultPrevented; })()"
    assert page.evaluate(leaving) is False
    time_btn(page, "k0-4-0").click()
    assert page.evaluate(leaving) is True
    questions: list[str] = []
    page.once("dialog", lambda d: (questions.append(d.message), d.dismiss()))
    page.click("#close")
    assert "unsaved" in questions[0]

    other = rig.saved()
    save_watchlist([dataclasses.replace(other, seats_together=4)], rig.paths.watchlist_path)
    page.click("#save")
    expect(page.locator("#conflict")).to_be_visible()
    pressed(time_btn(page, "k0-4-0"), True)
    assert "k0-4-0" not in rig.saved().picks
    page.once("dialog", lambda d: d.accept())
    page.click("#conflict-keep")
    expect(page.locator("#save-state")).to_have_text("Saved")
    assert "k0-4-0" in rig.saved().picks
    assert page.evaluate(leaving) is False
    page.click("#close")
    expect(page.locator("#closed")).to_contain_text("You can close this tab")


def test_refresh_shows_queued_and_blocked_and_keeps_the_draft(page, rig: PageRig) -> None:
    time_btn(page, "k0-4-0").click()
    lock = rig.launcher.build_picker_service()._lock_factory()
    assert lock.acquire()  # stands in for the running tracker
    try:
        page.click("#refresh")
        expect(page.locator("#load-status")).to_contain_text("Queued for the running tracker")
        with rig.catalog() as catalog:
            catalog.set_refresh_status(rig.entry.key, "done", now_ms=rig.clock())
        expect(page.locator("#load-status")).to_contain_text("Listing updated")
        pressed(time_btn(page, "k0-4-0"), True)
    finally:
        lock.release()
    rig.block()
    page.click("#refresh")
    expect(page.locator("#load-status")).to_contain_text("Blocked until")
    assert rig.loads == []


def test_add_movie_loads_and_asks_nothing_twice(page, rig: PageRig) -> None:
    rig.gate.clear()
    page.click("#add-open")
    page.fill("#add-link", "https://example.com/nope")
    page.click("#add-submit")
    expect(page.locator("#add-message")).to_contain_text("link")
    page.fill("#add-link", NEW_LINK)
    page.click("#add-submit")
    expect(page.locator("#load-status")).to_contain_text("Loading the movie page")
    rig.gate.set()
    expect(page.locator("#movie option")).to_have_count(2)
    expect(page.locator("#empty")).to_contain_text("No listing yet")
    expect(page.locator("#load-status")).to_contain_text("Movie added")


def test_add_asks_continue_or_new_for_an_archived_run(page, rig: PageRig) -> None:
    with rig.catalog() as catalog:
        catalog.archive_run(rig.run.run_id, now_ms=rig.clock())
    page.click("#add-open")
    page.fill("#add-link", rig.entry.link)
    page.click("#add-submit")
    expect(page.locator("#add-choices input")).to_have_count(2)
    expect(page.locator("#add-choices")).to_contain_text("Continue Picker Movie")


def test_no_token_asks_to_open_again(browser, server) -> None:
    context = browser.new_context()
    tab = context.new_page()
    tab.goto(f"http://127.0.0.1:{server.server_address[1]}/")
    expect(tab.locator("#locked")).to_contain_text("Open the picker again")
    context.close()


def test_address_is_printed_only_when_no_browser_opens(rig: PageRig) -> None:
    lines: list[str] = []
    rig.service.idle_expired = lambda: True
    run_picker(rig.service, open_fn=lambda _u: False, print_fn=lines.append, poll_s=0.01, add=True)
    assert any(line.startswith("http://127.0.0.1:") and line.endswith("&add") for line in lines)


def test_phone_width_has_no_sideways_scroll_and_screenshots(page) -> None:
    time_btn(page, "k0-0-0").click()
    star_btn(page, "k0-1-0").click()
    time_btn(page, "k0-2-0").click()
    expect(page.locator("#plan")).to_contain_text("Plan:")
    page.click(f'#date-tabs [data-day="{SUN}"]')
    time_btn(page, "k1-1-0").click()
    page.fill("#search", "galaxy")  # keeps the chosen and vanished shows in view
    expect(page.locator("#plan")).not_to_contain_text("updating")
    page.evaluate("scrollTo(0, 0)")
    page.screenshot(path=SHOTS / "picker_desktop.png")
    page.set_viewport_size({"width": 360, "height": 780})
    overflow = "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    assert page.evaluate(overflow) <= 0
    time_btn(page, "vanishes").scroll_into_view_if_needed()
    page.screenshot(path=SHOTS / "picker_phone.png")
    page.fill("#search", "")
    page.click("#follow-summary")
    page.click("#seats-panel summary")
    assert page.evaluate(overflow) <= 0
    page.click("#add-open")
    assert page.evaluate(overflow) <= 0
