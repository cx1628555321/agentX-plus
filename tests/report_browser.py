"""Optional browser check for the bundled practice report. Uses Playwright Chromium offline."""

import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright


def validate(browser, uri, output, width, scripting):
    mobile = width < 700
    height = 932 if mobile else 1010
    page = browser.new_page(
        viewport={"width": width, "height": height},
        is_mobile=mobile,
        has_touch=mobile,
        java_script_enabled=scripting,
        offline=True,
    )
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda r: errors.append(r.url) if not r.url.startswith("file:") else None)
    page.goto(uri)
    assert page.locator(".metric").count() == 15
    assert page.locator("h1").is_visible()
    assert page.locator(".ring b").inner_text().replace(" ", "") == "13/15"
    assert page.locator("h1").evaluate(
        "el => el.offsetHeight < 1.5*parseFloat(getComputedStyle(el).lineHeight)"
    )

    def fit():
        bad = page.evaluate("""() => Array.from(document.querySelectorAll(
            'body,.hero,.bar,.device,.tabs,table,.metric,.box,.ledger div,.heading,.stat,.note,.colhead,.filters,footer'))
            .filter(n=>n.clientWidth && n.scrollWidth>n.clientWidth+1)
            .map(n=>[n.className,n.scrollWidth,n.clientWidth])""")
        assert not bad, (width, bad)

    fit()
    if scripting and width in (320, 390, 1440):
        page.screenshot(path=output / f"preview-{width}.png")
    if scripting:
        assert page.locator(".series:visible").count() == 1
        page.locator(".tabs button").last.click()
        assert "0.67" in page.locator(".series:visible").inner_text()
        page.locator(".tabs button").first.click()
        assert "1,598" in page.locator(".series:visible").inner_text()
        for item in ("quality", "trace", "fault", "metrics"):
            page.locator(f'nav a[href="#{item}"]').click()
            assert page.locator("#" + item).evaluate(
                "n=>n.getBoundingClientRect().top>=document.querySelector('header').offsetHeight-1"
            )
        for name, n in [("0", 4), ("1", 4), ("2", 3), ("3", 4), ("missing", 2), ("all", 15)]:
            page.locator(f'[data-filter="{name}"]').click()
            assert page.locator(".metric:visible").count() == n
        page.locator("#fold").click()
        assert page.locator(".metric[open]").count() == 15
        fit()
        page.locator("#fold").click()
        page.locator("[data-filter=missing]").click()
        page.locator(".stat").nth(1).click()
        page.wait_for_selector("#m-INF-2[open]")
        assert page.locator("#m-INF-2 .ledger").is_visible()
        if width == 1440:
            page.locator("[data-filter=missing]").click()
            page.pdf(
                path=output / "print.pdf", format="A4", print_background=True, prefer_css_page_size=True
            )
            assert page.locator(".metric:visible").count() == 2
            assert page.locator(".series:visible").count() == 1
            page.locator("[data-filter=all]").click()
            page.locator("#m-INF-2 summary").click()
            page.locator('a[href="#top"]').first.click()
            page.screenshot(path=output / "full.png", full_page=True)
    else:
        assert page.locator(".series:visible").count() == 2
        assert not page.locator("#print").is_visible()
        page.locator("#m-A03 summary").click()
        assert page.locator("#m-A03 .explain").is_visible()
        fit()
    page.close()
    assert not errors, errors
    print(f"{width} px, JS={scripting}, offline OK")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("file", type=Path)
    p.add_argument("out", type=Path)
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        for width in (320, 375, 390, 430, 650, 768, 861, 1024, 1440):
            validate(b, a.file.resolve().as_uri(), a.out, width, True)
        for width in (320, 1440):
            validate(b, a.file.resolve().as_uri(), a.out, width, False)
        b.close()
