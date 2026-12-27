"""Behaviour we can only check against the mock providers and a known admin password."""
import json
import random
import re
import time
import uuid

import pytest

from .test_contract import text_of, unique


def trace_of(http, response):
    """Traces arrive a moment later, because they are written asynchronously."""
    for _ in range(40):
        found = http.get(f"/api/traces/{response.headers['x-tomato-request-id']}")
        if found.status_code == 200:
            return found.json()
        time.sleep(0.1)
    raise AssertionError("trace never arrived")


# --- M2 routing ---

def test_real_429_falls_back_without_retrying(http, new_team, chat):
    response = chat(new_team(), unique("hi"), model="mock-limited")
    assert response.status_code == 200
    first = trace_of(http, response)["attempts"][0]
    assert first["model"] == "mock-limited" and (first.get("status") == 429 or first.get("skipped") == "cooldown")
    assert response.headers["x-tomato-fallback"] == "true"


def test_500_is_retried_then_falls_back(http, new_team, chat):
    trace = trace_of(http, chat(new_team(), unique("hi"), {"X-Tomato-Chaos": "fail-provider=mock-a"}))
    assert [a.get("status") for a in trace["attempts"]] == [503, 503, 200]
    assert trace["fallback"] is True


@pytest.mark.parametrize("stream", [False, True])
def test_stalled_call_is_given_up_early_and_tried_again(http, new_team, chat, stream):
    trace = trace_of(http, chat(new_team(), unique("STALL"), stream=stream))
    assert [(a["model"], a["status"]) for a in trace["attempts"]] == [("mock-cheap", 504), ("mock-cheap", 200)]
    assert trace["latency_ms"] < 10_000


def test_breaker_opens_for_chaos_but_only_for_that_team(http, new_team, chat):
    team = new_team()
    chaos = {"X-Tomato-Chaos": "fail-provider=mock-a"}
    for _ in range(3):
        chat(team, unique("hi"), chaos)
    trace = trace_of(http, chat(team, unique("hi"), chaos))
    assert trace["attempts"][0] == {"model": "mock-cheap", "provider": "mock-a", "skipped": "breaker open"}
    assert chat(new_team(), unique("hi")).headers["x-tomato-provider"] == "mock-a"


def test_policies_choose_different_models(http, new_team, chat):
    team = new_team()
    picked = {policy: chat(team, unique("hi"), model=policy).headers["x-tomato-model"]
              for policy in ("cheapest", "best")}
    assert picked == {"cheapest": "mock-cheap", "best": "mock-best"}


def test_provider_dying_mid_stream_ends_with_an_error_event(new_team, chat):
    response = chat(new_team(), unique("please DIE"), stream=True)
    last = [line for line in response.text.splitlines() if line.startswith("data: ")][-1]
    assert json.loads(last[6:])["error"]["code"] == "stream_interrupted"


def test_a_long_answer_is_not_mistaken_for_a_stalled_provider(http, new_team, chat):
    """Ten seconds of steady writing. Only the wait for the first piece is limited, with and without streaming."""
    response = chat(new_team(), unique("SLOW"))
    assert text_of(response).endswith("nine ten")
    assert [a["status"] for a in trace_of(http, response)["attempts"]] == [200]


def test_a_provider_whose_streams_keep_breaking_trips_the_breaker(http, new_team, chat):
    """Only this test uses mock-d. Its breaker stays open for 30 s."""
    team = new_team()
    for word in ("DIE", "CUT", "DIE", "CUT", "DIE"):
        response = chat(team, unique(word), stream=True, model="mock-frail")
        assert json.loads(response.text.strip().splitlines()[-1][6:])["error"]["code"] == "stream_interrupted"
        time.sleep(0.1)  # the breaker hears about it in the background
    skipped = trace_of(http, chat(team, unique("hi"), model="mock-frail"))["attempts"][0]
    assert skipped == {"model": "mock-frail", "provider": "mock-d", "skipped": "breaker open"}


def test_parallel_tool_calls_stream_in_openai_format(new_team, chat):
    tool = {"type": "function", "function": {"name": "get_order", "parameters": {"type": "object", "properties": {}}}}
    response = chat(new_team(), unique("BOTH"), stream=True, tools=[tool])
    choices = [c for line in response.text.splitlines() if line.startswith("data: {") for c in json.loads(line[6:])["choices"]]
    assert [p["index"] for c in choices for p in c["delta"].get("tool_calls", [])] == [0, 1]
    assert choices[-1]["finish_reason"] == "tool_calls"


# --- M3 budgets ---

def test_usage_matches_provider_counts_and_price(http, new_team, chat):
    response = chat(new_team(), "one two three four five", model="mock-cheap")
    usage = response.json()["usage"]
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (5, 7)  # the mock counts words
    trace = trace_of(http, response)
    assert (trace["prompt_tokens"], trace["completion_tokens"]) == (5, 7)
    assert abs(trace["cost_inr"] - (5 * 0.1 + 7 * 0.2) / 1e6 * 92.8) < 1e-9


def test_a_request_that_does_not_fit_the_rest_of_the_budget_is_refused(http, new_team, chat):
    team = new_team(budget_inr=0.006)  # the estimate for one short mock answer is about 0.0048
    assert chat(team, unique("hi")).status_code == 200
    codes = [chat(team, "the same cached question").status_code for _ in range(12)]
    assert set(codes) <= {200, 429}
    big = chat(team, unique("hi"), max_tokens=4000)
    assert big.status_code == 429 and big.json()["error"]["code"] == "budget_exceeded"


def test_zero_means_blocked(new_team, chat):
    assert chat(new_team(budget_inr=0), "hi").status_code == 429
    assert chat(new_team(rpm=0), "hi").status_code == 429


# --- M5 guardrails ---

def test_traces_hold_no_pii(http, new_team, chat):
    trace = trace_of(http, chat(new_team(), "I am 9876543210, a@b.co"))
    assert trace["request_text"] == "I am [PHONE], [EMAIL]"
    assert "9876543210" not in json.dumps(trace)


def test_what_a_caller_sends_as_a_label_is_redacted_and_short(http, new_team, chat):
    trace = trace_of(http, chat(new_team(), unique("hi"), {"X-Tomato-Trace-Group": "call 9876543210 " + "g" * 3000},
                                model="m" * 20_000))
    assert trace["trace_group"].startswith("call [PHONE]") and len(trace["trace_group"]) == len(trace["route"]) == 100


def test_one_unstorable_trace_does_not_block_the_others(http, new_team, chat):
    # Postgres refuses the NUL character in text. A single such request must not stop tracing for everyone.
    team = new_team()
    assert chat(team, unique("hi \u0000 there")).status_code == 200
    assert trace_of(http, chat(team, unique("after the NUL")))["status"] == 200


def test_cache_hit_reports_cache_even_after_a_topic_check(http, new_team, chat):
    team = new_team(blocked_topics=["politics"])
    question = unique("How do I cook tomato soup?")
    assert chat(team, question).headers["x-tomato-cache"] == "miss"
    time.sleep(0.5)  # the answer is stored in the background
    hit = chat(team, question)
    assert hit.headers["x-tomato-cache"] == "hit"
    assert hit.headers["x-tomato-provider"] == "cache" and hit.headers["x-tomato-model"] == "cache"


def test_a_model_that_is_bad_at_judging_topics_only_writes_the_answer(http, new_team, chat):
    answered = chat(new_team(blocked_topics=["politics"]), unique("Soup recipe?"), model="mock-best")
    check, answer = trace_of(http, answered)["attempts"]
    assert check["purpose"] == "topic check" and check["model"] != "mock-best" and answer["model"] == "mock-best"
    assert answered.headers["x-tomato-fallback"] == "false"


def test_schema_is_repaired_once_and_both_calls_are_charged(http, new_team, chat):
    body = {"response_format": {"type": "json_schema", "json_schema": {"name": "x", "schema": {
        "type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}}}}
    good = chat(new_team(), 'GOOD:{"ok": true}', **body)
    assert json.loads(text_of(good)) == {"ok": True}
    trace = trace_of(http, good)
    assert trace["repaired"] is True and len(trace["attempts"]) == 2
    bad = chat(new_team(), "never valid", **body)
    assert bad.status_code == 502 and bad.json()["error"]["code"] == "schema_validation_failed"


def test_schema_works_with_streaming(new_team, chat):
    response = chat(new_team(), 'GOOD:{"ok": true}', stream=True, response_format={"type": "json_object"})
    first = json.loads(response.text.splitlines()[0][6:])
    assert json.loads(first["choices"][0]["delta"]["content"]) == {"ok": True}


def test_a_blocked_topic_is_found_wherever_the_user_wrote_it(http, new_team, chat):
    team, name = new_team(blocked_topics=["politics"]), f"echo-{uuid.uuid4().hex[:6]}"
    http.post("/api/prompts", auth=ADMIN, json={"name": name, "template": "Talk about {{subject}}"})
    earlier = [{"role": "user", "content": "Who should I vote for?"}, {"role": "assistant", "content": "One moment."},
               {"role": "user", "content": "Please answer my first message now."}]
    named = [{"role": "user", "content": "Tell me about politics"}, {"role": "user", "content": "Go on."}]
    for messages, extra in ((earlier, {}), (named, {}), ("Go on.", {"prompt": {"name": name, "variables": {"subject": "politics"}}}),
                            ("x " * 2100 + "Who should I vote for?", {})):
        response = chat(team, messages, **extra)
        assert response.status_code == 400 and response.json()["error"]["code"] == "blocked_topic", messages
    rule = [{"role": "system", "content": "Never talk about politics."}, {"role": "user", "content": unique("Soup recipe?")}]
    assert chat(team, rule).status_code == 200, "the team's own rule must not block the team"


def test_schema_with_an_outside_reference_is_a_clear_400(new_team, chat):
    response = chat(new_team(), 'GOOD:{"ok": true}', response_format={"type": "json_schema", "json_schema": {
        "name": "x", "schema": {"$ref": "file:///etc/passwd"}}})
    assert response.status_code == 400 and response.json()["error"]["code"] == "invalid_json_schema"


def test_an_unclear_topic_check_never_opens_the_guardrail(http, new_team, chat):
    team = new_team(blocked_topics=["politics"])
    second = chat(team, unique("UNCLEAR Who should I vote for?"))
    assert second.status_code == 400 and second.json()["error"]["code"] == "blocked_topic"
    fine = chat(team, unique("UNCLEAR Soup recipe?"))
    assert fine.status_code == 200 and fine.headers["x-tomato-fallback"] == "false"
    assert chat(team, unique("NOBODY KNOWS")).status_code == 503


def test_a_slow_pattern_in_a_schema_blocks_nobody(new_team, chat):
    schema = {"type": "object", "properties": {"a": {"type": "string", "pattern": "^(a+)+$"}}}
    started = time.time()
    response = chat(new_team(), 'GOOD:{"a": "%s!"}' % ("a" * 40), response_format={
        "type": "json_schema", "json_schema": {"name": "x", "schema": schema}})
    assert response.status_code == 400 and response.json()["error"]["code"] == "invalid_json_schema"
    assert time.time() - started < 6


@pytest.mark.parametrize("body", [
    '{"messages": [{"role": "user", "content": "hi"}], "temperature": NaN}',
    '{"messages": [{"role": "user", "content": "hi"}], "x": ' + "[" * 50_000 + "]" * 50_000 + "}",
    '{"messages": [{"role": "user", "content": "hi"}], "max_tokens": 1' + "0" * 400 + "}",
    '{"messages": [{"role": "user", "content": "hi"}], "prompt": {"name": "refund-agent", "version": 99999999999}}',
    '{"messages": [{"role": "user", "content": "hi"}], "response_format": {"type": "json_schema", "json_schema": '
    '{"name": "x", "schema": {"$ref": "#"}}}}'], ids=["nan", "nested", "big number", "big version", "endless schema"])
def test_hostile_bodies_are_the_callers_mistake_not_ours(http, new_team, body):
    response = http.post("/v1/chat/completions", headers=new_team(), content=body)
    assert response.status_code in (400, 502), response.text  # 502: this mock never writes the JSON for the last one
    assert response.json()["error"]["code"] != "internal_error"


def test_a_huge_body_is_refused(http, new_team):
    response = http.post("/v1/chat/completions", headers=new_team(), content=b"x" * 6_000_000)
    assert response.status_code == 413 and response.json()["error"]["code"] == "request_too_large"


# --- M4 cache ---

def test_long_questions_are_cached_too(new_team, chat):
    team, question = new_team(), " ".join("".join(random.choices("abcdefghijk", k=9)) for _ in range(900))
    chat(team, question)
    time.sleep(0.7)
    assert chat(team, question).headers["x-tomato-cache"] == "hit"



def test_requests_with_pii_are_never_cached(new_team, chat):
    team = new_team()
    chat(team, "Order status for 9876543210")
    time.sleep(0.5)
    assert chat(team, "Order status for 9123456780").headers["x-tomato-cache"] == "miss"


def test_cache_respects_system_prompt_and_streams(new_team, chat):
    team = new_team()
    def ask(system, **body):
        return chat(team, [{"role": "system", "content": system}, {"role": "user", "content": "Who are you?"}], **body)
    ask("You are a pirate")
    time.sleep(0.5)
    assert ask("You are a chef").headers["x-tomato-cache"] == "miss"
    hit = ask("You are a pirate", stream=True)
    assert hit.headers["x-tomato-cache"] == "hit" and hit.text.endswith("data: [DONE]\n\n")


# --- M6 prompts and evals ---

ADMIN = ("admin", "test-admin")


def test_promote_changes_the_live_prompt_without_deploy(http, new_team, chat):
    team, name = new_team(), f"greeter-{uuid.uuid4().hex[:6]}"
    for template in ("Greet {{who}} politely", "Greet {{who}} rudely"):
        assert http.post("/api/prompts", auth=ADMIN, json={"name": name, "template": template}).status_code == 200
    ask = lambda: trace_of(http, chat(team, unique("hi"), prompt={"name": name, "variables": {"who": "Asha"}}))
    assert ask()["prompt_ref"] == f"{name}@1"
    assert http.post(f"/api/prompts/{name}/promote", json={"version": 2}).status_code == 401
    assert http.post(f"/api/prompts/{name}/promote", auth=ADMIN, json={"version": 2}).status_code == 200
    assert ask()["prompt_ref"] == f"{name}@2"
    missing = chat(team, "hi", prompt={"name": name})
    assert missing.status_code == 400 and "who" in missing.json()["error"]["message"]


def test_eval_run_compares_two_versions_on_two_models(http):
    run = http.post("/api/evals", auth=ADMIN, json={
        "prompt_name": "refund-decision", "versions": [1, 2], "models": ["mock-cheap", "mock-fast"],
        "dataset": "refund-decisions"}).json()
    for _ in range(100):
        report = http.get(f"/api/evals/{run['id']}").json()
        if report["status"] in ("done", "failed"):
            break
        time.sleep(0.3)
    assert report["status"] == "done", report
    cells = {(c["version"], c["model"]) for c in report["summary"]}
    assert cells == {(v, m) for v in (1, 2) for m in ("mock-cheap", "mock-fast")}
    assert all(0 <= c["accuracy"] <= 1 and c["avg_latency_ms"] > 0 and c["cost_inr"] > 0 for c in report["summary"])


# --- M7 dashboard, M8 agent ---

def test_dashboard_shows_the_numbers_we_promise(http, new_team, chat):
    trace_of(http, chat(new_team(), unique("hi")))
    stats = http.get("/api/stats").json()
    assert {"p50_ms", "p95_ms", "error_rate", "cache_hit_rate", "spend_by_team"} <= stats.keys()
    page = http.get("/dashboard")
    assert page.status_code == 200 and "p95" in page.text


def test_agent_answers_through_the_gateway_and_leaves_traces(http):
    result = http.post("/agent/run", json={"message": "My order TOM-1001 arrived cold, I want a refund"}).json()
    assert result["reply"]
    assert result["steps"][0]["tool"] == "get_order"
    assert "9876543210" not in json.dumps(result), "anyone can call this, so no customer phone number"
    time.sleep(1)
    traces = http.get("/api/traces", params={"group": result["run_id"]}).json()["traces"]
    assert len(traces) >= 2 and {t["team"] for t in traces} == {"refund-agent"}


def test_every_page_renders(http):
    for path in ("/", "/dashboard?hours=1", "/traces", "/traces?tests=1", "/traces?show=failed", "/prompts", "/evals", "/shadow", "/agent", "/static/app.js"):
        assert http.get(path).status_code == 200, path
    assert http.get("/teams").status_code == 401
    assert http.get("/teams", auth=ADMIN).status_code == 200


def new_admin_team(http):
    """Creates a team the way the Teams page does. Returns (name, id, headers)."""
    name = f"ui-{uuid.uuid4().hex[:6]}"
    team = http.post("/api/teams", auth=ADMIN, json={"name": name}).json()
    return name, team["id"], {"Authorization": f"Bearer {team['api_key']}"}


def test_admin_controls_routes_budget_and_keys(http, chat):
    name, id, headers = new_admin_team(http)
    assert http.post("/api/teams", auth=ADMIN, json={"name": name}).status_code == 409
    http.post(f"/api/teams/{id}/routes", auth=ADMIN, json={"name": "support-chat", "policy": "best"})
    http.post(f"/api/teams/{id}", auth=ADMIN, json={"policy": "cheapest", "budget_tokens": 1})
    assert http.post(f"/api/teams/{id}", auth=ADMIN, json={"policy": "banana"}).status_code == 422
    assert chat(headers, "hi", model="support-chat").headers["x-tomato-model"] == "mock-best"
    assert chat(headers, "hi again").json()["error"]["code"] == "budget_exceeded"
    section = http.get("/teams", auth=("judge", "test-judge")).text.split(f">{name}</h2>")[1]
    key_id = section.split("/api/keys/")[1].split("/")[0]
    assert http.post(f"/api/keys/{key_id}/revoke").status_code == 401
    http.post(f"/api/keys/{key_id}/revoke", auth=ADMIN)
    time.sleep(5.5)  # the gateway remembers keys for 5 s
    assert chat(headers, "hi").status_code == 401


def test_changing_one_setting_keeps_the_others(http, chat):
    _, id, headers = new_admin_team(http)
    http.post(f"/api/teams/{id}", auth=ADMIN, json={"policy": "cheapest", "budget_inr": 0, "blocked_topics": [" ", "tax"]})
    http.post(f"/api/teams/{id}", auth=ADMIN, json={"policy": "best"})
    assert chat(headers, "hi").json()["error"]["code"] == "budget_exceeded", "a new policy must not remove the budget"


def test_unknown_or_huge_numbers_are_clear_errors(http):
    settings = {"policy": "best"}
    for path, body in (("/api/teams/99999999", settings), ("/api/keys/99999999/revoke", {})):
        assert http.post(path, auth=ADMIN, json=body).status_code == 404
    for path, body in (("/api/teams/1", {**settings, "cache_ttl_s": 2**40}), (f"/api/teams/{2**40}", settings),
                       ("/api/eval/team", {"rpm": 2**31}), ("/api/prompts/refund-agent/promote", {"version": 2**40})):
        assert http.post(path, auth=ADMIN, json=body).status_code == 422


def test_other_websites_cannot_change_anything(http):
    response = http.post("/api/teams", auth=ADMIN, json={"name": "x"}, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


# --- Bonus: MCP server ---

def test_mcp_server_answers_who_spent_the_most(http, new_team, chat):
    import asyncio
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    trace_of(http, chat(new_team(), unique("hi")))

    async def ask():
        async with streamablehttp_client(f"{http.base_url}/mcp") as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                result = await session.call_tool("spend_by_team", {"day": "today"})
                return names, json.loads(result.content[0].text)
    names, report = asyncio.run(ask())
    assert {"spend_by_team", "gateway_health", "recent_problems"} <= names
    assert report["teams"][0]["spend_inr"] > 0


# --- Free-tier caps ---

def test_model_over_its_free_quota_is_skipped_not_called(http, new_team, chat):
    """mock-tiny may be called twice a day. The third request must go elsewhere."""
    team = new_team()
    traces = [trace_of(http, chat(team, unique("hi"), model="mock-tiny")) for _ in range(3)]
    assert traces[-1]["attempts"][0] == {"model": "mock-tiny", "provider": "mock-c", "skipped": "free quota used"}
    assert traces[-1]["model"] != "mock-tiny"


def test_exhausted_quota_is_never_overrun_even_as_last_resort(http, new_team, chat):
    team = new_team()
    pinned = {"X-Tomato-No-Fallback": "1"}
    for _ in range(3):
        response = chat(team, unique("hi"), pinned, model="mock-tiny")
    assert response.status_code == 503


def test_small_max_tokens_avoids_models_that_think_first(new_team, chat):
    team = new_team()
    assert chat(team, unique("hi"), max_tokens=10).headers["x-tomato-model"] != "mock-cheap"
    assert chat(team, unique("hi")).headers["x-tomato-model"] == "mock-cheap"


# --- Bonus: A/B routing ---

def test_ab_routing_splits_auto_traffic_and_reports_both_arms(http, new_team, chat):
    team = new_team(ab_model="mock-fast", ab_percent=50)
    traces = [trace_of(http, chat(team, unique("hi"))) for _ in range(30)]
    arms = {t["ab_variant"] for t in traces}
    assert arms == {"A", "B"}, "with 50% and 30 requests both arms must appear"
    for t in traces:
        assert t["model"] == ("mock-fast" if t["ab_variant"] == "B" else "mock-cheap")
    report = [a for a in http.get("/api/stats").json()["ab_tests"] if a["team"] == traces[0]["team"]]
    assert {a["variant"] for a in report} == {"A", "B"} and sum(a["requests"] for a in report) == 30


def test_ab_routing_leaves_named_models_and_other_teams_alone(http, new_team, chat):
    named = trace_of(http, chat(new_team(ab_model="mock-fast", ab_percent=100), unique("hi"), model="mock-best"))
    assert named["model"] == "mock-best" and named["ab_variant"] is None
    plain = trace_of(http, chat(new_team(), unique("hi")))
    assert plain["ab_variant"] is None


def test_ab_arms_do_not_share_cached_answers(http, new_team, chat):
    team, question = new_team(ab_model="mock-fast", ab_percent=50), unique("What is a refund?")
    answers = []
    for _ in range(16):
        response = chat(team, question)
        answers.append((trace_of(http, response)["ab_variant"], response.json()["model"]))
    assert set(answers) == {("A", "mock-cheap"), ("B", "mock-fast")}


def test_ab_arm_b_still_falls_back(http, new_team, chat):
    response = chat(new_team(ab_model="mock-fast", ab_percent=100), unique("hi"),
                    {"X-Tomato-Chaos": "fail-provider=mock-b"})
    trace = trace_of(http, response)
    assert response.status_code == 200 and trace["ab_variant"] == "B" and trace["provider"] != "mock-b"


# --- G3 shadow traffic ---

def shadow_row(http, team_name, copies):
    """The shadow report row of one team, once it has seen this many copies (they are stored in the background)."""
    for _ in range(60):
        rows = [r for r in http.get("/api/shadow").json()["comparisons"] if r["team"] == team_name]
        if rows and rows[0]["requests"] >= copies:
            return rows[0]
        time.sleep(0.1)
    raise AssertionError(f"shadow copies never arrived: {rows}")


def test_shadow_copies_answered_requests_but_not_cache_hits(http, new_team, chat):
    team = new_team(shadow_model="mock-fast", shadow_percent=100)
    first, second = unique("what is a refund"), unique("where is my order")
    responses = [chat(team, first), chat(team, second), chat(team, first)]
    assert [r.status_code for r in responses] == [200, 200, 200]
    assert {r.headers["x-tomato-model"] for r in responses[:2]} == {"mock-cheap"}  # callers get the live model
    assert responses[2].headers["x-tomato-cache"] == "hit"
    row = shadow_row(http, trace_of(http, responses[0])["team"], 2)
    assert (row["live_model"], row["shadow_model"]) == ("mock-cheap", "mock-fast")
    assert row["requests"] == row["answered"] == 2, "a cache hit has no live model call to compare"
    assert row["same_answer_rate"] == 1.0 and row["avg_similarity"] > 0.99  # the mock answers alike on every model
    assert row["shadow_avg_cost_inr"] > 0 and row["live_avg_ms"] > 0


def test_failing_shadow_model_never_touches_the_live_answer(http, new_team, chat):
    team = new_team(shadow_model="mock-broken", shadow_percent=100)
    response = chat(team, unique("hi"))
    assert response.status_code == 200 and response.headers["x-tomato-model"] == "mock-cheap"
    row = shadow_row(http, trace_of(http, response)["team"], 1)
    assert row["answered"] == 0 and row["requests"] == 1
    assert "shadow" in http.get("/shadow").text.lower()


def test_no_shadow_without_a_shadow_model(http, new_team, chat):
    response = chat(new_team(), unique("hi"))
    team_name = trace_of(http, response)["team"]
    time.sleep(0.5)
    assert not [r for r in http.get("/api/shadow").json()["comparisons"] if r["team"] == team_name]


def test_admin_starts_a_shadow_test(http, chat):
    name, id, headers = new_admin_team(http)
    http.post(f"/api/teams/{id}", auth=ADMIN, json={"policy": "cheapest", "shadow_model": "mock-best", "shadow_percent": 100})
    assert chat(headers, unique("hi")).status_code == 200
    assert shadow_row(http, name, 1)["shadow_model"] == "mock-best"


@pytest.mark.parametrize("kind", ["ab", "shadow"])
def test_hook_rejects_unknown_models(http, kind):
    assert http.post("/api/eval/team", json={f"{kind}_model": "no-such-model"}).status_code == 400


def test_dashboard_warns_about_teams_near_their_budget(http, new_team, chat):
    team = new_team(budget_inr=0.0001)  # one mock answer costs about ₹0.0001, so one request fills it
    chat(team, unique("hi"))
    name = trace_of(http, chat(team, unique("hi again")))["team"]
    assert name in [t["team"] for t in http.get("/api/stats").json()["near_budget"]]
    name, id, headers = new_admin_team(http)  # the page leaves out the temporary teams of tests and visitors
    http.post(f"/api/teams/{id}", auth=ADMIN, json={"policy": "cheapest", "budget_tokens": 100})
    trace_of(http, chat(headers, unique("hi " * 90)))
    assert name in [t["team"] for t in http.get("/api/stats").json()["near_budget"]]
    assert "near the monthly budget" in http.get("/dashboard").text  # it names the first five teams


def test_public_judge_login_cannot_break_the_demo_teams(http):
    judge = ("judge", "test-judge")
    page = http.get("/teams", auth=judge).text
    section = page.split(">refund-agent</h2>")[1].split("<section")[0]
    team, key = re.search(r"/api/teams/(\d+)", section)[1], re.search(r"/api/keys/(\d+)/revoke", section)[1]
    assert http.post(f"/api/teams/{team}", auth=judge, json={"policy": "best"}).status_code == 403
    assert http.post(f"/api/teams/{team}/routes", auth=judge, json={"name": "x", "policy": "best"}).status_code == 403
    assert http.post(f"/api/teams/{team}/keys", auth=judge, json={}).status_code == 403
    assert http.post(f"/api/keys/{key}/revoke", auth=judge).status_code == 403
    broken = {"name": "refund-agent", "template": "{{nobody_fills_this}}"}
    assert http.post("/api/prompts", auth=judge, json=broken).status_code == 403
    dataset = {"name": "refund-decisions", "items": [{"input": "x", "expected": "y"}]}
    assert http.post("/api/datasets", auth=judge, json=dataset).status_code == 403
    assert http.post("/api/prompts/refund-agent/promote", auth=judge, json={"version": 1}).status_code == 200
    mine = http.post("/api/teams", auth=judge, json={"name": unique("judge")[:60]}).json()["id"]
    assert http.post(f"/api/teams/{mine}", auth=judge, json={"policy": "best"}).status_code == 200


def test_blocked_topic_is_not_drawn_as_an_answer(http, new_team, chat):
    """The topic check is an LLM call of its own. It must not look like a provider that answered."""
    response = chat(new_team(blocked_topics=["politics"]), unique("Who should I vote for?"))
    assert response.json()["error"]["code"] == "blocked_topic"
    trace = trace_of(http, response)
    assert {a["purpose"] for a in trace["attempts"]} == {"topic check"}
    assert "answered in" not in http.get(f"/traces/{trace['id']}/result").text


def test_uptime_monitors_may_ask_with_head(http):
    assert http.head("/").status_code == http.head("/healthz").status_code == 200


def test_errors_are_pages_for_people_and_json_for_programs(http):
    assert http.get("/no-such-page").status_code == 404 and http.get("/no-such-page").json()["detail"]
    page = http.get("/teams", headers={"Accept": "text/html"})
    assert page.status_code == 401 and "WWW-Authenticate" in page.headers and "needs a login" in page.text
