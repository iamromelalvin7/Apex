"""Tests for the tool picker that keeps quick Groq turns under the free token limit."""

import toolpick


def _tools(*names):
    return [{"name": n, "description": "", "parameters": {}} for n in names]


ALL = _tools("remember", "research", "send_email", "create_document", "shutdown", "brand_new_tool")


def names(tools):
    return [t["name"] for t in tools]


def test_plain_chat_leaves_out_only_the_big_specialised_tools():
    assert names(toolpick.pick(ALL, "how are you doing today?")) == ["remember", "research", "shutdown", "brand_new_tool"]


def test_words_in_the_request_bring_their_tool():
    assert "send_email" in names(toolpick.pick(ALL, "email Kofi the notes"))
    assert "create_document" in names(toolpick.pick(ALL, "write a report on solar"))


def test_a_follow_up_keeps_the_tool_the_last_turn_was_about():
    recent = "Here's the email to Kofi. Shall I send it?"
    assert "send_email" in names(toolpick.pick(ALL, "go ahead", recent))


def test_order_is_kept(monkeypatch):
    monkeypatch.setattr(toolpick, "ENABLED", False)
    assert names(toolpick.pick(ALL, "hi")) == names(ALL)


def test_plain_chat_sends_none_of_the_routed_tools():
    routed = _tools(*toolpick.WORDS)
    assert names(toolpick.pick(routed, "what's the weather like?")) == []
