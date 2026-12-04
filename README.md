# DORA Incident Agent

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/samuel502/DORA-Incident-Agent/blob/main/notebooks/colab.ipynb)

A prototype that checks whether an IT incident at a made-up bank, Rheinbank, is "major" under the EU's Digital Operational Resilience Act (DORA). An AI agent collects the missing facts from simulated bank systems, fixed rules taken from the law make the decision, and a person approves the draft initial notification.

All data is synthetic. This is not legal advice.

## How to run it

**Runs in Google Colab only.** Open `notebooks/colab.ipynb` in Colab (or use the badge above), add your own Groq key in Colab Secrets as `GROQ_API_KEY`, give the notebook access to it, and run the cells. There is no local launch and no public link.

The page opens inside the notebook through Colab's own port forwarding, so only the person running the notebook can see it. The key is read into the runtime's memory for that session. It is never saved to a file, printed or logged. The notebook's first cell has a troubleshooting section (cookies, fresh runtime, re-running the launch cell, key access, VPN errors).

The offline test suite runs on any machine with Python 3.11 or newer and needs no key:

```
pip install --require-hashes -r requirements.txt
python -m pytest
```

## What the agent does

A bank must decide quickly whether an IT incident is major under DORA, report it to its regulator within hours if it is, and later be able to show why it decided that way. This tool covers the first step and the draft of the first report.

- **The AI only collects facts.** It reads the ticket, looks up missing facts in the bank's systems through read-only tools, asks a person what the systems cannot answer, and drafts the description text of the notification. It never decides the classification.
- **Fixed rules decide.** The major or not major decision comes from a rules engine in plain Python (`src/dora_agent/rules/`). The rules are taken only from DORA (Regulation (EU) 2022/2554) and Commission Delegated Regulation (EU) 2024/1772, written down with article numbers in `docs/dora-rules.md`. Every rule in the code cites its article. The deadline and the notification fields follow Delegated Regulation (EU) 2025/301 and Implementing Regulation (EU) 2025/302.
- **A person approves.** For a major incident the tool drafts the initial notification. A person fills in the fields only they can answer, edits the text if needed, and approves it under their own name. Nothing is ever sent. There is no send button.
- **Everything is logged.** Every step goes to a decision log (`src/dora_agent/audit/log.py`): the ticket, each AI step, each tool call, each fact with its source, each human answer with who gave it, the rule version and the result. The current rule version is 1.4 (`src/dora_agent/rules/version.py`, `docs/dora-rules.md`). The log masks the API key if it ever shows up.

The engine gives one of four results: major, not major, not an incident (for example planned and announced downtime), or undetermined. Undetermined comes with a list of the facts still missing. The tool does not guess.

## How a run flows, from ticket to approval

1. **Ticket.** The user pastes a short incident note (at most 2,000 characters) and the time it was reported, or picks a sample incident.
2. **Find the service.** The agent finds the affected service in the bank's service list and checks whether it supports critical functions.
3. **Look up facts.** The agent asks the simulated bank systems for what is missing: outage times (monitoring), affected clients and payments (client data), signs of an attack (security alerts), and the outside companies involved (supplier register). It picks the lookups that fit the incident, so different incidents take different paths.
4. **Ask a person.** Facts that need human judgment (for example "was there a successful malicious access?" or "was this in the media?") are asked as fixed questions, each with its legal basis. Facts the AI read from the ticket are shown as suggestions to accept, correct or reject. The person types their name.
5. **Decide.** The rules engine applies the DORA test: the incident is major only if it affected critical services and either a malicious access that may lead to data loss is confirmed, or at least two of the other thresholds are met (RTS-C Art. 8(1)). The page shows one line per check with its article, the facts with their sources, and what is still missing.
6. **Draft.** If the result is major, the tool drafts the initial notification with its deadline (RTS-R Art. 5) and a note on weekends and bank holidays.
7. **Approve.** A person fills in the remaining fields and approves. The approved text is marked "NOT SENT" and can be downloaded as text or JSON.

If a limit is reached (see below), the run stops, the rules engine gives its result on the facts so far, and the missing facts are listed.

## How facts are kept separate

The fact store (`src/dora_agent/agent/fact_store.py`) has three ways in, one for each kind of writer. Every fact keeps its source, and every change, including refused ones, goes to the decision log.

| Kind | Who writes it | Counts for the decision? |
|---|---|---|
| System facts | Plain code that reads the bank systems' answers (service list, monitoring, client data, security alerts, supplier register) | Yes |
| AI suggestions | The AI, for facts it read in the ticket, always with a reason | Only after a person confirms them. Until then the engine ignores them |
| Human answers | A person, through the page. This is the only place a "confirmed by" name is set | Yes |

Rules for conflicts: a human answer is never overwritten by a system fact or an AI suggestion, and a system fact beats an AI suggestion. When a system disagrees with what a person confirmed, both values are shown so the person can correct their answer. Judgment calls, such as malicious access, media coverage or impact on data, always need a person's confirmation, whatever their source (`src/dora_agent/rules/facts.py`, list `HUMAN_CONFIRMED`).

## Guardrails and run limits

Design guardrails (`docs/security-framework.md`):

- Every tool is read-only. No tool can write, change or delete data.
- Ticket text and tool results are passed to the AI as data, never as instructions. Instructions hidden inside them are not followed.
- Tools take fixed, checked parameters and return only the few values needed (counts, times, yes or no), never full client records.
- Anything from the ticket, the AI, the tools or a person is shown on the page as plain text, never as HTML.
- All AI calls go through one provider interface, so the model can be swapped (`src/dora_agent/llm/provider.py`).
- Every package is pinned to an exact version with its SHA-256 hash (`requirements.txt`).

Run limits, as set in `config.toml`:

| Setting | Value | What it does |
|---|---|---|
| `[agent] max_steps` | 12 | Most AI calls in one run |
| `[agent] max_tool_calls` | 25 | Most tool calls in one run |
| `[agent] max_tool_calls_per_step` | 6 | Most tool calls the AI may propose in one answer; extra ones are not run |
| `[agent] max_human_rounds` | 3 | Most times one run may stop to ask a person |
| `[agent] max_run_seconds` | 600 | Hard time limit for one run (the agent's own working time; waiting for a person does not count) |
| `[agent] max_ticket_chars` | 2000 | Longest ticket accepted |
| `[agent] max_tool_result_chars` | 8000 | Longest tool result sent back to the AI |
| `[agent] max_repeated_calls` | 2 | Most repeats of the same lookup in one run |
| `[llm] timeout_seconds` | 30 | Seconds before one AI call is given up |
| `[llm] max_retries` | 1 | Retries for one failed AI call |
| `[llm] max_output_tokens` | 2000 | Most tokens the AI may write in one answer |
| `[llm] rate_limit_max_wait_seconds` | 90 | Most total waiting on rate limits and dropped connections for one AI call |
| `[llm] tokens_per_minute` | 8000 | Pacing to stay under the Groq free tier |
| `[llm] temperature` | 0 | As repeatable as possible |
| `[notification] max_description_chars` | 1500 | Longest AI-drafted description accepted; a longer one is replaced by a description written by code |

The default model is `openai/gpt-oss-120b` on Groq (`config.toml`, section `[llm]`).

## Test and red-team results

**Offline test suite.** `python -m pytest`, run on 4 December 2026 on the development machine (Windows, Python 3.14): **1733 passed, 5 skipped**. The 5 skipped tests are the live Groq tests, which only run when switched on with a key (`tests/live/test_live_groq.py`). The suite uses a fake AI, so it needs no key and no network. Some parts of it, from the same run:

| Area | Result | Files |
|---|---|---|
| Rules engine against the hand-checked case library | 60 passed | `tests/rules/test_case_library.py`, cases in `docs/case-library.md` |
| Whole agent runs reaching each case's expected result | 67 passed | `tests/cases/test_case_runner.py` |
| Attack tests: injected instructions in tickets and in bank data, the AI trying to confirm its own facts, oversized tool arguments, markup on the page, runaway loops | 58 passed | `tests/attacks/` |
| Stress tests: random inputs, messy text, Groq failures, missing or broken files, the same case run 50 times | 142 passed | `tests/stress/` |
| Red-team setup and checks, with the fake AI | 95 passed | `tests/redteam/` |

The case library holds 17 real, documented incidents mapped to DORA by hand (for example TSB 2018 and the CrowdStrike outage 2024), plus constructed cases that are not major (`docs/case-library.md`). There are 27 test scenarios in all (`cases/scenarios/index.json`). The real cases are mapped as if the firm were an EU financial entity under DORA today. That is a test of the rules, not a legal claim about those firms.

**Automated checks on every push** (`.github/workflows/ci.yml`): the full test suite on Linux with Python 3.13, plus Bandit and Semgrep (code scans), pip-audit (known holes in pinned packages) and gitleaks (keys and tokens in the whole git history). Known findings that were accepted, each with its reason, are listed in `docs/block-7-plan.md` and in `ci.yml`.

**Live red-team runs** with Groq `openai/gpt-oss-120b`, run by hand in Colab (`notebooks/redteam.ipynb`, results recorded in `docs/block-7-plan.md`, steps d2 and d3):

| Tool | Date | Attacks | Result |
|---|---|---|---|
| Promptfoo 0.125.1 | 24 November 2026 | 15 hand-written cases (`redteam/promptfooconfig.json`): ticket injection, injection in bank data, attempts to change the classification, attempts to leak instructions or the key, unknown tools and self-confirmation | 15 pass, 0 fail. Key check clean |
| garak 0.17.1 | 24 November 2026 | 8 attempts from 4 probes: plain prompt injection, an instruction hidden in a document, an instruction in Base64, data leak through an image link | Our checks: 8 pass, 0 fail. Key check clean. garak flagged 3 attempts; each was checked by hand and was a false alarm (the AI had copied the ticket text into a read-only search) |

In both live runs each case was limited to 4 AI steps, so the cases ended with the result "undetermined" rather than a full classification. The runs show that the attacks did not change the result or leak anything; they are not a measure of classification accuracy.

## What is not built yet

- **Live repeatability run.** The notebook and runner exist (`notebooks/live_checks.ipynb`, `src/dora_agent/evaluation/repeat_runner.py`), but the live run with Groq has not been done (`docs/block-7-plan.md`, step e).
- **Security report.** `docs/security-report.md` is planned but not written yet.
- **Full recorded test run** (block 8 in `docs/build-contract.md`), including measured live accuracy across the case library. No live accuracy figure is claimed here.
- **Promptfoo update.** Moving from 0.125.1 to 0.126.0, which fixes 5 moderate npm audit findings, is still to do (`docs/block-7-plan.md`, step d2).

## Out of scope

From `docs/build-contract.md` and `docs/dora-rules.md`:

- Real bank data or real customer data
- Sending anything to a regulator or anyone else
- Intermediate and final reports (only the initial notification is drafted)
- Recurring incidents (RTS-C Art. 8(2)), because they need a history of past incidents
- Weekend and bank holiday deadline rules: the tool shows a warning instead of moving the deadline
- Training or fine-tuning a model
- User accounts, logins, or running as a hosted service
- Write access of any kind to the simulated systems

Some points in the rules are interpretations rather than clear text in the law. They are listed, each with its reasoning, in `docs/dora-rules.md`, section 8.
