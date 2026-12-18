# Unattended virtual audio verification

## Goal

Run dictation verification without a person speaking. Play a known speech
fixture into the existing Line 1 Virtual Audio Cable output. Record from its
corresponding input and exercise real Windows capture, VAD, local recognition,
focus checks, and paste into a disposable owned window.

## Approach

Use a redistributable or locally generated deterministic speech fixture with
known expected words. Document its provenance and license. Discover both cable
endpoints by name and host API, not fixed indices. Do not install a driver,
modify default Windows audio devices, or permanently change the user's settings.
Block with an actionable reason if discovery is ambiguous, loopback fails, the
desktop is locked, or validated assets are missing.

The prior human-spoken microphone approach requires a person. Feeding samples
directly to the recognizer would not exercise Windows capture. The virtual cable
exercises that path but does not verify physical microphones or their drivers.

Run PR #27 and #28 failure scenarios separately and label injected boundaries.
Report each result as pass, fail, or blocked. Do not bypass VAD, send Enter, log
audio or transcripts, or paste outside an owned focused target. With explicit
opt-in the test may replace the clipboard. Terminate owned processes and remove
owned temporary audio. Do not claim live verification when a prerequisite fails.
