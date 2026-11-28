"""Block 7 step e: repeatability, offline (docs/block-7-plan.md, step e, "Repeatability").

The same case run 50 times with the fake AI gives the identical result and the identical decision log, apart
from the times: each record's clock time ("at") and the measured working time ("seconds_used"). Every run gets
the same run ID, so nothing else may differ. The live part (each sample 3 times with Groq) runs by hand in Colab.

Also: every one of the 27 scenarios 3 times, the offline mirror of that live check.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from dora_agent.agent.loop import AgentRun, RunResult
from dora_agent.evaluation.case_runner import AS_OF, SCRIPTED_HUMAN, Scenario, ScriptedHuman, load_scenarios

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cases"))
from ideal_llm import IdealLlm  # noqa: E402

SCENARIOS = {s.scenario_id: s for s in load_scenarios()}
# Major after two rounds of questions: the longest path offline (6 lookups, 2 human rounds, ticket review).
CASE = "C07"
RUNS = 50
RUN_ID = "repeat-run"
# The only fields that may differ between two runs of the same case: clock times.
TIME_FIELDS = frozenset({"at", "seconds_used"})


def run_once(scenario: Scenario, log_dir: Path) -> tuple[RunResult, list[dict]]:
    """One full run with the fake AI and the scripted human, as the case runner does it. Returns the end result
    and the decision log as written to the file."""
    human = ScriptedHuman(scenario.human_answers, scenario.service_id)
    run = AgentRun(scenario.ticket, scenario.around, IdealLlm(scenario), as_of=AS_OF, log_dir=log_dir,
                   run_id=RUN_ID)
    result = run.start()
    while result.status == "needs_human":
        answers, estimates = human.answer(result.questions)
        result = run.resume(confirmed_by=SCRIPTED_HUMAN, answers=answers, estimates=estimates,
                            review=human.review(result.review_items))
    lines = (log_dir / f"{RUN_ID}.jsonl").read_text(encoding="utf-8").splitlines()
    return result, [json.loads(line) for line in lines]


def without_times(records: list[dict]) -> list[dict]:
    return [{k: v for k, v in record.items() if k not in TIME_FIELDS} for record in records]


def outcome(result: RunResult) -> dict:
    """Everything a run gives back except its clock times and its trace (the trace is the log, compared apart)."""
    return {
        "status": result.status, "stop_reason": result.stop_reason, "message": result.message,
        "classification": result.classification.model_dump(mode="json"), "tool_path": result.tool_path,
        "steps": result.steps_used, "tool_calls": result.tool_calls_used, "human_rounds": result.human_rounds,
        "conflicts": [c.model_dump(mode="json") for c in result.conflicts],
    }


def test_the_same_case_50_times_gives_the_identical_result_and_log(tmp_path):
    scenario = SCENARIOS[CASE]
    first_result, first_log = run_once(scenario, tmp_path / "run-1")
    # A real path, not an empty one: questions were asked, and the engine decided.
    assert first_result.classification.result == "major" and first_result.human_rounds == 2
    assert len(first_log) > 30
    assert without_times(first_log) == without_times(first_result.trace)  # the file holds what the run kept
    for number in range(2, RUNS + 1):
        result, log = run_once(scenario, tmp_path / f"run-{number}")
        assert outcome(result) == outcome(first_result), f"run {number} gave a different result"
        assert without_times(log) == without_times(first_log), f"run {number} wrote a different decision log"


def test_only_the_clock_times_are_left_out_of_the_comparison(tmp_path):
    """Guard for the test above: every other field of every record is compared."""
    _, log = run_once(SCENARIOS[CASE], tmp_path)
    removed = {key for record in log for key in record} - {key for record in without_times(log) for key in record}
    assert removed == {"at", "seconds_used"}


@pytest.mark.parametrize("scenario_id", sorted(SCENARIOS))
def test_every_scenario_three_times_gives_the_identical_result_and_log(scenario_id, tmp_path):
    scenario = SCENARIOS[scenario_id]
    runs = [run_once(scenario, tmp_path / f"run-{n}") for n in range(3)]
    first_result, first_log = runs[0]
    for result, log in runs[1:]:
        assert outcome(result) == outcome(first_result)
        assert without_times(log) == without_times(first_log)
