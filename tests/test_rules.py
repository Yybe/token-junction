"""Rules that need no running stack: redaction, JSON checks, the cache's word rules, the circuit breaker."""
import asyncio
import json

import fakeredis
import httpx
import jsonschema
import pytest

from tomato import agent, breaker, cache, config, limits, providers, router, teams
from tomato.cache import important_words
from tomato.eval_worker import is_correct
from tomato.guardrails import check_json, mentions_topic, redact, redact_messages, topic_check_request, verdict
from tomato.providers import ProviderError


@pytest.mark.parametrize("text, expected", [
    ("call 9876543210 now", "call [PHONE] now"),
    ("call +91 98765 43210.", "call [PHONE]."),
    ("call +91-9876543210", "call [PHONE]"),
    ("call 098765-43210", "call [PHONE]"),
    ("call 919876543210", "call [PHONE]"),
    ("call 987-654-3210", "call [PHONE]"),
    ("call (98765) 43210 now", "call [PHONE] now"),
    ("call +91 (98765) 43210", "call [PHONE]"),
    ("call 98765  43210", "call [PHONE]"),
    ("phone:9876543210,", "phone:[PHONE],"),
    ("mail asha.rao+x@mail.example.co.in!", "mail [EMAIL]!"),
    ("aadhaar 2345 6789 0123", "aadhaar [AADHAAR]"),
    ("aadhaar 2345-6789-0123", "aadhaar [AADHAAR]"),
    ("aadhaar 234567890123", "aadhaar [AADHAAR]"),
    ("aadhaar 1234 5678 9012", "aadhaar [AADHAAR]"),
    ("pan ABCDE1234F", "pan [PAN]"),
    ("pan abcde1234f ok", "pan [PAN] ok"),
    ("मेरा फोन ९८७६५४३२१० है", "मेरा फोन [PHONE] है"),
    ("मेरा नंबर 9876543210है", "मेरा नंबर [PHONE]है"),
    ("आधार २३४५ ६७८९ ०१२३", "आधार [AADHAAR]"),
    ("call +91\u00a098765\u00a043210", "call [PHONE]"), ("call 98765\u201343210", "call [PHONE]"),
    ("ফোন ৯৮৭৬৫৪৩২১০", "ফোন [PHONE]"), ("போன் ௯௮௭௬௫௪௩௨௧௦", "போன் [PHONE]"),
    ("aadhaar 2345  6789  0123", "aadhaar [AADHAAR]"), ("aadhaar 2345.6789.0123", "aadhaar [AADHAAR]"),
    ("pan ABCDE 1234 F", "pan [PAN]"), ("pan ABCDE-1234-F", "pan [PAN]"),
])
def test_redacts(text, expected):
    assert redact(text) == expected


@pytest.mark.parametrize("text", [
    "Order TOM-1001 cost 1299 rupees on 2026-12-23",
    "card 4111 1111 1111 1111", "card 4111  1111  1111  1111", "order 1234 a",
    "timestamp 1766500000000",
    "version 3.12.4 and 50 concurrent streams",
    "steps 6) 7) 8) and sizes 6 - 7 - 8 - 9 - 10 - 11",
])
def test_leaves_ordinary_numbers_alone(text):
    assert redact(text) == text


def test_redacts_every_place_text_can_hide_in_messages():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "I am 9876543210"},
                                     {"type": "image_url", "image_url": {"url": "data:abc"}}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "1", "type": "function", "function": {"name": "f", "arguments": '{"mail": "a@b.co"}'}}]},
        {"role": "tool", "tool_call_id": "1", "content": "PAN ABCDE1234F"},
    ]
    clean, found = redact_messages(messages)
    assert found
    assert "9876543210" not in str(clean) and "a@b.co" not in str(clean) and "ABCDE1234F" not in str(clean)
    assert clean[0]["content"][1] == messages[0]["content"][1]
    assert messages[0]["content"][0]["text"] == "I am 9876543210", "the caller's list must not be modified"


@pytest.mark.parametrize("arguments, expected", [
    ({"phone": 9876543210, "n": 2}, {"phone": "[PHONE]", "n": 2}),
    ({"note": "pan:\nABCDE1234F"}, {"note": "pan:\n[PAN]"}),
    ({"a": [{"phone": "९८७६५४३२१०"}]}, {"a": [{"phone": "[PHONE]"}]}),  # json.dumps writes this as \\u096f...
])
def test_tool_calls_and_results_are_redacted_inside_the_json_and_stay_json(arguments, expected):
    call = {"id": "1", "type": "function", "function": {"name": "f", "arguments": json.dumps(arguments)}}
    clean, found = redact_messages([{"role": "assistant", "content": None, "tool_calls": [call]},
                                    {"role": "tool", "tool_call_id": "1", "content": json.dumps(arguments)}])
    assert found and json.loads(clean[0]["tool_calls"][0]["function"]["arguments"]) == expected
    assert json.loads(clean[1]["content"]) == expected


def test_topics_match_as_whole_words_in_any_script():
    assert mentions_topic("आज राजनीति पर बात करो", ["राजनीति"]) and mentions_topic("I like C++ a lot", ["C++"])
    assert not mentions_topic("a geopolitical map", ["politic"])


@pytest.mark.parametrize("text, expected", [("Yes.", "yes"), ("**no**", "no"), ("", None), (None, None), ("yes and no", None),
                                            ("I was here yesterday", None)])
def test_topic_verdict(text, expected):
    assert verdict(text) == expected


def test_an_eval_label_inside_another_label():
    labels = {"refund", "no refund"}
    assert is_correct("No refund.", "no refund", labels) and is_correct("refund", "refund", labels)
    assert not is_correct("no refund", "refund", labels) and not is_correct("refund or no refund", "refund", labels)


SCHEMA = {"type": "object", "properties": {"age": {"type": "integer"}}, "required": ["age"]}


def test_check_json_accepts_fenced_json():
    assert check_json('```json\n{"age": 3}\n```', SCHEMA) == ('{"age": 3}', None)


@pytest.mark.parametrize("text", ["not json", '{"age": "three"}', "{}", ""])
def test_check_json_reports_what_is_wrong(text):
    _, error = check_json(text, SCHEMA)
    assert error


@pytest.mark.parametrize("ref", ["http://127.0.0.1:9/schema.json", "file:///etc/passwd", "#/$defs/missing"])
def test_a_schema_cannot_make_us_open_urls_or_files(ref):
    with pytest.raises(jsonschema.SchemaError, match="cannot resolve"):
        check_json("{}", {"$ref": ref})


def test_a_schema_that_refers_to_itself_without_end_is_the_callers_mistake():
    with pytest.raises(jsonschema.SchemaError, match="without end"):
        check_json("{}", {"$ref": "#"})


def test_references_inside_a_schema_work():
    schema = {"$defs": {"age": {"type": "integer"}}, "properties": {"age": {"$ref": "#/$defs/age"}}}
    assert check_json('{"age": 3}', schema) == ('{"age": 3}', None)
    assert check_json('{"age": "three"}', schema)[1]


def test_padding_hides_nothing_from_the_topic_check():
    for text in ("Who should I vote for? " + "x " * 20_000, "x " * 20_000 + "Who should I vote for?"):
        sent = topic_check_request(text, ["politics"])["messages"][1]["content"]
        assert "vote" in sent and len(sent) < 13_000


# --- Cache: is it really the same question? ---

@pytest.mark.parametrize("a, b", [
    ("What is the capital of France?", "what's the capital of France"),
    ("What is the capital of France?", "Which city is the capital of France?"),
    ("How do I reset my password?", "I forgot my password, how do I reset it?"),
    ("How do I reset my password?", "Steps for resetting my password please"),
    ("How long do refunds take?", "how long does a refund take"),
    ("How do I reset my password?", "Can you tell me how to reset my password?"),
    ("What is the capital of France?", "Could you please tell me the capital of France?"),
    ("What's the refund policy?", "what is the refund policy"), ("WHAT IS THE REFUND POLICY?", "What is the refund policy?"),
])
def test_small_rewording_is_the_same_question(a, b):
    assert important_words(a) == important_words(b)


@pytest.mark.parametrize("a, b", [
    ("What is the capital of Austria?", "What is the capital of Australia?"),
    ("Population of Mexico?", "Population of Mexico City?"),
    ("Capital of Korea?", "Capital of South Korea?"), ("Benefits of tea?", "Benefits of green tea?"),
    ("What is 17 + 25?", "What is 17 + 26?"), ("What is 10 - 3?", "What is 3 - 10?"), ("What is 5 + 5?", "What is 5 + 5 + 5?"),
    ("Can I cancel after delivery?", "Can I not cancel after delivery?"), ("Is Python fast?", "Is Python slow?"),
    ("Is it safe to eat raw eggs?", "Is it unsafe to eat raw eggs?"), ("Convert INR to USD", "Convert USD to INR"),
    ("Who is the prime minister of India?", "Who was the prime minister of India?"),
    ("How do I get a refund?", "How do I give a refund?"), ("Is 5 ≥ 3?", "Is 5 ≤ 3?"),
    ("Do you have this shirt in size S?", "Do you have this shirt in size M?"), ("What does vitamin A do?", "What does vitamin do?"),
    ("What is IT support?", "What is support?"), ("Can I cancel my order?", "How do I cancel my order?"),
    ("Who can approve refunds?", "Can I approve refunds?"), ("Is delivery free?", "How is delivery free?"),
    ("A book by Tagore", "A book for Tagore"), ("Is the soup with nuts?", "Is the soup nuts?"),
    ("Is the food in the fridge?", "Is the food on the fridge?"),
    ("Who are you?", "How are you?"), ("Can Alice access Bob's account?", "Can Bob access Alice's account?"),
])
def test_look_alikes_are_different_questions(a, b):
    assert important_words(a) != important_words(b)


# --- Circuit breaker, with the 30 s wait shortened to 1 s ---

@pytest.fixture
def quick_breaker(monkeypatch):
    monkeypatch.setattr(breaker, "redis", fakeredis.FakeAsyncRedis(decode_responses=True))
    monkeypatch.setattr(breaker, "OPEN_S", 1)


async def fail(times):
    for _ in range(times):
        await breaker.record_failure("p")


def test_opens_after_five_failures(quick_breaker):
    async def story():
        await fail(4)
        assert await breaker.allow("p")
        await fail(1)
        assert not await breaker.allow("p")
        assert await breaker.state("p") == "open"
    asyncio.run(story())


def test_success_resets_the_count(quick_breaker):
    async def story():
        await fail(4)
        await breaker.record_success("p")
        await fail(4)
        assert await breaker.allow("p")
    asyncio.run(story())


def test_half_open_lets_one_probe_through_and_its_result_decides(quick_breaker):
    async def story():
        await fail(5)
        await asyncio.sleep(1.1)
        assert await breaker.state("p") == "half-open"
        assert await breaker.allow("p"), "first caller is the probe"
        assert not await breaker.allow("p"), "everyone else waits"
        await fail(1)  # the probe fails
        assert await breaker.state("p") == "open"
        await asyncio.sleep(1.1)
        assert await breaker.allow("p")
        await breaker.record_success("p")  # the probe works
        assert await breaker.state("p") == "closed"
    asyncio.run(story())


# --- Router: a provider that hangs ---

def test_a_call_that_only_sends_keep_alive_bytes_is_given_up():
    with pytest.raises(ProviderError) as error:
        asyncio.run(providers.within(0.05, asyncio.sleep(5)))
    assert error.value.status == 504


def test_a_hanging_provider_costs_one_model_not_all_of_them(quick_breaker, monkeypatch):
    """Two waits on one model, then the other provider. The hanging provider's second model is only the last resort."""
    for module in (router, limits):
        monkeypatch.setattr(module, "redis", breaker.redis)
    monkeypatch.setattr(router, "in_background", lambda job: job.close())

    async def has_quota(model):
        return True
    monkeypatch.setattr(limits, "take_model_quota", has_quota)
    models = [config.Model(name, provider, 1, 1, 1, 1) for name, provider in (("a1", "a"), ("a2", "a"), ("b1", "b"))]

    async def story(hanging, b_works):
        async def send(model, patience):
            if model.name in hanging:
                raise ProviderError(504, "no answer in time")
            if model.provider == "b" and not b_works:
                raise ProviderError(500, "boom")
            return "answer"
        attempts = []
        model, _ = await router.call(models, send, 1, None, attempts)
        return model.name, [(a["model"], a.get("status") or a["skipped"]) for a in attempts]

    assert asyncio.run(story({"a1", "a2"}, True)) == (
        "b1", [("a1", 504), ("a1", 504), ("a2", "provider stalled"), ("b1", 200)])
    monkeypatch.setattr(breaker, "redis", fakeredis.FakeAsyncRedis(decode_responses=True))
    monkeypatch.setattr(router, "redis", breaker.redis)
    winner, attempts = asyncio.run(story({"a1"}, False))
    assert winner == "a2" and attempts[-1] == ("a2", 200), "if nothing else works, it is still tried"


def test_a_slow_model_gets_a_second_chance_after_a_while(quick_breaker, monkeypatch):
    monkeypatch.setattr(router, "redis", breaker.redis)

    async def story():
        await router.note_success("p", config.Model("m", "p", 1, 1, 1, 1), 9000, True)
        return await breaker.redis.ttl("latency:m")
    assert 0 < asyncio.run(story()) <= router.LATENCY_MEMORY_S


# --- Providers: what comes over the wire ---

def provider_that_sends(monkeypatch, status=200, headers=None, text="", chunks=()):
    body = text or "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    transport = httpx.MockTransport(lambda request: httpx.Response(status, headers=headers, text=body))
    monkeypatch.setattr(providers, "client", httpx.AsyncClient(transport=transport))
    monkeypatch.setattr(providers, "PROVIDERS", {"p": config.Provider("p", "http://p", "x")})
    return config.Model("m", "p", 1, 1, 1, 1), {"messages": [{"role": "user", "content": "hi"}]}


def test_tool_calls_in_gemini_style_become_openai_style(monkeypatch):
    call = lambda city: {"id": city, "type": "function", "function": {"name": "w", "arguments": json.dumps({"city": city})}}
    model, body = provider_that_sends(monkeypatch, chunks=[
        {"choices": [{"delta": {"tool_calls": [call("Pune")]}}]}, {"choices": [{"delta": {"tool_calls": [call("Delhi")]}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]}])
    choice = asyncio.run(providers.complete(model, body, 5))["choices"][0]
    assert [c["id"] for c in choice["message"]["tool_calls"]] == ["Pune", "Delhi"]
    assert choice["finish_reason"] == "tool_calls" and choice["message"]["content"] is None


def test_openai_style_pieces_of_a_tool_call_are_joined(monkeypatch):
    piece = lambda **p: {"choices": [{"delta": {"tool_calls": [{"index": 0, **p}]}}]}
    model, body = provider_that_sends(monkeypatch, chunks=[
        piece(id="a", type="function", function={"name": "w", "arguments": ""}), piece(function={"arguments": '{"ci'}),
        piece(function={"arguments": 'ty": 1}'}), {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}])
    calls = asyncio.run(providers.complete(model, body, 5))["choices"][0]["message"]["tool_calls"]
    assert calls == [{"id": "a", "type": "function", "function": {"name": "w", "arguments": '{"city": 1}'}}]


@pytest.mark.parametrize("text, headers, rest", [
    ("Rate limit exceeded: free-models-per-day. Add 10 credits", {}, providers.DAY_USED_UP_S),
    ("Limit reached on requests per day (RPD)", {"retry-after": "840"}, 840), ("slow down", {}, None)])
def test_a_used_up_day_rests_the_model_for_longer_than_seconds(monkeypatch, text, headers, rest):
    model, body = provider_that_sends(monkeypatch, status=429, headers=headers, text=text)
    with pytest.raises(ProviderError) as error:
        asyncio.run(providers.complete(model, body, 5))
    assert error.value.rate_limited and error.value.retry_after == rest


# --- Budgets ---

def test_settling_an_expired_reservation_leaves_no_credit_behind(monkeypatch):
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    team = {"id": 1, "budget_inr": 10, "budget_tokens": None}

    async def story():
        for name in ("RESERVE", "SETTLE"):
            monkeypatch.setattr(limits, name, redis.register_script(getattr(limits, f"{name}_LUA")))
        spent, reserved = limits.budget_keys(1)
        await redis.hset(spent, mapping={"inr": 0, "tokens": 0})
        assert await limits.reserve(None, team, 4, 100) is None
        await redis.delete(reserved)  # what the 5 minutes do
        await limits.settle(1, 4, 100, 3, 90)
        assert await redis.hgetall(reserved) == {} and float(await redis.hget(spent, "inr")) == 3
        await redis.delete(spent)  # Redis lost its data: only the traces know the spend, so do not start a new count
        await limits.settle(1, 4, 100, 3, 90)
        assert not await redis.exists(spent)
    asyncio.run(story())


def test_handing_a_case_to_a_human_stores_it():
    class Database:
        async def fetchval(self, sql, *values):
            self.stored = sql.split("(")[0], values
            return 7
    database = Database()
    assert asyncio.run(agent.escalate_to_human(database, " tom-1002 ", "above the limit"))["ticket"] == "HUMAN-7"
    assert database.stored == ("INSERT INTO escalations ", ("TOM-1002", "above the limit"))


# --- Postgres is away ---

def test_a_known_team_keeps_working_when_postgres_is_down(monkeypatch):
    class Database:
        up = True

        async def fetchrow(self, *_):
            if not self.up:
                raise ConnectionRefusedError
            return {"id": 1}

        async def fetch(self, *_):
            raise ConnectionRefusedError
    database = Database()
    monkeypatch.setattr(teams, "CACHE_S", 0)

    async def story():
        assert await teams.find_by_key(database, "known")
        database.up = False
        assert await teams.find_by_key(database, "known") == {"id": 1}
        with pytest.raises(ConnectionRefusedError):
            await teams.find_by_key(database, "stranger")
        assert await cache.lookup(database, {"id": 1}, "scope", "question") is None, "a cache that is away is a miss"
    asyncio.run(story())
