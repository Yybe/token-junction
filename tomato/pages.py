"""What every web page shares: the templates, number formats, and the story of one request as a route.

The route is the site's one picture: six checks in a row, then the providers. The same data draws the large
version (home, trace page) and the small one in every row of the trace list.
"""
import re
from datetime import timedelta, timezone
from itertools import groupby
from pathlib import Path

from fastapi.templating import Jinja2Templates

from . import config

INDIA = timezone(timedelta(hours=5, minutes=30))
STOPS = ("Key", "Rate limit", "Budget", "Redaction", "Topics", "Cache")
REFUSED = {  # error code -> (which stop, label, sentence)
    "rate_limit_exceeded": (1, "Rate limit", "Refused: too many requests in one minute."),
    "budget_exceeded": (2, "Over budget", "Refused: it does not fit in the team's budget."),
    "invalid_prompt": (3, "Bad prompt", "Refused: the prompt or one of its variables does not exist."),
    "invalid_json_schema": (3, "Bad schema", "Refused: the JSON schema is not valid."),
    "blocked_topic": (4, "Blocked topic", "Blocked: this team may not ask about that topic. No answer was generated."),
}
WHY = {"free quota used": "had no free quota left", "cooldown": "was resting after a rate limit",
       "breaker open": "was switched off by its circuit breaker",
       "provider stalled": "did not answer in time", 429: "was at its rate limit", 504: "did not answer in time"}


def brand(provider):
    return "OpenRouter" if provider == "openrouter" else provider.title()


def short(model):
    return (model or "").split("/")[-1]


def route(trace, providers=()):
    """Turns a trace into {tone, label, headline, removed, stops, ends}. Tones: ok, warn, bad."""
    refused_at, label, headline = REFUSED.get(trace["error"], (None, None, None))
    # The topic check is an LLM call too, but it is not the answer.
    tries = [a for a in trace["attempts"] if a.get("purpose") != "topic check" and refused_at is None]
    removed = sorted(set(re.findall(r"\[(?:PHONE|EMAIL|AADHAAR|PAN)\]", trace["request_text"] or "")))
    tone = "bad"
    if trace["cache_hit"]:
        tone, label, headline = "ok", "Cache", "Answered from the cache. No provider was called."
    elif refused_at is None and trace["status"] == 200:
        tone, label, headline = answered(tries, trace)
    elif refused_at is None:
        label = "Caller left" if trace["status"] == 499 else "Failed"
        headline = {499: "The caller hung up before the answer was complete.", 503: "Every provider failed.",
                    429: "Failed: the model was at its provider's rate limit."}.get(
            trace["status"], f"Failed: {(trace['error'] or 'unknown error').replace('_', ' ')[:80]}.")
    last = 5 if trace["cache_hit"] else 6 if refused_at is None else refused_at
    notes = [trace["team"], "under the limit", "fits", "removed " + ", ".join(removed) if removed else "nothing to remove",
             "allowed", "hit, answered here" if trace["cache_hit"] else "miss"]
    stops = [{"name": name, "state": "ok" if i < last else "off" if i > last else "home" if tone == "ok" else "stop",
              "note": note if i < last or trace["cache_hit"] else "not reached" if i > last else "stopped here"}
             for i, (name, note) in enumerate(zip(STOPS, notes))]
    ends = [end(name, [a for a in tries if a["provider"] == name])
            for name in dict.fromkeys([*providers, *(a["provider"] for a in trace["attempts"])])]
    return {"tone": tone, "label": label, "headline": headline, "removed": removed, "stops": stops, "ends": ends,
            "end": tone if last == 6 else "off"}


def answered(tries, trace):
    winner, first = short(trace["model"]), tries[0] if tries else {"status": 200}
    if first.get("status") == 200:
        return "ok", "First choice", f"{winner} answered on the first try."
    if first["model"] == trace["model"]:
        return "ok", "Second try", f"{winner} answered on the second try."
    why = WHY.get(first.get("skipped")) or WHY.get(first.get("status")) or f"failed ({first.get('status')})"
    who = short(first["model"])
    if first["provider"] != trace["provider"]:
        who, winner = f"{brand(first['provider'])} ({who})", f"{brand(trace['provider'])} ({winner})"
    return "warn", "Fallback", f"{who} {why}, so {winner} answered."


def end(name, tries):
    for a in tries:
        if a.get("status") == 200:
            return {"name": brand(name), "state": "ok", "note": f"{short(a['model'])} answered in {a['ms']:,} ms"}
    if not tries:
        return {"name": brand(name), "state": "off", "note": "not needed"}
    a = tries[-1]
    return {"name": brand(name), "state": "bad", "note": f"{short(a['model'])} " + (
        WHY.get(a.get("skipped")) or WHY.get(a.get("status")) or f"failed ({a.get('status')})")}


ENOUGH = 5  # fewer answers than this prove nothing, so the pages show no percentage and no verdict


def by_model(run):
    """The summary of an eval run as [(model, [one row per version])]."""
    return [(model, list(rows)) for model, rows in groupby(run["summary"], key=lambda row: row["model"])]


def finding(run):
    """The result of an eval run in one sentence, from the model with the clearest difference."""
    best = None
    for model, rows in by_model(run):
        judged = sorted((r for r in rows if r["items"] - r["errors"] >= ENOUGH), key=lambda r: r["accuracy"])
        if len(judged) > 1 and (best is None or judged[-1]["accuracy"] - judged[0]["accuracy"] > best[0]):
            best = judged[-1]["accuracy"] - judged[0]["accuracy"], model, judged[-1], judged[0]
    if best is None:
        return "Too few answers to compare the versions."
    gap, model, good, bad = best
    if gap == 0:
        return f"Both versions are right {good['accuracy']:.0%} of the time on {short(model)}."
    return (f"Version {good['version']} is right {good['accuracy']:.0%} of the time on {short(model)}, "
            f"version {bad['version']} only {bad['accuracy']:.0%}.")


def changed_lines(new, old):
    """[(line, is it new?)] for a prompt version next to the version before it."""
    before = set(old.splitlines()) if old is not None else set(new.splitlines())
    return [(line, line not in before) for line in new.splitlines()]


def compared(new, old, less, more):
    """For example "85% cheaper": how a shadow model compares with the live one."""
    if not old or abs(new - old) / old < 0.01:
        return "same" if less == "cheaper" else "same speed"
    change = abs(new - old) / old
    return f"{change:.0%} {less if new < old else more}"


templates = Jinja2Templates(Path(__file__).parent / "templates")
templates.env.filters |= {
    "ms": lambda x: "–" if x is None else f"{x / 1000:.1f} s" if x >= 10_000 else f"{x:,.0f} ms",
    "inr": lambda x: f"₹{x:,.2f}" if x >= 1 or x == 0 else f"₹{x:.5f}" if x >= 0.00001 else "under ₹0.00001",
    "pct": lambda x: f"{x * 100:.0f}%",
    "when": lambda t, form="%d %b %H:%M:%S": t.astimezone(INDIA).strftime(form),
    "short": short, "brand": brand, "route": route, "by_model": by_model, "finding": finding}
# The pages show the judge login only while it is the public one from the README, never one somebody chose.
PUBLIC_PASSWORD = "all-aboard-2026"
templates.env.globals |= {
    "judge_password": PUBLIC_PASSWORD if config.LOGINS["judge"] == PUBLIC_PASSWORD else "", "enough": ENOUGH,
    "changed_lines": changed_lines, "compared": compared, "repo": "https://github.com/Yybe/tomato-ai-gateway"}
