"""Opt-in Windows verification harness with privacy-safe reports."""

from __future__ import annotations

import argparse
import ctypes
import json
import multiprocessing
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
import wave
from collections.abc import Callable, Mapping, Sequence
from ctypes import wintypes
from dataclasses import dataclass, replace
from logging import Logger
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from transcriber import service
from transcriber.__main__ import Runtime, check_assets
from transcriber.audio import Recorder
from transcriber.config import MODEL_NAME, Paths
from transcriber.diagnostics import make_logger
from transcriber.indicator import Indicator
from transcriber.insertion import (
    ClipboardOutcome,
    PasteOutcome,
    WindowsInsertion,
    paste_text_result,
    safe_text,
)
from transcriber.recognizer import Recognizer
from transcriber.session import SessionController
from transcriber.targets import (
    TargetOutcome,
    TargetResult,
    TargetSnapshot,
    capture_target_result,
    check_focus,
)

PASS = "pass"
FAIL = "fail"
BLOCKED = "blocked"
LIVE = "live"
INJECTED = "injected"
NONE = "none"

STATUSES = frozenset({PASS, FAIL, BLOCKED})
MODES = frozenset({LIVE, INJECTED, NONE})
FOREGROUND_STATES = frozenset({"not_run", "success", "failure"})

SCENARIO_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SUFFIX_PATTERN = re.compile(r"^\.[a-z0-9]{1,8}$")
REASON_LIMIT = 160
DESKTOP_READOBJECTS = 0x0001
UOI_NAME = 2

REASON_OPT_IN_REQUIRED = "explicit interactive opt-in is required"
REASON_DESKTOP_UNAVAILABLE = "an unlocked interactive desktop is unavailable"
REASON_INSTANCE_RUNNING = "another YAT instance is running and will not be interrupted"
REASON_ASSETS_MISSING = "runtime assets or manifest verification failed"
REASON_FOCUS_LOST = "the focused window is no longer the owned test target"
REASON_FOREGROUND_DENIED = (
    "Windows did not allow the owned test window to become foreground"
)
REASON_CLIPBOARD_UNSAFE = "clipboard contents cannot be preserved safely"
REASON_CLIPBOARD_NOT_EMPTY = (
    "clear the clipboard, then confirm --confirm-empty-clipboard"
)
REASON_CLIPBOARD_CHANGED = "clipboard changed during the test; it was left untouched"
REASON_CLIPBOARD_RESIDUE = "clipboard may contain the synthetic test transcript"
REASON_CLIPBOARD_FAILURE = (
    "scenario failed; clipboard may contain the synthetic test transcript"
)
REASON_CLIPBOARD_OPT_IN = "clipboard mutation requires --confirm-clipboard-mutation"
REASON_MICROPHONE_OPT_IN = "microphone use requires --confirm-microphone"
REASON_MICROPHONE_UNAVAILABLE = (
    "microphone is unavailable; run 'yat doctor' and 'yat microphone list'"
)
REASON_VIRTUAL_DEVICES_MISSING = "Line 1 virtual audio input or output was not found"
REASON_VIRTUAL_DEVICES_AMBIGUOUS = "Line 1 virtual audio endpoints are ambiguous"
REASON_VIRTUAL_FORMAT_UNSUPPORTED = (
    "Line 1 virtual audio endpoints do not support 16 kHz mono"
)
REASON_VIRTUAL_SIGNAL_MISSING = "virtual cable playback was not captured"
REASON_EXPECTED_WORDS_MISSING = "recognized words did not match the expected phrase"
REASON_PROBE_UNAVAILABLE = "prerequisite check is unavailable"
REASON_SCENARIO_ERROR = "scenario raised an unexpected error; details withheld"
REASON_INVALID_RESULT = "scenario produced an invalid result"
REASON_CHECK_FAILED = "scenario invariant check failed; details withheld"
REASON_STAGE_FIXTURE = "live scenario failed during fixture preparation"
REASON_STAGE_DEVICE = "live scenario failed during virtual device setup"
REASON_STAGE_FOCUS = "live scenario failed during owned focus setup"
REASON_STAGE_RECORD = "live scenario failed during recording"
REASON_STAGE_PLAYBACK = "live scenario failed during fixture playback"
REASON_STAGE_RECOGNITION = "live scenario failed during recognition"
REASON_STAGE_PASTE = "live scenario failed during paste"
REASON_STAGE_COMPLETION = "live scenario failed during completion checks"
REASON_STAGE_JOB = "live scenario worker job failed"
REASON_STAGE_JOB_CRASH = "live scenario worker terminated abnormally"
REASON_STAGE_JOB_EXIT = "live scenario worker exited unsuccessfully"
REASON_STAGE_JOB_RESULT_MISSING = "live scenario worker returned no result"
REASON_STAGE_JOB_PARENT = "live scenario job supervision failed"
REASON_STAGE_JOB_START = "live scenario worker could not start"
REASON_STAGE_JOB_ASSIGN = "live scenario worker could not be assigned safely"
REASON_STAGE_JOB_RELEASE = "live scenario worker could not be released safely"
REASON_STAGE_JOB_WAIT = "live scenario worker could not be joined safely"
REASON_STAGE_JOB_RESULT = "live scenario worker result could not be read"
REASON_LIFECYCLE_UNSAFE = (
    "safe worker termination is unconfirmed; "
    "clipboard may contain the synthetic transcript"
)
# Synthetic payloads prove the flows without ever carrying private content.
SYNTHETIC_TEXT = "synthetic verification phrase"
FAKE_SECRET = "fake-secret transcript words"
LIVE_REQUIRES = ("interactive_desktop", "no_running_instance")

PREREQUISITES: Mapping[str, str] = {
    "interactive_desktop": REASON_DESKTOP_UNAVAILABLE,
    "no_running_instance": REASON_INSTANCE_RUNNING,
    "assets_verified": REASON_ASSETS_MISSING,
    "owned_focus": REASON_FOCUS_LOST,
    "clipboard_opt_in": REASON_CLIPBOARD_OPT_IN,
    "microphone_opt_in": REASON_MICROPHONE_OPT_IN,
    "microphone_ready": REASON_MICROPHONE_UNAVAILABLE,
    "safe_worker_lifecycle": REASON_LIFECYCLE_UNSAFE,
}
STATIC_PREREQUISITES: tuple[str, ...] = (
    "interactive_desktop",
    "no_running_instance",
    "assets_verified",
)
REASONS = frozenset(
    {
        REASON_OPT_IN_REQUIRED,
        REASON_DESKTOP_UNAVAILABLE,
        REASON_INSTANCE_RUNNING,
        REASON_ASSETS_MISSING,
        REASON_FOCUS_LOST,
        REASON_FOREGROUND_DENIED,
        REASON_CLIPBOARD_UNSAFE,
        REASON_CLIPBOARD_NOT_EMPTY,
        REASON_CLIPBOARD_CHANGED,
        REASON_CLIPBOARD_RESIDUE,
        REASON_CLIPBOARD_FAILURE,
        REASON_CLIPBOARD_OPT_IN,
        REASON_MICROPHONE_OPT_IN,
        REASON_MICROPHONE_UNAVAILABLE,
        REASON_VIRTUAL_DEVICES_MISSING,
        REASON_VIRTUAL_DEVICES_AMBIGUOUS,
        REASON_VIRTUAL_FORMAT_UNSUPPORTED,
        REASON_VIRTUAL_SIGNAL_MISSING,
        REASON_EXPECTED_WORDS_MISSING,
        REASON_PROBE_UNAVAILABLE,
        REASON_SCENARIO_ERROR,
        REASON_INVALID_RESULT,
        REASON_CHECK_FAILED,
        REASON_STAGE_FIXTURE,
        REASON_STAGE_DEVICE,
        REASON_STAGE_FOCUS,
        REASON_STAGE_RECORD,
        REASON_STAGE_PLAYBACK,
        REASON_STAGE_RECOGNITION,
        REASON_STAGE_PASTE,
        REASON_STAGE_COMPLETION,
        REASON_STAGE_JOB,
        REASON_STAGE_JOB_CRASH,
        REASON_STAGE_JOB_EXIT,
        REASON_STAGE_JOB_RESULT_MISSING,
        REASON_STAGE_JOB_PARENT,
        REASON_STAGE_JOB_START,
        REASON_STAGE_JOB_ASSIGN,
        REASON_STAGE_JOB_RELEASE,
        REASON_STAGE_JOB_WAIT,
        REASON_STAGE_JOB_RESULT,
        REASON_LIFECYCLE_UNSAFE,
    }
)


@dataclass(frozen=True)
class Outcome:
    """What a scenario executor reports after it runs."""

    status: str
    mode: str
    reason: str = ""
    clipboard_residue: bool = False
    foreground_parent: str = "not_run"
    foreground_grant: str = "not_run"
    foreground_child: str = "not_run"


@dataclass(frozen=True)
class ScenarioResult:
    """One privacy-safe, three-valued scenario outcome for the report."""

    name: str
    status: str
    mode: str
    reason: str
    clipboard_residue: bool = False
    foreground_parent: str = "not_run"
    foreground_grant: str = "not_run"
    foreground_child: str = "not_run"


@dataclass(frozen=True)
class VirtualEndpoints:
    """Current transient indices for a unique virtual input/output pair."""

    input_index: int
    output_index: int


class VirtualAudioError(RuntimeError):
    """A safe, allowlisted virtual audio prerequisite failure."""

    def __init__(self, reason: str):
        """Store a report-safe failure reason."""
        super().__init__(reason)
        self.reason = reason


def resolve_virtual_endpoints(devices, hostapis, host_api_name="MME"):
    """Resolve one Line 1 input/output pair by endpoint name and host API."""
    api_names = {index: item.get("name") for index, item in enumerate(hostapis)}
    inputs = [
        index
        for index, device in enumerate(devices)
        if device.get("name", "").strip().casefold() == "line 1 (virtual audio cable)"
        and api_names.get(device.get("hostapi")) == host_api_name
        and device.get("max_input_channels", 0) > 0
    ]
    outputs = [
        index
        for index, device in enumerate(devices)
        if device.get("name", "").strip().casefold() == "line 1 (virtual audio cable)"
        and api_names.get(device.get("hostapi")) == host_api_name
        and device.get("max_output_channels", 0) > 0
    ]
    if not inputs or not outputs:
        raise VirtualAudioError(REASON_VIRTUAL_DEVICES_MISSING)
    if len(inputs) != 1 or len(outputs) != 1:
        raise VirtualAudioError(REASON_VIRTUAL_DEVICES_AMBIGUOUS)
    if any(
        devices[index].get("default_samplerate", 0) < 16000
        for index in (inputs[0], outputs[0])
    ):
        raise VirtualAudioError(REASON_VIRTUAL_FORMAT_UNSUPPORTED)
    return VirtualEndpoints(inputs[0], outputs[0])


@dataclass(frozen=True)
class Scenario:
    """A named check with its prerequisites and executor."""

    name: str
    run: Callable[[OwnedWorkspace], Outcome]
    requires: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Reject unsafe definitions before anything can run."""
        if not SCENARIO_NAME_PATTERN.fullmatch(self.name):
            raise ValueError("Unsafe scenario name")
        if len(set(self.requires)) != len(self.requires):
            raise ValueError("Duplicate prerequisites")
        for key in self.requires:
            if key not in PREREQUISITES:
                raise ValueError(f"Unknown prerequisite: {key}")


class OwnedWorkspace:
    """Create and remove only the temporary files this harness owns."""

    PREFIX = "yat-verify-"

    def __init__(self, root: Path) -> None:
        """Track owned files under one directory."""
        self.root = Path(root)
        self._owned: list[Path] = []
        self._trees: list[Path] = []
        self.cleanup_safe = True

    def new_file(self, suffix: str) -> Path:
        """Create a tracked empty file under the owned root directory."""
        if not SUFFIX_PATTERN.fullmatch(suffix):
            raise ValueError("Unsafe file suffix")
        path = self.root / f"{self.PREFIX}{uuid.uuid4().hex[:12]}{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        self._owned.append(path)
        return path

    def new_tree(self) -> Path:
        """Create a tracked directory for owned scratch data."""
        path = self.root / f"{self.PREFIX}{uuid.uuid4().hex[:12]}"
        path.mkdir(parents=True, exist_ok=False)
        self._trees.append(path)
        return path

    def cleanup(self) -> None:
        """Delete tracked files and trees; leave everything else untouched."""
        if not self.cleanup_safe:
            return
        for path in self._owned:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
        for tree in self._trees:
            try:
                shutil.rmtree(tree)
            except OSError:
                continue
        self._owned.clear()
        self._trees.clear()


def _known_reason(reason: object) -> str:
    """Keep only declared reasons so reports never carry free-form content."""
    if not isinstance(reason, str) or reason not in REASONS:
        return ""
    cleaned = "".join(char for char in reason if char.isprintable())
    cleaned = " ".join(cleaned.split())
    return cleaned[:REASON_LIMIT]


def preflight(probes: Mapping[str, Callable[[], bool]]) -> dict[str, bool]:
    """Evaluate read-only prerequisites; errors count as unavailable."""
    availability: dict[str, bool] = {}
    for key in STATIC_PREREQUISITES:
        probe = probes.get(key)
        ready = False
        if probe is not None:
            try:
                ready = bool(probe())
            except Exception:
                ready = False
        availability[key] = ready
    return availability


def run_verification(
    scenarios: Sequence[Scenario],
    probes: Mapping[str, Callable[[], bool]],
    workspace: OwnedWorkspace,
    opt_in: bool,
) -> list[ScenarioResult]:
    """Run each scenario only when its prerequisites and the opt-in hold."""
    return [
        _run_scenario(scenario, probes, workspace, opt_in) for scenario in scenarios
    ]


def _run_scenario(
    scenario: Scenario,
    probes: Mapping[str, Callable[[], bool]],
    workspace: OwnedWorkspace,
    opt_in: bool,
) -> ScenarioResult:
    """Gate one scenario before any side effect, then run it safely."""
    if not opt_in:
        return ScenarioResult(scenario.name, BLOCKED, NONE, REASON_OPT_IN_REQUIRED)
    for key in scenario.requires:
        probe = probes.get(key)
        if probe is None:
            return ScenarioResult(
                scenario.name, BLOCKED, NONE, REASON_PROBE_UNAVAILABLE
            )
        try:
            ready = bool(probe())
        except Exception:
            return ScenarioResult(
                scenario.name, BLOCKED, NONE, REASON_PROBE_UNAVAILABLE
            )
        if not ready:
            return ScenarioResult(scenario.name, BLOCKED, NONE, PREREQUISITES[key])
    try:
        outcome = scenario.run(workspace)
    except Exception:
        # Raw exception text must never reach the report.
        return ScenarioResult(scenario.name, FAIL, NONE, REASON_SCENARIO_ERROR)
    finally:
        workspace.cleanup()
    return _validated_result(scenario.name, outcome)


def _validated_result(name: str, outcome: Outcome) -> ScenarioResult:
    """Reject outcomes that cannot be reported honestly."""
    if not isinstance(outcome, Outcome):
        return ScenarioResult(name, FAIL, NONE, REASON_INVALID_RESULT)
    foreground = tuple(
        state if isinstance(state, str) and state in FOREGROUND_STATES else "not_run"
        for state in (
            outcome.foreground_parent,
            outcome.foreground_grant,
            outcome.foreground_child,
        )
    )
    if outcome.status == BLOCKED:
        return ScenarioResult(
            name,
            BLOCKED,
            NONE,
            _known_reason(outcome.reason),
            outcome.clipboard_residue,
            *foreground,
        )
    if outcome.status in STATUSES and outcome.mode in (LIVE, INJECTED):
        return ScenarioResult(
            name,
            outcome.status,
            outcome.mode,
            _known_reason(outcome.reason),
            outcome.clipboard_residue,
            *foreground,
        )
    return ScenarioResult(name, FAIL, NONE, REASON_INVALID_RESULT)


def render_report(
    results: Sequence[ScenarioResult], prerequisites: Mapping[str, bool]
) -> dict[str, object]:
    """Build the fixed-schema report from allowlisted fields only."""
    return {
        "schema": 3,
        "prerequisites": {
            key: bool(prerequisites[key])
            for key in STATIC_PREREQUISITES
            if key in prerequisites
        },
        "results": [
            {
                "name": result.name,
                "status": result.status,
                "mode": result.mode,
                "reason": result.reason,
                "clipboard_residue": result.clipboard_residue,
                "foreground": {
                    "parent_activation": result.foreground_parent,
                    "child_grant": result.foreground_grant,
                    "child_activation": result.foreground_child,
                },
            }
            for result in results
        ],
    }


def desktop_interactive() -> bool:
    """Return whether the input desktop is the normal interactive desktop."""
    return _input_desktop_name() == "Default"


def _input_desktop_name() -> str | None:
    """Read the input desktop name without switching or activating desktops."""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.OpenInputDesktop.argtypes = (
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        )
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        handle = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
        if not handle:
            return None
        try:
            name = ctypes.create_unicode_buffer(256)
            required = wintypes.DWORD()
            user32.GetUserObjectInformationW.argtypes = (
                wintypes.HANDLE,
                wintypes.INT,
                wintypes.LPVOID,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
            )
            user32.GetUserObjectInformationW.restype = wintypes.BOOL
            if not user32.GetUserObjectInformationW(
                handle,
                UOI_NAME,
                name,
                ctypes.sizeof(name),
                ctypes.byref(required),
            ):
                return None
            return name.value
        finally:
            user32.CloseDesktop(handle)
    except OSError:
        return None


def instance_active() -> bool:
    """Return True when another instance mutex exists or its state is unknown."""
    try:
        name = service._instance_name()
        mutex = service._kernel.OpenMutexW(0x00100000, False, name + "-mutex")
        if mutex:
            service._kernel.CloseHandle(mutex)
            return True
        return ctypes.get_last_error() != 2
    except OSError:
        return True


def assets_verified() -> bool:
    """Check pinned assets with the existing runtime validation."""
    home = os.environ.get("USERPROFILE")
    if not home:
        return False
    try:
        return check_assets(Paths.for_home(Path(home)))
    except (OSError, ValueError, UnicodeError):
        return False


def microphone_ready() -> bool:
    """Check the unique Line 1 virtual input/output formats without opening them."""

    try:
        import sounddevice as sd

        endpoints = resolve_virtual_endpoints(sd.query_devices(), sd.query_hostapis())
        sd.check_input_settings(
            device=endpoints.input_index, samplerate=16000, channels=1, dtype="int16"
        )
        sd.check_output_settings(
            device=endpoints.output_index, samplerate=16000, channels=1, dtype="int16"
        )
        return True
    except Exception:
        return False


def build_probes() -> dict[str, Callable[[], bool]]:
    """Return read-only readiness probes; none of them disturb the desktop."""
    return {
        "interactive_desktop": desktop_interactive,
        "no_running_instance": lambda: not instance_active(),
        "assets_verified": assets_verified,
        "microphone_ready": microphone_ready,
        "safe_worker_lifecycle": _safe_worker_lifecycle_ready,
    }


def _safe_worker_lifecycle_ready() -> bool:
    """Verify a Windows Job Object can be created before live audio starts."""
    try:
        job = _WindowsJob()
        job.close()
        return True
    except Exception:
        return False


def default_workspace_root() -> Path:
    """Owned temporary files live under the user's YAT tmp directory."""
    home = os.environ.get("USERPROFILE") or str(Path.home())
    return Paths.for_home(Path(home)).tmp


def _injected(hold):
    """Self-check one injected scenario and classify its result honestly."""
    try:
        checked = bool(hold())
    except Exception:
        return Outcome(FAIL, INJECTED, REASON_CHECK_FAILED)
    if checked:
        return Outcome(PASS, INJECTED)
    return Outcome(FAIL, INJECTED, REASON_CHECK_FAILED)


class _RecordingLogger:
    """Collect allowlisted events in memory instead of writing a log file."""

    def __init__(self) -> None:
        """Start with an empty event list."""
        self.events: list[dict] = []

    def info(self, message: str) -> None:
        """Record one serialized diagnostic line when it parses cleanly."""
        record = json.loads(message)
        if isinstance(record, dict):
            self.events.append(record)


class _FaultLogger(_RecordingLogger):
    """Record events until one carries a marked outcome, then raise."""

    def __init__(self, marker: str) -> None:
        """Store the serialized value that triggers the injected fault."""
        super().__init__()
        self._marker = f'"{marker}"'

    def info(self, message: str) -> None:
        """Raise once an event carries the marker; record all others."""
        if self._marker in message:
            raise RuntimeError("injected logging fault")
        super().info(message)


class _CountingRecorder:
    """Fake microphone that counts lifecycle calls without hardware."""

    def __init__(self, start_raises=False, close_raises=False):
        """Optionally fail at start or close to exercise cleanup origins."""
        self.starts = 0
        self.closes = 0
        self._start_raises = start_raises
        self._close_raises = close_raises

    def start(self):
        """Count one recording start; optionally raise instead."""
        if self._start_raises:
            raise RuntimeError("injected microphone fault")
        self.starts += 1

    def stop(self):
        """Return fixed-size fake samples so audio metrics stay numeric."""
        return SimpleNamespace(size=16000)

    def close(self):
        """Count cleanup; optionally raise to exercise failure logging."""
        self.closes += 1
        if self._close_raises:
            raise RuntimeError("injected recorder fault")


class _FakeRecognizer:
    """Return canned transcript text without running speech recognition."""

    def __init__(self, text=SYNTHETIC_TEXT):
        """Store the canned result returned for every transcription."""
        self._text = text

    def transcribe(self, samples, paths, session_id, cancellation):
        """Return the canned transcript immediately."""
        return self._text


def _submitted_paste(text, **kwargs):
    """Pretend a guarded submission succeeded without touching hardware."""
    return PasteOutcome.INPUT_SUBMITTED


def _owned_paths(tree: Path) -> Paths:
    """Build real app paths that live inside one owned directory."""
    return Paths(
        root=tree,
        model=tree / "models" / MODEL_NAME,
        vad_model=tree / "vad.bin",
        cli=tree / "whisper-cli.exe",
        tmp=tree / "tmp",
        log=tree / "logs" / "app.jsonl",
    )


def _close_logs(logger) -> None:
    """Release owned log handles so cleanup can delete the tree."""
    for handler in list(getattr(logger, "handlers", ())):
        logger.removeHandler(handler)
        handler.close()


def _error_categories(events: list[dict]) -> list[str]:
    """Collect logged error categories in the order they were written."""
    return [
        item.get("error_category", "")
        for item in events
        if item.get("event") == "error"
    ]


def _log_records(text: str) -> list[dict]:
    """Parse written log lines, skipping anything that is not JSON."""
    records = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _happy_flow(paths, logger, *, paste, copy, text):
    """Drive one recording through the controller to a finished insertion."""
    seen = {"states": []}
    snapshot = TargetSnapshot(hwnd=1, runtime_id=(9, 9))
    controller = SessionController(
        paths=paths,
        logger=logger,
        recorder=_CountingRecorder(),
        recognizer=_FakeRecognizer(text),
        show_state=lambda state, shown=None: seen["states"].append((state, shown)),
        schedule=lambda seconds, fn: None,
        worker=lambda job: job(),
        post=lambda fn: fn(),
        capture=lambda: TargetResult(TargetOutcome.MATCH, snapshot),
        focused=lambda target: TargetOutcome.MATCH,
        paste=paste,
        copy=copy,
    )
    controller.on_hotkey()  # start recording
    controller.on_hotkey()  # stop and complete the insertion
    return seen


def _run_drain_recovery(workspace) -> Outcome:
    """Log a failing queued callback and confirm draining reschedules itself."""

    def check():
        tree = workspace.new_tree()
        paths = _owned_paths(tree)
        loop_calls = []
        app = Runtime(
            paths=paths,
            indicator=SimpleNamespace(
                show=lambda state, text=None: None,
                clipboard_owner=lambda: 0,
                close=lambda: None,
            ),
            listener=SimpleNamespace(start=lambda fn: None, stop=lambda: None),
            loop=SimpleNamespace(after=lambda ms, fn: loop_calls.append((ms, fn))),
            assets_ok=lambda owned: True,
            recorder=_CountingRecorder(),
        )
        if not app.start():
            return False
        try:

            def explode():
                raise RuntimeError("injected queue fault")

            app.queue.put(explode)
            app.drain()
            records = _log_records(paths.log.read_text(encoding="utf-8"))
            logged = any(
                record.get("session_id") == "drain"
                and record.get("event") == "error"
                and record.get("error_category") == "unknown"
                for record in records
            )
            # Drain must always reschedule itself on the loop after handling.
            rescheduled = loop_calls[-1] == (50, app.drain)
            return logged and rescheduled
        finally:
            _close_logs(app.logger)

    return _injected(check)


def _run_recovered_text_copyable(workspace) -> Outcome:
    """Keep the result of a failed paste copyable instead of lost."""

    def check():
        tree = workspace.new_tree()
        paths = _owned_paths(tree)
        copies = []

        def explode(text, **kwargs):
            raise RuntimeError("injected paste fault")

        def capture_copy(shown):
            copies.append(shown)
            return ClipboardOutcome.COPIED

        seen = _happy_flow(
            paths,
            _RecordingLogger(),
            paste=explode,
            copy=capture_copy,
            text=SYNTHETIC_TEXT,
        )
        # Slice access keeps an empty history failing the check safely.
        return copies[-1:] == [SYNTHETIC_TEXT] and seen["states"][-1:] == [
            ("copy", SYNTHETIC_TEXT)
        ]

    return _injected(check)


def _run_no_duplicate_after_submit(workspace) -> Outcome:
    """Never offer a duplicate paste when reporting fails after submission."""

    def check():
        tree = workspace.new_tree()
        paths = _owned_paths(tree)
        copies = []

        def capture_copy(shown):
            copies.append(shown)
            return ClipboardOutcome.COPIED

        seen = _happy_flow(
            paths,
            _FaultLogger("input_submitted"),
            paste=_submitted_paste,
            copy=capture_copy,
            text=SYNTHETIC_TEXT,
        )
        return copies == [] and seen["states"][-1:] == [("idle", None)]

    return _injected(check)


def _run_logging_privacy(workspace) -> Outcome:
    """Diagnostic logs record metrics but never transcript text."""

    def check():
        tree = workspace.new_tree()
        paths = _owned_paths(tree)
        logger = make_logger(paths.log)
        try:
            copies = []

            def capture_copy(shown):
                copies.append(shown)
                return ClipboardOutcome.COPIED

            _happy_flow(
                paths,
                logger,
                paste=_submitted_paste,
                copy=capture_copy,
                text=FAKE_SECRET,
            )
            content = paths.log.read_text(encoding="utf-8")
            return (
                FAKE_SECRET not in content
                and '"event": "result"' in content
                and copies == []
            )
        finally:
            _close_logs(logger)

    return _injected(check)


def _run_start_failure_cleanup_origin(workspace) -> Outcome:
    """Close the opened microphone exactly once when a UI-stage fault hits."""

    def check():
        tree = workspace.new_tree()
        paths = _owned_paths(tree)
        logger = _RecordingLogger()
        recorder = _CountingRecorder(close_raises=True)
        snapshot = TargetSnapshot(hwnd=1, runtime_id=(9, 9))
        states = []

        def explode(seconds, fn):
            raise RuntimeError("injected schedule fault")

        controller = SessionController(
            paths=paths,
            logger=logger,
            recorder=recorder,
            recognizer=_FakeRecognizer(),
            show_state=lambda state, shown=None: states.append((state, shown)),
            schedule=explode,
            worker=lambda job: job(),
            post=lambda fn: fn(),
            capture=lambda: TargetResult(TargetOutcome.MATCH, snapshot),
            focused=lambda target: TargetOutcome.MATCH,
        )
        # One press only; a second would retry the failing start and count twice.
        controller.on_hotkey()
        return (
            _error_categories(logger.events) == ["microphone", "ui"]
            and recorder.closes == 1
            and states[-1:] == [("error", "Recording could not be started.")]
        )

    return _injected(check)


def _run_start_error_categories(workspace) -> Outcome:
    """Capture and microphone faults map to their own error categories."""

    def check():
        tree = workspace.new_tree()
        paths = _owned_paths(tree)
        logger = _RecordingLogger()
        recorder = _CountingRecorder(start_raises=True)
        snapshot = TargetSnapshot(hwnd=1, runtime_id=(9, 9))
        states = []
        captures = {"count": 0}

        def capture_once():
            captures["count"] += 1
            if captures["count"] == 1:
                raise RuntimeError("injected capture fault")
            return TargetResult(TargetOutcome.MATCH, snapshot)

        controller = SessionController(
            paths=paths,
            logger=logger,
            recorder=recorder,
            recognizer=_FakeRecognizer(),
            show_state=lambda state, shown=None: states.append((state, shown)),
            schedule=lambda seconds, fn: None,
            worker=lambda job: job(),
            post=lambda fn: fn(),
            capture=capture_once,
            focused=lambda target: TargetOutcome.MATCH,
        )
        controller.on_hotkey()  # fails at the capture stage
        controller.on_hotkey()  # now fails at the microphone stage
        return (
            _error_categories(logger.events) == ["focus", "microphone"]
            and recorder.closes == 0
            and states[-2:]
            == [
                ("error", "Could not identify the target window."),
                ("error", "Microphone could not be opened."),
            ]
        )

    return _injected(check)


class _BoundedWorker:
    """Run one verification job and bound the caller's wait for termination."""

    def __init__(self, timeout: float = 2.0):
        self.timeout = timeout
        self.thread = None

    def __call__(self, job):
        self.thread = threading.Thread(target=job, daemon=True)
        self.thread.start()

    def wait(self) -> bool:
        """Wait at most the configured interval and report true termination."""
        if self.thread is None:
            return True
        self.thread.join(self.timeout)
        return not self.thread.is_alive()


def _run_bounded_worker_lifecycle(workspace) -> Outcome:
    """Prove owned audio is cleaned only after bounded worker termination."""

    def check():
        worker = _BoundedWorker(timeout=0.02)
        release = threading.Event()
        worker(lambda: release.wait())
        audio = workspace.new_file(".wav")
        # A live worker means cleanup is unsafe; retain owned data until it exits.
        timed_out = not worker.wait()
        if audio.exists() and timed_out:
            release.set()
            terminated = worker.wait()
        else:
            terminated = False
        if terminated:
            audio.unlink(missing_ok=True)
        return timed_out and terminated and not audio.exists()

    return _injected(check)


def _clipboard_is_empty() -> bool:
    """Return True only when the clipboard has no formats."""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
        user32.EnumClipboardFormats.restype = wintypes.UINT
        if not user32.OpenClipboard(None):
            return False
        try:
            ctypes.set_last_error(0)
            first = user32.EnumClipboardFormats(0)
            return first == 0 and ctypes.get_last_error() == 0
        finally:
            user32.CloseClipboard()
    except Exception:
        return False


def _clipboard_formats(user32) -> list[int]:
    """Enumerate clipboard formats while the caller owns the clipboard lock."""
    user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
    user32.EnumClipboardFormats.restype = wintypes.UINT
    found = []
    ctypes.set_last_error(0)
    current = user32.EnumClipboardFormats(0)
    if current == 0 and ctypes.get_last_error():
        raise OSError("Cannot enumerate clipboard formats")
    while current:
        found.append(int(current))
        ctypes.set_last_error(0)
        current = user32.EnumClipboardFormats(current)
        if current == 0 and ctypes.get_last_error():
            raise OSError("Cannot enumerate clipboard formats")
    return found


def _clear_test_clipboard(
    expected_sequence: int,
    *,
    sequence_number: Callable[[], int],
    open_clipboard: Callable[[], bool],
    clipboard_formats: Callable[[], list[int]],
    empty_clipboard: Callable[[], bool],
    close_clipboard: Callable[[], None],
) -> bool:
    """Clear only our Unicode payload while holding the clipboard lock."""
    if not open_clipboard():
        return False
    try:
        # The lock prevents another writer between this check and EmptyClipboard.
        if sequence_number() != expected_sequence:
            return False
        if clipboard_formats() != [13]:
            return False
        return empty_clipboard()
    finally:
        close_clipboard()


def _claim_empty_clipboard(
    expected_sequence: int,
    *,
    sequence_number: Callable[[], int],
    open_clipboard: Callable[[], bool],
    clipboard_formats: Callable[[], list[int]],
    write_payload: Callable[[], bool],
    close_clipboard: Callable[[], None],
) -> bool:
    """Write only into an unchanged clipboard after explicit mutation consent."""
    if not open_clipboard():
        return False
    try:
        if sequence_number() != expected_sequence:
            return False
        return write_payload()
    finally:
        close_clipboard()


def _clear_owned_clipboard(expected_sequence: int) -> bool:
    """Clear our test clipboard payload only if no writer changed it."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
    user32.EnumClipboardFormats.restype = wintypes.UINT

    return _clear_test_clipboard(
        expected_sequence,
        sequence_number=lambda: int(user32.GetClipboardSequenceNumber()),
        open_clipboard=lambda: bool(user32.OpenClipboard(None)),
        clipboard_formats=lambda: _clipboard_formats(user32),
        empty_clipboard=lambda: bool(user32.EmptyClipboard()),
        close_clipboard=user32.CloseClipboard,
    )


class _TestInsertion(WindowsInsertion):
    """Replace the clipboard only after explicit mutation consent."""

    def __init__(self, owner: int):
        super().__init__(owner)
        user32 = ctypes.windll.user32
        user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
        self._initial_sequence = int(user32.GetClipboardSequenceNumber())
        self.sequence_number: int | None = None

    def set_clipboard(self, text: str) -> bool:
        if not self.owner:
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel.GlobalLock.restype = ctypes.c_void_p
        kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        kernel.GlobalFree.argtypes = [wintypes.HGLOBAL]
        user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        user32.SetClipboardData.restype = wintypes.HANDLE
        user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
        user32.EnumClipboardFormats.restype = wintypes.UINT
        data = (text + "\0").encode("utf-16-le")
        handle = kernel.GlobalAlloc(0x0002, len(data))
        if not handle:
            return False
        owned = True
        try:
            pointer = kernel.GlobalLock(handle)
            if not pointer:
                return False
            ctypes.memmove(pointer, data, len(data))
            kernel.GlobalUnlock(handle)

            def write_payload() -> bool:
                nonlocal owned
                if not user32.EmptyClipboard():
                    return False
                if not user32.SetClipboardData(13, handle):
                    return False
                owned = False
                self.sequence_number = int(user32.GetClipboardSequenceNumber())
                return True

            return _claim_empty_clipboard(
                self._initial_sequence,
                sequence_number=lambda: int(user32.GetClipboardSequenceNumber()),
                open_clipboard=lambda: bool(user32.OpenClipboard(self.owner)),
                clipboard_formats=lambda: _clipboard_formats(user32),
                write_payload=write_payload,
                close_clipboard=user32.CloseClipboard,
            )
        finally:
            if owned:
                kernel.GlobalFree(handle)


def _matching_capture(
    owner_hwnd: int, attempts: int = 10, focused_hwnd: Callable[[], int] | None = None
) -> TargetResult | None:
    """Capture only the owned top-level window and its focused child."""
    for _ in range(attempts):
        captured = capture_target_result()
        if (
            captured.outcome == TargetOutcome.MATCH
            and captured.target is not None
            and captured.target.hwnd == owner_hwnd
            and (focused_hwnd is None or bool(focused_hwnd()))
        ):
            return captured
        time.sleep(0.05)
    return None


def _stable_focus(target: TargetSnapshot, checks: int = 3) -> bool:
    """Repeat the production focus check until it agrees every time."""
    for index in range(checks):
        if index:
            time.sleep(0.05)
        outcome = check_focus(target)
        if not isinstance(outcome, TargetOutcome) or outcome != TargetOutcome.MATCH:
            return False
    return True


def _focus_still_matches(
    target: TargetSnapshot | None,
    owner_hwnd: int | None = None,
    focused_hwnd: Callable[[], int] | None = None,
) -> bool:
    """Require the captured window and live focused child to remain owned."""
    return (
        target is not None
        and (owner_hwnd is None or target.hwnd == owner_hwnd)
        and check_focus(target) == TargetOutcome.MATCH
        and (focused_hwnd is None or bool(focused_hwnd()))
    )


def _focused_window(root, focused_entry: int | None = None) -> int:
    """Return the exact focused entry only when it belongs to the owned root."""
    try:
        user32 = ctypes.windll.user32
        user32.GetFocus.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        focus = int(user32.GetFocus() or 0)
        if not focus:
            return 0
        # Tk's winfo_id() can identify a child HWND rather than the native
        # top-level wrapper. Compare GA_ROOT ancestors, not the Tk widget ID.
        tk_window = int(root.winfo_id())
        owner = int(user32.GetAncestor(tk_window, 2) or tk_window)
        focused_owner = int(user32.GetAncestor(focus, 2) or focus)
        if focused_owner != owner:
            return 0
        if focused_entry is not None and focus != focused_entry:
            return 0
        return focus
    except Exception:
        return 0


def _owned_root_hwnd(root) -> int:
    user32 = ctypes.windll.user32
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    hwnd = int(root.winfo_id())
    return int(user32.GetAncestor(hwnd, 2) or hwnd)


def _allow_child_foreground(pid: int) -> bool:
    """Allow only the opted-in scenario process to activate its owned window."""
    allow = ctypes.windll.user32.AllowSetForegroundWindow
    allow.argtypes = [wintypes.DWORD]
    allow.restype = wintypes.BOOL
    return bool(allow(pid))


def _activate_owned_window(root) -> bool:
    """Temporarily attach this thread to activate only the owned test window."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    owner = _owned_root_hwnd(root)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    current_thread = int(kernel32.GetCurrentThreadId())
    foreground = int(user32.GetForegroundWindow() or 0)
    foreground_thread = (
        int(user32.GetWindowThreadProcessId(foreground, None)) if foreground else 0
    )
    if not owner or not foreground_thread:
        return False
    if foreground_thread == current_thread:
        return (
            bool(user32.SetForegroundWindow(owner))
            and int(user32.GetForegroundWindow() or 0) == owner
        )
    if not user32.AttachThreadInput(current_thread, foreground_thread, True):
        return False
    try:
        return (
            bool(user32.SetForegroundWindow(owner))
            and int(user32.GetForegroundWindow() or 0) == owner
        )
    finally:
        user32.AttachThreadInput(current_thread, foreground_thread, False)


def _create_handoff_window():
    """Create the owned parent window used to establish foreground authority."""
    import tkinter as tk

    root = tk.Tk()
    root.title("YAT verification handoff")
    tk.Label(root, text="Preparing owned test window").pack(padx=16, pady=8)
    root.update()
    return root


def _live_owned_window_focus() -> Outcome:
    """Prove capture and focus checks agree on the harness-owned window."""
    import tkinter as tk

    root = tk.Tk()
    try:
        entry = tk.Entry(root)
        entry.pack()
        root.update()
        if not _activate_owned_window(root):
            return Outcome(BLOCKED, LIVE, REASON_FOREGROUND_DENIED)
        owner = _owned_root_hwnd(root)
        entry.focus_set()
        root.update()

        def focused() -> int:
            # Tk widgets share the root's native HWND; UIA runtime identity
            # (checked below) proves the exact Entry is focused.
            return _focused_window(root)

        captured = _matching_capture(owner, focused_hwnd=focused)
        if captured is None or captured.target is None:
            return Outcome(BLOCKED, LIVE, REASON_FOCUS_LOST)
        if not _stable_focus(captured.target) or not _focus_still_matches(
            captured.target, owner, focused
        ):
            return Outcome(FAIL, LIVE, REASON_CHECK_FAILED)
        return Outcome(PASS, LIVE)
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass


def _live_clipboard_paste_roundtrip() -> Outcome:
    """Paste synthetic text into an owned field; clipboard residue is uncertain."""
    import tkinter as tk

    root = tk.Tk()
    insertion = None
    submitted = False
    outcome = Outcome(FAIL, LIVE, REASON_CHECK_FAILED)
    try:
        entry = tk.Entry(root, width=48)
        entry.pack(padx=16, pady=16)
        root.update()
        if not _activate_owned_window(root):
            return Outcome(BLOCKED, LIVE, REASON_FOREGROUND_DENIED)
        owner = _owned_root_hwnd(root)
        entry.focus_set()
        root.update()
        target = _matching_capture(owner, focused_hwnd=lambda: _focused_window(root))
        if target is None or target.target is None or not _stable_focus(target.target):
            outcome = Outcome(BLOCKED, LIVE, REASON_FOCUS_LOST)
        else:
            insertion = _TestInsertion(owner)
            paste_result = paste_text_result(
                SYNTHETIC_TEXT,
                api=insertion,
                guard=lambda: _focus_still_matches(
                    target.target, owner, lambda: _focused_window(root)
                ),
            )
            submitted = paste_result == PasteOutcome.INPUT_SUBMITTED
            root.update()
            if submitted and entry.get() == SYNTHETIC_TEXT:
                outcome = Outcome(PASS, LIVE)
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass
    residue = insertion is not None and insertion.sequence_number is not None
    return replace(
        outcome,
        reason=REASON_CLIPBOARD_RESIDUE if outcome.status == PASS else outcome.reason,
        clipboard_residue=residue,
    )


def _live_end_to_end_worker(workspace: OwnedWorkspace) -> Outcome:  # noqa: C901
    """Play local synthetic speech into Line 1, capture, recognize, and paste."""
    import tkinter as tk

    import numpy as np
    import sounddevice as sd

    from transcriber.recognizer import RecognitionError

    expected_phrase = "the quick brown fox jumps over the lazy dog"
    root = tk.Tk()
    recognizer = None
    controller = None
    logger = _RecordingLogger()
    insertion = None
    entry = None
    completion: list[tuple[str, str | None]] = []
    expected_text: list[str] = []
    messages: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
    timed_out = [False]
    stage_reason = [REASON_STAGE_FIXTURE]
    foreground_child = "not_run"

    def show_state(state, shown=None):
        del shown
        if state in {
            "idle",
            "error",
            "copy",
            "copy_focus",
            "copy_input",
            "copy_clipboard",
            "copy_failed",
        }:
            completion.append((state, None))
            root.after_idle(root.quit)

    def drain_messages():
        while True:
            try:
                callback = messages.get_nowait()
            except queue.Empty:
                break
            callback()
        if root.winfo_exists():
            root.after(20, drain_messages)

    def paste(text, **kwargs):
        normalized = " ".join(re.findall(r"[a-z]+", safe_text(text).casefold()))
        if normalized != expected_phrase:
            return PasteOutcome.CLIPBOARD_FAILED
        expected_text.append(safe_text(text))
        if insertion is None:
            return PasteOutcome.CLIPBOARD_FAILED
        return paste_text_result(text, api=insertion, **kwargs)

    try:
        tree = workspace.new_tree()
        paths = replace(
            Paths.for_home(Path(os.environ["USERPROFILE"])), tmp=tree / "tmp"
        )
        stage_reason[0] = REASON_STAGE_DEVICE
        endpoints = resolve_virtual_endpoints(sd.query_devices(), sd.query_hostapis())
        sd.check_input_settings(
            device=endpoints.input_index, samplerate=16000, channels=1, dtype="int16"
        )
        sd.check_output_settings(
            device=endpoints.output_index, samplerate=16000, channels=1, dtype="int16"
        )
        fixture = workspace.new_file(".wav")
        stage_reason[0] = REASON_STAGE_FIXTURE
        _create_local_speech_fixture(fixture, expected_phrase)
        with wave.open(str(fixture), "rb") as source:
            rate = source.getframerate()
            channels = source.getnchannels()
            samples = np.frombuffer(source.readframes(source.getnframes()), dtype="<i2")
        if not samples.size or not np.any(samples):
            return Outcome(FAIL, LIVE, REASON_VIRTUAL_SIGNAL_MISSING)
        recorder = Recorder(device=endpoints.input_index)
        recognizer = Recognizer(cast(Logger, logger))
        entry = tk.Entry(root, width=48)
        entry.pack(padx=16, pady=8)
        prompt = tk.Label(root, text="Playing a local synthetic test phrase.")
        prompt.pack(padx=16, pady=8)
        root.update()
        stage_reason[0] = REASON_STAGE_FOCUS
        if not _activate_owned_window(root):
            foreground_child = "failure"
            return Outcome(
                BLOCKED,
                LIVE,
                REASON_FOREGROUND_DENIED,
                foreground_child=foreground_child,
            )
        foreground_child = "success"
        owner = _owned_root_hwnd(root)
        entry.focus_set()
        root.update()

        def focused():
            # Tk entries may share the root HWND. Verify the owned window here;
            # capture_target/check_focus enforce the exact focused UIA identity.
            return _focused_window(root)

        def capture_owned():
            return _matching_capture(owner, focused_hwnd=focused)

        def focused_target(target):
            return (
                TargetOutcome.MATCH
                if _focus_still_matches(target, owner, focused)
                else TargetOutcome.CHANGED
            )

        insertion = _TestInsertion(owner)
        controller = SessionController(
            paths=paths,
            logger=logger,
            recorder=recorder,
            recognizer=recognizer,
            show_state=show_state,
            schedule=lambda seconds, fn: root.after(int(seconds * 1000), fn),
            worker=lambda job: threading.Thread(target=job, daemon=True).start(),
            post=messages.put,
            capture=capture_owned,
            focused=focused_target,
            paste=paste,
            copy=lambda text: ClipboardOutcome.FAILED,
        )
        stage_reason[0] = REASON_STAGE_RECORD

        def timeout():
            if controller is not None and controller.state != "idle":
                timed_out[0] = True
                completion.append(("timeout", None))
                root.quit()

        root.after(20, drain_messages)
        root.after(750, controller.on_hotkey)

        def play_fixture():
            try:
                stage_reason[0] = REASON_STAGE_PLAYBACK
                sd.play(
                    samples.reshape(-1, channels),
                    samplerate=rate,
                    device=endpoints.output_index,
                    blocking=True,
                )
            except Exception:
                completion.append(("playback-error", None))
            finally:
                if root.winfo_exists():
                    stage_reason[0] = REASON_STAGE_RECORD
                    root.after(100, controller.on_hotkey)

        root.after(1100, play_fixture)
        root.after(45000, timeout)
        root.mainloop()
        stage_reason[0] = _live_failure_stage(completion, logger.events)
        outcome = (
            Outcome(FAIL, LIVE, _live_failure_stage(completion, logger.events))
            if timed_out[0]
            or completion[-1:] == [("playback-error", None)]
            or not _end_to_end_completed(
                completion, controller, recorder, expected_text, entry, expected_phrase
            )
            else Outcome(PASS, LIVE)
        )
    except RecognitionError:
        outcome = Outcome(FAIL, LIVE, REASON_STAGE_RECOGNITION)
    except Exception:
        outcome = Outcome(FAIL, LIVE, stage_reason[0])
    finally:
        try:
            if controller is not None:
                controller.close()
        finally:
            try:
                if recognizer is not None:
                    recognizer.close()
            finally:
                _close_logs(logger)
                try:
                    root.destroy()
                except tk.TclError:
                    pass
    residue = insertion is not None and insertion.sequence_number is not None
    return replace(
        outcome,
        reason=REASON_CLIPBOARD_RESIDUE if outcome.status == PASS else outcome.reason,
        clipboard_residue=residue,
        foreground_child=foreground_child,
    )


def _create_local_speech_fixture(path: Path, phrase: str) -> None:
    """Use the installed Windows System.Speech voice; no fixture is downloaded."""
    if os.name != "nt":
        raise OSError("Windows local speech synthesis is required")
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$s.SetOutputToWaveFile($env:YAT_FIXTURE_PATH); "
        "$s.Speak($env:YAT_FIXTURE_TEXT); $s.Dispose()"
    )
    subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
        ],
        check=True,
        timeout=20,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "YAT_FIXTURE_PATH": str(path),
            "YAT_FIXTURE_TEXT": phrase,
        },
    )


def _end_to_end_completed(
    completion, controller, recorder, expected_text, entry, expected_phrase
):
    """Check recognition, insertion, idle state, and recorder cleanup."""
    return (
        completion[-1:] == [("idle", None)]
        and controller.state == "idle"
        and recorder._stream is None
        and not recorder._backend_owned
        and bool(expected_text)
        and " ".join(re.findall(r"[a-z]+", entry.get().casefold())) == expected_phrase
    )


def _live_failure_stage(completion, events) -> str:
    """Map only known state/event names to bounded stage diagnostics."""
    names = {event.get("event") for event in events if isinstance(event, dict)}
    errors = {
        event.get("error_category")
        for event in events
        if isinstance(event, dict) and event.get("event") == "error"
    }
    states = {state for state, _ in completion}
    if "focus" in errors or "focus_check" in names:
        return REASON_STAGE_FOCUS
    if "microphone" in errors:
        return REASON_STAGE_RECORD
    if "paste" in names or states.intersection(
        {"copy", "copy_focus", "copy_input", "copy_clipboard", "copy_failed"}
    ):
        return REASON_STAGE_PASTE
    if (
        "audio" in names
        or "transcribing" in states
        or errors.intersection(
            {"cli_missing", "cli_failed", "cli_timeout", "model", "unknown"}
        )
    ):
        return REASON_STAGE_RECOGNITION
    if "recording" in names or "mic_open" in names:
        return REASON_STAGE_RECORD
    if "playback-error" in states:
        return REASON_STAGE_PLAYBACK
    if "timeout" in states:
        return REASON_STAGE_COMPLETION
    return REASON_STAGE_RECORD


def _end_to_end_clipboard_cleanup(insertion: _TestInsertion) -> Outcome | None:
    """Return a bounded failure if the owned clipboard cannot be cleared."""
    if insertion.sequence_number is None:
        return None
    if not _clear_owned_clipboard(insertion.sequence_number):
        return Outcome(BLOCKED, LIVE, REASON_CLIPBOARD_CHANGED)
    return None


class _WindowsJob:
    """Own a Windows Job Object that can terminate a worker and its descendants."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Windows Job Objects are required")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL
        self.kernel.AssignProcessToJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
        ]
        self.kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        self.kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.kernel.TerminateJobObject.restype = wintypes.BOOL
        self.kernel.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self.kernel.QueryInformationJobObject.restype = wintypes.BOOL
        self.kernel.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        self.kernel.SetInformationJobObject.restype = wintypes.BOOL
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

        class BasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [
                (name, ctypes.c_ulonglong)
                for name in (
                    "ReadOperationCount",
                    "WriteOperationCount",
                    "OtherOperationCount",
                    "ReadTransferCount",
                    "WriteTransferCount",
                    "OtherTransferCount",
                )
            ]

        class ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimit),
                ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        limits = ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        if not self.kernel.SetInformationJobObject(
            self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            self.close()
            raise ctypes.WinError(ctypes.get_last_error())

    def assign(self, process_handle: int) -> None:
        if not self.kernel.AssignProcessToJobObject(self.handle, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def terminate(self) -> None:
        if not self.kernel.TerminateJobObject(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def wait_empty(self, timeout: float) -> bool:
        class BasicAccounting(ctypes.Structure):
            _fields_ = [
                ("TotalUserTime", ctypes.c_longlong),
                ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong),
                ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaults", wintypes.DWORD),
                ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD),
                ("TotalTerminatedProcesses", wintypes.DWORD),
            ]

        deadline = time.monotonic() + max(0, timeout)
        while True:
            accounting = BasicAccounting()
            if not self.kernel.QueryInformationJobObject(
                self.handle,
                1,  # JobObjectBasicAccountingInformation
                ctypes.byref(accounting),
                ctypes.sizeof(accounting),
                None,
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if accounting.ActiveProcesses == 0:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.01, remaining))

    def close(self) -> None:
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def _live_end_to_end_child(root: str, result_queue, assigned) -> None:
    """Run the live scenario in an isolated child process."""
    assigned.wait()
    try:
        result = _live_end_to_end_worker(OwnedWorkspace(Path(root)))
        result_queue.put(
            (
                result.status,
                result.mode,
                result.reason,
                result.clipboard_residue,
                result.foreground_child,
            )
        )
    except BaseException:
        result_queue.put((FAIL, LIVE, REASON_CHECK_FAILED))


def _live_end_to_end(workspace: OwnedWorkspace) -> Outcome:  # noqa: C901
    """Bound the live scenario and kill its complete process tree on timeout."""
    context = multiprocessing.get_context("spawn")
    results = context.Queue()
    assigned = context.Event()
    tree = workspace.new_tree()
    process = context.Process(
        target=_live_end_to_end_child, args=(str(tree), results, assigned)
    )
    job = _WindowsJob()
    started = False
    assigned_to_job = False
    job_stage = ["start"]
    parent_activation = "not_run"
    child_grant = "not_run"
    parent_window = None
    try:
        parent_window = _create_handoff_window()
        process.start()
        started = True
        job_stage[0] = "assign"
        job.assign(process.sentinel)
        assigned_to_job = True
        job_stage[0] = "release"
        parent_activation = (
            "success" if _activate_owned_window(parent_window) else "failure"
        )
        if parent_activation != "success":
            job.terminate()
            process.join(10)
            if process.is_alive() or not job.wait_empty(10):
                workspace.cleanup_safe = False
                return Outcome(BLOCKED, LIVE, REASON_LIFECYCLE_UNSAFE)
            return Outcome(
                BLOCKED,
                LIVE,
                REASON_FOREGROUND_DENIED,
                foreground_parent=parent_activation,
            )
        child_grant = (
            "success"
            if process.pid is not None and _allow_child_foreground(process.pid)
            else "failure"
        )
        assigned.set()
        job_stage[0] = "wait"
        process.join(60)
        if process.is_alive():
            job.terminate()
            process.join(10)
            if process.is_alive() or not job.wait_empty(10):
                workspace.cleanup_safe = False
                return Outcome(BLOCKED, LIVE, REASON_LIFECYCLE_UNSAFE)
            return Outcome(FAIL, LIVE, REASON_STAGE_JOB, True)
        if not job.wait_empty(10):
            workspace.cleanup_safe = False
            return Outcome(BLOCKED, LIVE, REASON_LIFECYCLE_UNSAFE)
        job_stage[0] = "result"
        if process.exitcode != 0:
            reason = (
                REASON_STAGE_JOB_CRASH
                if process.exitcode is not None and process.exitcode < 0
                else REASON_STAGE_JOB_EXIT
            )
            return Outcome(FAIL, LIVE, reason, True)
        try:
            result = results.get(timeout=1)
        except queue.Empty:
            return Outcome(FAIL, LIVE, REASON_STAGE_JOB_RESULT_MISSING, True)
        if len(result) >= 5:
            status, mode, reason, clipboard_residue, foreground_child = result[:5]
        elif len(result) == 4:
            status, mode, reason, clipboard_residue = result
            foreground_child = "not_run"
        else:
            status, mode, reason = result
            clipboard_residue = status == PASS
            foreground_child = "not_run"
        if status == PASS:
            return Outcome(
                status,
                mode,
                REASON_CLIPBOARD_RESIDUE,
                True,
                parent_activation,
                child_grant,
                foreground_child,
            )
        return Outcome(
            status,
            mode,
            _known_reason(reason) or REASON_STAGE_JOB,
            clipboard_residue=bool(clipboard_residue),
            foreground_parent=parent_activation,
            foreground_grant=child_grant,
            foreground_child=foreground_child,
        )
    except Exception:
        if started and process.is_alive() and not assigned_to_job:
            process.terminate()
            process.join(10)
            if process.is_alive():
                workspace.cleanup_safe = False
        elif started and process.is_alive():
            try:
                job.terminate()
            finally:
                process.join(10)
                if process.is_alive() or not job.wait_empty(10):
                    workspace.cleanup_safe = False
        elif started and not job.wait_empty(10):
            workspace.cleanup_safe = False
        if not workspace.cleanup_safe:
            return Outcome(BLOCKED, LIVE, REASON_LIFECYCLE_UNSAFE)
        reason = {
            "start": REASON_STAGE_JOB_START,
            "assign": REASON_STAGE_JOB_ASSIGN,
            "release": REASON_STAGE_JOB_RELEASE,
            "wait": REASON_STAGE_JOB_WAIT,
            "result": REASON_STAGE_JOB_RESULT,
        }.get(job_stage[0], REASON_STAGE_JOB_PARENT)
        return Outcome(
            FAIL,
            LIVE,
            reason,
            True,
            parent_activation,
            child_grant,
        )
    finally:
        job.close()
        if started:
            process.close()
        if parent_window is not None:
            try:
                parent_window.destroy()
            except Exception:
                pass
        results.close()


def _live_indicator_overlay() -> Outcome:
    """Prove the overlay is visible while recording and hidden when idle."""
    import tkinter as tk

    root = tk.Tk()
    try:
        indicator = Indicator(root=root)
        user32 = ctypes.windll.user32
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        hwnd = root.winfo_id()
        indicator.show("recording")
        root.update()
        if not user32.IsWindowVisible(hwnd):
            return Outcome(FAIL, LIVE, REASON_CHECK_FAILED)
        indicator.show("idle")
        root.update()
        if user32.IsWindowVisible(hwnd):
            return Outcome(FAIL, LIVE, REASON_CHECK_FAILED)
        indicator.close()
    finally:
        try:
            # The adapter may already have destroyed the window.
            root.destroy()
        except tk.TclError:
            pass
    return Outcome(PASS, LIVE)


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(name="drain-recovery", run=_run_drain_recovery),
    Scenario(name="bounded-worker-lifecycle", run=_run_bounded_worker_lifecycle),
    Scenario(name="recovered-text-copyable", run=_run_recovered_text_copyable),
    Scenario(name="no-duplicate-after-submit", run=_run_no_duplicate_after_submit),
    Scenario(name="logging-privacy", run=_run_logging_privacy),
    Scenario(
        name="start-failure-cleanup-origin", run=_run_start_failure_cleanup_origin
    ),
    Scenario(name="start-error-categories", run=_run_start_error_categories),
    Scenario(
        name="owned-window-focus",
        requires=LIVE_REQUIRES,
        run=lambda workspace: _live_owned_window_focus(),
    ),
    Scenario(
        name="clipboard-paste-roundtrip",
        requires=LIVE_REQUIRES + ("clipboard_opt_in",),
        run=lambda workspace: _live_clipboard_paste_roundtrip(),
    ),
    Scenario(
        name="live-end-to-end",
        requires=LIVE_REQUIRES
        + (
            "assets_verified",
            "clipboard_opt_in",
            "microphone_opt_in",
            "microphone_ready",
            "safe_worker_lifecycle",
        ),
        run=_live_end_to_end,
    ),
    Scenario(
        name="indicator-overlay",
        requires=LIVE_REQUIRES,
        run=lambda workspace: _live_indicator_overlay(),
    ),
)


def main(argv: Sequence[str] | None = None) -> int:
    """Print the verification report; exit nonzero when any scenario fails."""
    parser = argparse.ArgumentParser(
        description=(
            "Run opt-in Windows verification scenarios and print a privacy-safe report."
        )
    )
    parser.add_argument(
        "--confirm-interactive",
        action="store_true",
        help="Opt in to owned-window side effects on an unlocked interactive desktop.",
    )
    parser.add_argument(
        "--confirm-clipboard-mutation",
        action="store_true",
        help="Allow clipboard mutation; the synthetic transcript may remain afterward.",
    )
    parser.add_argument(
        "--confirm-microphone",
        "--confirm-virtual-audio",
        action="store_true",
        dest="confirm_microphone",
        help="Opt in to recording synthetic speech from the virtual audio cable.",
    )
    args = parser.parse_args(argv)
    probes = build_probes()
    probes = {
        **probes,
        "clipboard_opt_in": lambda: args.confirm_clipboard_mutation,
        "microphone_opt_in": lambda: args.confirm_microphone,
    }
    results = run_verification(
        SCENARIOS,
        probes,
        OwnedWorkspace(default_workspace_root()),
        opt_in=args.confirm_interactive,
    )
    report = render_report(results, preflight(probes))
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if any(result.status == FAIL for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
