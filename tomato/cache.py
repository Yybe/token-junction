"""Semantic cache: reuse an answer when the same team asks the same thing in other words."""
import asyncio
import hashlib
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor

from fastembed import TextEmbedding


_model = None
_threads = ThreadPoolExecutor(os.cpu_count())  # more threads than cores only makes every embedding slower


def load_model():
    global _model
    # One thread per embedding: many small jobs side by side beat one job using every core.
    _model = TextEmbedding("sentence-transformers/all-MiniLM-L6-v2", threads=1)
    list(_model.embed(["warm up"]))


async def vector(text):
    """Costs about 5 to 10 ms of CPU. Runs in a thread, so the event loop keeps serving other requests meanwhile."""
    return await asyncio.get_running_loop().run_in_executor(_threads, lambda: next(iter(_model.embed([text]))))


async def embed(text):
    return "[" + ",".join(f"{x:.6f}" for x in await vector(text)) + "]"  # pgvector's text format


def can_cache(body, had_pii):
    if body.get("tools") or body["messages"][-1].get("role") != "user":
        return False  # tool calls act on live data
    if had_pii:
        # "status for 98765..." and "status for 91234..." look identical after redaction. Never mix them up.
        return False
    return isinstance(body["messages"][-1].get("content"), str)  # no images


def scope_of(body, prompt_ref):
    """Everything that can change the answer except the last question. It must match exactly:
    another system prompt, history, model name, temperature or prompt version is another cache."""
    parts = {k: v for k, v in body.items() if k not in ("messages", "stream", "stream_options", "user", "metadata")}
    parts["history"] = body["messages"][:-1]
    parts["prompt_ref"] = prompt_ref
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


# --- Is it really the same question? ------------------------------------------------------------
# Embeddings score "capital of Austria" and "capital of Australia" as nearly equal. So after the
# similarity threshold we also compare the words themselves.

FILLER = set("a an the is are was were be do does did can could would should will may i me my we our you your it its "
             "of to for in on at by with and s re m ll what whats which who how tell explain give show please "
             "hi hello hey thanks kindly want need know about there this that".split())
EXTRA_WORD_SIMILARITY = 0.92  # measured on our examples: narrowing extras (green tea) reach 0.90
ORDER_MATTERS = {"to", "from", "than", "before", "after", "over", "into"}


def important_words(text):
    words = re.findall(r"[^\W_]+|[+\-*/%<>=]", text.lower().replace("n't", " not"))
    # A light plural strip, so "refund" equals "refunds".
    return [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words if w not in FILLER]


def same_question(a, b, similarity=1.0):
    words_a, words_b = important_words(a), important_words(b)
    only_a, only_b = set(words_a) - set(words_b), set(words_b) - set(words_a)
    if only_a and only_b:
        return False  # a swapped word (Austria/Australia, cancel/track, 25/26) changes the question
    extra = only_a | only_b
    if any(w in ("not", "no", "never", "without") or not w.isalpha() for w in extra):
        return False  # an added negation, number or operator changes it too
    if extra and similarity < EXTRA_WORD_SIMILARITY:
        return False  # "green tea" is not "tea": added words often narrow the question
    if set(re.findall(r"\w+", (a + " " + b).lower())) & ORDER_MATTERS:
        # "INR to USD" and "USD to INR" have the same words. With such words the order must match.
        shared = set(words_a) & set(words_b)
        return [w for w in words_a if w in shared] == [w for w in words_b if w in shared]
    return True


async def lookup(db, team, scope, question, vector):
    # MATERIALIZED makes Postgres parse the vector once. Without it, it parses it again for every row.
    rows = await db.fetch(
        "WITH asked AS MATERIALIZED (SELECT $3::text::vector AS embedding) "
        "SELECT c.question, c.response, 1 - (c.embedding <=> asked.embedding) AS similarity "
        "FROM cache_entries c, asked WHERE c.team_id = $1 AND c.scope = $2 AND c.expires_at > now() "
        "ORDER BY similarity DESC LIMIT 5",
        team["id"], scope, vector)
    for row in rows:
        if row["similarity"] >= team["cache_threshold"] and same_question(question, row["question"],
                                                                               row["similarity"]):
            return row["response"]
    return None


async def store(db, team, scope, question, vector, response):
    await db.execute("DELETE FROM cache_entries WHERE team_id = $1 AND scope = $2 AND expires_at < now()",
                     team["id"], scope)
    await db.execute(
        "INSERT INTO cache_entries (team_id, scope, question, embedding, response, expires_at) "
        "VALUES ($1, $2, $3, $4::text::vector, $5, now() + make_interval(secs => $6))",
        team["id"], scope, question, vector, response, team["cache_ttl_s"])
