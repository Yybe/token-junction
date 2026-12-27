"""Settings from the environment, and the catalog of models we can route to."""
import os
from dataclasses import dataclass, field
from datetime import timedelta, timezone

# Forgives a value pasted into a host's dashboard with its name or quotes still on it.
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip().removeprefix("DATABASE_URL=").strip("\"' ")
REDIS_URL = os.environ.get("REDIS_URL", "")
# Connections per service. The one-container build runs 5 services, and Supabase's free pooler allows about 15.
DB_POOL_MAX = int(os.environ.get("DB_POOL_MAX", "5"))
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://gateway:8000/v1")
EVAL_HOOKS = os.environ.get("EVAL_HOOKS") == "1"
# "judge" is the public test login. It can do everything except change our own two teams, which the demo depends on.
# Without a password a login does not exist.
LOGINS = {"admin": os.environ.get("ADMIN_PASSWORD", ""), "judge": os.environ.get("JUDGE_PASSWORD", "")}
AGENT_API_KEY = os.environ.get("AGENT_API_KEY", "")
EVALS_API_KEY = os.environ.get("EVALS_API_KEY", "")
USD_TO_INR = 92.8  # rate on 23 Dec 2026
INDIA = timezone(timedelta(hours=5, minutes=30))  # where the teams are: budget months, "yesterday", times on pages
MAX_INT = 2**31 - 1  # the largest number an int column in Postgres holds
MAX_BODY_BYTES = 5_000_000  # of one request; the Caddyfile has the same limit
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
    thinks: bool = False  # always spends some output tokens on thinking before it answers
    # Our own caps, at or below the provider's free tier. We stop calling before the provider would have to.
    per_minute: int = 10
    per_day: int = 95
    can_check_topics: bool = True  # good enough to decide whether a message is about a blocked topic

    def cost_inr(self, prompt_tokens, completion_tokens):
        usd = (prompt_tokens * self.usd_in + completion_tokens * self.usd_out) / 1_000_000
        return usd * USD_TO_INR


# Reasoning is turned down everywhere: thinking tokens cost money and delay the first token.
if MOCK:
    _mock = "http://mock-provider:8000"
    _providers = [Provider(n, f"{_mock}/{n}", "x") for n in ("mock-a", "mock-b", "mock-c", "mock-d")]
    _many = {"per_minute": 10**6, "per_day": 10**6}
    _models = [
        Model("mock-cheap", "mock-a", 0.1, 0.2, 1, 300, thinks=True, **_many),
        Model("mock-fast", "mock-b", 0.5, 1.0, 2, 50, **_many),
        Model("mock-best", "mock-b", 5.0, 10.0, 9, 500, can_check_topics=False, **_many),
        Model("mock-tiny", "mock-c", 80, 80, 0, 9000, per_day=2),
        Model("mock-limited", "mock-c", 90, 90, 0, 9000, **_many),  # always 429
        Model("mock-broken", "mock-c", 99, 99, 0, 9999, **_many),   # always 500
        Model("mock-frail", "mock-d", 99, 99, 0, 9999, **_many),    # for tests that open the breaker
    ]
else:
    _providers = [
        Provider("groq", "https://api.groq.com/openai/v1", os.environ.get("GROQ_API_KEY", "")),
        Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
                 os.environ.get("GEMINI_API_KEY", "")),
        Provider("openrouter", "https://openrouter.ai/api/v1", os.environ.get("OPENROUTER_API_KEY", "")),
    ]
    # Prices are the paid list prices (Dec 2026). We pay nothing on the free tiers, but budgets need a real price.
    # Groq publishes its free limits: 10 per minute and 100 per day per model. Google shows them only in AI Studio,
    # so the Gemini caps are cautious guesses. If they are too high, Gemini answers 429 and we fall back.
    _gemini = {"extra": {"reasoning_effort": "minimal"}, "per_minute": 12, "per_day": 400}
    # OpenRouter allows 20 free calls per minute and 50 per day for the whole account, not per model, so its two models
    # share that. Prices are those of the same models without ":free". Both missed 3 of 4 political questions when we
    # tried them as topic judges, so they only write answers.
    _openrouter = {"extra": {"reasoning": {"enabled": False}}, "per_minute": 10, "per_day": 24, "can_check_topics": False}
    _models = [
        Model("openai/gpt-oss-20b", "groq", 0.17, 0.36, 4, 500, {"reasoning_effort": "low"}, thinks=True),
        Model("openai/gpt-oss-120b", "groq", 0.33, 0.71, 8, 600, {"reasoning_effort": "low"}, thinks=True),
        Model("qwen/qwen3.8-27b", "groq", 0.80, 4.00, 7, 450, {"reasoning_effort": "none"}),
        Model("gemini-3.1-flash-lite", "gemini", 0.25, 1.50, 5, 700, **_gemini),
        Model("gemini-3.5-flash-lite", "gemini", 0.30, 2.50, 6, 2000, **_gemini),
        # Spare capacity: its own free quota, so Gemini can still answer when the two models above are used up.
        Model("gemini-3-flash-preview", "gemini", 0.50, 3.00, 8, 1000, **_gemini),
        Model("nvidia/nemotron-3.5-lightning:free", "openrouter", 0.025, 0.10, 3, 700, **_openrouter),
        Model("nvidia/nemotron-3.5-super-vl:free", "openrouter", 0.15, 0.47, 6, 900, **_openrouter),
    ]

# A provider without a key does not exist as far as routing is concerned.
PROVIDERS = {p.name: p for p in _providers if p.api_key}
MODELS = {m.name: m for m in _models if m.provider in PROVIDERS}
