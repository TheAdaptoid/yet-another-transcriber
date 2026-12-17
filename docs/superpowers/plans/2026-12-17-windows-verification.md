# Agent-driven Windows Verification Implementation Plan

> **For agentic workers:** Use the approved design and implement each task with test-first regression coverage. Do not delegate further.

**Goal:** Provide safe, repeatable Windows integration evidence for the behaviors changed by PRs #27 and #28.

**Architecture:** An opt-in developer harness runs independently of normal application startup. It creates owned test targets, checks prerequisites, separates real Windows integration from fault-injected cases, and emits bounded reports.

**Tech Stack:** Windows 11 x64, Python 3.13, pytest, Tk and existing Windows APIs.

**Spec:** `docs/superpowers/specs/2026-12-17-windows-verification-design.md`

## Global Constraints

- Honor all privacy, focus, VAD, audio cleanup, and no-Enter boundaries in CONTRIBUTING.md and the spec.
- No modifications to a running user instance or unsafe clipboard restoration.
- A missing prerequisite is blocked, never pass; no network downloads.
- Do not claim end-to-end results for synthetic or injected partial paths.

## Review Focus

- Non-interactive or locked desktop must block before side effects.
- Existing YAT instance must not be interrupted.
- Clipboard with unsupported formats or concurrent user changes must not be destroyed.
- Focus changes during testing must prevent input to unrelated windows.
- Exceptions or interrupted runs must clean up only owned resources.

## Task 1: Safe runner and report

**Files:** Create `scripts/windows_verification.py` and
`tests/test_windows_verification.py`; document usage in `CONTRIBUTING.md`.

- [ ] Write tests for opt-in, blocked prerequisites, three-valued results,
  privacy-safe reports, owned-resource cleanup, and every review-focus case.
- [ ] Run the tests and confirm they fail for the missing runner.
- [ ] Implement the smallest runner that satisfies those tests. Separate
  preflight from side-effecting scenarios; default invocation must not touch
  audio, focus, clipboard, or a running instance.
- [ ] Run the runner tests and confirm they pass.

## Task 2: Windows scenarios

**Files:** Extend the runner and its tests; add focused helper files only when
needed to keep scenario code reviewable.

- [ ] Write tests for scenario selection, labeling and failure handling.
- [ ] Implement real owned-window focus, clipboard, Ctrl+V, indicator and audio
  checks where the prerequisites can be established safely. Include a full
  microphone-to-local-recognition path only when it can be verified honestly.
- [ ] Implement controlled fault cases for #27 drain recovery, preserved
  copyable text, post-submission duplicate prevention and logging privacy,
  and #28 recorder cleanup and error origin. Identify injected boundaries.
- [ ] Verify each scenario reports pass, fail, or blocked independently; failure
  and cleanup reports must not expose synthetic or private content.

## Task 3: Verify, document, and open PR

- [ ] Run `uv sync --locked`, `uv run ruff check .`, `uv run ruff format --check .`,
  `uv run ty check`, and `uv run pytest -q`.
- [ ] Run preflight on the current desktop without side effects. Execute only
  scenarios whose prerequisites and safeguards are satisfied; otherwise
  document blocked reasons and what is needed to run them.
- [ ] Record automated results, live versus injected evidence and all untested
  cases in the PR using the repository template. Create a PR targeting main.
- [ ] Parent independently reviews the implementation and results before using
  the harness to assess the merged #27 and #28 changes.
