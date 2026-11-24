---
title: 'Opt-in HTTPS certificate verification bypass'
type: feature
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

**Problem:** `fbg record` rejects a portal whose HTTPS certificate fails Python's CA validation before Chrome opens, although the user can open that portal in a browser. The user needs an explicit opt-out for certificate-related HTTPS failures.

**Approach:** Add a strict top-level TOML boolean `ignore_https_errors`, defaulting to `false`. Thread its typed value through both `record` and `run` to the urllib preflight and Playwright browser context. With `true`, use an unverified SSL context for the preflight and Playwright's `ignore_https_errors=True`; with `false` or no key, retain current verification behavior. Document the security tradeoff and reject non-boolean values before opening a browser.

</frozen-after-approval>

## Implementation Notes

Small, mechanical cross-layer configuration change suitable for direct oneshot implementation. Production changes belong in `src/fbg/cli/config.py`, `src/fbg/cli/main.py`, and `src/fbg/platform/session.py`; regression coverage belongs in the existing CLI/session test modules. Preserve the user's existing `portal_url` edit in `fbg.toml`.

Implemented `ignore_https_errors` with one `false` default owned by `platform.session` and re-exported through `cli.config`, matching the repository's existing default-owner pattern. The CLI passes it to both the urllib preflight and `BrowserSession`; Playwright receives it at context creation. Added parsing, propagation, TLS-context, and browser-context tests plus README/TOML documentation. The existing custom `portal_url` remains unchanged.

Verification: 204 focused tests and all 570 suite tests passed; strict mypy passed for all 39 source files. Ruff found no issues in changed files, but the repository-wide run retains three unrelated pre-existing UP038 findings in `src/fbg/models/report.py` and `tests/test_record_chrome.py`. Against the reported portal, the real preflight reproduced CERTIFICATE_VERIFY_FAILED with `false` and passed with `true`; real headless Chromium then opened the portal successfully with `true`. After the review default-owner patch, the focused suite, strict mypy, changed-file ruff, and all 570 tests passed again.

## Plan Change Log

## Review Triage Log

- Quick lens, duplicate downstream defaults — **low**, patched. The literals could drift and weaken AD-10's single-default invariant. `platform.session` now owns the sole constant; config, preflight, session, and context creation share it.

## Verification

**Commands:**
- Focused pytest coverage for config parsing, both CLI commands' configuration flow, preflight SSL contexts, and Playwright context options — expected: all pass.
- `python -m pytest` — expected: the complete existing suite passes.
- `python -m mypy src tests` and `python -m ruff check src tests` — expected: strict typing and lint pass.
- Exercise `_probe_portal` against the reported portal with the option disabled and enabled — expected: disabled preserves certificate failure; enabled obtains an HTTP response or fails only for a non-certificate network reason.

**Manual checks:**
- Given no `ignore_https_errors` key, when configuration is loaded, then verification remains enabled.
- Given `ignore_https_errors = true`, when either command starts, then both preflight and browser context bypass certificate validation; DNS, connection, and timeout errors still fail normally.
- Given a non-boolean value, when configuration is loaded, then `ConfigError` names `ignore_https_errors` and no browser starts.
