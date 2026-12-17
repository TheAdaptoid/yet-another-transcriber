"""Regression tests for the opt-in Windows verification harness."""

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
    probes = ready_probes(clipboard_preservable=False)

    def execute(workspace):
        clipboard_writes.append("overwrite")
        return runner.Outcome(runner.PASS, runner.LIVE)

    scenario = runner.Scenario(
        name="paste-target", requires=("clipboard_preservable",), run=execute
    )
    results = runner.run_verification(
        [scenario], probes, runner.OwnedWorkspace(Path(".")), opt_in=True
    )
    assert results[0].status == runner.BLOCKED
    assert results[0].reason == runner.REASON_CLIPBOARD_UNSAFE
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


def test_results_only_use_allowed_statuses_modes_and_blocked_means_no_run():
    probes = ready_probes(clipboard_preservable=False)

    def passing(workspace):
        return runner.Outcome(runner.PASS, runner.LIVE)

    def failing(workspace):
        return runner.Outcome(runner.FAIL, runner.INJECTED, runner.REASON_FOCUS_LOST)

    scenarios = [
        runner.Scenario(name="passing", run=passing),
        runner.Scenario(name="failing", run=failing),
        runner.Scenario(
            name="blocked", requires=("clipboard_preservable",), run=passing
        ),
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
    assert report["schema"] == 1
    assert set(report["prerequisites"]) == set(runner.STATIC_PREREQUISITES)
    assert all(isinstance(value, bool) for value in report["prerequisites"].values())
    assert len(report["results"]) == 1
    entry = report["results"][0]
    assert set(entry) == {"name", "status", "mode", "reason"}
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
