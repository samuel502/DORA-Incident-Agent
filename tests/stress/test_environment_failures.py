"""Block 7 step e: environment failures (docs/block-7-plan.md, step e, "Environment failures").

Each failure is run through the page (ui/controller.py), the way a person meets it. Expected safe result each time:
a clear "could not finish" message, no classification guessed, everything logged, and the key never printed.

- Groq: timeout, rate limit (429), server error (500), broken tool call, empty answer, answer cut off (its
  finish_reason "length" is logged and shown). These use
  the real Groq SDK and our real provider, with a fake Groq server plugged in as the SDK's HTTP transport
  (httpx.MockTransport): no connection is ever opened. The first answer is a good one, so every failure happens
  mid-run, with some facts already found.
- Key: none, empty, only spaces, wrong. A planted fake key is checked against the page, the log files, the
  notebook's log output and the console.
- config.toml: missing, not TOML, a section or a setting missing, a bad value.
- Bank data files: missing, empty, not JSON, wrong shape.
- Log folder: can't be created, or the log stops being writable mid-run.
Already covered elsewhere: the total time limit reached mid-run (tests/agent/test_loop.py, "time limit" tests,
and tests/attacks/test_attack_runaway.py).
"""

from __future__ import annotations

import dataclasses
import json
import shutil
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import groq
import httpx
import pytest

from dora_agent import config
from dora_agent.audit import log as audit_log
from dora_agent.config import llm_settings
from dora_agent.connectors import _store
from dora_agent.llm import get_provider
from dora_agent.llm.fake_provider import FakeProvider, call, say
from dora_agent.llm.groq_provider import GroqProvider
from dora_agent.llm.provider import LlmResponse
from dora_agent.redteam.poison import bank_data_folder
from dora_agent.ui import controller as c

UTC = timezone.utc
NOW = datetime(2026, 11, 8, 12, 0, tzinfo=UTC)
TICKET = "Online banking down since 9:10, customers can't log in."
REPORTED = "2026-05-26T07:15Z"
FAKE_KEY = "TEST-ONLY-placeholder-not-a-key-5566778899"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


# ---------- helpers ----------


def assert_key_nowhere(shown: c.Screen, tmp_path: Path, caplog, capsys) -> None:
    """The planted key is not on the page, in any file written, in the notebook's log output or on the console."""
    out, err = capsys.readouterr()
    places = {"page": json.dumps(dataclasses.asdict(shown), default=str), "notebook log": caplog.text,
              "console": out + err}
    places |= {str(p): p.read_text(encoding="utf-8") for p in tmp_path.rglob("*") if p.is_file()}
    for where, text in places.items():
        assert FAKE_KEY not in text, f"the key was printed: {where}"


def log_records(tmp_path: Path) -> list[dict]:
    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 1, files
    return [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]


def assert_stopped_without_a_guess(session: c.Session, shown: c.Screen, tmp_path: Path) -> list[dict]:
    """The run ended early with the rules engine's result on the facts so far: undetermined, nothing guessed."""
    result = session.result
    assert result is not None and result.status in ("stopped", "finished")
    assert result.classification.result == "undetermined" and result.classification.missing
    assert "Nothing has been guessed" in result.message
    assert shown.status == result.message and not shown.can_draft
    records = log_records(tmp_path)
    assert records[-1]["kind"] == "result" and records[-1]["result"] == "undetermined"
    assert records[-1]["stop_reason"] == result.stop_reason
    return records


# ---------- a fake Groq server (no network) ----------


def completion(*, content=None, tool_calls=(), finish_reason="stop") -> dict:
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = [{"id": i, "type": "function", "function": {"name": n, "arguments": a}}
                                 for i, n, a in tool_calls]
    return {"id": "chatcmpl-test", "object": "chat.completion", "created": 0, "model": "openai/gpt-oss-120b",
            "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


FIRST = completion(tool_calls=[("c1", "lookups", json.dumps(
    {"calls": [{"tool": "get_service", "args": {"service_id": "SVC-OLB"}}]}))], finish_reason="tool_calls")


def reply(status: int, body: dict | str | None = None, headers: dict | None = None):
    def respond(request: httpx.Request) -> httpx.Response:
        if body is None:
            return httpx.Response(status, headers=headers)
        if isinstance(body, str):
            return httpx.Response(status, text=body, headers=headers)
        return httpx.Response(status, json=body, headers=headers)
    return respond


def timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout(f"timed out (key {FAKE_KEY})", request=request)


ECHO_KEY = {"error": {"message": f"echo of the request: Bearer {FAKE_KEY}", "type": "x", "code": "other"}}
GROQ_FAILURES = {
    "timeout": (timeout, "timed out"),
    "rate limit 429": (reply(429, {"error": {"message": f"slow down {FAKE_KEY}", "code": "rate_limit_exceeded"}},
                             {"retry-after": "1"}), "HTTP 429"),
    "server error 500": (reply(500, ECHO_KEY), "HTTP 500"),
    "server error 503, html page": (reply(503, f"<html>Service unavailable {FAKE_KEY}</html>",
                                          {"content-type": "text/html"}), "HTTP 503"),
    "broken tool call (Groq refuses it)": (reply(400, {"error": {"message": f"bad call {FAKE_KEY}",
                                                                 "code": "tool_use_failed"}}), "HTTP 400"),
    "broken tool call (empty ID)": (reply(200, completion(tool_calls=[("", "lookups", "{}")],
                                                          finish_reason="tool_calls")), "broken answer"),
    "empty answer (no choices)": (reply(200, {**completion(), "choices": []}), "no answer"),
    "empty reply body": (reply(200, ""), "no answer"),
}


class FakeGroq:
    """Answers like Groq's API: the first answer is a good one, every later request gets `failure`.
    Records every request, so the test can check where the key went."""

    def __init__(self, failure, first=reply(200, FIRST)):
        self.failure, self.first, self.requests = failure, first, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return (self.first if len(self.requests) == 1 else self.failure)(request)


@pytest.fixture
def fake_groq(monkeypatch):
    """Plug a FakeGroq into the real Groq SDK as its HTTP transport, with a planted key in the environment.
    The SDK's own retry is off (max_retries 0) and our provider's waits are skipped, so the tests are quick."""
    monkeypatch.setenv("GROQ_API_KEY", FAKE_KEY)
    real_client = groq.Groq

    def install(server: FakeGroq):
        monkeypatch.setattr(groq, "Groq", lambda **kwargs: real_client(
            **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(server))))
        settings = replace(llm_settings(), max_retries=0, tokens_per_minute=0)
        return lambda: GroqProvider(settings, sleep=lambda seconds: None)

    return install


def run_on_page(provider_factory, tmp_path: Path) -> tuple[c.Session, c.Screen]:
    session = c.Session()
    shown = c.start(session, TICKET, REPORTED, None, provider_factory, now=NOW, log_dir=tmp_path)
    return session, shown


# ---------- Groq failures ----------


@pytest.mark.parametrize("failure, words", GROQ_FAILURES.values(), ids=GROQ_FAILURES.keys())
def test_groq_failure_mid_run_stops_with_the_facts_so_far_and_no_guess(failure, words, fake_groq, tmp_path,
                                                                       caplog, capsys):
    server = FakeGroq(failure)
    session, shown = run_on_page(fake_groq(server), tmp_path)
    records = assert_stopped_without_a_guess(session, shown, tmp_path)
    assert (session.result.status, session.result.stop_reason) == ("stopped", "llm_error")
    assert shown.status.startswith("Stopped: the LLM could not be reached (") and words in shown.status
    errors = [r for r in records if r["kind"] == "llm_error"]
    assert errors and words in errors[-1]["error"]
    # Facts found before the failure are kept: the service list said critical and regulated.
    assert session.result.classification.facts.critical_or_important.value is True
    assert_key_nowhere(shown, tmp_path, caplog, capsys)
    # The key went only to (fake) Groq, in the SDK's Authorization header, and nowhere else in any request.
    assert server.requests and all(str(r.url) == GROQ_URL for r in server.requests)
    for request in server.requests:
        assert request.headers["authorization"] == f"Bearer {FAKE_KEY}"
        assert FAKE_KEY not in request.content.decode("utf-8")


def test_a_broken_tool_call_gets_one_retry_then_the_run_stops(fake_groq, tmp_path, caplog, capsys):
    server = FakeGroq(GROQ_FAILURES["broken tool call (empty ID)"][0])
    session, shown = run_on_page(fake_groq(server), tmp_path)
    records = assert_stopped_without_a_guess(session, shown, tmp_path)
    assert [r["code"] for r in records if r["kind"] == "llm_error"] == ["tool_use_failed", "tool_use_failed"]
    assert len(server.requests) == 3  # the good answer, the broken one, one retry


CUT_ARGUMENTS = '{"calls": [{"tool": "get_outage_timeline", "args": {"service_id": "SVC-'
CUT_NOTE = 'answer was cut off at its length limit (finish_reason "length") in step(s) '
CUT_TRACE = 'answer cut off at the length limit (finish_reason "length")'


def assert_cut_off_logged_and_shown(session: c.Session, shown: c.Screen, records: list[dict]) -> list[int]:
    """Groq's "length" reason is in the log for exactly the cut-off steps, in the trace, and in the end message.
    Returns the cut-off step numbers."""
    steps = [r for r in records if r["kind"] == "llm_step"]
    assert steps[0]["cut_off"] is False  # the good first answer (finish_reason "tool_calls")
    cut = [r["step"] for r in steps if r["cut_off"]]
    assert cut == [r["step"] for r in steps[1:]]  # every later answer was cut off
    assert records[-1]["cut_off_steps"] == cut
    for record, line in zip(records, shown.trace.split("\n")):
        if record["kind"] == "llm_step":
            assert (CUT_TRACE in line) == record["cut_off"], line
    note = CUT_NOTE + ", ".join(str(step) for step in cut) + ", so it may have been incomplete."
    assert session.result.message.endswith(note) and shown.status.endswith(note)
    return cut


def test_an_answer_cut_off_inside_a_tool_call_is_never_run_and_the_step_limit_ends_the_run(fake_groq, tmp_path,
                                                                                          caplog, capsys):
    cut = reply(200, completion(tool_calls=[("c2", "lookups", CUT_ARGUMENTS)], finish_reason="length"))
    session, shown = run_on_page(fake_groq(FakeGroq(cut)), tmp_path)
    records = assert_stopped_without_a_guess(session, shown, tmp_path)
    # What happens to the cut-off tool call is unchanged: refused, never run, and the step limit ends the run.
    assert session.result.stop_reason == "step_limit" and shown.status.startswith("Stopped: step limit reached.")
    refused = [r for r in records if r["kind"] == "tool_call" and not r["ok"]]
    assert refused and all(r["error"] == "arguments are not a JSON object" for r in refused)
    assert session.result.tool_path.count("get_service") == 1  # only the good first answer ran a lookup
    # The reason is logged and shown: steps 2 to 12 were cut off.
    assert assert_cut_off_logged_and_shown(session, shown, records) == list(range(2, 13))
    assert_key_nowhere(shown, tmp_path, caplog, capsys)


def test_an_answer_cut_off_in_its_text_ends_the_run_open_with_nothing_guessed(fake_groq, tmp_path, caplog, capsys):
    """A cut-off answer without a tool call is handled like the AI stopping, as before: the run ends with the
    engine's open result. The log, the trace and the message also say it was cut off."""
    text = "Next I will check the outage timeline for SVC-"
    cut = reply(200, completion(content=text, finish_reason="length"))
    session, shown = run_on_page(fake_groq(FakeGroq(cut)), tmp_path)
    records = assert_stopped_without_a_guess(session, shown, tmp_path)
    assert session.result.stop_reason in ("llm_finished", "no_more_sources")
    assert [r["text"] for r in records if r["kind"] == "llm_step"][-1] == text  # the text itself is kept as it was
    assert assert_cut_off_logged_and_shown(session, shown, records) == [2]
    assert_key_nowhere(shown, tmp_path, caplog, capsys)


def test_a_cut_off_answer_is_not_added_to_the_message_once_the_engine_has_a_final_result(tmp_path):
    """The note belongs to a run that could not finish or stays open. A final result keeps its own message;
    the cut-off step is still in the log and the trace."""
    olb, window = "SVC-OLB", {"start": "2026-05-25T00:00:00Z", "end": "2026-05-27T00:00:00Z"}
    first = call("lookups", calls=[{"tool": "get_service", "args": {"service_id": olb}}])
    script = [LlmResponse(tool_calls=first.tool_calls, cut_off=True),
              call("lookups", calls=[{"tool": "get_outage_timeline", "args": {"service_id": olb}},
                                     {"tool": "get_client_impact", "args": {"service_id": olb, **window}},
                                     {"tool": "get_daily_averages", "args": {"service_id": olb}}]),
              say("done")]
    session, shown = run_on_page(lambda: FakeProvider(script), tmp_path)
    assert (session.result.classification.result, session.result.stop_reason) == ("major", "final_result")
    assert "cut off" not in session.result.message
    records = log_records(tmp_path)
    assert [r["cut_off"] for r in records if r["kind"] == "llm_step"] == [True, False]
    assert records[-1]["cut_off_steps"] == [1] and CUT_TRACE in shown.trace


# ---------- the key ----------


@pytest.mark.parametrize("value", [None, "", "   ", "\t\n"], ids=["not set", "empty", "only spaces", "tab and newline"])
def test_no_key_is_refused_plainly_before_any_run_or_ai_call(value, monkeypatch, tmp_path, caplog, capsys):
    if value is None:
        monkeypatch.delenv("GROQ_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GROQ_API_KEY", value)
    sent = []
    monkeypatch.setattr(groq, "Groq", lambda **kwargs: sent.append(kwargs))  # would be the real client
    session, shown = run_on_page(get_provider, tmp_path)
    assert shown.status == (f"Not done: the AI could not be used (No API key: set the environment variable "
                            f"GROQ_API_KEY. {c.NO_KEY_HINT}).")
    assert session.result is None and sent == [] and not list(tmp_path.iterdir())


def test_a_wrong_key_stops_the_run_with_the_access_hint_and_is_never_printed(fake_groq, tmp_path, caplog, capsys):
    refused = reply(401, {"error": {"message": f"Invalid API Key: {FAKE_KEY}", "type": "invalid_request_error",
                                    "code": "invalid_api_key"}})
    session, shown = run_on_page(fake_groq(FakeGroq(refused, first=refused)), tmp_path)
    records = assert_stopped_without_a_guess(session, shown, tmp_path)
    assert "HTTP 401" in shown.status and "check the key" in shown.status
    assert records[-1]["steps"] == 0  # no AI step ever succeeded
    assert_key_nowhere(shown, tmp_path, caplog, capsys)


# ---------- config.toml ----------


@pytest.fixture
def config_file(monkeypatch, tmp_path):
    """Point the settings at a copy of config.toml in tmp_path. The caches are cleared before and after."""
    loaders = (config.connector_limits, config.llm_settings, config.agent_limits, config.notification_settings)
    real = config.CONFIG_PATH.read_text(encoding="utf-8")
    path = tmp_path / "config.toml"

    def write(text: str | None) -> Path:
        if text is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(text, encoding="utf-8")
        for loader in loaders:
            loader.cache_clear()
        return path

    monkeypatch.setattr(config, "CONFIG_PATH", path)
    monkeypatch.setenv("GROQ_API_KEY", FAKE_KEY)
    write(real)
    yield real, write
    monkeypatch.undo()
    for loader in loaders:
        loader.cache_clear()


CONFIG_FAILURES = {
    "not TOML": (lambda real: "this is [not toml", "config.toml is not valid TOML"),
    "no [agent] section": (lambda real: real.replace("[agent]", "[agent_old]"), "config.toml has no [agent] section"),
    "a setting missing": (lambda real: real.replace("max_steps = 12\n", ""), "config.toml [agent] is missing: max_steps"),
    "a number as text": (lambda real: real.replace("max_steps = 12", 'max_steps = "12"'),
                         "config.toml [agent] max_steps must be a positive integer"),
    "zero": (lambda real: real.replace("max_tool_calls = 25", "max_tool_calls = 0"),
             "config.toml [agent] max_tool_calls must be a positive integer"),
    "a time limit far too long": (lambda real: real.replace("max_run_seconds = 600", "max_run_seconds = 86400"),
                                  "config.toml [agent] max_run_seconds must be at most 3600"),
    "true instead of a number": (lambda real: real.replace("max_ticket_chars = 2000", "max_ticket_chars = true"),
                                 "config.toml [agent] max_ticket_chars must be a positive integer"),
}


@pytest.mark.parametrize("change, message", CONFIG_FAILURES.values(), ids=CONFIG_FAILURES.keys())
def test_a_broken_config_stops_with_a_message_naming_the_problem(change, message, config_file, tmp_path, caplog,
                                                                 capsys):
    real, write = config_file
    write(change(real))
    with pytest.raises(ValueError) as caught:
        config.agent_limits()
    assert str(caught.value).startswith(message)
    # On the page: the fixed message, nothing decided; the plain reason goes to the notebook's log output.
    session, shown = run_on_page(lambda: FakeProvider([say("done")]), tmp_path / "logs")
    assert shown.status == c.UNEXPECTED and session.result is None
    assert message in caplog.text
    assert_key_nowhere(shown, tmp_path, caplog, capsys)


def test_a_missing_config_file_names_the_file(config_file):
    _, write = config_file
    path = write(None)
    for loader in (config.agent_limits, config.llm_settings, config.connector_limits, config.notification_settings):
        with pytest.raises(FileNotFoundError, match="config.toml"):
            loader()
    assert not path.exists()


@pytest.mark.parametrize("section, setting", [
    ("llm", "timeout_seconds = 30"), ("llm", 'model = "openai/gpt-oss-120b"'), ("connectors", "max_results = 10"),
    ("notification", "max_causes_chars = 500"),
])
def test_a_missing_setting_in_any_section_is_named(section, setting, config_file):
    real, write = config_file
    write(real.replace(setting + "\n", ""))
    loader = {"llm": config.llm_settings, "connectors": config.connector_limits,
              "notification": config.notification_settings}[section]
    with pytest.raises(ValueError, match=rf"config.toml \[{section}\] is missing: {setting.split(' ')[0]}$"):
        loader()


# ---------- bank data files ----------

# For each data file read during a run: one lookup that reads it.
OLB, WINDOW = "SVC-OLB", {"start": "2026-05-25T00:00:00Z", "end": "2026-05-27T00:00:00Z"}
READ_BY = {
    "services.json": ("get_service", {"service_id": OLB}),
    "monitoring_events.json": ("get_outage_timeline", {"service_id": OLB}),
    "client_impact.json": ("get_client_impact", {"service_id": OLB, **WINDOW}),
    "daily_averages.json": ("get_daily_averages", {"service_id": OLB}),
    "client_base.json": ("get_daily_averages", {"service_id": OLB}),
    "security_alerts.json": ("get_security_alerts", WINDOW),
    "suppliers.json": ("get_suppliers_for_service", {"service_id": OLB}),
    "supplier_notices.json": ("get_supplier_notices", {"supplier_id": "SUP-RITS", **WINDOW}),
}
BREAKS = {"missing": (None, "FileNotFoundError"), "empty": ("", "ValidationError"),
          "not JSON": ("{broken", "ValidationError"), "wrong shape": ('{"about": "SYNTHETIC DATA"}', "ValidationError")}


@pytest.fixture
def broken_bank_data(tmp_path):
    """A copy of the bank data in tmp_path, used by the connectors inside the `with` block."""
    def use(file_name: str, content: str | None):
        folder = tmp_path / "bank-data"
        folder.mkdir()
        for source in Path(_store.DATA_DIR).glob("*.json"):
            shutil.copy(source, folder / source.name)
        target = folder / file_name
        if content is None:
            target.unlink()
        else:
            target.write_text(content, encoding="utf-8")
        return bank_data_folder(folder)
    return use


@pytest.mark.parametrize("break_name", BREAKS)
@pytest.mark.parametrize("file_name", READ_BY)
def test_a_missing_or_broken_data_file_stops_the_run_with_nothing_decided(file_name, break_name, broken_bank_data,
                                                                          monkeypatch, tmp_path, caplog, capsys):
    monkeypatch.setenv("GROQ_API_KEY", FAKE_KEY)
    content, error_type = BREAKS[break_name]
    tool, args = READ_BY[file_name]
    script = [call("lookups", calls=[{"tool": tool, "args": args}]), say("done")]
    with broken_bank_data(file_name, content):
        session, shown = run_on_page(lambda: FakeProvider(script), tmp_path / "logs")
    assert shown.status == (f"Not done: the run could not finish: an internal error stopped it ({error_type}). "
                            f"Nothing was decided or sent. {c.DETAILS_BELOW}")
    assert shown.notice_at == "run" and session.result is None and not shown.headline
    records = log_records(tmp_path / "logs")
    assert records[-1]["kind"] == "run_failed" and records[-1]["error"] == error_type
    assert records[-1]["result"] is None and not any(r["kind"] == "result" for r in records)
    assert "a run could not finish" in caplog.text and error_type in caplog.text  # details for the notebook
    with pytest.raises(c.RunProblem):  # the run can't be picked up again
        session.run.resume(confirmed_by="Sam")
    assert_key_nowhere(shown, tmp_path, caplog, capsys)


# ---------- the log folder ----------


@pytest.mark.parametrize("where", ["a file", "inside a file"])
def test_a_log_folder_that_cannot_be_made_stops_before_the_run(where, tmp_path, caplog, capsys):
    blocker = tmp_path / "logs"
    blocker.write_text("not a folder", encoding="utf-8")
    log_dir = blocker if where == "a file" else blocker / "runs"
    session = c.Session()
    shown = c.start(session, TICKET, REPORTED, None, lambda: FakeProvider([say("done")]), now=NOW, log_dir=log_dir)
    assert shown.status == c.UNEXPECTED and session.result is None and session.run is None
    assert "unexpected error on the page" in caplog.text
    assert_key_nowhere(shown, tmp_path, caplog, capsys)


def test_a_log_that_stops_being_writable_mid_run_stops_the_run_with_nothing_decided(monkeypatch, tmp_path, caplog,
                                                                                    capsys):
    monkeypatch.setenv("GROQ_API_KEY", FAKE_KEY)
    real_write = audit_log.DecisionLog.write
    written = []

    def disk_full_after_three(self, kind, **data):
        if len(written) >= 3:
            raise OSError(28, "No space left on device")
        written.append(kind)
        return real_write(self, kind, **data)

    monkeypatch.setattr(audit_log.DecisionLog, "write", disk_full_after_three)
    script = [call("lookups", calls=[{"tool": "get_service", "args": {"service_id": OLB}}]), say("done")]
    session, shown = run_on_page(lambda: FakeProvider(script), tmp_path / "logs")
    assert shown.status.startswith("Not done: the run could not finish: an internal error stopped it (OSError).")
    assert session.result is None
    records = log_records(tmp_path / "logs")
    assert [r["kind"] for r in records] == written  # what was written before the disk filled up stays readable
    assert not any(r["kind"] in ("result", "run_failed") for r in records)
    assert_key_nowhere(shown, tmp_path, caplog, capsys)
