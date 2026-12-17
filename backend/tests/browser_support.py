"""Isolate optional Playwright checks from all network services."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import Page, Route, sync_playwright


@contextmanager
def browser_page(client: TestClient) -> Generator[Page, None, None]:
    def serve(route: Route) -> None:
        request = route.request
        if urlsplit(request.url).netloc != "testserver":
            route.abort()
            return
        result = client.request(request.method, request.url, content=request.post_data_buffer,
                                headers=request.headers)
        route.fulfill(status=result.status_code, body=result.content,
                      content_type=result.headers.get("content-type"))

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ.get("BROWSER_CHANNEL"))
        try:
            page = browser.new_page()
            page.route("**/*", serve)
            yield page
        finally:
            browser.close()
