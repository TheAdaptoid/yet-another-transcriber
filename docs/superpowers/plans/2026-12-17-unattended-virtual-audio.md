# Unattended Virtual Audio Implementation Plan

> **For agentic workers:** Implement the approved spec in PR #29. Use test-first changes and report real versus injected evidence.

**Goal:** Run the real Windows dictation path without a person using the existing virtual audio cable.

**Architecture:** The opt-in harness discovers the matching virtual input and output, plays a known fixture, and drives a real recorder and recognition pipeline in its owned process. Separate injected scenarios cover failure paths.

**Tech Stack:** Windows 11, Python 3.13, sounddevice, Tk, local pinned models.

**Spec:** `docs/superpowers/specs/2026-12-17-unattended-virtual-audio-design.md`

## Global Constraints

- No driver installation, default device changes, unapproved cloud recognition, VAD bypass, Enter, transcript logs, or automatic paste outside the owned target.
- Preserve user settings and clean up only owned audio and processes.
- Report missing, ambiguous, locked, or failing prerequisites as blocked.

## Review Focus

- Multiple similarly named endpoints must not select an arbitrary device.
- Playback without captured signal must not pass the test.
- Silence, incorrect recognition, or a wrong target must not pass.
- Worker timeout must not cause unsafe cleanup of active audio files.
- Test failure must not change saved microphone settings.

## Task 1: Fixture and endpoint discovery

**Files:** `scripts/windows_verification.py`, `tests/test_windows_verification.py`, and a documented speech fixture under `tests/fixtures/`.

- [ ] Write tests for matching input and output by Line 1 name and host API, missing endpoints, ambiguous endpoints, and unsupported formats.
- [ ] Run the tests and verify failure before implementation.
- [ ] Implement discovery without selecting by persistent numeric index or changing defaults. Add a known speech fixture with source and license.
- [ ] Verify tests pass and record fixture provenance.

## Task 2: Unattended dictation

**Files:** `scripts/windows_verification.py`, `tests/test_windows_verification.py`.

- [ ] Add failing tests for playback/capture ordering, silent loopback, expected-word comparison, focus rejection, timeout, cleanup, and unchanged device settings.
- [ ] Replace human speech prompts with fixture playback into the selected virtual cable output. Record from the paired input using the real recorder, then use real VAD, recognizer, and guarded owned-window insertion.
- [ ] Verify the expected words without logging recognized text. Label failures and blocked prerequisites accurately. Keep injected PR #27/#28 checks separate.
- [ ] Run focused tests, then `uv run ruff check .`, `uv run ruff format --check .`, `uv run ty check`, and `uv run pytest -q`.

## Task 3: Windows verification and PR

- [ ] Run safe preflight and the unattended virtual cable loopback; capture only bounded status, never audio or transcript.
- [ ] Run the unattended harness on this desktop if prerequisites are met. Record each actual result, including blocked scenarios and physical microphone limits.
- [ ] Update PR #29 with the actual evidence and request independent review. Assess PRs #27 and #28 against the scenario matrix without claiming untested paths pass.
