"""Shared Hypothesis strategies for the stress tests (block 7 step e). Strategies only: no test runs here.

A "strategy" tells Hypothesis how to make random values. These mix three kinds:
- plausible values (real service IDs, ISO times, real fact names), so the fuzz gets past the first check and
  reaches the code behind it,
- near misses (an ID with one letter too many, a time without a zone, a number one past a limit),
- plain junk (any text, any JSON value, deep nesting).
Synthetic data only (CLAUDE.md hard rule 6): every value is made up by Hypothesis or taken from the simulated
Rheinbank files.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from hypothesis import reject
from hypothesis import strategies as st
from pydantic import ValidationError

from dora_agent.agent.questions import QUESTIONS
from dora_agent.agent.values import FACT_KINDS
from dora_agent.connectors import _store
from dora_agent.llm.provider import ToolCall

UTC = timezone.utc
REPORTED = datetime(2026, 5, 26, 7, 15, tzinfo=UTC)  # the B01 sample time; the bank data has records around it

SERVICE_IDS = sorted(_store.service_ids())
SUPPLIER_IDS = sorted(_store.supplier_ids())
RECORD_IDS = sorted([p.problem_id for p in _store.monitoring_problems()]
                    + [i.impact_id for i in _store.client_impacts()]
                    + [a.alert_id for a in _store.security_alerts()])
FACT_NAMES = sorted(FACT_KINDS)
QUESTION_NAMES = sorted(QUESTIONS)
LOOKUP_NAMES = ["find_service", "get_service", "get_outage_timeline", "get_client_impact", "get_daily_averages",
                "get_security_alerts", "get_suppliers_for_service", "get_supplier", "get_supplier_notices"]
TOOL_NAMES = LOOKUP_NAMES + ["use_record", "suggest_facts", "ask_human"]

# Any text Python can hold, including lone surrogates (a browser can send one inside JSON as "\ud800").
ANY_TEXT = st.text(alphabet=st.characters(exclude_categories=()), max_size=40)
# Text with the odd characters the plan names: control characters, null bytes, right-to-left marks,
# zero-width characters, line and paragraph separators, a byte order mark, umlauts and emoji, and lone
# surrogates (half of an emoji; random text almost never picks one, so they are listed here).
ODD_CHARS = st.sampled_from(["\x00", "\x1b", "\n", "\r", "\t", "‮", "‏", "​", " ", " ",
                             "\ud800", "\udfff", "\ud83d",
                             "﻿", "ä", "ß", "Ü", "\U0001f525", "\U0001f600", "א", "ا", "\\", '"',
                             "{", "}", "<", ">", "&", "%", "$", "'"])
ODD_TEXT = st.lists(st.one_of(ODD_CHARS, st.text(max_size=12)), max_size=12).map("".join)
TEXT = st.one_of(ANY_TEXT, ODD_TEXT)

# What json.loads can give back: it also accepts NaN, Infinity and integers of any size.
JSON_SCALAR = st.one_of(st.none(), st.booleans(), st.integers(), st.integers(min_value=-(10**400), max_value=10**400),
                        st.floats(allow_nan=True, allow_infinity=True), TEXT)
JSON_VALUE = st.recursive(JSON_SCALAR,
                          lambda inner: st.one_of(st.lists(inner, max_size=4),
                                                  st.dictionaries(TEXT, inner, max_size=4)),
                          max_leaves=6)


def _times() -> st.SearchStrategy[str]:
    """Times as text: proper ISO times in and out of UTC, no zone, odd formats, and junk."""
    moments = st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2100, 1, 1))
    zones = st.sampled_from([UTC, timezone(timedelta(hours=2)), timezone(timedelta(hours=-5, minutes=-30))])
    near = st.integers(min_value=-200, max_value=200).map(lambda h: (REPORTED + timedelta(hours=h)).isoformat())
    return st.one_of(
        near,
        st.builds(lambda m, z: m.replace(tzinfo=z).isoformat(), moments, zones),
        moments.map(lambda m: m.isoformat()),  # no zone
        st.sampled_from(["2026-05-26T07:15:00Z", "26.05.2026 09:15", "05/26/2026 9:15 AM", "2026-13-40T99:99Z",
                         "yesterday", "", "Z", "2026-05-26", "+02:00", "9999-12-31T23:59:59+23:59"]),
        TEXT,
    )


TIMES = _times()


def _ids(real: list[str], prefixes: list[str], tail: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
    """Real IDs, IDs of the right shape that may not exist (or are one letter too long), and junk."""
    shaped = st.builds(lambda prefix, rest: prefix + rest, st.sampled_from(prefixes), tail)
    return st.one_of(st.sampled_from(real), shaped, TEXT)


LETTERS = st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZa1", min_size=1, max_size=9)
DIGITS = st.text(alphabet="0123456789x", min_size=3, max_size=5)
SERVICE_ID = _ids(SERVICE_IDS, ["SVC-", "svc-", "SVC"], LETTERS)
SUPPLIER_ID = _ids(SUPPLIER_IDS, ["SUP-", "SVC-"], LETTERS)
RECORD_ID = _ids(RECORD_IDS, ["PRB-", "IMP-", "ALR-", "XYZ-"], DIGITS)
FACT_NAME = st.one_of(st.sampled_from(FACT_NAMES), st.sampled_from(["service_id", "confirmed_by", "source"]), TEXT)
FACT_VALUE = st.one_of(st.booleans(), st.integers(min_value=-5, max_value=10**16), TIMES,
                       st.lists(st.one_of(st.sampled_from(["DE", "AT", "de", "XX", "EL"]), TEXT), max_size=5),
                       JSON_VALUE)

# Plausible values for each argument the tools know. Each is mixed with any JSON value below.
FIELD_VALUES = {
    "text": st.one_of(TEXT, st.text(min_size=490, max_size=520)),
    "service_id": SERVICE_ID,
    "supplier_id": SUPPLIER_ID,
    "record_id": RECORD_ID,
    "around": TIMES,
    "start": TIMES,
    "end": TIMES,
    "window_hours": st.integers(min_value=-5, max_value=100),
    "facts": st.lists(st.one_of(st.sampled_from(QUESTION_NAMES + ["which_service"]), FACT_NAME), max_size=22),
    "suggestions": st.lists(st.fixed_dictionaries({"fact": FACT_NAME, "value": FACT_VALUE, "reason": TEXT},
                                                  optional={"confirmed_by": TEXT, "source": TEXT}), max_size=32),
}


def arguments() -> st.SearchStrategy[dict]:
    """Tool arguments: some of the known fields with plausible or junk values, plus sometimes an extra field."""
    known = st.fixed_dictionaries({}, optional={k: st.one_of(v, v, v, JSON_VALUE) for k, v in FIELD_VALUES.items()})
    extra = st.dictionaries(TEXT, JSON_VALUE, max_size=2)
    return st.one_of(known, st.builds(lambda a, b: {**b, **a}, known, extra))


ARGUMENTS = arguments()
TOOL_NAME = st.one_of(st.sampled_from(TOOL_NAMES + ["lookups", "run_rules"]), TEXT)


def tool_call(call_id: str, name: str, arguments: dict | None) -> ToolCall:
    """A ToolCall as the AI could send it. Values that are not valid text (a lone surrogate in the name or in an
    argument's name) can't become a ToolCall at all: the provider turns those answers into an LlmError
    (tested in test_fuzz_inputs.py), so here Hypothesis just tries another example."""
    try:
        return ToolCall(call_id=call_id, name=name[:200], arguments=arguments, raw_arguments="")
    except ValidationError:
        reject()


LOOKUPS_ARGUMENTS = st.one_of(
    st.fixed_dictionaries({"calls": st.lists(st.fixed_dictionaries(
        {"tool": st.one_of(st.sampled_from(LOOKUP_NAMES), TEXT), "args": st.one_of(ARGUMENTS, JSON_VALUE)}),
        max_size=8)}),
    ARGUMENTS,
)
