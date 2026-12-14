"""Claude (Anthropic API) provider, using the official ``anthropic`` SDK."""

from __future__ import annotations

import logging
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from quackaloger.ai import AIError

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

#: Models that support server-side refusal fallbacks. On a policy decline the API
#: re-runs the request on a fallback model inside the same call.
FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ClaudeProvider:
    id = "claude"
    label = "Claude"

    def __init__(self, api_key: str, model: str, client: object | None = None) -> None:
        self.model = model
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=api_key, max_retries=3, timeout=120.0)
        self._client = client

    def extract(self, system: str, prompt: str, schema: type[T]) -> T:
        import anthropic

        kwargs: dict = {
            "model": self.model,
            "max_tokens": 8000,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
            "output_format": schema,
            # Reading file names is light work; low effort keeps it quick and cheap.
            "output_config": {"effort": "low"},
        }
        if self.model in FALLBACK_MODELS:
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"
        try:
            response = self._client.beta.messages.parse(**kwargs)
        except anthropic.AuthenticationError as exc:
            raise AIError("Claude rejected the API key. Check it in Settings.") from exc
        except anthropic.PermissionDeniedError as exc:
            raise AIError("This API key can't use that model.") from exc
        except anthropic.NotFoundError as exc:
            raise AIError(f"Claude doesn't know the model {self.model!r}.") from exc
        except anthropic.RateLimitError as exc:
            raise AIError("Claude is rate limiting this key. Try again later.") from exc
        except anthropic.BadRequestError as exc:
            raise AIError(f"Claude refused the request: {exc.message}") from exc
        except anthropic.APIStatusError as exc:
            raise AIError(f"Claude API error {exc.status_code}. Try again later.") from exc
        except anthropic.APIConnectionError as exc:
            raise AIError("Couldn't reach the Claude API. Check the container's internet access.") from exc
        except ValidationError as exc:
            raise AIError("Claude's answer didn't match the expected format.") from exc

        if response.stop_reason == "refusal":
            raise AIError("Claude declined to answer for this item.")
        if response.stop_reason == "max_tokens":
            raise AIError("Claude's answer was cut off.")
        parsed = response.parsed_output
        if parsed is None:
            raise AIError("Claude's answer didn't match the expected format.")
        usage = response.usage
        log.info("Claude %s: %s in / %s out tokens (request %s)", self.model,
                 usage.input_tokens, usage.output_tokens, getattr(response, "_request_id", ""))
        return parsed
