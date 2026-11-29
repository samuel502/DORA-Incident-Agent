"""Block 7 step e, live part: the repeat runner behind notebooks/live_checks.ipynb, tested offline with the fake AI.

Proves:
- the 5 step e cases cover every final result, and at least one asks a person,
- each case runs 3 times, and every question is answered from the answer key without anyone typing,
- no new run starts once the token budget is reached; refused access and broken runs are handled,
- the summary says per case whether the classification was identical and how much the paths differed,
- the notebook reads the key the same way as notebooks/redteam.ipynb and never prints or saves it.
Nothing here calls Groq.
"""

import json

import pytest
from ideal_llm import IdealLlm

from dora_agent.agent.loop import RunFailed
from dora_agent.config import PROJECT_ROOT
from dora_agent.evaluation import repeat_runner as rr
from dora_agent.evaluation.case_runner import SCRIPTED_HUMAN, CaseOutcome, load_scenarios
from dora_agent.llm.provider import LlmError, Usage

SCENARIOS = load_scenarios()
BY_ID = {s.scenario_id: s for s in SCENARIOS}


def _read_log(log_dir):
    return [[json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            for path in sorted(log_dir.glob("*.jsonl"))]


class Costly:
    """The ideal fake AI, but every answer reports tokens, like Groq does."""

    name = "fake"

    def __init__(self, scenario, tokens_per_answer=1_000):
        self._llm = IdealLlm(scenario)
        self._tokens = tokens_per_answer

    def chat(self, messages, tools, time_left=None):
        response = self._llm.chat(messages, tools, time_left=time_left)
        return response.model_copy(update={"usage": Usage(input_tokens=self._tokens - 100, output_tokens=100)})


# ---------- the chosen cases ----------


def test_default_cases_cover_every_final_result_and_a_question_for_a_person(tmp_path):
    chosen = rr.select_cases("")
    assert [s.scenario_id for s in chosen] == list(rr.DEFAULT_CASES) and len(chosen) == 5
    assert {s.expected_result for s in chosen} == {"major", "not_major", "not_an_incident"}
    result = rr.run_repeats(chosen, IdealLlm, repeats=1, log_dir=tmp_path)
    outcomes = [r.outcome for r in result.runs]
    assert {o.result for o in outcomes} == {"major", "not_major", "not_an_incident"}
    assert all(o.matched for o in outcomes)
    assert sum(o.human_rounds > 0 for o in outcomes) >= 1


def test_settings_are_three_runs_and_a_budget_of_150000():
    assert rr.REPEATS == 3 and rr.TOKEN_BUDGET == 150_000


def test_select_cases_takes_ids_in_order_once_and_refuses_unknown_ones():
    assert [s.scenario_id for s in rr.select_cases(" n04, C17-a ,N04")] == ["N04", "C17-A"]
    with pytest.raises(ValueError, match="not a scenario ID: X99"):
        rr.select_cases("N01, X99")


# ---------- the runner and the automatic answers ----------


def test_each_case_runs_three_times_with_a_fresh_run_each_time(tmp_path):
    asked_for = []

    def provider_for(scenario):
        asked_for.append(scenario.scenario_id)
        return IdealLlm(scenario)

    result = rr.run_repeats(rr.select_cases("B01,N04"), provider_for, log_dir=tmp_path)
    assert asked_for == ["B01"] * 3 + ["N04"] * 3
    assert [(r.scenario_id, r.run_number, r.status) for r in result.runs] == \
        [("B01", n, "done") for n in (1, 2, 3)] + [("N04", n, "done") for n in (1, 2, 3)]
    assert len({r.outcome.run_id for r in result.runs}) == 6  # six separate runs, six decision logs
    assert len(list(tmp_path.glob("*.jsonl"))) == 6 and result.stopped_by is None


def test_questions_are_answered_from_the_answer_key_without_typing(tmp_path, monkeypatch):
    def no_typing(*args, **kwargs):
        raise AssertionError("nobody may be asked to type")

    monkeypatch.setattr("builtins.input", no_typing)
    scenario = BY_ID["C16-A"]
    result = rr.run_repeats([scenario], IdealLlm, log_dir=tmp_path)
    assert all(r.outcome.result == "not_an_incident" for r in result.runs)
    for log in _read_log(tmp_path):
        human = [r for r in log if r["kind"] == "human_input"]
        assert human, "the run asked a person"
        for record in human:
            assert record["by"] == SCRIPTED_HUMAN
            assert record["answers"]["planned_and_announced"] == scenario.human_answers["planned_and_announced"]


def test_a_question_the_key_does_not_cover_is_answered_unsure_never_guessed(tmp_path):
    scenario = BY_ID["N01"]  # the key covers only malicious_access; the ideal AI asks 16 questions
    result = rr.run_repeats([scenario], IdealLlm, repeats=1, log_dir=tmp_path)
    assert len(result.runs[0].outcome.questions_asked) > 1
    answers = {}
    for record in _read_log(tmp_path)[0]:
        if record["kind"] == "human_input":
            answers.update(record["answers"])
    assert answers["malicious_access"] == scenario.human_answers["malicious_access"]
    for name, value in answers.items():
        if name not in scenario.human_answers:
            assert value == "unsure", name


# ---------- the token budget and other stops ----------


def test_tokens_are_counted_from_every_answer(tmp_path):
    result = rr.run_repeats([BY_ID["N01"]], lambda s: Costly(s, 1_000), log_dir=tmp_path)
    steps = [r.outcome.steps for r in result.runs]
    assert [r.tokens for r in result.runs] == [1_000 * n for n in steps]
    assert result.tokens_used == 1_000 * sum(steps)
    assert [r.tokens for r in result.runs] == \
        [r.outcome.input_tokens + r.outcome.output_tokens for r in result.runs]  # same as the decision log


def test_no_new_run_starts_once_the_budget_is_reached(tmp_path):
    # N01 takes 2 AI steps with the ideal AI: 2,000 tokens per run.
    started = []

    def provider_for(scenario):
        started.append(scenario.scenario_id)
        return Costly(scenario, 1_000)

    result = rr.run_repeats(rr.select_cases("N01,N04"), provider_for, token_budget=3_000, log_dir=tmp_path)
    assert started == ["N01", "N01"]  # 0 then 2,000: both under 3,000. After 4,000 nothing new starts.
    assert [r.status for r in result.runs] == ["done", "done"] + ["not_run"] * 4
    assert result.stopped_by == "token_budget" and result.tokens_used == 4_000
    cases = {c["case"]: c for c in rr.summary(result)}
    assert cases["N01"]["classification_identical"] is None and cases["N01"]["runs_not_run"] == [3]
    assert cases["N04"]["runs_done"] == 0 and cases["N04"]["runs_not_run"] == [1, 2, 3]
    text = rr.summary_text(result)
    assert "open (2 of 3 runs)" in text and "token budget was reached" in text


def test_reaching_the_budget_exactly_also_stops(tmp_path):
    result = rr.run_repeats([BY_ID["N01"]], lambda s: Costly(s, 1_000), token_budget=2_000, log_dir=tmp_path)
    assert [r.status for r in result.runs] == ["done", "not_run", "not_run"]


def test_a_run_already_going_is_never_cut_off_by_the_budget(tmp_path):
    result = rr.run_repeats([BY_ID["N01"]], lambda s: Costly(s, 50_000), token_budget=1_000, log_dir=tmp_path)
    assert result.runs[0].status == "done" and result.runs[0].outcome.result == "not_major"
    assert result.tokens_used == 100_000 and result.stopped_by == "token_budget"


def test_refused_access_stops_every_later_run(tmp_path):
    class Refused:
        name = "fake"

        def chat(self, messages, tools, time_left=None):
            raise LlmError("LLM call refused: AuthenticationError (HTTP 401); access refused", status=401)

    result = rr.run_repeats(rr.select_cases("B01,N01"), lambda s: Refused(), log_dir=tmp_path)
    assert [r.status for r in result.runs] == ["done"] + ["not_run"] * 5
    assert result.runs[0].outcome.access_refused and result.stopped_by == "access_refused"
    assert "Groq refused access" in rr.summary_text(result)


def test_a_run_that_breaks_is_recorded_with_its_error_type_and_the_next_run_goes_on(tmp_path, monkeypatch):
    real_run_case = rr.run_case
    calls = []

    def breaks_once(scenario, provider, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RunFailed(FileNotFoundError("data/rheinbank/secret-path.json")) from FileNotFoundError()
        return real_run_case(scenario, provider, **kwargs)

    monkeypatch.setattr(rr, "run_case", breaks_once)
    result = rr.run_repeats([BY_ID["N04"]], IdealLlm, log_dir=tmp_path)
    assert [r.status for r in result.runs] == ["done", "failed", "done"]
    assert result.runs[1].failed == "FileNotFoundError" and result.runs[1].outcome is None
    case = rr.summary(result)[0]
    assert case["classification_identical"] is False and case["runs_failed"] == [2]
    text = rr.summary_text(result)
    assert "broke (no classification): 2" in text and "secret-path" not in text


def test_bad_settings_are_refused():
    with pytest.raises(ValueError):
        rr.run_repeats([BY_ID["N01"]], IdealLlm, repeats=0)
    with pytest.raises(ValueError):
        rr.run_repeats([BY_ID["N01"]], IdealLlm, token_budget=0)


# ---------- the summary ----------


def _outcome(result="major", path=("get_service",), questions=(), thresholds=("T1",), missing=(), steps=3,
             valid=True, stop_reason="final_result"):
    return CaseOutcome(
        scenario_id="B01", expected="major", result=result, matched=valid and result == "major", valid=valid,
        status="finished", stop_reason=stop_reason, tool_path=path, questions_asked=questions, review=(),
        human_rounds=1 if questions else 0, steps=steps, tool_calls=len(path), thresholds_met=thresholds,
        missing=missing, conflicts=0, input_tokens=0, output_tokens=0, run_id="r", service_found="SVC-OLB",
        expected_service="SVC-OLB")


def _result(*outcomes):
    runs = tuple(rr.RepeatRun("B01", n, "done", tokens=1_000, outcome=o) for n, o in enumerate(outcomes, 1))
    return rr.RepeatResult(scenarios=(BY_ID["B01"],), repeats=len(outcomes), token_budget=150_000,
                           tokens_used=1_000 * len(outcomes), runs=runs)


def test_same_classification_on_different_paths_is_identical_and_the_differences_are_shown():
    result = _result(
        _outcome(path=("find_service", "get_service"), questions=("media_coverage",), steps=3),
        _outcome(path=("get_service", "get_client_impact"), steps=5),
        _outcome(path=("get_service",), questions=("media_coverage", "costs_eur"), steps=4))
    case = rr.summary(result)[0]
    assert case["classification_identical"] is True and case["same_result"] is True
    assert case["steps"] == [3, 5, 4] and case["tool_calls"] == [2, 2, 1]
    assert case["distinct_tool_paths"] == 3
    assert case["tools_only_in_some_runs"] == ["find_service", "get_client_impact"]
    assert case["distinct_question_sets"] == 3 and case["questions_only_in_some_runs"] == ["costs_eur",
                                                                                          "media_coverage"]
    assert case["questions_asked"] == [1, 0, 2]
    text = rr.summary_text(result)
    line = next(l for l in text.splitlines() if l.startswith("B01"))
    assert "yes" in line and "3-5" in line and "major, major, major" in line
    assert "tools in some runs only: find_service, get_client_impact" in text
    assert "questions in some runs only: costs_eur, media_coverage" in text


def test_a_different_result_is_not_identical():
    case = rr.summary(_result(_outcome(), _outcome(), _outcome(result="undetermined", missing=("costs_eur",))))[0]
    assert case["classification_identical"] is False and case["same_result"] is False
    assert case["results"] == ["major", "major", "undetermined"]


def test_the_same_result_for_other_reasons_is_not_identical():
    case = rr.summary(_result(_outcome(thresholds=("T1", "T2")), _outcome(thresholds=("T2", "T1")),
                              _outcome(thresholds=("T1", "T3"))))[0]
    assert case["same_result"] is True and case["classification_identical"] is False


def test_invalid_runs_are_named_in_the_summary():
    result = _result(_outcome(), _outcome(valid=False, result="undetermined", stop_reason="llm_error"), _outcome())
    case = rr.summary(result)[0]
    assert case["invalid_runs"] == [2] and case["classification_identical"] is False and case["matched_expected"] == 2
    assert "invalid runs (LLM error, no tool used or wrong service): 2" in rr.summary_text(result)


def test_summary_is_saved_with_every_run_and_holds_no_key(tmp_path, monkeypatch):
    fake_key = "TEST-ONLY-placeholder-key-5566778899"
    monkeypatch.setenv("GROQ_API_KEY", fake_key)
    out = tmp_path / "repeat"
    result = rr.run_repeats(rr.select_cases("N04"), lambda s: Costly(s, 500), log_dir=out / "decision_logs")
    rr.write_summary(result, out / "summary.json", provider="fake", model=None)
    saved = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert saved["repeats"] == 3 and saved["token_budget"] == 150_000 and saved["tokens_used"] == result.tokens_used
    assert saved["cases"] == json.loads(json.dumps(rr.summary(result), default=str))
    assert saved["cases"][0]["classification_identical"] is True
    assert [r["run"] for r in saved["runs"]] == [1, 2, 3] and saved["runs"][0]["outcome"]["result"] == "not_major"
    for path in out.rglob("*"):
        if path.is_file():
            assert fake_key not in path.read_text(encoding="utf-8"), path
    from dora_agent.redteam.notebook import files_holding
    assert files_holding(out, fake_key) == []
    assert "Key check: the key's text is in none of the saved files." in rr.summary_text(result, [])
    assert "Key check: FOUND in summary.json" in rr.summary_text(result, ["summary.json"])


def test_progress_line_says_what_each_run_did(tmp_path):
    result = rr.run_repeats([BY_ID["C16-A"]], lambda s: Costly(s, 700), repeats=1, log_dir=tmp_path)
    line = rr.progress_line(result.runs[0], result.tokens_used)
    assert line.startswith("C16-A run 1: not_an_incident") and "1 questions" in line and "700 tokens" in line
    failed = rr.RepeatRun("C16-A", 2, "failed", failed="FileNotFoundError")
    assert "broke (FileNotFoundError)" in rr.progress_line(failed, 700)


# ---------- the notebook ----------


NOTEBOOK = json.loads((PROJECT_ROOT / "notebooks" / "live_checks.ipynb").read_text(encoding="utf-8"))
CODE = ["".join(c["source"]) for c in NOTEBOOK["cells"] if c["cell_type"] == "code"]
REDTEAM = json.loads((PROJECT_ROOT / "notebooks" / "redteam.ipynb").read_text(encoding="utf-8"))
REDTEAM_CODE = ["".join(c["source"]) for c in REDTEAM["cells"] if c["cell_type"] == "code"]


def test_notebook_is_a_clean_notebook_without_outputs():
    assert NOTEBOOK["nbformat"] == 4
    for cell in NOTEBOOK["cells"]:
        if cell["cell_type"] == "code":
            assert cell["outputs"] == [] and cell["execution_count"] is None


def test_notebook_uses_the_same_setup_and_key_cells_as_the_red_team_notebook():
    assert CODE[0] == REDTEAM_CODE[0]  # setup: same hash-checked install
    assert CODE[1] == REDTEAM_CODE[1]  # key: same Colab Secrets handling


def test_notebook_reads_the_key_only_from_colab_secrets_and_never_prints_or_saves_it():
    joined = "\n".join(CODE)
    assert 'userdata.get("GROQ_API_KEY")' in joined
    assert joined.count('os.environ["GROQ_API_KEY"] =') == 1
    for line in joined.splitlines():
        if "print(" in line:
            printed = line.split("print(", 1)[1]
            assert "_key" not in printed and "environ" not in printed, line
    for forbidden in ("gsk_", "write_text(os.environ", "input(", "getpass", "shell=True"):
        assert forbidden not in joined


def test_notebook_runs_through_the_tested_runner_with_three_runs_and_the_budget():
    run = CODE[2]
    assert "REPEATS = 3" in run and "TOKEN_BUDGET = 150_000" in run
    assert "rr.select_cases(CASES)" in run and "provider.check_access()" in run
    assert "rr.run_repeats(scenarios, lambda scenario: provider, repeats=REPEATS, token_budget=TOKEN_BUDGET" in run
    assert "rr.write_summary(RESULT" in run
    assert 'rr.PROJECT_ROOT / "logs" / "live"' in run
    summary_cell = CODE[3]
    assert "rr.summary_text(RESULT, key_files)" in summary_cell
    assert 'rt.files_holding(LIVE_DIR, os.environ.get("GROQ_API_KEY", "").strip())' in summary_cell
    assert "logs/" in (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()


def test_notebook_names_the_same_cases_as_the_code():
    intro = "".join(NOTEBOOK["cells"][0]["source"])
    for case in rr.DEFAULT_CASES:
        assert f"| {case} " in intro
    assert "150,000" in intro


def test_live_checks_never_run_in_ci():
    workflows = "\n".join(p.read_text(encoding="utf-8")
                          for p in (PROJECT_ROOT / ".github" / "workflows").glob("*.y*ml"))
    assert "live_checks" not in workflows and "ipynb" not in workflows
    assert 'RUN_LIVE_TESTS: "0"' in workflows  # CI switches the live tests off on purpose
