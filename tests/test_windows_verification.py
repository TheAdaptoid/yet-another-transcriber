"""Regression tests for the opt-in Windows verification harness."""

import ctypes
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "windows_verification.py"
spec = importlib.util.spec_from_file_location("windows_verification", SCRIPT)
runner = importlib.util.module_from_spec(spec)
# Dataclasses resolve string annotations through sys.modules; register first.
sys.modules["windows_verification"] = runner
spec.loader.exec_module(runner)

INJECTED_SCENARIO_NAMES = frozenset(
    {
        "drain-recovery",
        "recovered-text-copyable",
        "no-duplicate-after-submit",
        "logging-privacy",
        "start-failure-cleanup-origin",
        "start-error-categories",
        "bounded-worker-lifecycle",
    }
)
LIVE_SCENARIO_NAMES = frozenset(
    {
        "owned-window-focus",
        "clipboard-paste-roundtrip",
        "indicator-overlay",
        "live-end-to-end",
    }
)
LIVE_SEAM_NAMES = (
    "_live_owned_window_focus",
    "_live_clipboard_paste_roundtrip",
    "_live_indicator_overlay",
)


def scenario_named(name):
    """Return one registry scenario by name."""
    return next(scenario for scenario in runner.SCENARIOS if scenario.name == name)


def live_scenarios():
    """Return the registry scenarios that need an interactive desktop."""
    return [s for s in runner.SCENARIOS if s.name in LIVE_SCENARIO_NAMES]


def ready_probes(**overrides):
    """Return readiness probes; overrides may set False or raise an error."""
    probes: dict[str, object] = {key: lambda: True for key in runner.PREREQUISITES}
    for key, value in overrides.items():
        if isinstance(value, BaseException):

            def failing(error=value):
                raise error

            probes[key] = failing
        else:
            probes[key] = lambda ready=bool(value): ready
    return probes


def stub_handoff(monkeypatch, events=None):
    """Replace the parent-owned window used by live job supervision."""
    events = events if events is not None else []

    class Window:
        def destroy(self):
            events.append("parent-window-destroy")

    monkeypatch.setattr(runner, "_create_handoff_window", Window)
    monkeypatch.setattr(
        runner,
        "_activate_owned_window",
        lambda window: events.append("parent-activate") or True,
    )


def test_scenario_definition_rejects_unsafe_names_and_prerequisites():
    outcome = runner.Outcome(runner.PASS, runner.LIVE)
    with pytest.raises(ValueError):
        runner.Scenario(name="Bad Name", run=lambda workspace: outcome)
    with pytest.raises(ValueError):
        runner.Scenario(
            name="ok-name", requires=("unknown-check",), run=lambda workspace: outcome
        )


def test_missing_opt_in_blocks_scenarios_before_probes_or_side_effects():
    probe_calls = []

    def probe(key):
        probe_calls.append(key)
        return True

    probes = {key: (lambda key=key: probe(key)) for key in runner.PREREQUISITES}
    ran = []

    def execute(workspace):
        ran.append(workspace)
        return runner.Outcome(runner.PASS, runner.LIVE)

    scenario = runner.Scenario(
        name="owned-target", requires=("interactive_desktop",), run=execute
    )
    results = runner.run_verification(
        [scenario], probes, runner.OwnedWorkspace(Path(".")), opt_in=False
    )
    assert len(results) == 1
    result = results[0]
    assert result.status == runner.BLOCKED
    assert result.mode == runner.NONE
    assert result.reason == runner.REASON_OPT_IN_REQUIRED
    assert probe_calls == []
    assert ran == []


def test_locked_desktop_blocks_interactive_scenarios_but_not_injected_ones():
    probes = ready_probes(interactive_desktop=False)
    interactive_ran = []
    injected_ran = []

    def interactive_execute(workspace):
        interactive_ran.append(workspace)
        return runner.Outcome(runner.PASS, runner.LIVE)

    def injected_execute(workspace):
        injected_ran.append(workspace)
        return runner.Outcome(runner.PASS, runner.INJECTED)

    scenarios = [
        runner.Scenario(
            name="live-end-to-end",
            requires=("interactive_desktop",),
            run=interactive_execute,
        ),
        runner.Scenario(name="drain-recovery", run=injected_execute),
    ]
    results = runner.run_verification(
        scenarios, probes, runner.OwnedWorkspace(Path(".")), opt_in=True
    )
    assert [result.status for result in results] == [runner.BLOCKED, runner.PASS]
    blocked, passed = results
    assert blocked.reason == runner.REASON_DESKTOP_UNAVAILABLE
    assert blocked.mode == runner.NONE
    assert interactive_ran == []
    assert len(injected_ran) == 1
    assert passed.mode == runner.INJECTED


def test_running_instance_blocks_scenarios_and_is_never_interrupted():
    stopped = []
    probes = ready_probes(no_running_instance=False)

    def execute(workspace):
        stopped.append("stop-instance")
        return runner.Outcome(runner.PASS, runner.LIVE)

    scenario = runner.Scenario(
        name="live-end-to-end", requires=("no_running_instance",), run=execute
    )
    results = runner.run_verification(
        [scenario], probes, runner.OwnedWorkspace(Path(".")), opt_in=True
    )
    assert results[0].status == runner.BLOCKED
    assert results[0].reason == runner.REASON_INSTANCE_RUNNING
    assert stopped == []


def test_missing_or_unverifiable_assets_block_and_never_pass():
    missing = runner.run_verification(
        [
            runner.Scenario(
                name="assets-case",
                requires=("assets_verified",),
                run=lambda workspace: runner.Outcome(runner.PASS, runner.LIVE),
            )
        ],
        ready_probes(assets_verified=False),
        runner.OwnedWorkspace(Path(".")),
        opt_in=True,
    )
    assert missing[0].status == runner.BLOCKED
    assert missing[0].reason == runner.REASON_ASSETS_MISSING

    broken = runner.run_verification(
        [
            runner.Scenario(
                name="assets-case",
                requires=("assets_verified",),
                run=lambda workspace: runner.Outcome(runner.PASS, runner.LIVE),
            )
        ],
        ready_probes(assets_verified=OSError("disk error")),
        runner.OwnedWorkspace(Path(".")),
        opt_in=True,
    )
    assert broken[0].status == runner.BLOCKED
    assert broken[0].reason == runner.REASON_PROBE_UNAVAILABLE

    absent = runner.run_verification(
        [
            runner.Scenario(
                name="assets-case",
                requires=("assets_verified",),
                run=lambda workspace: runner.Outcome(runner.PASS, runner.LIVE),
            )
        ],
        {},
        runner.OwnedWorkspace(Path(".")),
        opt_in=True,
    )
    assert absent[0].status == runner.BLOCKED
    assert absent[0].reason == runner.REASON_PROBE_UNAVAILABLE


def test_unsafe_clipboard_blocks_mutation_scenarios_before_touching_it():
    clipboard_writes = []
    probes = ready_probes(clipboard_opt_in=False)

    def execute(workspace):
        clipboard_writes.append("overwrite")
        return runner.Outcome(runner.PASS, runner.LIVE)

    scenario = runner.Scenario(
        name="paste-target", requires=("clipboard_opt_in",), run=execute
    )
    results = runner.run_verification(
        [scenario], probes, runner.OwnedWorkspace(Path(".")), opt_in=True
    )
    assert results[0].status == runner.BLOCKED
    assert results[0].reason == runner.REASON_CLIPBOARD_OPT_IN
    assert clipboard_writes == []


def test_lost_focus_blocks_paste_scenarios_before_input_is_sent():
    keystrokes = []
    probes = ready_probes(owned_focus=False)

    def execute(workspace):
        keystrokes.append("ctrl-v")
        return runner.Outcome(runner.PASS, runner.LIVE)

    scenario = runner.Scenario(
        name="paste-target", requires=("owned_focus",), run=execute
    )
    results = runner.run_verification(
        [scenario], probes, runner.OwnedWorkspace(Path(".")), opt_in=True
    )
    assert results[0].status == runner.BLOCKED
    assert results[0].reason == runner.REASON_FOCUS_LOST
    assert keystrokes == []


def test_invalid_executor_outcomes_fail_without_claiming_results():
    probes = ready_probes()

    def bad_status(workspace):
        return runner.Outcome("maybe", runner.LIVE)

    def bad_mode(workspace):
        return runner.Outcome(runner.PASS, "simulated")

    def unclassified(workspace):
        return runner.Outcome(runner.PASS, runner.NONE)

    scenarios = [
        runner.Scenario(name="bad-status", run=bad_status),
        runner.Scenario(name="bad-mode", run=bad_mode),
        runner.Scenario(name="unclassified", run=unclassified),
    ]
    results = runner.run_verification(
        scenarios, probes, runner.OwnedWorkspace(Path(".")), opt_in=True
    )
    for result in results:
        assert result.status == runner.FAIL
        assert result.mode == runner.NONE
        assert result.reason == runner.REASON_INVALID_RESULT


def test_private_executor_details_are_withheld_from_results():
    probes = ready_probes()

    def leaky(workspace):
        return runner.Outcome(
            runner.PASS, runner.INJECTED, "clipboard held a private window title"
        )

    scenario = runner.Scenario(name="leaky", run=leaky)
    results = runner.run_verification(
        [scenario], probes, runner.OwnedWorkspace(Path(".")), opt_in=True
    )
    assert results[0].status == runner.PASS
    assert results[0].reason == ""


def test_scenario_error_is_failed_with_details_withheld_and_cleanup_runs(tmp_path):
    workspace = runner.OwnedWorkspace(tmp_path)
    unrelated = tmp_path / "unrelated.txt"
    unrelated.write_text("keep me", encoding="utf-8")

    def explode(workspace):
        workspace.new_file(".wav")
        raise RuntimeError("secret transcript words")

    scenario = runner.Scenario(name="explodes", run=explode)
    results = runner.run_verification(
        [scenario], ready_probes(), workspace, opt_in=True
    )
    assert results[0].status == runner.FAIL
    assert results[0].mode == runner.NONE
    assert results[0].reason == runner.REASON_SCENARIO_ERROR
    owned = list(tmp_path.glob("yat-verify-*"))
    assert owned == []
    assert unrelated.read_text(encoding="utf-8") == "keep me"


def test_interrupted_run_propagates_after_cleaning_owned_files(tmp_path):
    workspace = runner.OwnedWorkspace(tmp_path)

    def interrupted(workspace):
        workspace.new_file(".wav")
        raise KeyboardInterrupt

    scenario = runner.Scenario(name="interrupted", run=interrupted)
    with pytest.raises(KeyboardInterrupt):
        runner.run_verification([scenario], ready_probes(), workspace, opt_in=True)
    assert list(tmp_path.glob("yat-verify-*")) == []


def test_workspace_tracks_and_deletes_only_its_own_files(tmp_path):
    workspace = runner.OwnedWorkspace(tmp_path)
    first = workspace.new_file(".tmp")
    second = workspace.new_file(".wav")
    unrelated = tmp_path / "user-notes.txt"
    unrelated.write_text("keep me", encoding="utf-8")
    assert first.name.startswith(runner.OwnedWorkspace.PREFIX)
    assert second.name.startswith(runner.OwnedWorkspace.PREFIX)
    workspace.cleanup()
    assert not first.exists()
    assert not second.exists()
    assert unrelated.read_text(encoding="utf-8") == "keep me"
    workspace.cleanup()


def test_workspace_rejects_unsafe_suffixes(tmp_path):
    workspace = runner.OwnedWorkspace(tmp_path)
    for suffix in ("../evil", "tmp", ""):
        with pytest.raises(ValueError):
            workspace.new_file(suffix)
    assert list(tmp_path.iterdir()) == []


def test_bounded_worker_lifecycle_waits_for_termination_before_audio_cleanup(tmp_path):
    workspace = runner.OwnedWorkspace(tmp_path)
    outcome = runner._run_bounded_worker_lifecycle(workspace)
    assert outcome.status == runner.PASS
    assert list(tmp_path.glob("yat-verify-*")) == []


def test_close_logs_accepts_in_memory_recording_logger():
    runner._close_logs(runner._RecordingLogger())


def test_allow_child_foreground_targets_only_the_scenario_process(monkeypatch):
    calls = []
    user32 = type(
        "User32",
        (),
        {"AllowSetForegroundWindow": staticmethod(lambda pid: calls.append(pid) or 1)},
    )()
    monkeypatch.setattr(runner.ctypes, "windll", type("Dlls", (), {"user32": user32})())
    assert runner._allow_child_foreground(4321)
    assert calls == [4321]


def test_live_report_distinguishes_parent_grant_from_child_activation():
    result = runner.ScenarioResult(
        "live-end-to-end",
        runner.BLOCKED,
        runner.NONE,
        runner.REASON_FOREGROUND_DENIED,
        foreground_parent="success",
        foreground_grant="success",
        foreground_child="failure",
    )
    report = runner.render_report([result], ready_probes())
    entry = report["results"][0]
    assert entry["foreground"] == {
        "parent_activation": "success",
        "child_grant": "success",
        "child_activation": "failure",
    }


def test_live_child_uses_job_and_reports_completed_result(monkeypatch, tmp_path):  # noqa: C901
    events = []
    stub_handoff(monkeypatch, events)

    class Child:
        exitcode = 0
        sentinel = 123
        pid = 4321
        pid = 4321

        def start(self):
            events.append("start")

        def join(self, timeout):
            events.append(("join", timeout))

        def is_alive(self):
            return False

        def terminate(self):
            events.append("child-terminate")

        def close(self):
            events.append("close")

    class Results:
        def get(self, timeout):
            return (
                runner.PASS,
                runner.LIVE,
                runner.REASON_CLIPBOARD_RESIDUE,
                True,
                "success",
            )

        def empty(self):
            return False

        def close(self):
            pass

    class Context:
        def Queue(self):
            return Results()

        def Event(self):
            return type("Gate", (), {"set": lambda self: events.append("assigned")})()

        def Process(self, **kwargs):
            return Child()

    class Job:
        def __init__(self):
            pass

        def assign(self, handle):
            events.append(("assign", handle))

        def terminate(self):
            events.append("terminate")

        def wait_empty(self, timeout):
            events.append(("wait-empty", timeout))
            return True

        def close(self):
            events.append("job-close")

    monkeypatch.setattr(runner.multiprocessing, "get_context", lambda mode: Context())
    monkeypatch.setattr(runner, "_WindowsJob", Job)
    monkeypatch.setattr(
        runner,
        "_allow_child_foreground",
        lambda pid: events.append(("grant", pid)) or True,
    )
    workspace = runner.OwnedWorkspace(tmp_path)
    result = runner._live_end_to_end(workspace)
    assert result == runner.Outcome(
        runner.PASS,
        runner.LIVE,
        runner.REASON_CLIPBOARD_RESIDUE,
        True,
        "success",
        "success",
        "success",
    )
    assert events.index("start") < events.index(("assign", 123))
    assert events.index("parent-activate") < events.index(("grant", 4321))
    assert events.index(("grant", 4321)) < events.index("assigned")
    assert ("join", 60) in events
    assert "terminate" not in events
    workspace.cleanup()
    assert list(tmp_path.glob("yat-verify-*")) == []


def test_live_child_failure_reason_survives_clipboard_residue_check(  # noqa: C901
    monkeypatch, tmp_path
):
    stub_handoff(monkeypatch)
    monkeypatch.setattr(runner, "_allow_child_foreground", lambda pid: False)

    class Child:
        exitcode = 0
        sentinel = 123
        pid = 4321

        def start(self):
            pass

        def join(self, timeout):
            pass

        def is_alive(self):
            return False

        def close(self):
            pass

    class Results:
        def get(self, timeout):
            return (
                runner.FAIL,
                runner.LIVE,
                runner.REASON_VIRTUAL_SIGNAL_MISSING,
                True,
                "failure",
            )

        def close(self):
            pass

    class Context:
        def Queue(self):
            return Results()

        def Event(self):
            return type("Gate", (), {"set": lambda self: None})()

        def Process(self, **kwargs):
            return Child()

    class Job:
        def assign(self, handle):
            pass

        def wait_empty(self, timeout):
            return True

        def close(self):
            pass

    monkeypatch.setattr(runner.multiprocessing, "get_context", lambda mode: Context())
    monkeypatch.setattr(runner, "_WindowsJob", Job)
    result = runner._live_end_to_end(runner.OwnedWorkspace(tmp_path))
    assert result.status == runner.FAIL
    assert result.reason == runner.REASON_VIRTUAL_SIGNAL_MISSING
    assert result.clipboard_residue
    assert result.foreground_parent == "success"
    assert result.foreground_grant == "failure"
    assert result.foreground_child == "failure"


def test_live_child_waits_for_parent_assignment_before_worker(monkeypatch, tmp_path):
    stub_handoff(monkeypatch)
    started = []

    class Gate:
        def wait(self):
            started.append("wait")

    monkeypatch.setattr(
        runner,
        "_live_end_to_end_worker",
        lambda workspace: (
            started.append("worker") or runner.Outcome(runner.PASS, runner.LIVE)
        ),
    )
    results = type("Results", (), {"put": lambda self, value: started.append("put")})()
    runner._live_end_to_end_child(str(tmp_path), results, Gate())
    assert started == ["wait", "worker", "put"]


def test_windows_job_wait_empty_queries_active_process_count(monkeypatch):
    class Kernel:
        def QueryInformationJobObject(self, handle, info_class, buffer, size, returned):
            assert handle == 7
            assert info_class == 1
            assert size == ctypes.sizeof(buffer._obj)
            buffer._obj.ActiveProcesses = 0
            return 1

    monkeypatch.setattr(runner.os, "name", "nt")
    monkeypatch.setattr(
        runner.ctypes, "WinDLL", lambda *args, **kwargs: Kernel(), raising=False
    )
    job = runner._WindowsJob.__new__(runner._WindowsJob)
    job.kernel = Kernel()
    job.handle = 7
    assert job.wait_empty(0.1)


def test_windows_job_wait_empty_times_out_while_processes_remain(monkeypatch):
    class Kernel:
        def QueryInformationJobObject(self, handle, info_class, buffer, size, returned):
            buffer._obj.ActiveProcesses = 1
            return 1

    job = runner._WindowsJob.__new__(runner._WindowsJob)
    job.kernel = Kernel()
    job.handle = 7
    assert not job.wait_empty(0)


def test_windows_job_wait_empty_observes_process_count_transition():
    class Kernel:
        calls = 0

        def QueryInformationJobObject(self, handle, info_class, buffer, size, returned):
            self.calls += 1
            buffer._obj.ActiveProcesses = 1 if self.calls == 1 else 0
            return 1

    kernel = Kernel()
    job = runner._WindowsJob.__new__(runner._WindowsJob)
    job.kernel = kernel
    job.handle = 7
    assert job.wait_empty(0.1)
    assert kernel.calls == 2


def test_windows_job_wait_empty_raises_on_query_error():
    class Kernel:
        def QueryInformationJobObject(self, *args):
            return 0

    job = runner._WindowsJob.__new__(runner._WindowsJob)
    job.kernel = Kernel()
    job.handle = 7
    with pytest.raises(OSError):
        job.wait_empty(0)


def test_live_child_assignment_failure_never_releases_worker(  # noqa: C901
    monkeypatch, tmp_path
):
    stub_handoff(monkeypatch)
    events = []

    class Child:
        sentinel = 123
        pid = 4321
        exitcode = -1
        alive = True

        def start(self):
            events.append("start")

        def terminate(self):
            events.append("terminate")
            self.alive = False

        def join(self, timeout):
            events.append(("join", timeout))

        def is_alive(self):
            return self.alive

        def close(self):
            pass

    class Gate:
        def set(self):
            events.append("release")

    class Job:
        def assign(self, handle):
            raise OSError("assignment rejected")

        def wait_empty(self, timeout):
            events.append(("wait-empty", timeout))
            return True

        def close(self):
            pass

    class Context:
        def Queue(self):
            return type("Results", (), {"close": lambda self: None})()

        def Event(self):
            return Gate()

        def Process(self, **kwargs):
            return Child()

    monkeypatch.setattr(runner.multiprocessing, "get_context", lambda mode: Context())
    monkeypatch.setattr(runner, "_WindowsJob", Job)
    outcome = runner._live_end_to_end(runner.OwnedWorkspace(tmp_path))
    assert outcome.status == runner.FAIL
    assert "start" in events and "terminate" in events
    assert "release" not in events
    assert ("join", 10) in events


def test_claim_clipboard_allows_nonempty_clipboard_after_consent():
    writes = []
    assert runner._claim_empty_clipboard(
        17,
        sequence_number=lambda: 17,
        open_clipboard=lambda: True,
        clipboard_formats=lambda: [1, 13],
        write_payload=lambda: writes.append(True) or True,
        close_clipboard=lambda: None,
    )
    assert writes == [True]


def test_unterminated_live_child_preserves_owned_audio(monkeypatch, tmp_path):  # noqa: C901
    stub_handoff(monkeypatch)
    workspace = runner.OwnedWorkspace(tmp_path)
    workspace.new_file(".wav")

    class Child:
        exitcode = None
        sentinel = 123
        pid = 4321

        def start(self):
            pass

        def join(self, timeout):
            pass

        def is_alive(self):
            return True

        def close(self):
            pass

    class Context:
        def Queue(self):
            return type("Queue", (), {"close": lambda self: None})()

        def Event(self):
            return type("Gate", (), {"set": lambda self: None})()

        def Process(self, **kwargs):
            return Child()

    class Job:
        def __init__(self):
            pass

        def assign(self, handle):
            pass

        def terminate(self):
            pass

        def wait_empty(self, timeout):
            return False

        def close(self):
            pass

    monkeypatch.setattr(runner.multiprocessing, "get_context", lambda mode: Context())
    monkeypatch.setattr(runner, "_WindowsJob", Job)
    outcome = runner._live_end_to_end(workspace)
    assert outcome.status == runner.BLOCKED
    workspace.cleanup()
    assert list(tmp_path.glob("yat-verify-*"))


def test_crashed_live_child_reports_possible_clipboard_residue(  # noqa: C901
    monkeypatch, tmp_path
):
    stub_handoff(monkeypatch)

    class Child:
        exitcode = 1
        sentinel = 123
        pid = 4321

        def start(self):
            pass

        def join(self, timeout):
            pass

        def is_alive(self):
            return False

        def close(self):
            pass

    class Results:
        def empty(self):
            return True

        def close(self):
            pass

    class Context:
        def Queue(self):
            return Results()

        def Event(self):
            return type("Gate", (), {"set": lambda self: None})()

        def Process(self, **kwargs):
            return Child()

    class Job:
        def assign(self, handle):
            pass

        def wait_empty(self, timeout):
            return True

        def close(self):
            pass

    monkeypatch.setattr(runner.multiprocessing, "get_context", lambda mode: Context())
    monkeypatch.setattr(runner, "_WindowsJob", Job)
    outcome = runner._live_end_to_end(runner.OwnedWorkspace(tmp_path))
    assert outcome.status == runner.FAIL
    assert outcome.reason == runner.REASON_STAGE_JOB_EXIT
    assert outcome.clipboard_residue


def test_results_only_use_allowed_statuses_modes_and_blocked_means_no_run():
    probes = ready_probes(clipboard_opt_in=False)

    def passing(workspace):
        return runner.Outcome(runner.PASS, runner.LIVE)

    def failing(workspace):
        return runner.Outcome(runner.FAIL, runner.INJECTED, runner.REASON_FOCUS_LOST)

    scenarios = [
        runner.Scenario(name="passing", run=passing),
        runner.Scenario(name="failing", run=failing),
        runner.Scenario(name="blocked", requires=("clipboard_opt_in",), run=passing),
    ]
    results = runner.run_verification(
        scenarios, probes, runner.OwnedWorkspace(Path(".")), opt_in=True
    )
    assert {result.status for result in results} <= {
        runner.PASS,
        runner.FAIL,
        runner.BLOCKED,
    }
    assert {result.mode for result in results} <= {
        runner.LIVE,
        runner.INJECTED,
        runner.NONE,
    }
    for result in results:
        if result.status == runner.BLOCKED:
            assert result.mode == runner.NONE


def test_report_is_machine_readable_and_privacy_safe(tmp_path):
    def exploding(workspace):
        raise RuntimeError("private clipboard contents leaked here")

    scenarios = [runner.Scenario(name="explodes", run=exploding)]
    results = runner.run_verification(
        scenarios, ready_probes(), runner.OwnedWorkspace(tmp_path), opt_in=True
    )
    report = runner.render_report(results, runner.preflight(ready_probes()))
    assert set(report) == {"schema", "prerequisites", "results"}
    assert report["schema"] == 3
    assert set(report["prerequisites"]) == set(runner.STATIC_PREREQUISITES)
    assert all(isinstance(value, bool) for value in report["prerequisites"].values())
    assert len(report["results"]) == 1
    entry = report["results"][0]
    assert set(entry) == {
        "name",
        "status",
        "mode",
        "reason",
        "clipboard_residue",
        "foreground",
    }
    text = json.dumps(report)
    assert json.loads(text) == report
    assert "private clipboard contents leaked here" not in text


def test_cli_without_opt_in_reports_blocked_and_touches_nothing(
    monkeypatch, capsys, tmp_path
):
    ran = []

    def execute(workspace):
        ran.append(workspace)
        return runner.Outcome(runner.PASS, runner.LIVE, "private window title")

    scenario = runner.Scenario(name="owned-target", run=execute)
    monkeypatch.setattr(runner, "build_probes", ready_probes)
    monkeypatch.setattr(runner, "SCENARIOS", (scenario,))
    monkeypatch.setattr(runner, "default_workspace_root", lambda: tmp_path)
    code = runner.main([])
    output = capsys.readouterr().out
    report = json.loads(output)
    assert code == 0
    entry = report["results"][0]
    assert entry["status"] == runner.BLOCKED
    assert entry["reason"] == runner.REASON_OPT_IN_REQUIRED
    assert ran == []
    assert "private window title" not in output


def test_cli_opt_in_runs_ready_scenarios_and_reports_failures(
    monkeypatch, capsys, tmp_path
):
    ran = []

    def passing(workspace):
        ran.append("pass")
        return runner.Outcome(runner.PASS, runner.INJECTED)

    def failing(workspace):
        ran.append("fail")
        return runner.Outcome(runner.FAIL, runner.INJECTED, runner.REASON_FOCUS_LOST)

    scenarios = (
        runner.Scenario(name="drain-recovery", run=passing),
        runner.Scenario(name="focus-case", requires=("owned_focus",), run=failing),
    )
    monkeypatch.setattr(runner, "build_probes", ready_probes)
    monkeypatch.setattr(runner, "SCENARIOS", (scenarios))
    monkeypatch.setattr(runner, "default_workspace_root", lambda: tmp_path)
    code = runner.main(["--confirm-interactive"])
    report = json.loads(capsys.readouterr().out)
    assert [entry["status"] for entry in report["results"]] == ["pass", "fail"]
    assert ran == ["pass", "fail"]
    assert code == 1


def test_registry_declares_injected_and_live_scenarios_with_honest_prerequisites():
    names = {scenario.name for scenario in runner.SCENARIOS}
    assert len(runner.SCENARIOS) == 11
    assert names == INJECTED_SCENARIO_NAMES | LIVE_SCENARIO_NAMES
    for scenario in runner.SCENARIOS:
        assert callable(scenario.run)
        if scenario.name in INJECTED_SCENARIO_NAMES:
            # Fault-injected cases must never demand desktop prerequisites.
            assert scenario.requires == ()
        else:
            assert set(scenario.requires) >= {
                "interactive_desktop",
                "no_running_instance",
            }
    assert "assets_verified" in scenario_named("live-end-to-end").requires
    assert "clipboard_opt_in" in scenario_named("clipboard-paste-roundtrip").requires
    assert "microphone_opt_in" in scenario_named("live-end-to-end").requires
    assert "microphone_ready" in scenario_named("live-end-to-end").requires


def test_owned_workspace_new_tree_tracks_directories_and_cleanup_removes_only_those(
    tmp_path,
):
    workspace = runner.OwnedWorkspace(tmp_path)
    tree = workspace.new_tree()
    assert tree.parent == tmp_path
    assert tree.name.startswith(runner.OwnedWorkspace.PREFIX)
    (tree / "inner").mkdir()
    (tree / "inner" / "note.txt").write_text("owned scratch", encoding="utf-8")
    unrelated = tmp_path / "keep.txt"
    unrelated.write_text("keep me", encoding="utf-8")
    workspace.cleanup()
    assert not tree.exists()
    assert unrelated.read_text(encoding="utf-8") == "keep me"
    workspace.cleanup()


def test_injected_registry_scenarios_run_headlessly_and_report_privately(tmp_path):
    injected = [s for s in runner.SCENARIOS if s.name in INJECTED_SCENARIO_NAMES]
    assert len(injected) == 7
    results = runner.run_verification(
        injected, ready_probes(), runner.OwnedWorkspace(tmp_path), opt_in=True
    )
    assert {result.status for result in results} == {runner.PASS}
    assert {result.mode for result in results} == {runner.INJECTED}
    assert all(result.reason == "" for result in results)
    report = runner.render_report(results, runner.preflight(ready_probes()))
    text = json.dumps(report)
    assert "fake-secret" not in text
    assert list(tmp_path.glob("yat-verify-*")) == []


def test_live_registry_scenarios_block_before_any_seam_runs(monkeypatch):
    calls = []

    def recording():
        calls.append(True)
        return runner.Outcome(runner.PASS, runner.LIVE)

    for name in LIVE_SEAM_NAMES:
        monkeypatch.setattr(runner, name, recording)
    scenarios = live_scenarios()
    assert len(scenarios) == 4
    workspace = runner.OwnedWorkspace(Path("."))

    locked = runner.run_verification(
        scenarios, ready_probes(interactive_desktop=False), workspace, opt_in=True
    )
    assert {result.status for result in locked} == {runner.BLOCKED}
    assert {result.reason for result in locked} == {runner.REASON_DESKTOP_UNAVAILABLE}

    running = runner.run_verification(
        scenarios, ready_probes(no_running_instance=False), workspace, opt_in=True
    )
    assert {result.status for result in running} == {runner.BLOCKED}
    assert {result.reason for result in running} == {runner.REASON_INSTANCE_RUNNING}

    broken = runner.run_verification(
        scenarios,
        ready_probes(interactive_desktop=OSError("probe failed")),
        workspace,
        opt_in=True,
    )
    assert {result.status for result in broken} == {runner.BLOCKED}
    assert {result.reason for result in broken} == {runner.REASON_PROBE_UNAVAILABLE}
    assert calls == []


def test_clipboard_cleanup_is_locked_and_end_to_end_requires_explicit_mic_opt_in():
    closed = []
    cleared = []

    # Clipboard ownership must be rechecked only after the lock is acquired.
    result = runner._clear_test_clipboard(
        17,
        sequence_number=lambda: 17,
        open_clipboard=lambda: True,
        clipboard_formats=lambda: [13],
        empty_clipboard=lambda: cleared.append(True) or True,
        close_clipboard=lambda: closed.append(True),
    )
    assert result
    assert cleared == [True]
    assert closed == [True]

    # A concurrent clipboard change must not be erased.
    cleared.clear()
    result = runner._clear_test_clipboard(
        17,
        sequence_number=lambda: 18,
        open_clipboard=lambda: True,
        clipboard_formats=lambda: [13],
        empty_clipboard=lambda: cleared.append(True) or True,
        close_clipboard=lambda: closed.append(True),
    )
    assert not result
    assert cleared == []
    assert closed == [True, True]

    writes = []
    for sequence, formats in ((18, []),):
        result = runner._claim_empty_clipboard(
            17,
            sequence_number=lambda sequence=sequence: sequence,
            open_clipboard=lambda: True,
            clipboard_formats=lambda formats=formats: formats,
            write_payload=lambda: writes.append(True) or True,
            close_clipboard=lambda: closed.append(True),
        )
        assert not result
    assert writes == []

    live = scenario_named("live-end-to-end")
    result = runner.run_verification(
        [live],
        ready_probes(microphone_opt_in=False),
        runner.OwnedWorkspace(Path(".")),
        opt_in=True,
    )[0]
    assert result.status == runner.BLOCKED
    assert result.mode == runner.NONE
    assert result.reason == runner.REASON_MICROPHONE_OPT_IN


def test_clipboard_scenario_requires_explicit_mutation_opt_in():
    ran = []
    scenario = scenario_named("clipboard-paste-roundtrip")
    scenario = runner.Scenario(
        scenario.name,
        run=lambda workspace: (
            ran.append(True) or runner.Outcome(runner.PASS, runner.LIVE)
        ),
        requires=scenario.requires,
    )
    result = runner.run_verification(
        [scenario],
        ready_probes(clipboard_opt_in=False),
        runner.OwnedWorkspace(Path(".")),
        opt_in=True,
    )[0]
    assert result.status == runner.BLOCKED
    assert result.reason == runner.REASON_CLIPBOARD_OPT_IN
    assert ran == []


def test_clipboard_residue_uncertainty_is_allowlisted_in_report():
    result = runner._validated_result(
        "live-end-to-end",
        runner.Outcome(runner.PASS, runner.LIVE, runner.REASON_CLIPBOARD_RESIDUE),
    )
    assert result.reason == runner.REASON_CLIPBOARD_RESIDUE


def test_matching_capture_rejects_an_unowned_foreground_window(monkeypatch):
    target = runner.TargetSnapshot(hwnd=200, runtime_id=(1, 2))
    monkeypatch.setattr(
        runner,
        "capture_target_result",
        lambda: runner.TargetResult(runner.TargetOutcome.MATCH, target),
    )
    assert runner._matching_capture(100, attempts=1) is None


def test_matching_capture_requires_owned_focused_window(monkeypatch):
    target = runner.TargetSnapshot(hwnd=100, runtime_id=(1, 2))
    monkeypatch.setattr(
        runner,
        "capture_target_result",
        lambda: runner.TargetResult(runner.TargetOutcome.MATCH, target),
    )
    assert runner._matching_capture(100, attempts=1, focused_hwnd=lambda: 0) is None


def test_matching_capture_accepts_distinct_owned_entry_hwnd(monkeypatch):
    target = runner.TargetSnapshot(hwnd=100, runtime_id=(1, 2))
    monkeypatch.setattr(
        runner,
        "capture_target_result",
        lambda: runner.TargetResult(runner.TargetOutcome.MATCH, target),
    )
    assert (
        runner._matching_capture(100, attempts=1, focused_hwnd=lambda: 201) is not None
    )


def test_focus_still_matches_distinct_owned_entry_hwnd(monkeypatch):
    target = runner.TargetSnapshot(hwnd=100, runtime_id=(1, 2))
    monkeypatch.setattr(
        runner, "check_focus", lambda target: runner.TargetOutcome.MATCH
    )
    assert runner._focus_still_matches(target, 100, lambda: 201)


def test_focused_window_requires_exact_entry_hwnd(monkeypatch):
    class Api:
        def __init__(self, result):
            self.result = result

        def __call__(self, *args):
            if callable(self.result):
                return self.result(*args)
            return self.result

    class User32:
        GetFocus = Api(201)
        GetAncestor = Api(None)

        def __init__(self):
            self.GetAncestor = Api(self._get_ancestor)

        @staticmethod
        def _get_ancestor(hwnd, flag):
            assert flag == 2
            return {100: 100, 200: 100, 201: 100}[hwnd]

    monkeypatch.setattr(
        runner.ctypes,
        "windll",
        type("Dlls", (), {"user32": User32()})(),
        raising=False,
    )
    root = type("Root", (), {"winfo_id": lambda self: 100})()
    assert runner._focused_window(root, focused_entry=201) == 201
    assert runner._focused_window(root, focused_entry=202) == 0


def test_focused_window_accepts_tk_child_hwnd_with_owned_root_focus(monkeypatch):
    class Api:
        def __init__(self, result):
            self.result = result

        def __call__(self, *args):
            return self.result

    class User32:
        GetFocus = Api(201)
        GetAncestor = Api(100)

    monkeypatch.setattr(
        runner.ctypes,
        "windll",
        type("Dlls", (), {"user32": User32()})(),
        raising=False,
    )
    root = type("Root", (), {"winfo_id": lambda self: 200})()
    assert runner._focused_window(root) == 201


def test_end_to_end_focus_uses_owned_hwnd_and_exact_uia_identity(monkeypatch):
    target = runner.TargetSnapshot(hwnd=100, runtime_id=(1, 2))
    monkeypatch.setattr(
        runner, "check_focus", lambda current: runner.TargetOutcome.MATCH
    )
    assert runner._focus_still_matches(target, 100, lambda: 201)
    monkeypatch.setattr(
        runner, "check_focus", lambda current: runner.TargetOutcome.CHANGED
    )
    assert not runner._focus_still_matches(target, 100, lambda: 201)


@pytest.mark.parametrize(
    ("desktop_name", "expected"),
    [("Default", True), ("Winlogon", False), ("Screen-saver", False), ("", False)],
)
def test_only_default_input_desktop_is_interactive(monkeypatch, desktop_name, expected):
    monkeypatch.setattr(runner, "_input_desktop_name", lambda: desktop_name)
    assert runner.desktop_interactive() is expected


def test_owned_window_activation_denial_is_reported_as_blocked(monkeypatch):
    import tkinter as tk

    class Root:
        def update(self):
            pass

        def destroy(self):
            pass

    class Entry:
        def __init__(self, root):
            del root

        def pack(self):
            pass

    monkeypatch.setattr(tk, "Tk", Root)
    monkeypatch.setattr(tk, "Entry", Entry)
    monkeypatch.setattr(runner, "_activate_owned_window", lambda root: False)
    outcome = runner._live_owned_window_focus()
    assert outcome.status == runner.BLOCKED
    assert outcome.reason == runner.REASON_FOREGROUND_DENIED


def test_owned_window_activation_attaches_only_while_setting_foreground(monkeypatch):
    calls = []

    class Api:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    class User32:
        GetForegroundWindow = Api(lambda: 100)
        SetForegroundWindow = Api(lambda hwnd: calls.append(("foreground", hwnd)) or 1)
        AttachThreadInput = Api(
            lambda source, target, attach: (
                calls.append(("attach", source, target, attach)) or 1
            )
        )
        GetWindowThreadProcessId = Api(lambda hwnd, process: hwnd + 1000)

    monkeypatch.setattr(
        runner.ctypes,
        "windll",
        type(
            "Dlls",
            (),
            {
                "user32": User32(),
                "kernel32": type(
                    "Kernel", (), {"GetCurrentThreadId": Api(lambda: 7)}
                )(),
            },
        )(),
        raising=False,
    )
    monkeypatch.setattr(runner, "_owned_root_hwnd", lambda root: 100)
    assert runner._activate_owned_window(object())
    assert calls == [
        ("attach", 7, 1100, True),
        ("foreground", 100),
        ("attach", 7, 1100, False),
    ]


def test_owned_window_activation_detaches_after_foreground_failure(monkeypatch):
    calls = []

    class Api:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    class User32:
        GetForegroundWindow = Api(lambda: 100)
        SetForegroundWindow = Api(lambda hwnd: calls.append("foreground") or 0)
        AttachThreadInput = Api(
            lambda source, target, attach: calls.append(("attach", attach)) or 1
        )
        GetWindowThreadProcessId = Api(lambda hwnd, process: 1100)

    monkeypatch.setattr(
        runner.ctypes,
        "windll",
        type(
            "Dlls",
            (),
            {
                "user32": User32(),
                "kernel32": type(
                    "Kernel", (), {"GetCurrentThreadId": Api(lambda: 7)}
                )(),
            },
        )(),
        raising=False,
    )
    monkeypatch.setattr(runner, "_owned_root_hwnd", lambda root: 100)
    assert not runner._activate_owned_window(object())
    assert calls == [("attach", True), "foreground", ("attach", False)]


def test_owned_window_activation_fails_closed_when_attachment_fails(monkeypatch):
    class Api:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    class User32:
        GetForegroundWindow = Api(lambda: 100)
        SetForegroundWindow = Api(lambda hwnd: pytest.fail("must not activate"))
        AttachThreadInput = Api(lambda source, target, attach: 0)
        GetWindowThreadProcessId = Api(lambda hwnd, process: 1100)

    monkeypatch.setattr(
        runner.ctypes,
        "windll",
        type(
            "Dlls",
            (),
            {
                "user32": User32(),
                "kernel32": type(
                    "Kernel", (), {"GetCurrentThreadId": Api(lambda: 7)}
                )(),
            },
        )(),
        raising=False,
    )
    monkeypatch.setattr(runner, "_owned_root_hwnd", lambda root: 100)
    assert not runner._activate_owned_window(object())


def test_end_to_end_focus_check_fails_closed_before_capture_or_paste(monkeypatch):
    checks = []
    target = runner.TargetSnapshot(hwnd=100, runtime_id=(1, 2))
    monkeypatch.setattr(
        runner,
        "_matching_capture",
        lambda owner, **kwargs: (
            checks.append(("capture", owner))
            or runner.TargetResult(runner.TargetOutcome.MATCH, target)
        ),
    )
    monkeypatch.setattr(runner, "_stable_focus", lambda target: True)
    monkeypatch.setattr(runner, "_focus_still_matches", lambda *args: False)
    assert not runner._focus_still_matches(target, 100, lambda: 101)


def test_clipboard_cleanup_runs_on_failed_end_to_end(monkeypatch):
    cleaned = []
    insertion = type("Insertion", (), {"sequence_number": 7})()
    monkeypatch.setattr(
        runner,
        "_clear_owned_clipboard",
        lambda sequence: cleaned.append(sequence) or True,
    )
    assert runner._end_to_end_clipboard_cleanup(insertion) is None
    assert cleaned == [7]


def test_live_scenario_reports_seam_outcomes_and_withheld_failures(monkeypatch):
    monkeypatch.setattr(
        runner,
        "_live_owned_window_focus",
        lambda: runner.Outcome(runner.PASS, runner.LIVE),
    )

    def raiser():
        raise RuntimeError("secret clipboard contents leaked here")

    monkeypatch.setattr(runner, "_live_clipboard_paste_roundtrip", raiser)
    monkeypatch.setattr(runner, "_live_indicator_overlay", lambda: "not-an-outcome")
    scenarios = [
        scenario_named(name)
        for name in (
            "owned-window-focus",
            "clipboard-paste-roundtrip",
            "indicator-overlay",
        )
    ]
    results = runner.run_verification(
        scenarios, ready_probes(), runner.OwnedWorkspace(Path(".")), opt_in=True
    )
    # One broken scenario must not sink the others in the same run.
    assert [result.status for result in results] == [
        runner.PASS,
        runner.FAIL,
        runner.FAIL,
    ]
    assert results[0].mode == runner.LIVE
    assert results[0].reason == ""
    assert results[1].reason == runner.REASON_SCENARIO_ERROR
    assert results[2].reason == runner.REASON_INVALID_RESULT
    text = json.dumps(runner.render_report(results, runner.preflight(ready_probes())))
    assert "secret clipboard contents leaked here" not in text


def test_declared_check_failure_reason_passes_through_unchanged(monkeypatch):
    assert runner.REASON_CHECK_FAILED in runner.REASONS

    def failing():
        return runner.Outcome(runner.FAIL, runner.LIVE, runner.REASON_CHECK_FAILED)

    monkeypatch.setattr(runner, "_live_owned_window_focus", failing)
    results = runner.run_verification(
        [scenario_named("owned-window-focus")],
        ready_probes(),
        runner.OwnedWorkspace(Path(".")),
        opt_in=True,
    )
    assert results[0].status == runner.FAIL
    assert results[0].mode == runner.LIVE
    assert results[0].reason == runner.REASON_CHECK_FAILED

    def leaky():
        return runner.Outcome(
            runner.FAIL, runner.LIVE, "a private window title leaked here"
        )

    monkeypatch.setattr(runner, "_live_owned_window_focus", leaky)
    results = runner.run_verification(
        [scenario_named("owned-window-focus")],
        ready_probes(),
        runner.OwnedWorkspace(Path(".")),
        opt_in=True,
    )
    assert results[0].reason == ""


def test_fault_scenario_self_check_reports_when_invariant_breaks(monkeypatch):
    # Break recovery in production so the scenario must report an honest fail.
    monkeypatch.setattr(
        runner.SessionController, "_recover_text", lambda self, text: None
    )
    results = runner.run_verification(
        [scenario_named("recovered-text-copyable")],
        ready_probes(),
        runner.OwnedWorkspace(Path(".")),
        opt_in=True,
    )
    assert results[0].status == runner.FAIL
    assert results[0].mode == runner.INJECTED
    assert results[0].reason == runner.REASON_CHECK_FAILED


def test_virtual_endpoints_match_name_and_host_api_and_require_unique_supported_pair():
    devices = [
        {
            "name": "Line 1 (Virtual Audio Cable)",
            "hostapi": 0,
            "max_input_channels": 2,
            "max_output_channels": 0,
            "default_samplerate": 48000,
        },
        {
            "name": "Line 1 (Virtual Audio Cable)",
            "hostapi": 0,
            "max_input_channels": 0,
            "max_output_channels": 2,
            "default_samplerate": 48000,
        },
        {
            "name": "Line 1 (Virtual Audio Cable)",
            "hostapi": 2,
            "max_input_channels": 2,
            "max_output_channels": 2,
            "default_samplerate": 48000,
        },
    ]
    hostapis = [{"name": "MME"}, {"name": "WASAPI"}]
    pair = runner.resolve_virtual_endpoints(devices, hostapis, "MME")
    assert (pair.input_index, pair.output_index) == (0, 1)


def test_local_speech_fixture_passes_text_and_path_as_environment(
    monkeypatch, tmp_path
):
    calls = []
    monkeypatch.setattr(runner.os, "name", "nt")
    monkeypatch.setattr(
        runner.subprocess, "run", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    output = tmp_path / "fixture.wav"
    runner._create_local_speech_fixture(output, "the quick brown fox")
    args, kwargs = calls[0]
    assert args[0][-2] == "-Command"
    assert kwargs["env"]["YAT_FIXTURE_PATH"] == str(output)
    assert kwargs["env"]["YAT_FIXTURE_TEXT"] == "the quick brown fox"
    assert kwargs["check"] is True


@pytest.mark.parametrize(
    "devices, hostapis, expected",
    [
        ([], [], runner.REASON_VIRTUAL_DEVICES_MISSING),
        (
            [
                {
                    "name": "Line 1 (Virtual Audio Cable)",
                    "hostapi": 0,
                    "max_input_channels": 1,
                    "max_output_channels": 0,
                    "default_samplerate": 48000,
                },
                {
                    "name": "Line 1 (Virtual Audio Cable)",
                    "hostapi": 0,
                    "max_input_channels": 0,
                    "max_output_channels": 1,
                    "default_samplerate": 48000,
                },
                {
                    "name": "Line 1 (Virtual Audio Cable)",
                    "hostapi": 0,
                    "max_input_channels": 1,
                    "max_output_channels": 0,
                    "default_samplerate": 48000,
                },
            ],
            [{"name": "MME"}],
            runner.REASON_VIRTUAL_DEVICES_AMBIGUOUS,
        ),
        (
            [
                {
                    "name": "Line 1 (Virtual Audio Cable)",
                    "hostapi": 0,
                    "max_input_channels": 1,
                    "max_output_channels": 0,
                    "default_samplerate": 8000,
                },
                {
                    "name": "Line 1 (Virtual Audio Cable)",
                    "hostapi": 0,
                    "max_input_channels": 0,
                    "max_output_channels": 1,
                    "default_samplerate": 8000,
                },
            ],
            [{"name": "MME"}],
            runner.REASON_VIRTUAL_FORMAT_UNSUPPORTED,
        ),
    ],
)
def test_virtual_endpoint_discovery_blocks_missing_ambiguous_or_unsupported(
    devices, hostapis, expected
):
    with pytest.raises(runner.VirtualAudioError) as error:
        runner.resolve_virtual_endpoints(devices, hostapis, "MME")
    assert error.value.reason == expected
