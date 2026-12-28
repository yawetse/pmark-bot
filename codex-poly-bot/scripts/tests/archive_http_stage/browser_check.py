"""Browser acceptance of the actual isolated HTTP service; synthetic data only."""
from pathlib import Path
import sys
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from playwright.sync_api import sync_playwright
from fixture_store import catalog
from service import make_auth

ROOT, KEY, OUTPUT = map(Path, sys.argv[1:])
BASE = "http://archive-http-stage:8080"
# Check the browser container's local route table, without any external probes.
assert all(line.split()[1] != "00000000" for line in Path("/proc/net/route").read_text().splitlines()[1:])
groups = catalog(ROOT)
auth = make_auth(KEY.read_text())


def path(label, kind="view"):
    return f"{BASE}/{kind}/production/{label}/{groups[label]['revision']}"


# Wait only for the internal isolated service to be listening; 401 proves route exists.
deadline = time.monotonic() + 20
while True:
    try:
        urlopen(Request(path("complete")), timeout=2)
        raise AssertionError("anonymous request unexpectedly allowed")
    except HTTPError as exc:
        assert exc.code == 401
        break
    except (URLError, ConnectionError):
        if time.monotonic() >= deadline:
            raise
        time.sleep(.25)

with sync_playwright() as pw:
    browser = pw.chromium.launch(headless=True)
    for label, heading, count, snippet in (
        ("complete", "Complete history", 2, "Showing 2 of 2"),
        ("partial", "Partial display", 25, "Showing 25 of 26"),
        ("corrupt", "History unavailable", 0, "No historical details are shown."),
    ):
        token = auth.create_session_token(username="fixture-owner")
        context = browser.new_context(viewport={"width": 1360, "height": 800},
                                      extra_http_headers={"Authorization": "Bearer " + token})
        context.route("**/*", lambda route: route.continue_()
                      if route.request.url.startswith(BASE + "/") else route.abort())
        page = context.new_page()
        response = page.goto(path(label), wait_until="load")
        assert response and response.status == 200
        assert page.get_by_role("heading", name=heading, exact=True).is_visible()
        assert page.locator("body").get_by_text(snippet, exact=False).is_visible()
        assert page.locator("tbody tr").count() == count
        assert "SYNTHETIC HTTP STAGING" in page.locator("body").inner_text()
        assert "source_payload" not in page.content()
        page.screenshot(path=str(OUTPUT / f"history-{label}.png"), full_page=True)
        context.close()
    browser.close()
print("Browser verified live authenticated HTTP: complete 2/2, partial 25/26, unavailable 0; no external route.")
