"""AI helper: provider plumbing (with a mocked HTTP transport) and the pipeline fallback."""

from __future__ import annotations

import json

import httpx2 as httpx
import pytest
from sqlmodel import select

from quackaloger import ai
from quackaloger.ai.claude import ClaudeProvider
from quackaloger.core import pipeline
from quackaloger.core import prefs as prefs_mod
from quackaloger.db import session_scope
from quackaloger.models import Event, Item, ItemStatus, Source
from quackaloger.verticals.audiobooks import AudiobookGuess
from tests.audio import make_mp3
from tests.test_pipeline import fake_audible  # noqa: F401  (fixture)

GUESS = {"title": "The Final Empire", "authors": ["Brandon Sanderson"], "narrators": ["Michael Kramer"],
         "series": "Mistborn", "sequence": "1", "year": "2006", "several_books": False,
         "confidence": "high", "reasoning": "Folder code matches the Mistborn rip."}


def _anthropic_client(handler):
    import anthropic

    return anthropic.Anthropic(api_key="sk-test", max_retries=0,
                               http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def _message(text: str, stop_reason: str = "end_turn") -> dict:
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": text}] if text else [], "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 900, "output_tokens": 120}}


def test_claude_provider_sends_structured_request_and_parses():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        seen["beta"] = request.headers.get("anthropic-beta", "")
        return httpx.Response(200, json=_message(json.dumps(GUESS)))

    p = ClaudeProvider("sk-test", "claude-opus-5-5", client=_anthropic_client(handler))
    guess = p.extract("system text", "Identify this audiobook.", AudiobookGuess)

    assert guess.series == "Mistborn" and guess.sequence == "1"
    body = seen["body"]
    assert body["model"] == "claude-opus-5-5"
    assert body["system"] == "system text"
    assert body["output_config"]["effort"] == "low"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in seen["beta"]


def test_claude_provider_haiku_skips_fallbacks_and_maps_errors():
    def ok(request: httpx.Request) -> httpx.Response:
        assert "fallbacks" not in json.loads(request.content)
        return httpx.Response(200, json=_message(json.dumps(GUESS)))

    ClaudeProvider("k", "claude-haiku-5-5", client=_anthropic_client(ok)).extract("s", "p", AudiobookGuess)

    def denied(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"type": "error", "error": {"type": "authentication_error", "message": "bad"}})

    with pytest.raises(ai.AIError, match="API key"):
        ClaudeProvider("k", "claude-opus-5-5", client=_anthropic_client(denied)).extract("s", "p", AudiobookGuess)

    def refused(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_message("", stop_reason="refusal"))

    with pytest.raises(ai.AIError, match="declined"):
        ClaudeProvider("k", "claude-opus-5-5", client=_anthropic_client(refused)).extract("s", "p", AudiobookGuess)

    def garbage(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_message('{"title": 1}'))

    with pytest.raises(ai.AIError, match="expected format"):
        ClaudeProvider("k", "claude-opus-5-5", client=_anthropic_client(garbage)).extract("s", "p", AudiobookGuess)


class FakeProvider:
    id = "fake"
    label = "Fake"
    model = "fake-1"

    def __init__(self, answer: dict | None = None, fail: bool = False):
        self.calls: list[str] = []
        self.answer = answer or GUESS
        self.fail = fail

    def extract(self, system, prompt, schema):
        self.calls.append(prompt)
        if self.fail:
            raise ai.AIError("boom")
        return schema(**self.answer)


@pytest.fixture()
def fake_ai(monkeypatch):
    p = FakeProvider()
    monkeypatch.setattr(ai, "_override", p)
    return p


def _messy_item(env):
    # A rip with a scene-style name and no tags: the normal matcher has nothing to go on.
    make_mp3(env["downloads"] / "xq_rip_0042" / "track01.mp3", seconds=3)
    with session_scope() as s:
        src = Source(name="Downloads", path=str(env["downloads"]))
        s.add(src)
        s.commit()
        pipeline.process_source(s, src)
        return s.exec(select(Item)).one().id


def test_ai_fallback_rescues_a_messy_item(env, fake_audible, fake_ai):  # noqa: F811
    with session_scope() as s:
        prefs_mod.set_many(s, {"ai_enabled": True})
    iid = _messy_item(env)
    with session_scope() as s:
        item = s.get(Item, iid)
        assert item.status == ItemStatus.MATCHED and item.match_id == "B002UZMLXM"
        assert item.detected["ai"]["series"] == "Mistborn" and item.detected["ai"]["model"] == "fake-1"
        assert prefs_mod.get_all(s)["ai_usage"]["count"] == 1
    # Only names, tags and lengths were sent.
    prompt = fake_ai.calls[0]
    assert "xq_rip_0042" in prompt and "track01.mp3" in prompt and "0h00m" in prompt

    # Looking it up again reuses the stored hints instead of paying for another call.
    with session_scope() as s:
        pipeline.identify_item(s, s.get(Item, iid))
    assert len(fake_ai.calls) == 1


def test_ai_is_off_by_default_and_failures_fall_back(env, fake_audible, monkeypatch):  # noqa: F811
    failing = FakeProvider(fail=True)
    monkeypatch.setattr(ai, "_override", failing)
    iid = _messy_item(env)
    assert failing.calls == []  # ai_enabled defaults to off
    with session_scope() as s:
        item = s.get(Item, iid)
        assert item.status == ItemStatus.UNMATCHED
        # Manual ask: the error becomes an event, the item stays usable.
        assert pipeline.ask_ai(s, item) is False
        s.commit()
        assert any("AI helper failed" in e.message for e in s.exec(select(Event)).all())


def test_daily_limit_stops_ai_calls(env, fake_audible, fake_ai):  # noqa: F811
    with session_scope() as s:
        prefs_mod.set_many(s, {"ai_enabled": True, "ai_daily_limit": 1})
        prefs = prefs_mod.get_all(s)
        assert ai.take_quota(s, prefs) is True
        assert ai.take_quota(s, prefs) is False
    _messy_item(env)
    assert fake_ai.calls == []


def test_key_resolution_and_masking(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert ai.api_key({}) == ("", "")
    assert ai.get_provider({}) is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env-1234567890")
    assert ai.api_key({}) == ("sk-env-1234567890", "env")
    assert ai.api_key({"ai_api_key": "sk-saved-abcdefgh"}) == ("sk-saved-abcdefgh", "settings")
    assert ai.mask("sk-saved-abcdefgh") == "…efgh"
    p = ai.get_provider({"ai_api_key": "sk-saved-abcdefgh", "ai_model": "not-a-model"})
    assert p.model == "claude-opus-5-5"
