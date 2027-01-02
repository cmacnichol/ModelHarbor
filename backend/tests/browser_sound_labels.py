"""The engine and codec labels of Discover (issue 476): in the results, on the download options
and above Download. Build the UI first. BROWSER_SHOTS names a folder for screenshots."""

import os
from pathlib import Path

import pytest
from browser_support import browser_page
from playwright.sync_api import expect
from sqlalchemy import select
from test_codecs import LARGE, NAMED, SMALL, SpeechHub
from test_downloads import _make, _tiers
from test_speech_parts import Api

from modelharbor.catalog.models import Dependency
from modelharbor.db import new_session
from modelharbor.sources.huggingface import HuggingFaceSource


@pytest.mark.parametrize("width", [1440, 375])
def test_a_speech_model_says_what_it_is_made_for_and_needs(tmp_path, width):
    client, _, hub, _ = _make(tmp_path, _tiers(tmp_path))
    real = HuggingFaceSource()
    real.api, real.siblings = Api(), lambda repo, tags=(): []
    hub.search, hub.detail = real.search, real.detail
    hub.card = lambda repo, revision=None: "Test card"

    def shot(page, name):
        if folder := os.environ.get("BROWSER_SHOTS"):
            page.screenshot(path=Path(folder) / f"sound-labels-{name}-{width}.png",
                            full_page=True)

    with browser_page(client) as page:
        page.set_viewport_size({"width": width, "height": 900})
        page.goto("http://testserver/#discover")

        def result(name):
            return page.locator("button.result").filter(has=page.get_by_text(name, exact=True))

        talker = result("qwen3-tts-1.7b-customvoice-GGUF")
        expect(talker.get_by_text("for CrispASR", exact=True)).to_be_visible()
        expect(talker.get_by_text("needs a codec", exact=True)).to_be_visible()
        expect(result("Qwen3-TTS-GGUF").locator(".badge", has_text="engine")).to_have_count(0)
        expect(result("qwen3-tts-tokenizer-12hz-GGUF")).to_contain_text("codec, not a model")
        expect(result("qwen3-tts-voices-GGUF")).to_contain_text("voice file, not a model")
        expect(result("kokoro-82m-GGUF")).to_contain_text("may need more files")
        expect(result("f5-tts-GGUF").locator(".badge", has_text="need")).to_have_count(0)
        expect(result("chat-GGUF").locator(".badge", has_text="engine")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        shot(page, "results")

        talker.click()
        expect(page.get_by_role("radio", name="Q8_0")).to_contain_text("needs a codec")
        expect(page.locator(".add-panel")).to_contain_text("Download brings the codec too")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        shot(page, "page")

        page.goto("http://testserver/#model/Serveurperso/Qwen3-TTS-GGUF")
        panel = page.locator(".add-panel")
        expect(panel).to_contain_text("2 separate model files")


@pytest.mark.parametrize("width", [1440, 375])
def test_one_download_brings_the_codec_and_the_library_can_get_it(tmp_path, width):
    client, _, _, _ = _make(tmp_path, _tiers(tmp_path))
    hub = SpeechHub()
    client.app.state.hf = hub

    def shot(page, name):
        if folder := os.environ.get("BROWSER_SHOTS"):
            page.screenshot(path=Path(folder) / f"codec-{name}-{width}.png", full_page=True)

    hub.siblings = lambda repo, tags=(): []
    hub.card = lambda repo, revision=None: "Test card"
    hub.search = lambda *a, **kw: []
    with browser_page(client) as page:
        page.set_viewport_size({"width": width, "height": 900})
        page.goto(f"http://testserver/#model/{LARGE}")
        choice = page.get_by_label("Its codec, downloaded with it")
        expect(choice).to_have_value(NAMED)
        expect(choice.locator("option")).to_have_count(2)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        shot(page, "form")
        page.get_by_role("button", name="Download", exact=True).click()
        expect(page.get_by_text("Downloading its codec, qwen3-tts-tokenizer-12hz-gguf, too.")
               ).to_be_visible()

        page.goto(f"http://testserver/#model/{SMALL}")
        expect(page.get_by_text("which the library has: Download links it")).to_be_visible()

        # The codec could not be read at the download: the Library gets it later.
        with new_session() as session:
            for link in session.scalars(select(Dependency)):
                session.delete(link)
            session.commit()
        page.goto("http://testserver/#library")
        page.get_by_text("qwen3-tts-1.7b-customvoice", exact=False).first.click()
        get = page.get_by_role("button", name="Get codec")
        expect(get).to_be_visible()
        shot(page, "library")
        get.click()
        expect(page.get_by_text("Served with the codec")).to_be_visible()
        expect(get).to_have_count(0)
