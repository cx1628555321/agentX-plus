"""Optional local Chromium checks for the single-file guide. Requires Playwright."""

import argparse
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
URI = (ROOT / "docs/architecture.html").as_uri()


def check(browser, out, width, scripting):
    page = browser.new_page(
        viewport=dict(width=width, height=920),
        offline=True,
        is_mobile=width < 700,
        has_touch=width < 700,
        java_script_enabled=scripting,
    )
    page.set_default_timeout(4000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "request", lambda req: errors.append(req.url) if req.url.startswith(("http:", "https:")) else None
    )
    page.goto(URI)
    assert page.locator("figure").count() == 5
    assert page.locator("main section").count() == 9
    assert page.locator(".compact:visible").count() == (5 if width <= 700 else 0)

    def fits():
        over = page.evaluate("""() => [...document.querySelectorAll('html, body, .bar, nav, .read, figure, li, table, pre, .explorer, #graph, .filemap, section, .step')]
            .filter(e=>e.clientWidth && e.scrollWidth>e.clientWidth+1)
            .map(e=>[e.tagName,e.className,e.clientWidth,e.scrollWidth])""")
        assert not over, (width, over)

    fits()
    if scripting and width in (320, 390, 1320):
        page.screenshot(path=out / f"view-{width}.png")
    if scripting:
        page.locator(".enlarge").first.click()
        assert page.locator("dialog").is_visible()
        page.locator("dialog img").evaluate("el=>el.decode()")
        page.locator("#plus").click()
        assert page.locator(".viewport").evaluate("n=>n.scrollWidth>n.clientWidth")
        page.locator("#reset").click()
        page.locator("#close").click()
        page.locator('nav a[href="#goals"]').click()
        assert page.locator("#goals h2").evaluate(
            "n=>n.getBoundingClientRect().top>document.querySelector('header').offsetHeight"
        )
        assert page.locator("#graph span").count() == 1
        for goal, n in [("AG-1", 4), ("INF-2", 10), ("all", 23)]:
            page.select_option("#goal", goal)
            assert page.locator("#graph span").count() == n
        fits()
        page.select_option("#source", "reference")
        assert page.locator("#graph span").count() == 31
        assert "--config config/local.json" in page.locator("#planCommand").inner_text()
        fits()
        page.locator(".primary").click()
        assert page.locator("#start h2").evaluate(
            "n=>n.getBoundingClientRect().top>document.querySelector('header').offsetHeight"
        )
        page.locator("details summary").first.click()
        page.locator("details summary").last.click()
        page.locator(".copy").first.click()
        expect(page.locator(".copy").first).not_to_have_text("复制", timeout=1800)
        fits()
        if width == 1320:
            page.locator(".copy").first.evaluate("e=>e.blur()")
            page.evaluate("getSelection().removeAllRanges()")
            with page.expect_download() as event:
                page.locator(".download").first.click()
            download = event.value
            assert download.suggested_filename == "01-architecture.svg"
            assert "<svg" in download.path().read_text()
            page.locator("figure svg").nth(1).screenshot(path=out / "flow.png")
            # A print copy has no access to the publisher's local filesystem.
            page.locator("a:not([href^='#'])").evaluate_all("nodes=>nodes.forEach(n=>n.removeAttribute('href'))")
            page.locator("details").evaluate_all("els=>els.forEach(e=>e.open=false)")
            page.pdf(path=out / "print.pdf", prefer_css_page_size=True, print_background=True)
            assert page.locator("details[open]").count() == 0
    else:
        assert page.locator(".picture svg:visible").count() == 5
        assert not page.locator(".explorer").is_visible()
        assert page.locator("table").first.is_visible()
    page.close()
    assert not errors, errors
    print(width, "js=" + str(scripting), "offline OK", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("out", type=Path)
    args = p.parse_args()
    args.out.mkdir(exist_ok=True, parents=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        for w in (320, 390, 540, 700, 768, 861, 1024, 1320):
            check(browser, args.out, w, True)
        for w in (320, 1320):
            check(browser, args.out, w, False)
        browser.close()
