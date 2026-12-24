"""Screenshots and a sideways-scroll check of a LOCAL dev instance. Never point this at prod.

    HELPDESK_DEBUG=1 uv run python manage.py runserver 127.0.0.1:8765
    OMNARIUS_DEV_USER=devadmin OMNARIUS_DEV_PASSWORD=... uv run python scripts/ui_check.py OUTDIR /inventory/ /tickets/123/=ticket ...

Each page is shot in dark and light, desktop (1440) and phone (390), full height, as
OUTDIR/<name>-<theme>-<size>.png; pages wider than the phone screen are listed with the
elements that stick out. A sticky composer floats mid-page in full-height shots; that's
the capture, not the layout.
"""

import os
import pathlib
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("OMNARIUS_DEV_URL", "http://127.0.0.1:8765")
if not BASE.startswith(("http://127.0.0.1", "http://localhost")):
    sys.exit("ui_check.py only runs against a local dev server")
SIZES = {"desktop": {"width": 1440, "height": 900}, "phone": {"width": 390, "height": 844}}
STICKING_OUT = """() => [...document.querySelectorAll('body *')]
  .filter(e => e.getBoundingClientRect().right > innerWidth + 2
               && ![...e.children].some(c => c.getBoundingClientRect().right > innerWidth + 2))
  .slice(0, 6).map(e => e.tagName.toLowerCase() + '.' + e.className + ': ' + (e.textContent || '').trim().slice(0, 40))"""


def main(out, pages):
    out = pathlib.Path(out)
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM", "/usr/bin/chromium"))
        for theme in ("dark", "light"):
            for size, viewport in SIZES.items():
                context = browser.new_context(viewport=viewport, color_scheme=theme)
                page = context.new_page()
                page.goto(BASE + "/login/")
                page.fill("input[name=username]", os.environ.get("OMNARIUS_DEV_USER", "devadmin"))
                page.fill("input[name=password]", os.environ["OMNARIUS_DEV_PASSWORD"])
                page.click("form button.primary")
                page.wait_for_load_state("networkidle")
                for item in pages:
                    path, _, name = item.partition("=")
                    page.goto(BASE + path)
                    page.wait_for_load_state("networkidle")
                    name = name or path.strip("/").replace("/", "_") or "home"
                    page.screenshot(path=str(out / f"{name}-{theme}-{size}.png"), full_page=True)
                    wide = page.evaluate("document.documentElement.scrollWidth")
                    if size == "phone" and theme == "dark" and wide > viewport["width"] + 4:
                        print(f"{path}: {wide}px wide on a {viewport['width']}px phone", page.evaluate(STICKING_OUT))
                context.close()
        browser.close()


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2:])
