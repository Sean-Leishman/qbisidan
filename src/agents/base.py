"""Base agent class with shared AI provider dispatch."""
import logging

logger = logging.getLogger(__name__)


class BaseAgent:
    """Base class for AI sub-agents. Handles provider dispatch."""

    def __init__(
        self,
        provider: str = "gemini",
        api_key: str = "",
        model: str | None = None,
        max_tokens: int = 1024,
    ):
        self.provider = provider
        self.api_key = api_key
        self.max_tokens = max_tokens

        if provider == "groq":
            self.model = model or "openai/gpt-oss-120b"
            self._init_groq()
        elif provider == "gemini":
            self.model = model or "gemini-flash-latest"
            self._init_gemini()
        else:
            self.model = model or "claude-sonnet-5-5"
            self._init_anthropic()

    def _init_groq(self):
        from groq import Groq
        self.client = Groq(api_key=self.api_key)

    def _init_gemini(self):
        from google import genai
        self.client = genai.Client(api_key=self.api_key)

    def _init_anthropic(self):
        from anthropic import Anthropic
        self.client = Anthropic(api_key=self.api_key)

    def _call(self, prompt: str) -> str:
        """Call the AI provider and return the response text."""
        if self.provider == "groq":
            return self._call_groq(prompt)
        elif self.provider == "gemini":
            return self._call_gemini(prompt)
        else:
            return self._call_anthropic(prompt)

    def _call_groq(self, prompt: str) -> str:
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=self.max_tokens,
            )
            return response.choices[0].message.content
        except Exception as e:
            logger.error(f"Groq API error: {e}")
            raise

    def _call_gemini(self, prompt: str) -> str:
        try:
            from google.genai import types
            # Thinking tokens share the output budget: a post naming 39 places spent 7,862 of 8,192
            # on thoughts, and the answer was cut off before its JSON. A subclass doing a mechanical task sets
            # THINKING_BUDGET = 0: the place classifier spent 3,486 thought tokens to emit 284
            # tokens of JSON, and on longer batches the thoughts crowded the answer out of
            # max_output_tokens and truncated it mid-array.
            budget = getattr(self, "THINKING_BUDGET", None)
            config = {"max_output_tokens": self.max_tokens + (0 if budget == 0 else self.THINKING_HEADROOM)}
            if budget is not None:
                config["thinking_config"] = types.ThinkingConfig(thinking_budget=budget)
            # A classifier should give the same answer twice: re-classifying flipped The
            # Marksman (a Sunday-roast pub) from "pub" to "food" between runs.
            temperature = getattr(self, "TEMPERATURE", None)
            if temperature is not None:
                config["temperature"] = temperature
            response = self.client.models.generate_content(
                model=self.model,
                contents=prompt,
                config=types.GenerateContentConfig(**config),
            )
            return response.text
        except Exception as e:
            logger.error(f"Gemini API error: {e}")
            raise

    # Current Claude models always think first, and thinking counts against max_tokens, so a
    # budget sized for the answer alone (8192 for summaries, 512 for the filters) can be spent
    # before the answer starts. Streaming keeps the larger ceiling clear of request timeouts;
    # only tokens actually produced are billed.
    THINKING_HEADROOM = 16_000

    def _anthropic_effort(self) -> str:
        """A subclass can set EFFORT; one that turned Gemini thinking off is mechanical work."""
        effort = getattr(self, "EFFORT", None)
        if effort:
            return effort
        return "low" if getattr(self, "THINKING_BUDGET", None) == 0 else "high"

    def _call_anthropic(self, prompt: str) -> str:
        try:
            # fallbacks "default": if a safety classifier declines (a false positive on a
            # security or biology video, say), the API reruns the request on Anthropic's
            # recommended fallback model instead of returning a refusal. The pinned SDK has no
            # `fallbacks` argument yet, so it goes in extra_body. No temperature: current
            # Claude models reject non-default sampling parameters.
            with self.client.beta.messages.stream(
                model=self.model,
                max_tokens=self.max_tokens + self.THINKING_HEADROOM,
                messages=[{"role": "user", "content": prompt}],
                output_config={"effort": self._anthropic_effort()},
                betas=["server-side-fallback-2026-07-01"],
                extra_body={"fallbacks": "default"},
            ) as stream:
                message = stream.get_final_message()
            if message.stop_reason == "refusal":
                raise RuntimeError(f"Claude declined the request ({getattr(message, 'stop_details', None)})")
            # Thinking (and any fallback marker) blocks come before the text; keep only text.
            text = "".join(b.text for b in message.content if b.type == "text")
            if message.stop_reason == "max_tokens":
                logger.warning(f"Claude hit max_tokens; the answer is cut off ({len(text)} chars)")
            return text
        except Exception as e:
            logger.error(f"Anthropic API error: {e}")
            raise
