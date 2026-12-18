# Agent-driven Windows verification

## Intent

Give agents repeatable evidence for real Windows dictation behavior and for
the recovery paths introduced by PRs #27 and #28. Report limitations honestly:
passing scenarios do not prove every failure or application works.

## Approach

Use the user's current interactive Windows desktop, not a dedicated VM. A
separate opt-in harness uses disposable target windows and synthetic content,
real Windows components where feasible, and controlled fault injection for
otherwise difficult failures. A dedicated VM would reduce interference but
is not the chosen environment; unit tests alone do not validate OS integration.

## Safety and boundaries

- Never silently stop a running YAT instance, take focus, use the microphone,
  or modify the clipboard. Require explicit invocation and preflight checks.
- Refuse to run interactive scenarios without an unlocked interactive desktop,
  safe target windows, required assets, and an explicit opt-in. Report blocked
  prerequisites rather than treating them as success.
- Do not send Enter or paste into a window other than the owned test target.
  Preserve the application's existing focus guards and VAD requirements.
- Clipboard mutation requires an explicit opt-in. The user accepts that the
  synthetic transcript can remain on the clipboard or be deleted. The harness
  must not inspect or log clipboard contents, and must report that clipboard
  residue is uncertain; it must not claim preservation or guaranteed cleanup.
- Do not capture or log private speech, transcripts, window titles, clipboard
  contents, or audio. Use synthetic test content and delete owned temporary
  files; do not modify or delete unrelated user files.
- Do not download models or change pinned validation. Verify assets using the
  existing runtime checks.

## Evidence

Produce a machine-readable, privacy-safe report per scenario with pass, fail,
or blocked and whether it was fully live or fault-injected. A real end-to-end
scenario includes microphone capture, VAD, local recognition, focus, clipboard,
paste, and indicator; a partial or simulated path must not be labeled live
end-to-end. Tests for #27 cover callback survival, text recovery, no duplicate
paste after submission, and logging privacy. Tests for #28 cover post-start
failure cleanup and source-appropriate error reporting. Preserve tests of
normal start, capture, stop, and shutdown.

The live end-to-end scenario requires explicit microphone and clipboard opt-ins,
verified local assets, and an available selected/default microphone format. It
prompts for a five-second synthetic phrase,
uses the production recorder, recognizer, VAD, target guard, and insertion
path, and deletes only owned audio. Do not label injected-recorder cases as
live microphone coverage.

## Delivery

Ship a documented opt-in harness and its automated tests in a separate PR.
Do not run live scenarios during implementation; report each #27/#28 scenario
separately, including blocked tests and exact prerequisites.
