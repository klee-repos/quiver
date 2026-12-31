"""What the owner's typed reply says about the cards that wait.

A model reads it, in a call of its own: no tools, one turn, and only the owner's message and
the card facts that Python validated. Nothing that a desk or analyst model wrote reaches it, so
text planted in research cannot speak for the owner. ``approvals.handle_words`` acts on the
answer, and every other check there is Python's. A failed call decides nothing."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

from lib.desk import agent
from lib.prompts import load_prompt

TIMEOUT_S = 30
DECISIONS = ("approve", "reject", "none")
STRENGTHS = ("explicit", "plain", "soft")


class Unread(RuntimeError):
    """The message could not be read: the call failed, or its reply has the wrong shape."""


def parse(reply: str) -> dict:
    """The reader's JSON object, or ``Unread``. A code fence around it is allowed."""
    try:
        got = json.loads(reply[reply.index("{"):reply.rindex("}") + 1])
    except ValueError as e:
        raise Unread(f"no JSON object in the reply: {reply[:200]!r}") from e
    if (got.get("decision") not in DECISIONS or got.get("strength") not in STRENGTHS
            or type(got.get("only_decision")) is not bool
            or "card" not in got or not (got["card"] is None or type(got["card"]) is int)):
        raise Unread(f"the reply has the wrong shape: {reply[:200]!r}")
    return got


async def _ask(prompt: str, options, timeout: float) -> str:
    import anyio
    from claude_agent_sdk import ResultMessage, query
    result = None
    with anyio.fail_after(timeout):
        async for m in query(prompt=prompt, options=options):
            if isinstance(m, ResultMessage):
                result = m
    if result is None or result.is_error:
        raise Unread(f"the call failed: {getattr(result, 'subtype', 'no result')} "
                     f"{str(getattr(result, 'result', ''))[:200]}")
    return result.result or ""


def read_reply(runtime, message: str, cards: list, *, timeout: float = TIMEOUT_S) -> dict:
    """``{"decision", "card", "strength", "only_decision"}`` for the owner's message against
    ``cards``. Raises ``Unread`` when the model gives no usable answer."""
    prompt = json.dumps({"message": message, "cards": cards}, ensure_ascii=False)
    options = agent.small_job_options(runtime, system_prompt=load_prompt("reply_reader"),
                                      model=runtime.reply_model)
    try:
        # A thread of its own: the caller may or may not be inside an event loop.
        with ThreadPoolExecutor(max_workers=1) as pool:
            reply = pool.submit(asyncio.run, _ask(prompt, options, timeout)).result()
    except Unread:
        raise
    except Exception as e:  # noqa: BLE001 — a timeout, a dead CLI or a login failure
        raise Unread(f"{type(e).__name__}: {e}") from e
    return parse(reply)
