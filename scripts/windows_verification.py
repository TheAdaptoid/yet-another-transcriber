"""Opt-in Windows verification harness with privacy-safe reports."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from transcriber import service
from transcriber.__main__ import check_assets
from transcriber.config import Paths

PASS = "pass"
FAIL = "fail"
BLOCKED = "blocked"
LIVE = "live"
INJECTED = "injected"
NONE = "none"

STATUSES = frozenset({PASS, FAIL, BLOCKED})
MODES = frozenset({LIVE, INJECTED, NONE})

SCENARIO_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SUFFIX_PATTERN = re.compile(r"^\.[a-z0-9]{1,8}$")
REASON_LIMIT = 160
DESKTOP_READOBJECTS = 0x0001

REASON_OPT_IN_REQUIRED = "explicit interactive opt-in is required"
REASON_DESKTOP_UNAVAILABLE = "an unlocked interactive desktop is unavailable"
REASON_INSTANCE_RUNNING = "another YAT instance is running and will not be interrupted"
REASON_ASSETS_MISSING = "runtime assets or manifest verification failed"
REASON_FOCUS_LOST = "the focused window is no longer the owned test target"
REASON_CLIPBOARD_UNSAFE = "clipboard contents cannot be preserved safely"
REASON_PROBE_UNAVAILABLE = "prerequisite check is unavailable"
REASON_SCENARIO_ERROR = "scenario raised an unexpected error; details withheld"
REASON_INVALID_RESULT = "scenario produced an invalid result"

PREREQUISITES: Mapping[str, str] = {
    "interactive_desktop": REASON_DESKTOP_UNAVAILABLE,
    "no_running_instance": REASON_INSTANCE_RUNNING,
    "assets_verified": REASON_ASSETS_MISSING,
    "owned_focus": REASON_FOCUS_LOST,
    "clipboard_preservable": REASON_CLIPBOARD_UNSAFE,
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
        REASON_CLIPBOARD_UNSAFE,
        REASON_PROBE_UNAVAILABLE,
        REASON_SCENARIO_ERROR,
        REASON_INVALID_RESULT,
    }
)


@dataclass(frozen=True)
class Outcome:
    """What a scenario executor reports after it runs."""

    status: str
    mode: str
    reason: str = ""


@dataclass(frozen=True)
class ScenarioResult:
    """One privacy-safe, three-valued scenario outcome for the report."""

    name: str
    status: str
    mode: str
    reason: str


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

    def new_file(self, suffix: str) -> Path:
        """Create a tracked empty file under the owned root directory."""
        if not SUFFIX_PATTERN.fullmatch(suffix):
            raise ValueError("Unsafe file suffix")
        path = self.root / f"{self.PREFIX}{uuid.uuid4().hex[:12]}{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        self._owned.append(path)
        return path

    def cleanup(self) -> None:
        """Delete tracked files; leave every unowned file untouched."""
        for path in self._owned:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
        self._owned.clear()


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
    if isinstance(outcome, Outcome) and outcome.status == BLOCKED:
        return ScenarioResult(name, BLOCKED, NONE, _known_reason(outcome.reason))
    if (
        isinstance(outcome, Outcome)
        and outcome.status in STATUSES
        and outcome.mode in (LIVE, INJECTED)
    ):
        return ScenarioResult(
            name, outcome.status, outcome.mode, _known_reason(outcome.reason)
        )
    return ScenarioResult(name, FAIL, NONE, REASON_INVALID_RESULT)


def render_report(
    results: Sequence[ScenarioResult], prerequisites: Mapping[str, bool]
) -> dict[str, object]:
    """Build the fixed-schema report from allowlisted fields only."""
    return {
        "schema": 1,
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
            }
            for result in results
        ],
    }


def desktop_interactive() -> bool:
    """Best-effort read-only check that an input desktop can be opened."""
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
            return False
        user32.CloseDesktop(handle)
        return True
    except OSError:
        return False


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


def build_probes() -> dict[str, Callable[[], bool]]:
    """Return read-only readiness probes; none of them disturb the desktop."""
    return {
        "interactive_desktop": desktop_interactive,
        "no_running_instance": lambda: not instance_active(),
        "assets_verified": assets_verified,
    }


def default_workspace_root() -> Path:
    """Owned temporary files live under the user's YAT tmp directory."""
    home = os.environ.get("USERPROFILE") or str(Path.home())
    return Paths.for_home(Path(home)).tmp


# Scenario implementations are added by the Windows scenario task.
SCENARIOS: tuple[Scenario, ...] = ()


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
    args = parser.parse_args(argv)
    probes = build_probes()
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
