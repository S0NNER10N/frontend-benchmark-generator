---
title: 'Retry record binding barrier across navigation'
type: bugfix
ticket: ''
created: '2026-11-24'
status: built
baseline_revision: 'de58ab77cbb533b33563b7f7b05a229f75e6b84e'
route: oneshot
route_source: auto
risk: medium
review: quick
review_source: pinned
lenses_ran: [quick]
review_loop_iteration: 0
context: []
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** On Windows, `fbg record` can abort `start` with `Page.evaluate: Execution context was destroyed, most likely because of a navigation`. The record delivery barrier currently retries immediately once, so two consecutive navigation invalidations still terminate recording; the timing differs on the user's Linux machine.

**Approach:** Make the record-only delivery barrier retry with a short bounded backoff when Playwright reports a destroyed execution context. Preserve immediate `SessionError` behavior for unrelated page failures and for a navigation failure that persists beyond the retry bound. Add a real-Chrome regression that invalidates two consecutive contexts and then lets the barrier succeed, without changing recorder semantics or the previous HTTPS work.

</frozen-after-approval>

## Implementation Notes

Narrow timing fix in `BrowserSession.consume_record_facts` plus one existing Chrome integration test, suitable for oneshot delivery. The exact error was reproduced before the change by wrapping a real Playwright page so two barrier evaluations navigated and invalidated their contexts; the existing two-attempt barrier raised the reported `SessionError`.

Preserve all pre-existing uncommitted SSL changes, the custom portal configuration, and the user-generated `hitl-scenario-readonly.log`.

Implemented five total barrier attempts with 50 ms sleeps between transient destroyed-context failures. Unrelated errors fail on the first attempt; persistent navigation errors still raise before the fact buffer is cleared. Added a real-Chrome regression that invalidates two contexts and parametrized unit coverage for unrelated and persistent failures.

Verification: the new Chrome regression passed, 97 focused tests passed, strict mypy passed for all 39 source files, and all 573 tests passed. Ruff reports only the previously documented unrelated UP038 findings in `test_record_chrome.py`; no new lint finding was introduced.

## Plan Change Log

## Review Triage Log

- Quick lens: no findings; no deferred work.

## Verification

**Commands:**
- Run the new real-Chrome regression against the fix — expected: two navigation invalidations are retried and record-fact consumption completes.
- Run `pytest tests/test_record_chrome.py tests/test_session_gate.py` — expected: all focused tests pass.
- Run the complete pytest suite and strict mypy — expected: all pass.
- Run ruff on changed Python files — expected: pass; retain the already documented unrelated repository-wide lint findings.

**Manual checks:**
- Given two transient destroyed-context errors, when recording facts are consumed, then the barrier retries with backoff and returns the accumulated facts.
- Given an unrelated evaluate error or a persistent navigation failure, when recording facts are consumed, then `SessionError` still reports the synchronization failure and accumulated facts are not cleared.
