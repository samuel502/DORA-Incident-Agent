"""Block 7 step e: fuzzing the rules engine with random fact combinations (docs/block-7-plan.md, step e).

Hypothesis builds random, valid sets of incident facts: every fact unknown or known, from any source, an estimate
or not, confirmed by a person or not, with numbers and times around the limits in docs/dora-rules.md. Then:
- the engine never crashes and always gives one of its four results,
- the same facts always give the same result, also after a copy of the facts is rebuilt from scratch,
- "missing" is filled exactly when the result is undetermined, and names only real facts,
- a value that still waits for a person (an AI suggestion, or a judgment call nobody confirmed) never decides
  the result: the engine treats it as unknown (dora-rules.md section 7).

No rule or threshold is added or changed here (CLAUDE.md hard rule 2). The test only checks how the existing
rules behave. The limits below are copied from thresholds.py to pick interesting numbers, not to decide anything.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from hypothesis import given, settings
from hypothesis import strategies as st

from dora_agent.agent.values import FACT_KINDS
from dora_agent.rules import RULE_VERSION, Fact, IncidentFacts, classify
from dora_agent.rules.facts import MAX_NUMBER
from dora_agent.rules.thresholds import EEA_MEMBER_STATES, MET, NOT_MET, T1_CLIENT_COUNT, T6_COSTS_EUR, UNKNOWN

UTC = timezone.utc
BASE = datetime(2026, 5, 26, 7, 0, tzinfo=UTC)
RESULTS = {"major", "not_major", "undetermined", "not_an_incident"}
FACT_NAMES = [name for name in IncidentFacts.model_fields if name != "service_id"]
SOURCES = ["ticket", "service_list", "monitoring", "client_data", "security_alerts", "supplier_register", "human",
           "ai_suggestion"]

# Numbers around every count and euro limit in thresholds.py, plus anything up to the largest allowed number.
NEAR_LIMITS = sorted({0, 1, 9, 10, 11, 29, 30, 31, 99, 100, 101, T1_CLIENT_COUNT - 1, T1_CLIENT_COUNT,
                      T1_CLIENT_COUNT + 1, T6_COSTS_EUR - 1, T6_COSTS_EUR, T6_COSTS_EUR + 1, MAX_NUMBER})
NUMBERS = st.one_of(st.sampled_from(NEAR_LIMITS), st.integers(min_value=0, max_value=2_000_000),
                    st.integers(min_value=0, max_value=MAX_NUMBER))
# Times within a few days of one another, by the minute, so durations land on both sides of 2 h and 24 h.
TIMES = st.integers(min_value=-3 * 24 * 60, max_value=5 * 24 * 60).map(lambda m: BASE + timedelta(minutes=m))
STATES = st.lists(st.sampled_from(sorted(EEA_MEMBER_STATES) + ["US", "CH", "GB", "XX"]), max_size=6).map(tuple)
VALUES = {"yes_no": st.booleans(), "count": NUMBERS, "euros": NUMBERS, "time": TIMES, "member_states": STATES}


TYPES = {name: IncidentFacts.model_fields[name].annotation for name in FACT_NAMES}


# "Calm" examples: mostly "no" and small numbers, the kind of incident the rules call not major.
CALM_VALUES = {"yes_no": st.sampled_from([False, False, False, True]), "count": st.integers(min_value=0, max_value=50),
               "euros": st.integers(min_value=0, max_value=50), "time": TIMES, "member_states": STATES}


@st.composite
def incident_facts(draw) -> IncidentFacts:
    """Every fact unknown, or a value with a source, maybe an estimate, maybe confirmed by a person.

    Three kinds of example, so every result is reached (test_the_fuzz_reaches_every_result):
    - "random": about a third of the facts unknown, sources and confirmations at random,
    - "settled": almost every fact known and confirmed by a person, so the rules can reach a final result,
    - "calm": settled, with mostly "no" and small numbers. Random facts almost never reach "not major", which needs
      many facts known, confirmed and low.
    """
    mode = draw(st.sampled_from(["random", "settled", "calm"]))
    settled = mode != "random"
    values = CALM_VALUES if mode == "calm" else VALUES
    facts = {}
    for name in FACT_NAMES:
        pick = draw(st.integers(min_value=0, max_value=15))  # one draw picks unknown, source and confirmation
        if pick < (1 if settled else 5):
            continue  # unknown
        source = SOURCES[pick % len(SOURCES)]
        confirmed = settled or source == "human" or pick >= 13
        facts[name] = TYPES[name](value=draw(values[FACT_KINDS[name]]), source=source, is_estimate=pick in (6, 11),
                                  confirmed_by="Sam" if confirmed else None)
    return IncidentFacts(service_id=draw(st.sampled_from([None, "SVC-OLB", "SVC-HR"])), **facts)


FACTS = incident_facts()
AS_OF = TIMES


def without_waiting_values(facts: IncidentFacts) -> IncidentFacts:
    """The same facts, but every value that still waits for a person is made unknown."""
    waiting = facts.pending_confirmations()
    return facts.model_copy(update={name: type(getattr(facts, name))() for name in waiting})


@settings(max_examples=800)
@given(facts=FACTS, as_of=AS_OF)
def test_random_facts_never_crash_and_always_give_one_allowed_result(facts, as_of):
    result = classify(facts, as_of)
    assert result.result in RESULTS
    assert result.rule_version == RULE_VERSION
    assert result.summary.strip() and result.reasons
    for threshold in (result.gate, result.t5b, *result.other_thresholds):
        if threshold is not None:
            assert threshold.status in (MET, NOT_MET, UNKNOWN)
    # "missing" lists the facts that would decide an undetermined result, and only then (section 7).
    if result.result == "undetermined":
        assert result.missing, "undetermined, but no fact is named as missing"
    else:
        assert result.missing == ()
    assert set(result.missing) <= set(FACT_NAMES)
    assert set(result.thresholds_met) <= {"T1", "T2", "T3", "T4", "T5-a", "T6"}


@settings(max_examples=400)
@given(facts=FACTS, as_of=AS_OF)
def test_the_same_facts_always_give_the_same_result(facts, as_of):
    first, second = classify(facts, as_of), classify(facts, as_of)
    assert first == second
    rebuilt = IncidentFacts.model_validate(facts.model_dump())  # a fresh copy, built from plain values
    assert classify(rebuilt, as_of) == first


@settings(max_examples=400)
@given(facts=FACTS, as_of=AS_OF)
def test_values_waiting_for_a_person_never_decide_the_result(facts, as_of):
    """AI suggestions and unconfirmed judgment calls count as unknown until a person confirms them (section 7).

    They may keep a result open, never decide one: if the result with them is final, it is the same without them.
    (One way they keep it open, by design: a planned window on record, even one only the AI suggested, makes the
    engine ask a person whether the downtime was planned. engine.py _is_incident, open question 5.)
    """
    with_waiting, without = classify(facts, as_of), classify(without_waiting_values(facts), as_of)
    if with_waiting.result != "undetermined":
        assert (with_waiting.result, with_waiting.thresholds_met) == (without.result, without.thresholds_met)


def test_the_fuzz_reaches_every_result():
    """Guard: the random facts above really produce all four results, so the tests above check each of them."""
    seen: set[str] = set()

    @settings(max_examples=200)
    @given(facts=FACTS, as_of=AS_OF)
    def collect(facts, as_of):
        seen.add(classify(facts, as_of).result)

    collect()
    assert seen == RESULTS, f"only reached {sorted(seen)}"
