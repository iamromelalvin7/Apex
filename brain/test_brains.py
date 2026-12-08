"""The two brains: Groq streamed for every day, Claude taking over in deep mode and for research."""

import asyncio
import json
import os
import tempfile
from pathlib import Path

os.environ["APEX_VOICE"] = "0"

import httpx  # noqa: E402

import reply  # noqa: E402
from memory import Memory  # noqa: E402
from reply import Replier  # noqa: E402


def mem() -> Memory:
    return Memory(Path(tempfile.mkdtemp()) / "memory.json")


def sse(*chunks: dict) -> bytes:
    return ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode()


def text_chunk(t: str) -> dict:
    return {"choices": [{"delta": {"content": t}}]}


def collect(agen) -> list[str]:
    async def run():
        return [p async for p in agen]

    return asyncio.run(run())


def test_groq_replies_stream_in_pieces():
    def handler(request: httpx.Request):
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(200, content=sse(text_chunk("Good "), text_chunk("evening, "), text_chunk("sir.")))

    r = Replier("groq", None, groq_key="k", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), memory=mem())
    parts = collect(r.reply_stream("hello"))
    assert parts == ["Good ", "evening, ", "sir."]
    assert r.memory.history[-1]["content"] == "Good evening, sir."


def test_a_rate_limited_model_is_skipped_before_a_word_is_said():
    seen = []

    def handler(request: httpx.Request):
        model = json.loads(request.content)["model"]
        seen.append(model)
        if len(seen) == 1:
            return httpx.Response(429, headers={"retry-after": "30"}, text="rate limited")
        return httpx.Response(200, content=sse(text_chunk("From the backup.")))

    r = Replier("groq", None, groq_key="k", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), memory=mem())
    assert "".join(collect(r.reply_stream("hi"))) == "From the backup."
    assert seen[0] == reply.GROQ_FALLBACKS[0] and seen[1] == reply.GROQ_FALLBACKS[1]


def test_a_streamed_tool_call_runs_and_the_answer_follows():
    rounds = []

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        rounds.append(body["messages"][-1]["role"])
        if body["messages"][-1]["role"] == "user":
            call = [{"index": 0, "id": "c1", "type": "function", "function": {"name": "remember", "arguments": '{"fact": '}}]
            more = [{"index": 0, "function": {"arguments": '"The boss drinks his coffee black."}'}}]
            return httpx.Response(200, content=sse(
                {"choices": [{"delta": {"tool_calls": call}}]},
                {"choices": [{"delta": {"tool_calls": more}}]},
            ))
        return httpx.Response(200, content=sse(text_chunk("Noted.")))

    m = mem()
    r = Replier("groq", None, groq_key="k", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), memory=m)
    assert "".join(collect(r.reply_stream("remember I drink my coffee black"))) == "Noted."
    assert [f["text"] for f in m.facts] == ["The boss drinks his coffee black."]
    assert rounds == ["user", "tool"]


# ── the deep brain ──
class FakeStream:
    def __init__(self, text: str, calls: list):
        self.text = text
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        async def gen():
            class Delta:
                type = "text_delta"
                text = self.text

            class Ev:
                type = "content_block_delta"
                delta = Delta()

            yield Ev()

        return gen()

    async def get_final_message(self):
        class Block:
            type = "text"
            text = self.text

            def model_dump(self):
                return {"type": "text", "text": self.text}

        class Msg:
            content = [Block()]

        return Msg()


class FakeClaude:
    def __init__(self, text="Deep answer."):
        self.calls: list[dict] = []
        outer = self

        class Messages:
            def stream(self, **kw):
                outer.calls.append(kw)
                return FakeStream(text, outer.calls)

        self.messages = Messages()


def quick_replier() -> Replier:
    def handler(request: httpx.Request):
        return httpx.Response(200, content=sse(text_chunk("Quick answer.")))

    return Replier("groq", None, groq_key="k", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), memory=mem())


def test_without_a_claude_key_there_is_no_deep_brain():
    r = quick_replier()
    assert not r.can_go_deep
    r.deep = True  # asked for it anyway
    assert "".join(collect(r.reply_stream("hi"))) == "Quick answer."


def test_groq_answers_until_deep_mode_then_claude_does():
    r = quick_replier()
    r.claude = FakeClaude()
    assert r.can_go_deep and r.brain.startswith("groq:")
    assert "".join(collect(r.reply_stream("hi"))) == "Quick answer."
    r.deep = True
    assert r.brain == f"anthropic:{reply.DEEP_MODEL}"
    assert "".join(collect(r.reply_stream("plan my quarter"))) == "Deep answer."
    call = r.claude.calls[-1]
    assert call["model"] == reply.DEEP_MODEL
    assert call["thinking"] == {"type": "adaptive"} and call["output_config"]["effort"] == reply.DEEP_EFFORT
    assert "Deep mode is on" in str(call["system"])


def test_research_uses_the_deep_brain_when_there_is_one():
    r = quick_replier()
    r.claude = FakeClaude('{"summary": "ok"}')
    assert asyncio.run(r.complete("system", "prompt")) == '{"summary": "ok"}'
    assert r.claude.calls[-1]["model"] == reply.DEEP_MODEL


def test_research_falls_back_to_the_quick_brain_if_claude_fails():
    def handler(request: httpx.Request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "quick research"}}]})

    r = Replier("groq", None, groq_key="k", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), memory=mem())

    class Broken:
        class messages:
            @staticmethod
            def stream(**kw):
                raise RuntimeError("credit balance is too low")

    r.claude = Broken()
    assert asyncio.run(r.complete("system", "prompt")) == "quick research"


def test_the_personality_is_in_the_prompt():
    r = quick_replier()
    assert "# Personality:" in r.system_prompt()


def limited_replier() -> Replier:
    def handler(request: httpx.Request):
        return httpx.Response(429, headers={"retry-after": "30"}, json={"error": {"message": "rate limited"}})

    return Replier("groq", None, groq_key="k", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), memory=mem())


def test_a_full_groq_overflows_to_haiku_instead_of_making_him_wait():
    r = limited_replier()
    r.claude = FakeClaude()
    out = "".join(collect(r.reply_stream("hi")))
    assert "free limit" not in out
    assert r.claude.calls[-1]["model"] == reply.OVERFLOW_MODEL


def test_without_claude_a_full_groq_still_says_so():
    assert "limit" in "".join(collect(limited_replier().reply_stream("hi")))
