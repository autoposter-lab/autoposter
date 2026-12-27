from contextlib import suppress

from openai.types.responses import Response
from pydantic_ai.messages import ModelResponse


def record_usage(usage: dict, response: ModelResponse) -> None:
    stats = response.usage
    if stats.unmeasured_requests:
        return

    usage.update(
        input_tokens=stats.input_tokens,
        output_tokens=stats.output_tokens,
        cache_read_tokens=stats.cache_read_tokens,
        cache_write_tokens=stats.cache_write_tokens,
    )
    with suppress(LookupError, ValueError):
        usage["cost"] = float(response.cost().total_price)


def record_openai_usage(usage: dict, result: Response) -> None:
    stats = result.usage
    if stats is None:
        return

    usage.update(input_tokens=stats.input_tokens, output_tokens=stats.output_tokens)
    if details := getattr(stats, "input_tokens_details", None):
        usage.update(
            cache_read_tokens=getattr(details, "cached_tokens", 0),
            cache_write_tokens=getattr(details, "cache_write_tokens", 0),
        )
