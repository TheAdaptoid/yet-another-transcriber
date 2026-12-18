# Local synthetic speech fixture

The unattended Windows verification harness creates its speech WAV at runtime
with the Windows `System.Speech.Synthesis.SpeechSynthesizer` installed with
Windows PowerShell. The fixed text is “the quick brown fox jumps over the lazy
dog”. No audio is downloaded, redistributed, or retained in the repository.

The generated WAV is written only to the harness-owned temporary directory and
is removed after the bounded worker exits. The Windows speech engine and voice
are local OS components; this harness does not install a voice or contact a
service. Recognition is checked against all expected words, without logging the
recognized text. This fixture verifies virtual audio routing and the local
recognition path; it does not verify a physical microphone or driver.
