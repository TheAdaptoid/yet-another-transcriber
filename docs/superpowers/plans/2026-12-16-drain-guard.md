# Drain callback guard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One failing queued callback must not stop `Runtime.drain` or wedge hotkey handling until restart.

**Architecture:** Guard each callback individually inside `drain`; log one allowlisted
diagnostic event per failure with a fixed session id; always reschedule the loop.
The logger is created in `start()` and stored on `self`.

**Tech Stack:** Python 3.13, pytest, Tk queue/loop (faked in tests).

**Spec:** docs/superpowers/specs/2026-12-16-drain-guard-design.md

## Global Constraints
- Never log exception text or callback data; callbacks touch transcript and clipboard content.
- Only allowlisted diagnostics values: event `error`, `error_category="unknown"`, session id `"drain"`.
- Do not change the readiness strings `main()` reports (`service.py` parses them exactly).

## Review Focus
- A raising callback must not starve later callbacks in the same batch (Task 1 test).
- Failure logging must never leak exception text into the log file (Task 1 test asserts absence).
- The guard itself must not become a new wedge source: `drain` before `start()` has no logger, so logging must be skipped instead of raising (Task 1 test).

### Task 1: Guarded drain with failure diagnostics

**Files:**
- Modify: `transcriber/__main__.py` (`Runtime.__init__`, `Runtime.start`, `Runtime.drain`)
- Test: `tests/test_runtime.py`

**Interfaces:**
- Consumes: existing fakes in `tests/test_runtime.py` (`FakeListener`, `Overlay`, `FakeRecorder`), `FakeLoop.after(delay, callback)`, `Paths.for_home(tmp_path).log`.
- Produces: `Runtime.logger` attribute (`logging.Logger | None`, set by `start()`); unchanged public signatures for `start()`, `drain()`, `shutdown()`.

- [ ] **Step 1: Write the failing tests**

Add two tests to `tests/test_runtime.py`, following
`test_runtime_start_wires_queue_and_reports_registration_error`:

```python
def test_one_raising_callback_does_not_wedge_the_drain_loop(tmp_path):
    # start() a Runtime with fakes; record loop reschedules via FakeLoop.
    # Queue one callback raising RuntimeError("callback touched private state")
    # followed by one appending to ran. Call drain().
    # Assert: ran == ["later"]; drain rescheduled (loop recorded after(50, ...));
    # paths.log contains an "error" event with session_id "drain" and no
    # exception text ("private state") anywhere in the file.

def test_drain_before_start_does_not_raise():
    # Runtime without start(); queue a raising callback; drain() must not raise.
```

Extend `FakeLoop.after` to append `(delay, callback)` to a list so rescheduling is assertable.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest -q tests/test_runtime.py::test_one_raising_callback_does_not_wedge_the_drain_loop tests/test_runtime.py::test_drain_before_start_does_not_raise`
Expected: FAIL — the callback exception propagates out of `drain()` today.

- [ ] **Step 3: Implement in `transcriber/__main__.py`**

- `Runtime.__init__`: add `self.logger = None`.
- `Runtime.start`: keep `make_logger(self.paths.log)` and store it as `self.logger`.
- `Runtime.drain`: wrap the call to `fn()` in `try/except Exception`; on failure, when
  `self.logger` is set, call `log_event(self.logger, "drain", "error", error_category="unknown")`
  (import `log_event` from `transcriber.diagnostics`). Never include exception text. The
  reschedule `self.loop.after(50, self.drain)` stays outside the guard so it always runs.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest -q tests/test_runtime.py`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add transcriber/__main__.py tests/test_runtime.py docs/superpowers/
git commit -m "Guard drain callbacks so one failure cannot wedge the queue"
```

### Task 2: Verification and PR

- [ ] Run `uv run ruff check .`, `uv run ruff format --check .`, `uv run ty check`, and `uv run pytest -q`. All must pass.
- [ ] Push branch; create PR from `.github/pull_request_template.md`; note in the body that verification is fully automated (queue logic only, no manual Windows gate) and record untested live cases.
- [ ] Comment on issue #20: fix ships here; the misleading `error:assets_or_hotkey` label stays out of scope because service.py parses those exact strings.

## Review follow-up (2026-12-17)

Reviewer feedback on PR #27 (`transcriber/__main__.py` drain guard): a failed
completion callback can leave `SessionController.state = "inserting"` forever —
`on_transcription_done` sets that state before `_initial_focus`, `paste`, and
logging, the drain guard swallows any exception raised there, `enqueue_hotkey()`
rejects every later press while busy, and `cancel()` ignores `"inserting"`, so
dictation wedges until restart. Verified against `transcriber/session.py`; claim holds.

### Task 3: Controller-safe recovery on failed insertion

- [x] RED: `tests/test_session.py::test_failed_completion_callback_does_not_wedge_next_hotkey` — real `SessionController` driven hotkey → stop → worker completion whose paste raises; watched fail with `'inserting' == 'idle'`.
- [x] GREEN: wrap the insertion window in `SessionController.on_transcription_done`; on exception reset `state = "idle"` first (so logging/display failures cannot re-wedge), log allowlisted `error` event (`error_category="unknown"`, real session id — never exception text), and show fixed message `"Text could not be inserted."`.
- [x] Full checks: ruff, format, ty, pytest all green (146 tests).

Design note: recovery lives in the controller because it owns the state machine;
`Runtime.drain` stays a last-resort swallow for non-completion callbacks. The
pre-insertion `"transcribing"` window remains cancel-recoverable by existing design.

### Task 4: Preserve recognized text on pre-clipboard failure

Second reviewer feedback (thread on `transcriber/session.py`): the new recovery
path discards `text` and shows only a generic error, so an exception before the
clipboard write loses the utterance. Verified against `transcriber/__main__.py`
and `transcriber/insertion.py`: the runtime paste lambda evaluates
`insertion_api()` → `indicator.clipboard_owner()` (Tk `update_idletasks` + Win32)
*before* `paste_text_result`'s internal guard, so that exception reaches the
controller handler. Claim holds.

- [x] RED: `tests/test_session.py::test_exception_before_clipboard_submission_preserves_sanitized_text` — paste raises before submission; watched fail with `copies == []` instead of `["first second"]`. The wedge test keeps asserting state recovery and drops the superseded generic-error display assertion.
- [x] GREEN: except handler now mirrors the existing failure branch — reset `state = "idle"` first, log allowlisted `error` (`unknown`) plus a `fallback` outcome event, sanitize with `safe_text`, attempt one guarded copy (no second automatic paste because submission may already have happened), then show `"copy"` when copied else `"copy_failed"`. Only copy-family states carry selectable transcript text (`indicator.py`). Recovery extracted to `_recover_text` to keep complexity under the ruff C901 gate.
- [x] Full checks: ruff, format, ty, pytest all green (147 tests).
