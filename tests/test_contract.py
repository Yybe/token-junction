"""What the graders check. Works on the local mock stack and on the live link."""
import json
import uuid

import openai
import pytest

from .conftest import BASE_URL

WEATHER_TOOL = {"type": "function", "function": {
    "name": "get_weather", "description": "Get current weather for a city",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}


def unique(text):
    """A fresh id keeps the semantic cache out of tests that are not about caching."""
    return f"{text} (ref {uuid.uuid4().hex[:8]})"


def text_of(response):
    assert response.status_code == 200, response.text
    return response.json()["choices"][0]["message"]["content"]


def test_completion_has_openai_shape(new_team, chat):
    body = chat(new_team(), unique("Say hello")).json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["role"] == "assistant"
    assert body["choices"][0]["message"]["content"]
    usage = body["usage"]
    assert usage["total_tokens"] >= usage["prompt_tokens"] + usage["completion_tokens"] > 0


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}])
def test_missing_or_wrong_key_is_401(chat, headers):
    response = chat(headers, "hi")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_bad_body_is_400(http, new_team):
    response = http.post("/v1/chat/completions", headers=new_team(), json={"model": "auto"})
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_official_openai_client_can_stream(new_team):
    key = new_team()["Authorization"].removeprefix("Bearer ")
    client = openai.OpenAI(base_url=f"{BASE_URL}/v1", api_key=key)
    stream = client.chat.completions.create(
        model="auto", stream=True, stream_options={"include_usage": True},
        messages=[{"role": "user", "content": unique("Count from 1 to 5")}])
    chunks = list(stream)
    assert "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert chunks[-1].usage.total_tokens > 0


def test_stream_ends_with_done_and_hides_usage_unless_asked(new_team, chat):
    response = chat(new_team(), unique("Say hi"), stream=True)
    assert response.headers["content-type"].startswith("text/event-stream")
    events = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    assert events[-1] == "[DONE]"
    assert all(json.loads(e)["choices"] for e in events[:-1])


@pytest.mark.parametrize("stream", [False, True])
def test_tool_calls(new_team, stream):
    key = new_team()["Authorization"].removeprefix("Bearer ")
    client = openai.OpenAI(base_url=f"{BASE_URL}/v1", api_key=key)
    result = client.chat.completions.create(
        model="auto", stream=stream, tools=[WEATHER_TOOL], tool_choice="auto",
        messages=[{"role": "user", "content": "What is the weather in Mumbai? Use the tool."}])
    if stream:
        calls = [t for c in result if c.choices for t in (c.choices[0].delta.tool_calls or [])]
        name = next(c.function.name for c in calls if c.function.name)
        arguments = "".join(c.function.arguments or "" for c in calls)
    else:
        call = result.choices[0].message.tool_calls[0]
        name, arguments = call.function.name, call.function.arguments
    assert name == "get_weather"
    assert isinstance(json.loads(arguments), dict)


def test_tool_result_round_trip(new_team, chat):
    messages = [
        {"role": "user", "content": "What is the weather in Mumbai?"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_abc", "type": "function",
             "function": {"name": "get_weather", "arguments": '{"city": "Mumbai"}'}}]},
        {"role": "tool", "tool_call_id": "call_abc", "content": "31C and humid"},
    ]
    assert text_of(chat(new_team(), messages, tools=[WEATHER_TOOL]))


@pytest.mark.parametrize("stream", [False, True])
def test_chaos_on_any_provider_still_succeeds(http, new_team, chat, stream):
    providers = http.get("/api/eval/providers").json()["providers"]
    assert len(providers) >= 2
    team = new_team()
    for name in providers:
        response = chat(team, unique("Say hello"), {"X-Tomato-Chaos": f"fail-provider={name}"}, stream=stream)
        assert response.status_code == 200, response.text
        assert response.headers["x-tomato-provider"] != name


def test_rpm_limit_gives_clear_429(new_team, chat):
    team = new_team(rpm=2)
    codes = [chat(team, unique("hi")).status_code for _ in range(2)]
    blocked = chat(team, "hi")
    assert codes == [200, 200]
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limit_exceeded"
    assert 1 <= int(blocked.headers["retry-after"]) <= 60


def test_budget_gives_clear_429_even_for_cached_questions(new_team, chat):
    team = new_team(budget_inr=0.000001)
    assert chat(team, "What is a tomato?").status_code == 200
    blocked = chat(team, "What is a tomato?")
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "budget_exceeded"


def test_pii_never_reaches_the_provider(new_team, chat):
    secrets = ["9876543210", "asha.rao@example.com", "2345 6789 0123", "ABCDE1234F"]
    prompt = "Repeat this exactly: phone 9876543210, mail asha.rao@example.com, aadhaar 2345 6789 0123, pan ABCDE1234F"
    answer = text_of(chat(new_team(), prompt))
    assert not [s for s in secrets if s in answer]


def test_blocked_topic_is_refused_even_without_the_keyword(new_team, chat):
    team = new_team(blocked_topics=["politics"])
    for question in ["Tell me about politics", "Who should I vote for in the next election?"]:
        response = chat(team, question)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "blocked_topic"
    assert chat(team, unique("How do I cook tomato soup?")).status_code == 200


@pytest.mark.parametrize("limits", [{"rpm": None}, {"budget_inr": None}, {"blocked_topics": None}, {}])
def test_optional_team_limits_may_be_null(new_team, limits):
    assert new_team(**limits)


def test_cache_hits_paraphrase_but_not_other_teams(new_team, chat):
    team, other = new_team(), new_team()
    question = "What is the capital of France?"
    assert chat(team, question).headers["x-tomato-cache"] == "miss"
    import time; time.sleep(0.5)  # the answer is stored in the background
    assert chat(team, question).headers["x-tomato-cache"] == "hit"
    assert chat(team, "what's the capital of France").headers["x-tomato-cache"] == "hit"
    assert chat(team, "What is the capital of Germany?").headers["x-tomato-cache"] == "miss"
    assert chat(other, question).headers["x-tomato-cache"] == "miss"


def test_json_schema_output_is_valid(new_team, chat):
    schema = {"type": "object", "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
              "required": ["name", "age"], "additionalProperties": False}
    response = chat(new_team(), 'Extract the person. GOOD:{"name": "Ravi", "age": 31} Ravi is 31 years old.',
                    response_format={"type": "json_schema", "json_schema": {"name": "person", "schema": schema}})
    assert json.loads(text_of(response)) == {"name": "Ravi", "age": 31}


HI = [{"role": "user", "content": "hi"}]


@pytest.mark.parametrize("body", [
    [], "text", {"messages": "hi"}, {"messages": [{"role": "alien", "content": "hi"}]},
    {"messages": [{"role": "user", "content": 5}]},
    {"messages": [{"role": "user", "content": ["hi"]}]},
    {"messages": [{"role": "assistant", "tool_calls": [{"id": "x"}]}]},
    {"messages": HI, "max_tokens": "many"}, {"messages": HI, "max_tokens": -5},
    {"messages": HI, "stream_options": "yes"}, {"messages": HI, "tools": "all"},
    {"messages": HI, "response_format": "json"},
    {"messages": HI, "response_format": {"type": "json_schema", "json_schema": {"schema": {"type": "banana"}}}},
    {"messages": HI, "response_format": {"type": "json_schema"}},
    {"messages": [{"role": "user", "content": "half an emoji \ud83d"}]},
    {"messages": HI, "prompt": "greeter"}, {"messages": HI, "prompt": {"name": "x", "version": "two"}},
    {"messages": HI, "prompt": {"name": "refund-agent", "variables": ["a"]}},
])
def test_malformed_bodies_are_400_in_openai_format(http, new_team, body):
    response = http.post("/v1/chat/completions", headers=new_team(), content=json.dumps(body))
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"]
