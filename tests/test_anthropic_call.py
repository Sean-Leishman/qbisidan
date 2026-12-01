"""BaseAgent._call_anthropic: streaming, thinking headroom, effort, fallbacks, refusals."""
from types import SimpleNamespace

import pytest

from src.agents.base import BaseAgent


class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get_final_message(self):
        return self.message


def agent(message, cls=BaseAgent, max_tokens=8192):
    a = cls.__new__(cls)
    a.provider, a.model, a.max_tokens = "anthropic", "claude-sonnet-5-5", max_tokens
    a.calls = []

    def stream(**kw):
        a.calls.append(kw)
        return FakeStream(message)

    a.client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))
    return a


def msg(*blocks, stop="end_turn"):
    return SimpleNamespace(content=list(blocks), stop_reason=stop, stop_details=None)


def text(t):
    return SimpleNamespace(type="text", text=t)


THINK = SimpleNamespace(type="thinking", thinking="")


def test_request_shape_and_text_only():
    a = agent(msg(THINK, text("Hello "), text("world")))
    assert a._call("p") == "Hello world"
    kw = a.calls[0]
    assert kw["model"] == "claude-sonnet-5-5"
    assert kw["max_tokens"] == 8192 + BaseAgent.ANTHROPIC_THINKING_HEADROOM
    assert kw["output_config"] == {"effort": "high"}
    assert kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert kw["extra_body"] == {"fallbacks": "default"}
    assert "temperature" not in kw


def test_mechanical_agents_use_low_effort():
    class Mechanical(BaseAgent):
        THINKING_BUDGET = 0
        TEMPERATURE = 0

    class Explicit(BaseAgent):
        EFFORT = "medium"

    a = agent(msg(text("x")), Mechanical)
    a._call("p")
    assert a.calls[0]["output_config"] == {"effort": "low"} and "temperature" not in a.calls[0]
    assert agent(msg(text("x")), Explicit)._anthropic_effort() == "medium"


def test_refusal_raises():
    with pytest.raises(RuntimeError, match="declined"):
        agent(msg(stop="refusal"))._call("p")


def test_max_tokens_returns_partial_and_warns(caplog):
    assert agent(msg(text("cut"), stop="max_tokens"))._call("p") == "cut"
    assert "max_tokens" in caplog.text
