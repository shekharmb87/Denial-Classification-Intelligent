"""The only place that talks to the Claude API. One call in, validated JSON out, every failure mapped to a plain error."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, Optional

from denial_agent import config

FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16000          # thinking tokens count toward this; the visible answer is a few hundred


class AiError(RuntimeError):
    """Base class: the AI step did not produce usable text. Rule-based results are unaffected."""


class AiUnavailable(AiError):
    """No SDK, no credentials, or the account cannot use the model."""


class AiRefused(AiError):
    """The model declined the request (a safety classifier, after any fallback)."""


class AiFailed(AiError):
    """The call failed or the answer was unusable."""


@dataclass
class AiResult:
    data: Dict[str, Any]
    model_served: Optional[str]
    usage: Dict[str, Any]
    request_id: Optional[str]


def make_client() -> Any:
    try:
        import anthropic
    except ImportError:
        raise AiUnavailable("The 'anthropic' package is not installed. Run: pip install \"anthropic>=0.125,<1\"")
    return anthropic.Anthropic(max_retries=2, timeout=180.0)


def validate_output(data: Any, schema: Dict[str, Any]) -> Dict[str, Any]:
    """The schema is enforced by the API; this only guards against an unexpected shape reaching the UI."""
    if not isinstance(data, dict):
        raise AiFailed("The model's answer was not a JSON object.")
    for key in schema["required"]:
        if key not in data:
            raise AiFailed("The model's answer is missing '{}'.".format(key))
        want = schema["properties"][key]["type"]
        value = data[key]
        if want == "string" and not isinstance(value, str):
            raise AiFailed("'{}' should be text.".format(key))
        if want == "array" and not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            raise AiFailed("'{}' should be a list of text items.".format(key))
    return {k: data[k] for k in schema["required"]}


def generate(client: Any, *, system: str, user: str, schema: Dict[str, Any], effort: str = "medium") -> AiResult:
    """Send one request and return validated structured output. Raises an AiError subclass on any problem."""
    try:
        import anthropic
    except ImportError:
        raise AiUnavailable("The 'anthropic' package is not installed.")
    try:
        response = client.beta.messages.create(
            model=config.AI_MODEL, max_tokens=MAX_TOKENS, system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            betas=[FALLBACK_BETA], fallbacks="default")
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
        raise AiUnavailable("The Claude API did not accept the credentials. Set ANTHROPIC_API_KEY in the .env file "
                            "(or sign in with `ant auth login`) and try again.")
    except anthropic.NotFoundError:
        raise AiUnavailable("The model '{}' is not available to this account.".format(config.AI_MODEL))
    except anthropic.RateLimitError:
        raise AiFailed("The Claude API is rate limiting this account. Try again in a minute.")
    except anthropic.APIConnectionError:
        raise AiFailed("Could not reach the Claude API. Check the network connection.")
    except anthropic.BadRequestError as exc:
        raise AiFailed("The Claude API rejected the request: {}".format(getattr(exc, "message", exc)))
    except anthropic.APIStatusError as exc:
        raise AiFailed("The Claude API returned an error ({}).".format(exc.status_code))
    except (TypeError, ValueError) as exc:             # includes a missing credential raised by the SDK itself
        raise AiUnavailable("The Claude client could not be set up: {}".format(exc))

    stop = getattr(response, "stop_reason", None)
    if stop == "refusal":
        raise AiRefused("The model declined to write this text. The rule-based results above are unaffected.")
    if stop == "max_tokens":
        raise AiFailed("The model ran out of room before finishing. Try again.")
    block = next((b for b in response.content if getattr(b, "type", "") == "text"), None)
    if block is None:
        raise AiFailed("The model returned no text.")
    try:
        data = json.loads(block.text)
    except ValueError:
        raise AiFailed("The model's answer was not valid JSON.")
    usage = getattr(response, "usage", None)
    return AiResult(
        data=validate_output(data, schema), model_served=getattr(response, "model", None),
        usage={"input_tokens": getattr(usage, "input_tokens", None), "output_tokens": getattr(usage, "output_tokens", None)},
        request_id=getattr(response, "_request_id", None))
