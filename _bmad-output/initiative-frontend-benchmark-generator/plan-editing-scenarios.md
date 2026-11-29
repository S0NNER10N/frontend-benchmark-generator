---
title: 'Editing scenario record and replay'
type: feature
ticket: ''
created: '2026-11-28'
status: built
baseline_revision: '171dd1edc1c9021a57c12334eca9d152d6cd3e25'
route: full
route_source: auto
risk: high
review: quick
review_source: pinned
lenses_ran: [quick]
review_loop_iteration: 0
context: []
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Recording loses or distorts double-click cell activation, contenteditable/cleared text, and native-dialog choices. Editing scenarios must reproduce these actions rather than creating ordinary clicks, empty input, or automatic cancellation.

**Approach:** Extend `type`/fill to contenteditable and empty values; add `double_click` and `dialog` in schema v2 and report v2. Keep HTML modal buttons as clicks and arm native responses before the triggering action to prevent deadlock.

## Boundaries & Constraints

**Always:** Load v1 scenarios/reports and preserve readonly behavior; emit new recordings/reports as v2. Keep CDP in `platform`, immutable strict models, timing/order semantics, password masking, and cookie/token exclusion. Record actual user choices; the user performs final portal HITL.

**Never:** Do not emulate double-click with two clicks, silently resolve unexpected dialogs, roll back portal data, change the portal, mock traffic, automate login, or weaken readiness/target rules.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Text edit | Input, textarea, or contenteditable | One coalesced `type` with final plain text and usable targets | Empty v2 value clears; no focus/input snapshot means no step |
| Cell activation | Physical double-click | Exactly one `double_click`, not two clicks | Existing target fallback/readiness applies |
| HTML modal | DOM/ARIA OK or Cancel | Ordinary clicks reproduce the chosen result | Existing missing-target failure/partial report |
| Native dialog | alert/confirm/prompt accepted or dismissed | A following `dialog` preserves Enter/accept, Escape/dismiss, and optional prompt text, including empty | Unexpected/missing dialog fails explicitly without hanging; messages are not logged |
| Compatibility | Existing v1 artifacts | v1 loads and scenario serialization preserves its version | v1 rejects new step types and empty `type.value` clearly |

</frozen-after-approval>

## Code Map

- `models/{scenario,report}.py` -- versioned types/rules and v1-compatible parsing; no new timing fields.
- `platform/injection.py` -- editing-host/value extraction, field `css_path`, `dblclick`, and constituent-click suppression.
- `core/recorder/__init__.py` -- edit coalescing, double-click folding, empty edits, dialog outcomes.
- `platform/session.py` -- `ElementFace.dblclick`, native listeners, CDP close outcomes, pre-armed responses.
- `core/replayer/replayer.py` -- double-click dispatch and next-dialog lookahead/readiness pairing.
- `tests/{conftest.py,recorder_facts.py,test_scenario.py,test_recorder.py,test_session_gate.py,test_replay_steps.py,test_report_contract.py,test_injection.py}` -- contracts, fakes, unit regressions.
- `tests/test_record_chrome.py` -- real record→parse→replay fixtures for all requested interactions.
- `README.md` and new `schema-v2.md` beside v1 -- behavior and compatibility documentation.

## Tasks & Acceptance

**Execution:**
- [ ] `src/fbg/models/scenario.py` and `report.py` -- implement v2 contracts with v1 compatibility.
- [ ] `src/fbg/platform/injection.py` and `core/recorder/__init__.py` -- capture edits and outcomes without duplicates.
- [ ] `src/fbg/platform/session.py` and `core/replayer/replayer.py` -- implement double-click and deadlock-free dialog replay.
- [ ] Contract tests/fakes -- cover versions, folding, empty edits, dispatch, dialog pairing, and failures.
- [ ] Real-Chrome tests -- prove cell editing, HTML choices, and native confirm/prompt end to end.
- [ ] `README.md` and `schema-v2.md` -- document steps, compatibility, and mutating-scenario cautions.

**Acceptance Criteria:**
- Given a recorded cell double-click and contenteditable edit, when parsed and replayed, then one double-click activates the editor and final text—including empty—is reproduced.
- Given an HTML modal, when OK or Cancel is chosen and replayed, then the same button sequence and state result.
- Given native confirm/prompt choices, when replay runs, then responses are armed before the trigger and produce the same result without blocking.
- Given v1 artifacts, when loaded, then existing scenarios replay and reports parse; v1 scenario serialization retains its version.
- Given an unexpected/missing native dialog, when reached, then the run fails clearly and retains completed-step metrics without choosing a response or hanging.
- Given the completed change, when focused/full tests and static checks run, then all pass.

## Implementation Notes

- Dialog responses own subsequent SPA/full transitions; response-application failures close the page to unblock Playwright while retaining the failure.
- Asynchronous dialogs are consumed with bounded Playwright polling up to the existing `step_timeout_ms`.
- Double-click folding preserves the earliest constituent timestamp and transition, including SPA-materialized first clicks, without dropping earlier independent clicks.

## Plan Change Log

## Review Triage Log

- high | patch | `core/replayer/replayer.py`, `platform/session.py` — Immediate `consume_dialog_response()` rejected valid asynchronous dialogs. Resolved with bounded Playwright polling up to `step_timeout_ms`, proven by fake-page and real-Chrome delayed-dialog tests.
- high | patch | `core/recorder/__init__.py` — SPA-materialized constituent clicks survived folding. Resolved by folding the matching finished click and preserving its transition, with SPA, boundary, and independent-click regressions.
- medium | patch | `core/recorder/__init__.py` — Replacement `double_click.started_t` used the later `dblclick` timestamp. Resolved by retaining the earliest constituent timestamp; the duration regression expects 200 ms from the first click to readiness.

## Design Notes

Before a trigger whose next step is `dialog`, the session arms its response. Its listener accepts/dismisses with any prompt value; a consumed response skips only the trigger's readiness wait, and the dialog step then waits for resulting page readiness. Missing or unexpected dialogs fail explicitly.

Recording leaves the dialog to the user and reads Chromium's `Page.javascriptDialogClosed` result and optional `userInput`. A ready fact at dialog opening ends the previous action's duration, excluding the user's decision pause. DOM modal buttons need no special step.

## Verification

**Commands:**
- `.venv/Scripts/python.exe -m pytest -q tests/test_scenario.py tests/test_recorder.py tests/test_session_gate.py tests/test_replay_steps.py tests/test_report_contract.py tests/test_injection.py tests/test_record_chrome.py` -- expected: all focused and Chrome regressions pass.
- `.venv/Scripts/python.exe -m pytest -q` -- expected: full suite passes.
- `.venv/Scripts/python.exe -m mypy src tests` and `.venv/Scripts/python.exe -m ruff check src tests` -- expected: no findings.
- `git diff --check` -- expected: no whitespace errors.

**Manual checks (if no CLI):**
- User HITL on the authenticated portal: record/replay edits and confirmations; verify effects and report without agent-driven portal changes.
