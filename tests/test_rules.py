"""Rules that need no running stack: redaction, JSON checks, the cache's word rules, the circuit breaker."""
import asyncio

import fakeredis
import jsonschema
import pytest

from tomato import breaker, config, limits, router
from tomato.cache import important_words
from tomato.guardrails import check_json, redact, redact_messages, topic_check_request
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
])
def test_redacts(text, expected):
    assert redact(text) == expected


@pytest.mark.parametrize("text", [
    "Order TOM-1001 cost 1299 rupees on 2026-12-23",
    "card 4111 1111 1111 1111",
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


# --- Router: backup models ---

@pytest.mark.parametrize("policy", ["cheapest", "best"])
def test_a_backup_model_is_tried_last_even_if_it_looks_better(monkeypatch, policy):
    models = [config.Model("backup", "c", 0.1, 0.1, 9, 1, backup=True),
              config.Model("thinker", "a", 1, 1, 5, 1, thinks=True), config.Model("plain", "b", 2, 2, 4, 1)]
    monkeypatch.setattr(router, "MODELS", {m.name: m for m in models})
    order = lambda *args: [m.name for m in asyncio.run(router.candidates(*args))]
    assert order("auto", policy) == ["thinker", "plain", "backup"]
    assert order("auto", policy, 10) == ["plain", "thinker", "backup"], "also when the answer must be small"
    assert order("backup", policy)[0] == "backup", "asked for by name it goes first"


# --- Router: a provider that hangs ---

def test_a_call_that_only_sends_keep_alive_bytes_is_given_up():
    with pytest.raises(ProviderError) as error:
        asyncio.run(router.within(0.05, asyncio.sleep(5)))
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
