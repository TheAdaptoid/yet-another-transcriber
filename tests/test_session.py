import json

import numpy as np
import pytest

from transcriber.config import Paths
from transcriber.diagnostics import make_logger
from transcriber.microphones import MicrophoneError
from transcriber.session import SessionController
from transcriber.targets import TargetSnapshot


class Recorder:
    def __init__(self):
        self.starts = 0
        self.stops = 0
        self.closes = 0

    def start(self):
        self.starts += 1

    def stop(self):
        self.stops += 1
        return np.array([1000], dtype=np.int16)

    def close(self):
        self.closes += 1


class Recognizer:
    def __init__(self):
        self.text = "private words"
        self.error = None
        self.closed = False

    def transcribe(self, samples, paths, session_id, cancellation=None):
        if self.error:
            raise RuntimeError("private words")
        return self.text

    def close(self):
        self.closed = True


def setup_controller(tmp_path):
    paths = Paths.for_home(tmp_path)
    rec = Recorder()
    recognizer = Recognizer()
    states = []
    timers = []
    work = []
    ui = []
    pastes = []
    copies = []
    target = TargetSnapshot(42, (1, 2))
    clock = iter(range(10000))
    ctl = SessionController(
        paths=paths,
        logger=make_logger(paths.log),
        recorder=rec,
        recognizer=recognizer,
        show_state=lambda state, text: states.append((state, text)),
        capture=lambda: target,
        focused=lambda t: t == target,
        paste=lambda text, **kwargs: (
            pastes.append(text) or kwargs["on_clipboard"](0.1) or kwargs["guard"]()
        ),
        copy=lambda text: copies.append(text) or True,
        schedule=lambda delay, fn: timers.append((delay, fn)),
        worker=lambda fn: work.append(fn),
        post=lambda fn: ui.append(fn),
        clock=lambda: next(clock),
    )
    return ctl, rec, recognizer, states, timers, work, ui, pastes, copies, paths


def finish_work(work, ui):
    work.pop(0)()
    ui.pop(0)()


def test_failed_paste_and_fallback_are_logged_without_transcript(tmp_path):
    from transcriber.insertion import PasteOutcome

    ctl, _, _, states, _, work, ui, _, _, paths = setup_controller(tmp_path)
    ctl.paste = lambda text, **kwargs: PasteOutcome.CLIPBOARD_FAILED
    ctl.copy = lambda text: False
    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)
    records = [json.loads(line) for line in paths.log.read_text().splitlines()]
    assert any(r.get("outcome") == "clipboard_failed" for r in records)
    assert any(
        r["event"] == "clipboard_write" and r.get("outcome") == "clipboard_failed"
        for r in records
    )
    assert any(r.get("outcome") == "copy_failed" for r in records)
    assert states[-1][0] == "copy_failed"
    assert "private words" not in paths.log.read_text()


def test_recognition_timeout_shows_actionable_message(tmp_path):
    ctl, _, _, states, _, _, _, _, _, _ = setup_controller(tmp_path)
    ctl.state = "transcribing"
    ctl.session_id = "test"
    ctl.on_transcription_done(None, "cli_timeout")
    assert states[-1] == ("error", "Transcription timed out. Try a shorter recording.")


def test_focus_logs_identify_each_verification_stage(tmp_path):
    from transcriber.targets import TargetOutcome

    ctl, _, _, _, _, work, ui, _, _, paths = setup_controller(tmp_path)
    ctl.focused = lambda target: TargetOutcome.MATCH
    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)
    records = [json.loads(line) for line in paths.log.read_text().splitlines()]
    assert {r.get("stage") for r in records if r["event"] == "focus_check"} >= {
        "initial",
        "final",
    }


def test_final_focus_logging_occurs_after_input_submission(tmp_path, monkeypatch):
    from transcriber import session
    from transcriber.insertion import paste_text_result
    from transcriber.targets import TargetOutcome

    ctl, _, _, _, _, work, ui, _, _, _ = setup_controller(tmp_path)
    current_target = ["original"]
    sent_to = []
    events = []
    original_log = session.log_event

    def log(logger, session_id, event, **fields):
        if event == "focus_check" and fields.get("stage") == "final":
            events.append("final_log")
            current_target[0] = "other"
        original_log(logger, session_id, event, **fields)

    class Windows:
        def set_clipboard(self, text):
            return True

        def send_keys(self, keys):
            events.append("send")
            sent_to.append(current_target[0])
            return True

    monkeypatch.setattr(session, "log_event", log)
    ctl.focused = lambda target: TargetOutcome.MATCH
    ctl.paste = lambda text, **kwargs: paste_text_result(text, api=Windows(), **kwargs)
    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)
    assert sent_to == ["original"]
    assert events == ["send", "final_log"]


def test_cancel_recording_discards_audio_and_invalidates_queued_callbacks(tmp_path):
    ctl, rec, _, states, timers, work, ui, pastes, copies, _ = setup_controller(
        tmp_path
    )
    ctl.on_hotkey()
    ctl.enqueue_hotkey(ui.append)
    ctl.cancel()
    ctl.cancel()
    timers[0][1]()
    ui.pop(0)()
    assert ctl.state == "idle"
    assert states[-1] == ("idle", None)
    assert rec.stops == 0
    assert not work and not pastes and not copies
    ctl.on_hotkey()
    assert ctl.state == "recording"


def test_cancel_close_failure_never_starts_recognition(tmp_path):
    ctl, rec, _, states, _, work, _, _, _, _ = setup_controller(tmp_path)
    ctl.on_hotkey()

    def fail_close():
        raise OSError("private audio")

    rec.close = fail_close
    ctl.cancel()
    assert ctl.state == "idle"
    assert states[-1] == ("error", "Recording could not be closed.")
    assert not work


@pytest.mark.parametrize("error", [False, True])
def test_canceled_completion_cannot_affect_next_recording(tmp_path, error):
    ctl, _, recognizer, states, _, work, ui, pastes, copies, _ = setup_controller(
        tmp_path
    )
    ctl.on_hotkey()
    ctl.on_hotkey()
    recognizer.error = error
    work.pop(0)()
    ctl.cancel()
    ctl.on_hotkey()
    ui.pop(0)()
    assert ctl.state == "recording"
    assert states[-1] == ("recording", None)
    assert not pastes and not copies


def test_session_transitions_timings_busy_and_one_id(tmp_path):
    ctl, rec, _, states, timers, work, ui, pastes, _, paths = setup_controller(tmp_path)
    ctl.on_hotkey()
    assert ctl.state == "recording"
    assert timers[0][0] == 60
    ctl.on_hotkey()
    assert ctl.state == "transcribing"
    ctl.on_hotkey()
    ctl.on_limit()
    assert rec.starts == 1 and rec.stops == 1
    finish_work(work, ui)
    assert ctl.state == "idle"
    assert pastes == ["private words"]
    assert [s[0] for s in states] == ["recording", "transcribing", "idle"]
    events = [json.loads(line) for line in paths.log.read_text().splitlines()]
    assert len({event["session_id"] for event in events}) == 1
    assert {event["event"] for event in events} >= {
        "mic_open",
        "recording",
        "focus_check",
        "clipboard_write",
        "paste",
        "stop_to_input_submission",
    }
    assert any(
        event.get("output_characters") == len("private words") for event in events
    )
    assert all("process_name" not in event for event in events)
    assert any(event.get("model") == "ggml-base.en.bin" for event in events)
    assert "private words" not in paths.log.read_text()


def test_limit_only_stops_once_and_old_timer_cannot_stop_next_session(tmp_path):
    ctl, rec, _, _, timers, work, ui, _, _, _ = setup_controller(tmp_path)
    ctl.on_hotkey()
    old_timer = timers[0][1]
    old_timer()
    old_timer()
    assert rec.stops == 1
    finish_work(work, ui)
    ctl.on_hotkey()
    old_timer()
    assert ctl.state == "recording"
    assert rec.stops == 1


def test_missing_or_changed_focus_is_copyable_without_paste(tmp_path):
    ctl, _, _, states, _, work, ui, pastes, copies, _ = setup_controller(tmp_path)
    ctl.capture = lambda: None
    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)
    assert pastes == []
    assert copies == ["private words"]
    assert states[-1] == ("copy_focus", "private words")
    ctl.capture = lambda: TargetSnapshot(42, (1,))
    ctl.focused = lambda target: False
    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)
    assert not pastes and len(copies) == 2


def test_session_sanitizes_multiline_text_before_automatic_paste(tmp_path):
    ctl, _, recognizer, _, _, work, ui, pastes, _, _ = setup_controller(tmp_path)
    recognizer.text = "first\r\nsecond\x1b[31m"
    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)
    assert pastes == ["first second"]


@pytest.mark.parametrize("failure", ["missing_target", "changed_focus", "failed_paste"])
def test_fallback_copy_and_display_use_sanitized_text(tmp_path, failure):
    ctl, _, recognizer, states, _, work, ui, pastes, copies, _ = setup_controller(
        tmp_path
    )
    recognizer.text = "first\r\n\x1b[31msecond\x1b[0m\x07third"
    if failure == "missing_target":
        ctl.capture = lambda: None
    elif failure == "changed_focus":
        ctl.focused = lambda target: False
    else:
        ctl.paste = lambda text, **kwargs: pastes.append(text) or False

    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)

    assert pastes == (["first second third"] if failure == "failed_paste" else [])
    assert copies == ["first second third"]
    assert states[-1] == (
        "copy_focus" if failure == "missing_target" else "copy",
        "first second third",
    )


def test_silence_and_error_never_paste(tmp_path):
    ctl, _, recognizer, states, _, work, ui, pastes, _, _ = setup_controller(tmp_path)
    recognizer.text = ""
    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)
    assert ctl.state == "idle"
    assert not pastes
    recognizer.error = True
    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)
    assert states[-1][0] == "error"
    assert not pastes


def test_shutdown_while_processing_ignores_late_completion(tmp_path):
    ctl, rec, recognizer, _, _, work, ui, pastes, _, _ = setup_controller(tmp_path)
    ctl.on_hotkey()
    ctl.on_hotkey()
    ctl.close()
    assert recognizer.closed
    finish_work(work, ui)
    assert not pastes
    assert rec.stops == 1


def test_hotkeys_arriving_during_insertion_are_not_replayed(tmp_path):
    ctl, rec, _, _, _, work, ui, _, _, _ = setup_controller(tmp_path)
    queued_hotkeys = []

    def paste_during_hotkey(text, **kwargs):
        ctl.enqueue_hotkey(queued_hotkeys.append)
        return True

    ctl.paste = paste_during_hotkey
    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)
    for callback in queued_hotkeys:
        callback()
    assert ctl.state == "idle"
    assert rec.starts == 1


def test_old_queued_hotkey_is_invalidated_on_stop(tmp_path):
    ctl, rec, _, _, _, work, ui, _, _, _ = setup_controller(tmp_path)
    queued = []
    ctl.on_hotkey()
    ctl.enqueue_hotkey(queued.append)
    ctl.on_hotkey()
    finish_work(work, ui)
    queued.pop()()
    assert ctl.state == "idle"
    assert rec.starts == 1


def test_failed_completion_callback_does_not_wedge_next_hotkey(tmp_path):
    ctl, _, _, states, _, work, ui, _, _, paths = setup_controller(tmp_path)

    def fail_paste(text, **kwargs):
        raise RuntimeError("private words")

    ctl.paste = fail_paste
    ctl.on_hotkey()
    ctl.on_hotkey()
    work.pop(0)()
    queued = []
    try:
        ui.pop(0)()  # Runtime.drain swallows callback failures.
    except RuntimeError:
        pass
    assert ctl.state == "idle"
    records = [json.loads(line) for line in paths.log.read_text().splitlines()]
    assert any(
        r["event"] == "error" and r.get("error_category") == "unknown" for r in records
    )
    assert "private words" not in paths.log.read_text()
    ctl.enqueue_hotkey(queued.append)
    queued.pop()()
    assert ctl.state == "recording"


def test_failed_initial_focus_does_not_wedge_next_hotkey(tmp_path):
    ctl, _, _, states, _, work, ui, pastes, copies, _ = setup_controller(tmp_path)

    def fail_initial_focus(target):
        # An early raise must reach recovery with bound inputs instead of
        # escaping as UnboundLocalError and wedging the controller.
        raise RuntimeError("focus service unavailable")

    ctl._initial_focus = fail_initial_focus
    ctl.on_hotkey()
    ctl.on_hotkey()
    work.pop(0)()
    ui.pop(0)()  # Completion must recover without raising.

    assert ctl.state == "idle"
    assert pastes == []  # Nothing submitted, so no paste was attempted.
    assert copies == ["private words"]  # Recognized text stays selectable.
    assert states[-1] == ("copy", "private words")
    queued = []
    ctl.enqueue_hotkey(queued.append)
    queued.pop()()
    assert ctl.state == "recording"


def test_exception_before_clipboard_submission_preserves_sanitized_text(tmp_path):
    ctl, _, recognizer, states, _, work, ui, pastes, copies, _ = setup_controller(
        tmp_path
    )
    recognizer.text = "first\r\n\x1b[31msecond"

    def fail_paste(text, **kwargs):
        # Mirrors the runtime wrapper: insertion_api() raises before paste_text_result.
        raise RuntimeError("clipboard owner unavailable")

    ctl.paste = fail_paste
    ctl.on_hotkey()
    ctl.on_hotkey()
    work.pop(0)()
    try:
        ui.pop(0)()  # Recovery must preserve the utterance instead of raising.
    except RuntimeError:
        pass
    assert ctl.state == "idle"
    assert pastes == []  # No second automatic paste after a possible submission.
    assert copies == ["first second"]
    assert states[-1] == ("copy", "first second")


@pytest.mark.parametrize("fail_on", ["paste_event", "idle_display"])
def test_failure_after_input_submission_does_not_offer_duplicate_paste(
    tmp_path, fail_on
):
    from transcriber.insertion import PasteOutcome

    ctl, _, _, states, _, work, ui, pastes, copies, _ = setup_controller(tmp_path)
    ctl.paste = lambda text, **kwargs: (
        pastes.append(text)
        or kwargs["on_clipboard"](0.1)
        or PasteOutcome.INPUT_SUBMITTED
    )
    fired = []

    def boom_event(event, started):
        if event == "paste":
            raise RuntimeError("boom")

    def boom_show(state, text=None):
        states.append((state, text))
        if state == "idle" and not fired:
            fired.append(True)
            raise RuntimeError("boom")

    if fail_on == "paste_event":
        ctl._event = boom_event
    else:
        ctl.show_state = boom_show

    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)

    assert pastes == ["private words"]  # Submitted exactly once.
    assert copies == []  # Offering a copy would invite a duplicate paste.
    assert ctl.state == "idle"
    assert states[-1] == ("idle", None)
    assert not any(
        state in {"copy", "copy_focus", "copy_input", "copy_clipboard", "copy_failed"}
        for state, _ in states
    )


def test_controller_recovery_logging_failure_does_not_leak_exception_text(
    tmp_path, capsys
):
    ctl, _, _, _, _, work, ui, _, _, _ = setup_controller(tmp_path)

    def fail_paste(text, **kwargs):
        raise RuntimeError("private words")

    ctl.paste = fail_paste

    def boom_rollover(record):
        raise OSError("disk full")

    ctl.logger.handlers[0].shouldRollover = boom_rollover

    ctl.on_hotkey()
    ctl.on_hotkey()
    finish_work(work, ui)

    assert "private words" not in capsys.readouterr().err


def test_capture_failure_reports_focus_without_opening_device(tmp_path):
    ctl, rec, _, states, _, _, _, _, _, paths = setup_controller(tmp_path)

    def fail_capture():
        raise RuntimeError("focus service unavailable")

    ctl.capture = fail_capture
    ctl.on_hotkey()
    assert ctl.state == "idle"
    assert rec.starts == 0 and rec.closes == 0  # No device was opened.
    records = [json.loads(line) for line in paths.log.read_text().splitlines()]
    errors = [r for r in records if r["event"] == "error"]
    assert len(errors) == 1 and errors[0]["error_category"] == "focus"
    assert states[-1] == ("error", "Could not identify the target window.")
    assert "focus service unavailable" not in paths.log.read_text()


@pytest.mark.parametrize(
    ("exc", "message"),
    [
        (MicrophoneError("Microphone unavailable."), "Microphone unavailable."),
        (RuntimeError("Already recording."), "Microphone could not be opened."),
    ],
)
def test_mic_open_failure_keeps_message_and_does_not_double_close(
    tmp_path, exc, message
):
    ctl, rec, _, states, _, _, _, _, _, paths = setup_controller(tmp_path)

    def fail_start():
        raise exc

    rec.start = fail_start
    ctl.on_hotkey()
    assert ctl.state == "idle"
    # Recorder.start cleans up its own failure; the session must not close again.
    assert rec.closes == 0
    records = [json.loads(line) for line in paths.log.read_text().splitlines()]
    errors = [r for r in records if r["event"] == "error"]
    assert len(errors) == 1 and errors[0]["error_category"] == "microphone"
    assert states[-1] == ("error", message)
    assert message not in paths.log.read_text()


def test_display_failure_after_start_closes_recorder_and_reports_ui(tmp_path):
    ctl, rec, _, states, timers, _, _, _, _, paths = setup_controller(tmp_path)

    def fail_show(state, text=None):
        states.append((state, text))
        if state == "recording":
            raise RuntimeError("indicator unavailable")

    ctl.show_state = fail_show
    ctl.on_hotkey()
    assert ctl.state == "idle"
    assert rec.closes == 1  # The open recorder must not leak.
    assert timers == []  # Scheduling never ran after the display failed.
    records = [json.loads(line) for line in paths.log.read_text().splitlines()]
    errors = [r for r in records if r["event"] == "error"]
    assert len(errors) == 1 and errors[0]["error_category"] == "ui"
    assert states[-1] == ("error", "Recording could not be started.")
    assert "indicator unavailable" not in paths.log.read_text()


def test_schedule_failure_after_start_closes_recorder_and_reports_ui(tmp_path):
    ctl, rec, _, states, timers, _, _, _, _, paths = setup_controller(tmp_path)

    def fail_schedule(delay, fn):
        raise RuntimeError("timer unavailable")

    ctl.schedule = fail_schedule
    ctl.on_hotkey()
    assert ctl.state == "idle"
    assert rec.closes == 1  # The open recorder must not leak.
    assert timers == []
    records = [json.loads(line) for line in paths.log.read_text().splitlines()]
    errors = [r for r in records if r["event"] == "error"]
    assert len(errors) == 1 and errors[0]["error_category"] == "ui"
    assert states[-1] == ("error", "Recording could not be started.")


def test_post_start_cleanup_failure_logs_both_errors_and_still_reports(tmp_path):
    ctl, rec, _, states, _, _, _, _, _, paths = setup_controller(tmp_path)

    def fail_schedule(delay, fn):
        raise RuntimeError("timer unavailable")

    def fail_close():
        raise OSError("audio device busy")

    ctl.schedule = fail_schedule
    rec.close = fail_close
    ctl.on_hotkey()
    assert ctl.state == "idle"  # State resets even when cleanup fails.
    records = [json.loads(line) for line in paths.log.read_text().splitlines()]
    categories = [r["error_category"] for r in records if r["event"] == "error"]
    assert categories == ["microphone", "ui"]  # Cleanup error, then the origin.
    assert states[-1] == ("error", "Recording could not be started.")
