"""Semantic cache: reuse an answer when the same team asks the same thing in other words.

Two gates, cheap one first. Postgres finds stored questions with the same important words (one indexed query), and
only then do we compare the meaning with embeddings. So a miss, the usual case, computes no embedding at all.
That is also why there is no vector database: the words already narrow the search to a handful of rows.
"""
import asyncio
import hashlib
import json
import logging
import re
from functools import lru_cache

import asyncpg
import numpy
from fastembed import TextEmbedding

_model = None


def load_model():
    global _model
    _model = TextEmbedding("sentence-transformers/all-MiniLM-L6-v2", threads=1)
    vector("warm up")


@lru_cache(1000)
def vector(text):
    """About 5 ms of CPU. The model returns vectors of length 1, so a dot product is the cosine similarity."""
    return next(iter(_model.embed([text])))


async def similarity(a, b):
    """From -1 to 1, where 1 means the same. Runs in a thread, so the event loop keeps serving other requests."""
    return float(await asyncio.to_thread(lambda: numpy.dot(vector(a), vector(b))))


def can_cache(body, had_pii):
    if body.get("tools") or body["messages"][-1].get("role") != "user":
        return False  # tool calls act on live data
    if had_pii:
        # "status for 98765..." and "status for 91234..." look identical after redaction. Never mix them up.
        return False
    return isinstance(body["messages"][-1].get("content"), str)  # no images


def scope_of(body, prompt_ref, blocked_topics, ab_arm=None):
    """Everything that can change the answer except the last question. It must match exactly:
    another system prompt, history, model name, temperature, prompt version or A/B arm is another cache."""
    parts = {k: v for k, v in body.items() if k not in ("messages", "stream", "stream_options", "user", "metadata")}
    parts |= {"history": body["messages"][:-1], "prompt_ref": prompt_ref, "blocked_topics": blocked_topics, "ab_arm": ab_arm}
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


# --- Is it really the same question? ------------------------------------------------------------
# Embeddings score "capital of Korea" against "capital of South Korea" as high as an honest rewording (0.94), so no
# threshold is safe on its own. Both questions must also have the same important words.

# Not in the list on purpose: "was", "will", "should", "get", "give", "who", "on", "by" and "with". Who is and who was
# the president are two questions.
FILLER = set("a an the is are be do does can could would may i me my we our you your it its "
             "of to for in at and what whats which how tell explain show please "
             "hi hello hey thanks kindly want need know about there this that step steps way ways forgot have "
             "has possible exactly".split())
# "Can I cancel?" wants a yes or no, "How do I cancel?" wants the steps. "Can you tell me how..." is only polite.
YES_OR_NO = re.compile(r"(?!(?:can|could|would|will|do) you (?:please |kindly )?(?:tell|explain|show|help|know|give|describe|say)\b)"
                       r"(?:is|are|am|do|does|did|can|could|would|has|have)\b")
# Capitals after the first word make a name of a filler word: vitamin A, IT support, orders in May. "I" is only "I".
NAMES = re.compile(r"(?<=[\w,;:] )(?!I\b)(?:[A-Z]{1,3}|May|Will)\b")
ORDER_MATTERS = set("to from than before after over into + - * / % < > =".split())


def important_words(text):
    """The words that decide what a question asks: no filler, light word endings, sorted if there are only two, and
    whether it wants a yes or no.

    With two words a new order is a rewording: "reset my password", "my password, how do I reset it". With more it can be
    another question: "Can Alice access Bob's account?" is not "Can Bob access Alice's account?"."""
    text = re.sub(r"n['’]t\b", " not", text.strip())
    text = re.sub(r"['’](?:s|re|m|ll|d|ve)\b", "", text, flags=re.IGNORECASE)  # what's, but size S stays
    text = re.sub(r"\bwhich city\b", "what", text, flags=re.IGNORECASE)  # but Mexico City is not Mexico
    text = re.sub(r"\bhow to\b", "how", text, flags=re.IGNORECASE)  # this "to" is no direction
    names = {} if text.isupper() else {w.lower() for w in NAMES.findall(text)}
    every_word = re.findall(r"[^\W_]+|[+\-*/%<>=≥≤≠×÷√^#$€£₹]", text.lower())
    words = [stem(w) for w in every_word if w not in FILLER or w in names]
    if not words:
        return every_word  # "how are you?" is all filler
    kind = ["yes or no?"] if YES_OR_NO.match(text.lower()) else []
    in_order = len(words) > 2 or ORDER_MATTERS & set(every_word)  # "INR to USD"
    return (words if in_order else sorted(words)) + kind


def stem(word):
    """refunds -> refund, cancelled -> cancel, resetting -> reset."""
    if len(word) > 5 and word.endswith(("ing", "ed")):
        word = word.removesuffix("ing").removesuffix("ed")
        return word[:-1] if word[-1] == word[-2] else word
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def key_of(scope, question):
    """One hash for the scope and the words, because a long question does not fit into a database index."""
    return hashlib.sha256(json.dumps([scope, important_words(question)]).encode()).hexdigest()


async def lookup(db, team, scope, question):
    try:
        rows = await db.fetch("SELECT question, response FROM cache_entries WHERE team_id = $1 AND scope = $2 "
                              "AND expires_at > now() ORDER BY id DESC LIMIT 5", team["id"], key_of(scope, question))
    except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
        logging.warning("Postgres is not reachable, so this request goes without the cache")
        return None
    for row in rows:
        if row["question"] == question or await similarity(question, row["question"]) >= team["cache_threshold"]:
            return row["response"]
    return None


async def store(db, team, scope, question, response):
    await db.execute("DELETE FROM cache_entries WHERE expires_at < now()")
    await db.execute("INSERT INTO cache_entries (team_id, scope, question, words, response, expires_at) "
                     "VALUES ($1, $2, $3, $4, $5, now() + make_interval(secs => $6))",
                     team["id"], key_of(scope, question), question.replace("\0", ""), important_words(question), response,
                     team["cache_ttl_s"])
