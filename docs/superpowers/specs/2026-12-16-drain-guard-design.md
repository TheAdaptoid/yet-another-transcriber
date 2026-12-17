# Drain callback guard

## Intent
One failing queued callback must not permanently stop `Runtime.drain` and wedge
hotkey handling until the user restarts dictation (issue #20). The Tk drain loop
currently calls each queued callback unguarded; a single exception propagates out
of `drain`, skips its reschedule, and silently kills all later queue processing.

## Approach
Guard every callback individually inside `drain`: wrap the call to `fn()` in
`try/except Exception`. One bad callback cannot starve its batch — remaining
callbacks still run, and `self.loop.after(50, self.drain)` always reschedules.

On failure, log one allowlisted diagnostic event: `error` with a fixed session id
of `"drain"` (token-valid for `log_event`) and `error_category="unknown"`, both
already on the diagnostics allowlist. The logger is created in `start()` as today
and stored on `self` so `drain` can reach it. Exception text must never be logged:
callbacks touch transcript and clipboard content, which stay private per
CONTRIBUTING safety rules.

Out of scope: the misleading `error:assets_or_hotkey` label for path failures in
`main()`. `service.py` parses those exact readiness strings, so changing labels is
a wire-contract change to track separately.

## Verification
Regression test extends the existing drain coverage in `tests/test_runtime.py`:
queue a raising callback followed by working ones; assert later callbacks still
run and `drain` reschedules instead of propagating. No manual Windows gate needed
for queue logic; full automated checks (ruff, format, ty, pytest) must pass.
