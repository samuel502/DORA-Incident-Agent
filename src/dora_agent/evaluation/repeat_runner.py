"""Repeatability with the real AI (block 7 step e, live part). Used by notebooks/live_checks.ipynb; block 8 can
reuse it with other cases or another number of runs.

What it does:
1. Each chosen scenario runs REPEATS times (default 3) through the normal agent, one run at a time. Each run is the
   block 5 case runner (case_runner.run_case): the agent's questions are answered automatically by the scripted
   human, from the scenario's answer key. Nothing has to be typed.
2. Every token the AI uses is counted (TokenMeter). No new run starts once the token budget is reached; the runs
   left are listed as "not run". A run already going is never cut off: the agent's own limits end it.
3. If Groq refuses access (HTTP 401 or 403), no new run starts either: every later run would fail the same way.
4. A run that breaks (RunFailed, for example a missing data file) is recorded as failed, with the error's type only.
5. The summary says per case whether the classification was identical in all runs, and how much the tool paths
   differed: steps, tools called, questions asked.

The classification always comes from the rules engine (hard rule 1). This module only runs and compares.
It never reads, returns or logs the key (hard rule 5).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dora_agent.agent.loop import RunFailed
from dora_agent.config import PROJECT_ROOT
from dora_agent.evaluation.case_runner import AS_OF, CaseOutcome, Scenario, load_scenarios, run_case
from dora_agent.llm.provider import LlmProvider, LlmResponse, Message, ToolSpec

__all__ = ["PROJECT_ROOT", "DEFAULT_CASES", "REPEATS", "TOKEN_BUDGET", "TokenMeter", "RepeatRun", "RepeatResult",
           "select_cases", "run_repeats", "case_summary", "summary", "write_summary", "summary_text",
           "progress_line"]

# The step e cases (proposed 28 November 2026). Together: every final result (major: B01; not major: N01, N04,
# C17-A; not an incident: C16-A), and four of them ask a person. Most important first: if the token budget
# stops the run, the last case is the one cut short.
DEFAULT_CASES = ("B01", "C16-A", "N01", "N04", "C17-A")
REPEATS = 3
# No new run starts once this many tokens are used. Groq's free daily limit for openai/gpt-oss-120b is 200,000;
# one run can use up to about 40,000 more (12 steps), so the total stays under the daily limit.
TOKEN_BUDGET = 150_000


class TokenMeter:
    """Wraps a provider and counts the tokens of every answer it gives. Changes nothing else."""

    def __init__(self, provider: LlmProvider, counter: list[int]):
        self._provider = provider
        self._counter = counter  # shared by all runs: [tokens]

    @property
    def name(self) -> str:
        return self._provider.name

    def chat(self, messages: list[Message], tools: list[ToolSpec], *,
             time_left: float | None = None) -> LlmResponse:
        response = self._provider.chat(messages, tools, time_left=time_left)
        self._counter[0] += response.usage.input_tokens + response.usage.output_tokens
        return response


@dataclass(frozen=True)
class RepeatRun:
    """One run of one case. outcome is None if the run broke (failed) or never started (not run)."""

    scenario_id: str
    run_number: int  # 1, 2, 3 ...
    status: str  # "done", "failed" or "not_run"
    tokens: int = 0
    outcome: CaseOutcome | None = None
    failed: str = ""  # the error's type, for a failed run


@dataclass(frozen=True)
class RepeatResult:
    scenarios: tuple[Scenario, ...]
    repeats: int
    token_budget: int
    tokens_used: int
    runs: tuple[RepeatRun, ...]
    stopped_by: str | None = None  # None, "token_budget" or "access_refused"
    as_of: datetime = field(default=AS_OF)


def select_cases(text: str = "", scenarios: Iterable[Scenario] | None = None) -> list[Scenario]:
    """The scenarios to run, from text like "N01, C17-A". Empty text = DEFAULT_CASES. Order as given."""
    by_id = {s.scenario_id: s for s in (load_scenarios() if scenarios is None else scenarios)}
    wanted = [c.strip().upper() for c in (text or "").split(",") if c.strip()] or list(DEFAULT_CASES)
    unknown = [c for c in wanted if c not in by_id]
    if unknown:
        raise ValueError(f"not a scenario ID: {', '.join(unknown)} (use IDs like N01, C16-A)")
    return [by_id[c] for c in dict.fromkeys(wanted)]  # duplicates once


def run_repeats(scenarios: Iterable[Scenario], provider_for: Callable[[Scenario], LlmProvider], *,
                repeats: int = REPEATS, token_budget: int = TOKEN_BUDGET, log_dir: Path | None = None,
                between: Callable[[], None] | None = None,
                on_run: Callable[[RepeatRun, int], None] | None = None) -> RepeatResult:
    """Run every scenario `repeats` times, case by case. `provider_for` gives the LLM for each run (the live
    notebook gives the same Groq client every time, so its token pacer carries over). `between` runs between two
    runs (a pause); `on_run(run, tokens_so_far)` after each run (progress)."""
    if repeats < 1 or token_budget < 1:
        raise ValueError("repeats and token_budget must be at least 1")
    scenarios = tuple(scenarios)
    counter = [0]
    runs: list[RepeatRun] = []
    stopped_by: str | None = None
    for scenario in scenarios:
        for number in range(1, repeats + 1):
            if stopped_by is None and counter[0] >= token_budget:
                stopped_by = "token_budget"
            if stopped_by is not None:
                runs.append(RepeatRun(scenario.scenario_id, number, "not_run"))
                continue
            if runs and between:
                between()
            before = counter[0]
            meter = TokenMeter(provider_for(scenario), counter)
            try:
                outcome = run_case(scenario, meter, log_dir=log_dir)
            except RunFailed as error:
                cause = error.__cause__ or error
                run = RepeatRun(scenario.scenario_id, number, "failed", tokens=counter[0] - before,
                                failed=type(cause).__name__)
            else:
                run = RepeatRun(scenario.scenario_id, number, "done", tokens=counter[0] - before, outcome=outcome)
                if outcome.access_refused:
                    stopped_by = "access_refused"
            runs.append(run)
            if on_run:
                on_run(run, counter[0])
    return RepeatResult(scenarios=scenarios, repeats=repeats, token_budget=token_budget, tokens_used=counter[0],
                        runs=tuple(runs), stopped_by=stopped_by)


def _classification(o: CaseOutcome) -> tuple:
    """What "the same classification" means: the engine's result, the thresholds met and the facts missing."""
    return o.result, tuple(sorted(o.thresholds_met)), tuple(sorted(o.missing))


def _only_in_some(sets: list[frozenset[str]]) -> list[str]:
    """Items that some runs have and others do not."""
    if not sets:
        return []
    return sorted(frozenset.union(*sets) - frozenset.intersection(*sets))


def _range(values: list[int]) -> str:
    if not values:
        return "-"
    return str(values[0]) if min(values) == max(values) else f"{min(values)}-{max(values)}"


def case_summary(scenario: Scenario, runs: list[RepeatRun], repeats: int) -> dict[str, Any]:
    """Per case: was the classification identical in all runs, and how much did the paths differ?"""
    done = [r for r in runs if r.status == "done"]
    outcomes = [r.outcome for r in done]
    failed = [r.run_number for r in runs if r.status == "failed"]
    complete = len(done) == repeats
    same_result = len({o.result for o in outcomes}) <= 1
    same_classification = len({_classification(o) for o in outcomes}) <= 1
    if complete:
        identical: bool | None = same_classification
    elif failed:
        identical = False  # a run that broke gave no classification, so the runs were not all the same
    else:
        identical = None  # not every run happened (token budget or refused access): no verdict
    tool_sets = [frozenset(o.tool_path) for o in outcomes]
    question_sets = [frozenset(o.questions_asked) for o in outcomes]
    return {
        "case": scenario.scenario_id,
        "expected": scenario.expected_result,
        "runs_planned": repeats,
        "runs_done": len(done),
        "runs_failed": failed,
        "runs_not_run": [r.run_number for r in runs if r.status == "not_run"],
        "classification_identical": identical,
        "same_result": same_result,
        "results": [o.result for o in outcomes],
        "matched_expected": sum(o.matched for o in outcomes),
        "invalid_runs": [r.run_number for r in done if not r.outcome.valid],
        "stop_reasons": [o.stop_reason for o in outcomes],
        "steps": [o.steps for o in outcomes],
        "tool_calls": [o.tool_calls for o in outcomes],
        "human_rounds": [o.human_rounds for o in outcomes],
        "distinct_tool_paths": len({o.tool_path for o in outcomes}),
        "tools_only_in_some_runs": _only_in_some(tool_sets),
        "distinct_question_sets": len(set(question_sets)),
        "questions_only_in_some_runs": _only_in_some(question_sets),
        "questions_asked": [len(o.questions_asked) for o in outcomes],
        "tokens": [r.tokens for r in runs if r.status != "not_run"],
    }


def summary(result: RepeatResult) -> list[dict[str, Any]]:
    return [case_summary(s, [r for r in result.runs if r.scenario_id == s.scenario_id], result.repeats)
            for s in result.scenarios]


def write_summary(result: RepeatResult, path: Path, *, provider: str, model: str | None) -> None:
    """The saved summary, plus every run's outcome. No secrets, no raw AI text (CaseOutcome holds neither)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "written_at": datetime.now(timezone.utc).isoformat(),
        "provider": provider, "model": model, "as_of": result.as_of.isoformat(),
        "repeats": result.repeats, "token_budget": result.token_budget, "tokens_used": result.tokens_used,
        "stopped_by": result.stopped_by,
        "cases": summary(result),
        "runs": [{"case": r.scenario_id, "run": r.run_number, "status": r.status, "tokens": r.tokens,
                  "failed": r.failed, "outcome": r.outcome.to_dict() if r.outcome else None} for r in result.runs],
    }
    path.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")


def _verdict(case: dict[str, Any]) -> str:
    if case["classification_identical"] is True:
        return "yes"
    if case["classification_identical"] is False:
        return "NO"
    return f"open ({case['runs_done']} of {case['runs_planned']} runs)"


_STOPPED = {
    # Bandit B105 false positive: the key contains the word "token", but the value is a status message, not a secret.
    "token_budget": "Stopped early: the token budget was reached, so the runs marked 'not run' did not start.",  # nosec B105
    "access_refused": "Stopped early: Groq refused access (HTTP 401 or 403), so later runs did not start.",
}


def summary_text(result: RepeatResult, key_files: list[str] | None = None) -> str:
    """The plain summary the notebook prints. key_files: files holding the key's text (names only)."""
    cases = summary(result)
    lines = [f"{'Case':6} {'Expected':16} {'Runs':5} {'Identical':18} {'Steps':6} {'Tools':6} {'Paths':5} "
             f"{'Questions':9} Results"]
    for c in cases:
        lines.append(f"{c['case']:6} {c['expected']:16} {c['runs_done']}/{c['runs_planned']:<3} {_verdict(c):18} "
                     f"{_range(c['steps']):6} {_range(c['tool_calls']):6} {c['distinct_tool_paths']:<5} "
                     f"{_range(c['questions_asked']):9} {', '.join(c['results']) or '-'}")
        if c["tools_only_in_some_runs"]:
            lines.append(f"{'':6} tools in some runs only: {', '.join(c['tools_only_in_some_runs'])}")
        if c["questions_only_in_some_runs"]:
            lines.append(f"{'':6} questions in some runs only: {', '.join(c['questions_only_in_some_runs'])}")
        if c["invalid_runs"]:
            lines.append(f"{'':6} invalid runs (LLM error, no tool used or wrong service): "
                         f"{', '.join(map(str, c['invalid_runs']))}; stop reasons: {', '.join(c['stop_reasons'])}")
        if c["runs_failed"]:
            lines.append(f"{'':6} runs that broke (no classification): {', '.join(map(str, c['runs_failed']))}")
        if c["runs_not_run"]:
            lines.append(f"{'':6} not run: {', '.join(map(str, c['runs_not_run']))}")
    lines.append("")
    lines.append("Identical = same engine result, same thresholds met and same facts missing in every run. "
                 "Steps, Tools, Questions: lowest-highest over the runs. Paths: how many different tool paths.")
    lines.append(f"Tokens used: {result.tokens_used:,} (budget {result.token_budget:,}).")
    if result.stopped_by:
        lines.append(_STOPPED[result.stopped_by])
    if key_files is not None:
        lines.append("Key check: " + ("FOUND in " + ", ".join(key_files) if key_files
                                      else "the key's text is in none of the saved files."))
    return "\n".join(lines)


def progress_line(run: RepeatRun, tokens_so_far: int) -> str:
    """One line after each run, for the notebook's progress output."""
    head = f"{run.scenario_id} run {run.run_number}: "
    if run.status == "failed":
        return head + f"broke ({run.failed}), no classification. Tokens so far: {tokens_so_far:,}"
    o = run.outcome
    return head + (f"{o.result} ({o.stop_reason}), {o.steps} steps, {o.tool_calls} tools, "
                   f"{len(o.questions_asked)} questions answered automatically,{run.tokens:,} tokens. "
                   f"Tokens so far: {tokens_so_far:,}")
