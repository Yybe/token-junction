"""Settings from the environment, and the catalog of models we can route to."""
import os
from dataclasses import dataclass, field

DATABASE_URL = os.environ.get("DATABASE_URL", "")
REDIS_URL = os.environ.get("REDIS_URL", "")
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://gateway:8000/v1")
EVAL_HOOKS = os.environ.get("EVAL_HOOKS") == "1"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
AGENT_API_KEY = os.environ.get("AGENT_API_KEY", "")
EVALS_API_KEY = os.environ.get("EVALS_API_KEY", "")
USD_TO_INR = float(os.environ.get("USD_TO_INR", "92.8"))  # rate on 23 Dec 2026
POLICIES = ("cheapest", "fastest", "best")
MOCK = os.environ.get("PROVIDERS") == "mock"


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    api_key: str


@dataclass(frozen=True)
class Model:
    name: str
    provider: str
    usd_in: float   # list price per 1M prompt tokens
    usd_out: float  # list price per 1M completion tokens
    quality: int    # our own ranking for the "best" policy, higher is better
    typical_ms: int  # used by the "fastest" policy until we have measured latency
    extra: dict = field(default_factory=dict)  # provider-specific request fields

    def cost_inr(self, prompt_tokens, completion_tokens):
        usd = (prompt_tokens * self.usd_in + completion_tokens * self.usd_out) / 1_000_000
        return usd * USD_TO_INR


# Reasoning is turned down everywhere: thinking tokens cost money and delay the first token.
if MOCK:
    _mock = "http://mock-provider:8000"
    _providers = [Provider(n, f"{_mock}/{n}", "x") for n in ("mock-a", "mock-b", "mock-c")]
    _models = [
        Model("mock-cheap", "mock-a", 0.1, 0.2, 1, 300),
        Model("mock-fast", "mock-b", 0.5, 1.0, 2, 50),
        Model("mock-best", "mock-b", 5.0, 10.0, 9, 500),
        Model("mock-limited", "mock-c", 90, 90, 0, 9000),  # always 429
        Model("mock-broken", "mock-c", 99, 99, 0, 9999),   # always 500
    ]
else:
    _providers = [
        Provider("cerebras", "https://api.cerebras.ai/v1", os.environ.get("CEREBRAS_API_KEY", "")),
        Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
                 os.environ.get("GEMINI_API_KEY", "")),
        Provider("groq", "https://api.groq.com/openai/v1", os.environ.get("GROQ_API_KEY", "")),
    ]
    _models = [
        Model("qwen-3.8-27b", "cerebras", 0.99, 1.49, 6, 300, {"reasoning_effort": "none"}),
        Model("gemini-3.1-flash-lite", "gemini", 0.25, 1.50, 5, 700, {"reasoning_effort": "minimal"}),
        Model("gemini-3.5-flash-lite", "gemini", 0.30, 2.50, 7, 700, {"reasoning_effort": "minimal"}),
        Model("gemini-3.8-flash", "gemini", 0.75, 3.75, 9, 1500, {"reasoning_effort": "low"}),
        Model("openai/gpt-oss-20b", "groq", 0.17, 0.36, 4, 400, {"reasoning_effort": "low"}),
        Model("openai/gpt-oss-120b", "groq", 0.33, 0.71, 8, 500, {"reasoning_effort": "low"}),
    ]

# A provider without a key does not exist as far as routing is concerned.
PROVIDERS = {p.name: p for p in _providers if p.api_key}
MODELS = {m.name: m for m in _models if m.provider in PROVIDERS}
