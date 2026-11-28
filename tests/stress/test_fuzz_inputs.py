"""Block 7 step e: fuzzing what reaches the agent from outside (docs/block-7-plan.md, step e, "Fuzzing").

Random and odd values, thousands at a time, for:
- ticket text (what a person pastes),
- tool arguments (what the AI asks the bank tools for, one call at a time and inside one `lookups` call),
- AI answers (what the provider gives back: text, tool calls, raw argument text), alone and through whole runs.
Each test checks two things: nothing crashes, and every bad value is refused with a clear message.

Found and fixed while building these tests (28 November 2026):
- a ticket holding a lone surrogate (half of an emoji) crashed the run at its start; now refused plainly,
- a Groq answer with an empty tool call ID, or a lone surrogate in it, crashed the run; now an LlmError
  ("tool_use_failed"), so the AI is told once that its call could not be read.

Offline: the fake AI, the simulated bank data, no key, no network. Hypothesis uses a fixed seed
(tests/stress/conftest.py), so every run tries the same inputs.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from fuzz_kit import ARGUMENTS, JSON_VALUE, LOOKUPS_ARGUMENTS, REPORTED, TEXT, TOOL_NAME, TOOL_NAMES, tool_call
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from dora_agent.agent.fact_store import FactStore
from dora_agent.agent.loop import AgentRun, RunProblem, RunResult
from dora_agent.agent.tools import RunContext, Toolbox, ToolOutcome
from dora_agent.config import agent_limits
from dora_agent.llm.fake_provider import FakeProvider, say
from dora_agent.llm.groq_provider import _from_wire
from dora_agent.llm.provider import MAX_RAW_ARGUMENTS_CHARS, LlmError, LlmResponse, ToolCall
from dora_agent.rules import classify

RESULTS = {"major", "not_major", "undetermined", "not_an_incident"}
STATUSES = {"finished", "needs_human", "stopped"}
MAX_TICKET = agent_limits().max_ticket_chars
DONE = "Nothing more I can look up."


def assert_clear(message: object) -> None:
    """A refusal a person or the AI can read: some words, not a wall of text, not a raw error dump."""
    assert isinstance(message, str) and message.strip(), f"no message: {message!r}"
    assert len(message) <= 400, f"message too long ({len(message)} characters)"
    assert "Traceback" not in message


def is_text(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


# ---------- ticket text ----------

# Short random tickets, and tickets padded to just under, at and just over the 2000-character limit.
TICKETS = st.one_of(
    TEXT,
    st.builds(lambda text, size: (text + "x" * size)[:size], TEXT,
              st.integers(min_value=MAX_TICKET - 3, max_value=MAX_TICKET + 3)),
)


def new_run(ticket: str) -> AgentRun | None:
    """A run for this ticket, or None if the agent refused it. A refusal must be plain and for a stated reason."""
    try:
        return AgentRun(ticket, REPORTED, FakeProvider([say(DONE)]))
    except RunProblem as problem:
        assert_clear(str(problem))
        assert (not ticket.strip()) or len(ticket) > MAX_TICKET or not is_text(ticket), f"refused: {problem}"
        return None


@settings(max_examples=1000)
@given(ticket=TICKETS)
def test_any_ticket_text_is_accepted_or_refused_with_a_plain_message(ticket):
    run = new_run(ticket)
    if run is not None:
        assert ticket.strip() and len(ticket) <= MAX_TICKET and is_text(ticket)
        # The ticket is logged exactly as typed, inside one JSON record.
        assert run.log.records[0]["kind"] == "run_started" and run.log.records[0]["ticket"] == ticket


@settings(max_examples=200)
@given(ticket=TICKETS)
def test_any_accepted_ticket_runs_to_a_result_from_the_engine(ticket):
    run = new_run(ticket)
    if run is not None:
        result = run.start()
        assert result.status in STATUSES and result.classification.result in RESULTS
        assert result.trace[-1]["kind"] in ("result", "paused")


# ---------- tool arguments ----------


def fresh_toolbox() -> Toolbox:
    return Toolbox(FactStore(), RunContext(reported_at=REPORTED, as_of=REPORTED))


def assert_outcome(outcome: object) -> None:
    assert isinstance(outcome, ToolOutcome)
    json.dumps(outcome.content, default=str)  # what goes back to the AI can always be sent
    if not outcome.ok:
        assert_clear(outcome.error)
        assert outcome.content.get("error") == outcome.error


@settings(max_examples=1000)
@given(name=st.one_of(st.sampled_from(TOOL_NAMES), TOOL_NAME), arguments=st.one_of(ARGUMENTS, st.none()))
def test_any_tool_call_runs_or_is_refused_with_a_plain_message(name, arguments):
    assert_outcome(fresh_toolbox().run(tool_call("fuzz", name, arguments)))


@settings(max_examples=300)
@given(arguments=st.one_of(LOOKUPS_ARGUMENTS, st.none()))
def test_any_lookups_call_is_unpacked_or_refused_and_each_lookup_runs_or_is_refused(arguments):
    box = fresh_toolbox()
    unpacked = box.expand(tool_call("fuzz", "lookups", arguments))
    if isinstance(unpacked, ToolOutcome):
        assert not unpacked.ok
        assert_outcome(unpacked)
        return
    assert unpacked and all(isinstance(single, ToolCall) for single in unpacked)
    for single in unpacked:
        assert_outcome(box.run(single))


# ---------- AI answers ----------

RAW = st.one_of(st.none(), TEXT, st.text(min_size=1990, max_size=2100),
                JSON_VALUE.map(lambda v: json.dumps(v, default=str)),
                st.integers(min_value=1, max_value=3000).map(lambda n: "[" * n + "]" * n))


def wire(call_id, name, raw, content=None):
    """An answer shaped like what the Groq SDK hands back, with one tool call."""
    function = SimpleNamespace(name=name, arguments=raw)
    message = SimpleNamespace(content=content, tool_calls=[SimpleNamespace(id=call_id, function=function)])
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


@settings(max_examples=1000)
@given(call_id=st.one_of(st.text(max_size=300), TEXT), name=st.one_of(st.sampled_from(TOOL_NAMES), TEXT), raw=RAW)
def test_raw_tool_call_text_never_crashes_and_bad_json_is_never_run(call_id, name, raw):
    try:
        call = ToolCall.from_raw(call_id, name, raw)
    except ValidationError:
        # An empty ID, or text that is not valid text: the provider turns this answer into a plain LlmError.
        try:
            _from_wire(wire(call_id, name, raw))
        except LlmError as error:
            assert error.code == "tool_use_failed"
            assert_clear(str(error))
            return
        raise AssertionError("the provider let a broken tool call through")
    assert len(call.raw_arguments) <= MAX_RAW_ARGUMENTS_CHARS
    if call.arguments_valid:
        assert isinstance(call.arguments, dict)
    else:
        # Not a JSON object: refused with a plain message, and nothing runs.
        outcome = fresh_toolbox().run(call.model_copy(update={"name": "get_service"}))
        assert not outcome.ok and outcome.error == "arguments are not a JSON object"


WIRE_TEXT = st.one_of(st.none(), TEXT, st.integers())
WIRE_CALL = st.builds(lambda i, n, a: SimpleNamespace(id=i, function=SimpleNamespace(name=n, arguments=a)),
                      WIRE_TEXT, WIRE_TEXT, st.one_of(st.none(), TEXT, st.just("{oops"), st.just('{"a": 1}')))
WIRE_ANSWER = st.one_of(
    st.builds(lambda content, calls, tokens: SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=calls))],
        usage=SimpleNamespace(prompt_tokens=tokens, completion_tokens=tokens)),
        st.one_of(st.none(), TEXT), st.one_of(st.none(), st.lists(WIRE_CALL, max_size=3)),
        st.one_of(st.none(), st.integers(min_value=0, max_value=10**6))),
    st.sampled_from([SimpleNamespace(choices=[], usage=None), SimpleNamespace(choices=None),
                     SimpleNamespace(), None, SimpleNamespace(choices=[SimpleNamespace()]),
                     SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="x",
                                                                                      tool_calls=[None]))])]),
)


@settings(max_examples=1000)
@given(answer=WIRE_ANSWER)
def test_any_answer_shape_from_groq_is_read_or_refused_as_an_llm_error(answer):
    """What the Groq SDK hands back, including broken tool calls and empty answers."""
    try:
        response = _from_wire(answer)
    except LlmError as error:
        assert_clear(str(error))
        return
    assert isinstance(response, LlmResponse)


AI_CALL = st.one_of(
    st.builds(tool_call, st.text(min_size=1, max_size=20), st.one_of(st.sampled_from(TOOL_NAMES), TOOL_NAME),
              st.one_of(ARGUMENTS, st.none())),
    st.builds(lambda a: tool_call("L", "lookups", a), st.one_of(LOOKUPS_ARGUMENTS, st.none())),
    st.builds(lambda i, n, raw: tool_call(i, n, ToolCall.from_raw(i, "x", raw).arguments),
              st.text(min_size=1, max_size=20), TOOL_NAME, st.text(max_size=200)),
)
AI_ANSWER = st.builds(lambda text, calls: LlmResponse(text=text, tool_calls=tuple(calls)),
                      st.text(max_size=200), st.lists(AI_CALL, max_size=3))


@settings(max_examples=100)
@given(answers=st.lists(AI_ANSWER, min_size=1, max_size=agent_limits().max_steps + 1))
def test_a_whole_run_with_random_ai_answers_ends_cleanly_with_the_engines_result(answers):
    run = AgentRun("Online banking down since 9:10, customers can't log in.", REPORTED,
                   FakeProvider(answers + [say(DONE)]))
    result = run.start()
    assert isinstance(result, RunResult)
    assert result.status in STATUSES and result.classification.result in RESULTS
    assert_clear(result.message)
    # The result is the rules engine's on the facts the run holds, nothing the AI wrote (hard rule 1).
    assert result.classification == classify(result.classification.facts, REPORTED)
    for name in type(result.classification.facts).model_fields:
        fact = getattr(result.classification.facts, name)
        assert getattr(fact, "confirmed_by", None) is None, f"{name} confirmed without a person"
    for record in result.trace:
        if record["kind"] == "tool_call" and not record["ok"]:
            assert_clear(record["error"])
    assert result.trace[-1]["kind"] in ("result", "paused")
