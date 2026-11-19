from datetime import date

from overbae.core.model_registry import normalize_model_name

# Standard Responses pricing, verified 2026-11-18 from each model's official page.
# Sol's published promotional price expires on November 30.
RATES = {
    "gpt-5.6-terra": (2.0, 0.2, 12.0),
    "gpt-5.6-luna": (0.2, 0.02, 1.2),
    "gpt-5.6-sol": (4.0, 0.4, 20.0),
}


def estimate(model, input_tokens, output_tokens, cached_tokens=0, cache_write_tokens=0):
    name = normalize_model_name(model.removeprefix("openai/"))
    rates = RATES.get(name)
    if rates is None or name == "gpt-5.6-sol" and date.today() > date(2026, 11, 30):
        return None
    if input_tokens is None or output_tokens is None:
        return None
    fresh_rate, cached_rate, output_rate = rates
    cached = min(max(cached_tokens or 0, 0), input_tokens)
    written = min(max(cache_write_tokens or 0, 0), input_tokens - cached)
    multiplier = 2 if input_tokens > 272000 else 1
    amount = (
        (input_tokens - cached + written * 0.25) * fresh_rate * multiplier
        + cached * cached_rate * multiplier
        + output_tokens * output_rate * (1.5 if multiplier == 2 else 1)
    ) / 1000000
    return {
        "estimated_usd": round(amount, 8),
        "source": f"https://developers.openai.com/api/docs/models/{name}",
        "rates_per_million": {
            "input": fresh_rate,
            "cached_input": cached_rate,
            "output": output_rate,
        },
        "verified_on": "2026-11-18",
        "basis": "Reported token usage at published standard pricing; not a provider invoice",
    }
