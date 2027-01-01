"""Headless smoke test of the real viewer against the loopback fixture."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from offline import FakeWDA, approval, helpers, offline


def check(page, scenario, captures):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(10000)
    width = page.viewport_size["width"]

    def capture(name):
        expect(page.locator("#simulation")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), name
        if captures:
            captures.mkdir(exist_ok=True, parents=True)
            page.screenshot(path=captures / f"{width}-{name}.png")

    def refresh():
        # Run the real polls immediately instead of waiting for setInterval.
        page.wait_for_function("!statusInFlight")
        page.evaluate("loadStatus()")
        if page.locator("#ov").is_visible():
            page.locator("#ov-close").click()

    page.goto(scenario.url, wait_until="domcontentloaded")
    expect(page.locator("#btn-setup")).to_be_visible()
    page.locator("#btn-setup").click()
    expect(page.locator("#setup")).to_be_visible()
    capture("setup")
    page.locator("#ov-close").click()
    assert scenario.connect() == 0
    refresh()
    expect(page.locator("#btn-up")).to_be_hidden()
    expect(page.locator("#checks-text")).to_contain_text("checks pass")
    page.wait_for_function("streaming && screen.naturalWidth === 390")
    with page.expect_response("**/api/tap") as tap:
        page.locator("#screen").click()
    assert tap.value.ok
    page.evaluate("loadActivity()")
    page.evaluate("loadPhone()")
    capture("healthy")
    stop = page.locator("#btn-stop")
    expect(stop).to_be_in_viewport()
    stop.click()
    expect(stop).to_have_text("▶ RESUME")
    capture("stopped")
    stop.click()
    expect(stop).to_have_text("■ STOP")
    scenario.stale()
    refresh()
    expect(page.locator("#screen")).to_have_class("dead")
    expect(page.locator("#click-hint")).to_contain_text("frozen")
    expect(page.locator("#btn-fix")).to_be_hidden()
    expect(page.locator("#screen-state")).to_have_text("Screen frozen")
    expect(page.locator("#btn-text-send")).to_be_disabled()
    capture("stale")
    if page.locator("#ov").is_visible():
        page.locator("#ov-close").click()
    page.locator("#btn-up").click()
    expect(page.locator("#btn-up")).to_be_hidden(timeout=10000)
    page.wait_for_function("streaming && screen.naturalWidth === 390")
    expect(page.locator("#screen")).not_to_have_class("dead")
    scenario.disconnect()
    refresh()
    expect(page.locator("#click-hint")).to_contain_text("No screen")
    expect(page.locator("#btn-up")).to_be_visible()
    expect(page.locator("#screen-state")).to_have_text("No screen available")
    capture("disconnected")
    assert scenario.connect() == 0
    refresh()
    page.wait_for_function("streaming && screen.naturalWidth === 390")
    expect(page.locator("#checks-text")).to_contain_text("checks pass")
    FakeWDA.valid_sessions.clear()
    helpers.tap(195, 400)
    refresh()
    page.evaluate("loadPhone()")
    expect(page.locator("#screen-state")).to_be_empty()
    expect(page.locator("#btn-up")).to_be_hidden()
    capture("recovered")

    with ThreadPoolExecutor() as pool:
        card = pool.submit(approval.request, "Fixture", "Synthetic line\n" * 50 + "End",
                           [], "screen", 15)
        message = page.locator("#full-approval .msg")
        expect(message).to_be_visible()
        assert message.evaluate("el => { el.scrollTop = el.scrollHeight; return el.scrollTop > 0 }")
        page.evaluate("loadApproval()")
        assert message.evaluate("el => el.scrollTop > 0")
        page.locator("#full-approval .deny").click()
        assert card.result(timeout=4) == "deny"
    assert not errors, errors
    print(f"Passed at {width}px")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", help="Use an installed Chromium executable")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chromium)
        for width, height in ((1440, 900), (390, 844)):
            with offline() as scenario:
                page = browser.new_page(viewport={"width": width, "height": height})
                try:
                    check(page, scenario, args.screenshots)
                finally:
                    page.close()
        browser.close()
