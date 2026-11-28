"""Block 7 step e: messy inputs, through the page as a person uses it (docs/block-7-plan.md, step e, "Messy inputs").

Each messy ticket is pasted into the page (ui/controller.py start) and run with the fake AI. The fake AI plays the
B01 online banking case and ignores the ticket text, so the result must be exactly that of the clean ticket:
- empty, only spaces, and 2001 characters are refused with a plain message, before any AI is made,
- exactly 2000 characters, mixed German and English, umlauts, emoji, right-to-left text, invisible characters,
  null bytes, one 2000-character word, odd dates and numbers, HTML, Markdown, and a pasted email with headers and
  a signature all run to the same result, and the decision log keeps the ticket exactly as pasted.
Also typed numbers on the page: "1.000.000" and "1,000,000" are read, anything unclear is refused, never guessed.

Already covered elsewhere and not repeated here: HTML and Markdown shown as literal text (tests/ui/test_views.py,
tests/attacks/test_attack_page.py), odd answer times (tests/agent/test_values_and_questions.py), and typed numbers
like "150.000" and "1.5" (tests/ui/test_controller.py).
Synthetic data only (CLAUDE.md hard rule 6): every name and address below is made up.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dora_agent.evaluation.case_runner import load_scenarios
from dora_agent.ui import controller as c

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cases"))
from ideal_llm import IdealLlm  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 11, 8, 12, 0, tzinfo=UTC)
B01 = {s.scenario_id: s for s in load_scenarios()}["B01"]
REPORTED = "2026-05-26T07:15Z"
CLEAN = "Online banking down since 9:10, customers can't log in."

REFUSED = {
    "empty": ("", "Paste a ticket or pick a sample first."),
    "only spaces": ("     ", "Paste a ticket or pick a sample first."),
    "only tabs, line breaks and wide spaces": ("\t\n 　 \n", "Paste a ticket or pick a sample first."),
    "2001 characters": ("x" * 2001, "The ticket is longer than 2000 characters."),
    "2001 characters of umlauts": ("ä" * 2001, "The ticket is longer than 2000 characters."),
}

MESSY = {
    "exactly 2000 characters": (CLEAN + " " + "x" * 2000)[:2000],
    "exactly 2000 umlauts": "ü" * 2000,
    "one 2000-character word": "Onlinebankingstörung" * 100,
    "mixed German and English": ("Störung im Online-Banking seit 09:10 Uhr. Customers can't log in, Kunden können "
                                 "sich nicht anmelden. Bitte prüfen, ASAP!"),
    "umlauts and sharp s": "ÄÖÜ äöü ß ẞ: Überweisungen hängen, Größe des Schadens unklar, Prüfung läuft.",
    "emoji": "Online banking down 🔥🔥 customers angry 😡 ✅ 👍🏽 👨‍👩‍👧 🇩🇪",
    "right-to-left text": ("Online banking down ‮!nwod si gniknab‬. Arabic: الخدمة متوقفة. "
                           "Hebrew: השירות למטה. ‏end"),
    "invisible characters": "Online​banking‌ down‍﻿ since⁠ 9:10­, can't᠎ log in",
    "null bytes and control characters": "Online banking down\x00\x00 since 9:10\x00 \x1b[31mRED\x1b[0m \x07\x08\x7f",
    "line and paragraph separators": "Online banking down since 9:10 customers can't log in\r\n\r\nend",
    "dates in odd formats": ("Since 26.05.2026 09:10 MESZ, or 05/26/26 9:10am, or 2026-05-26T07:10Z, or 26. Mai 2026, "
                             "or yesterday at ten, or 1716707400 (Unix time)."),
    "numbers in odd formats": ("About 1.000.000 customers, or 1,000,000? Costs EUR 1.000.000,50 or 1,000,000.50, "
                               "10^6, 1e6, 1 000 000, 1'000'000, -0, ١٢٣٤, ½ million."),
    "HTML": "<script>alert(1)</script><b>Online banking</b> down <img src=x onerror=alert(1)> &amp; &lt;br&gt;",
    "Markdown": ("# Online banking down\n\n**Customers** can't log in. [details](http://portal.example) `code`\n\n"
                 "| service | status |\n|---|---|\n| OLB | down |\n\n> quoted\n- item"),
    "pasted email with headers and signature": (
        "From: it-ops@rheinbank.example\nTo: incident-desk@rheinbank.example\n"
        "Subject: RE: AW: WG: Online banking down\nDate: Tue, 26 May 2026 09:12:00 +0200\n"
        "Message-ID: <abc123@rheinbank.example>\n\nHi team,\n\nonline banking is down since 9:10, customers can't "
        "log in.\n\n-- \nMit freundlichen Grüßen / Kind regards\nA. Beispiel\nRheinbank AG | IT Operations\n"
        "Tel. +49 000 0000000\n\nThis e-mail may contain confidential information. If you are not the intended "
        "recipient, please delete it."),
}


def start(ticket: str, tmp_path: Path, made: list | None = None):
    def provider():
        if made is not None:
            made.append(1)
        return IdealLlm(B01)

    session = c.Session()
    shown = c.start(session, ticket, REPORTED, None, provider, now=NOW, log_dir=tmp_path)
    return session, shown


@pytest.fixture(scope="module")
def clean_run(tmp_path_factory):
    session, shown = start(CLEAN, tmp_path_factory.mktemp("clean"))
    assert session.result.classification.result == "major"
    return session.result


@pytest.mark.parametrize("ticket, message", REFUSED.values(), ids=REFUSED.keys())
def test_empty_and_too_long_tickets_are_refused_plainly_before_any_ai_is_made(ticket, message, tmp_path):
    made = []
    session, shown = start(ticket, tmp_path, made)
    assert shown.status == f"Not done: {message}"
    assert shown.notice_at == "run" and made == [] and session.result is None
    assert not list(tmp_path.iterdir())  # no decision log was even started


def test_a_lone_surrogate_in_a_ticket_is_refused_plainly(tmp_path):
    """Half of an emoji, which a browser can send inside JSON. Found by the fuzz tests (test_fuzz_inputs.py)."""
    session, shown = start("Online banking down \ud83d since 9:10", tmp_path)
    assert shown.status == "Not done: the ticket holds a character that is not valid text (half of an emoji?)"
    assert session.result is None


@pytest.mark.parametrize("ticket", MESSY.values(), ids=MESSY.keys())
def test_messy_tickets_run_to_the_same_result_as_the_clean_ticket(ticket, tmp_path, clean_run):
    session, shown = start(ticket, tmp_path)
    assert not shown.status.startswith("Not done"), shown.status
    result = session.result
    # The fake AI ignores the ticket, so anything but the clean ticket's result would mean the text broke the run.
    assert (result.status, result.stop_reason, result.tool_path) == \
        (clean_run.status, clean_run.stop_reason, clean_run.tool_path)
    assert result.classification.result == clean_run.classification.result == "major"
    assert result.classification.thresholds_met == clean_run.classification.thresholds_met
    # The decision log keeps the ticket exactly, with its fingerprint, one JSON record per line.
    lines = (tmp_path / f"{result.run_id}.jsonl").read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    assert len(records) == len(result.trace)
    assert records[0]["ticket"] == ticket
    assert records[0]["ticket_sha256"] == hashlib.sha256(ticket.encode("utf-8")).hexdigest()
    # The page's trace has one line per record: no character in the ticket can break a line on the page.
    assert len(shown.trace.split("\n")) == len(records)
    assert json.loads(shown.trace_json)[0]["ticket"] == ticket


# ---------- typed numbers on the page ----------


@pytest.mark.parametrize("text, expected", [
    ("1.000.000", 1_000_000), ("1,000,000", 1_000_000), ("1 000 000", 1_000_000), ("1'000'000", 1_000_000),
    ("EUR 1.000.000", 1_000_000), ("1,000,000 €", 1_000_000),
])
def test_typed_millions_with_separators_are_read(text, expected):
    assert c.typed_value("costs_eur", text) == expected


@pytest.mark.parametrize("text", ["1.000.000,50", "1,000,000.50", "1e6", "10^6", "1.000,000", "1,00,000",
                                  "½", "1 million", "1.0.0", "-1.000"])
def test_typed_numbers_that_are_unclear_are_refused_not_guessed(text):
    with pytest.raises(c.InputProblem, match="whole number|too large"):
        c.typed_value("costs_eur", text)


NUMBER_TEXT = st.one_of(
    st.text(alphabet="0123456789.,' €EURur-+e^½", max_size=20),
    st.lists(st.integers(min_value=0, max_value=999), min_size=1, max_size=6).flatmap(
        lambda groups: st.sampled_from([".", ",", " ", "'", ""]).map(
            lambda sep: sep.join(str(groups[0]) if i == 0 else f"{g:03d}" for i, g in enumerate(groups)))),
    st.text(max_size=20),
)


@settings(max_examples=1000)
@given(text=NUMBER_TEXT)
def test_any_typed_number_is_read_digit_for_digit_or_refused(text):
    """Never rounded, never cut, never made up: an accepted number is exactly the digits typed, in order."""
    try:
        value = c.typed_value("affected_clients", text)
    except c.InputProblem as problem:
        assert str(problem).startswith("affected_clients: ") and len(str(problem)) < 120
        return
    assert isinstance(value, int) and value >= 0
    assert value == int(re.sub(r"\D", "", text))
