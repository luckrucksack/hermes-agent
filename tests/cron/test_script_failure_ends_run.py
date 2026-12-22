"""A pre-run script that exits non-zero ends the run; it never becomes a prompt.

Field failure 2026-12-12: the morning briefing's data script exited 3, the runner handed the
model a ``## Script Error`` block and told it to report the failure, the model answered with an
invented sentence, no call went out, and the job record said ``ok``. These tests pin the
structural fix: failed script -> failed run, fixed notice naming the exit code and the stage,
no model turn. Plus the lateness stamp that keeps a catch-up from reading as an on-time run.
"""

import sys
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

PST = timezone(timedelta(hours=-8))


@pytest.fixture
def cron_env(tmp_path, monkeypatch):
    """Isolated cron environment with a temp HERMES_HOME."""
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    (hermes_home / "cron").mkdir()
    (hermes_home / "cron" / "output").mkdir()
    (hermes_home / "scripts").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    import cron.jobs as jobs_mod

    monkeypatch.setattr(jobs_mod, "HERMES_DIR", hermes_home)
    monkeypatch.setattr(jobs_mod, "CRON_DIR", hermes_home / "cron")
    monkeypatch.setattr(jobs_mod, "JOBS_FILE", hermes_home / "cron" / "jobs.json")
    monkeypatch.setattr(jobs_mod, "OUTPUT_DIR", hermes_home / "cron" / "output")
    return hermes_home


def _failing_script(cron_env, body=("print('BRIEFING PARTLY BROKEN')\n"
                                   "print('STAGE: audio')\n"
                                   "raise SystemExit(3)")):
    # A .py script keeps the test off the managed-store interpreter path; the shell wrapper
    # the live job uses is exercised end-to-end, not here.
    path = cron_env / "scripts" / "brief.py"
    path.write_text(body + "\n")
    return path


class TestFailedScriptEndsTheRun:
    def test_failed_script_fails_the_run_and_never_starts_the_model(self, cron_env, monkeypatch):
        _failing_script(cron_env)
        from cron import scheduler

        # Execute in-process: the gateway dispatch path would spawn runtime discovery, which is
        # neither what this test measures nor runnable under the isolated home.
        monkeypatch.setattr("cron.scheduler_authority.job_executes_in_gateway", lambda _job: False)
        # On a sealed-payload install (a manifest.json beside ~/.hermes) build_subprocess_env
        # probes the REAL manifest to find the launcher dir, which the isolated home forbids.
        monkeypatch.setattr("terminal_backends.local._HERMES_BIN_DIR", None)
        # The live-system guard inspects every subprocess spawn and asks which launchers count as
        # "hermes", which reads the host payload manifest. Answer it without the disk.
        monkeypatch.setattr("gateway.status.cli_launcher_names", lambda: frozenset({"hermes"}))

        def _no_model(*_a, **_k):
            raise AssertionError("the model must not run when the data script failed")

        monkeypatch.setattr(scheduler, "_construct_cron_agent", _no_model)
        job = {
            "id": "fail0001",
            "name": "Morning voice briefing",
            "prompt": "Call him with the briefing.",
            "script": "brief.py",
            # Pin the interpreter: without one, a POSIX managed-store install resolves the
            # dependency venv from the host's manifest.json, which the isolated home forbids.
            "interpreter": sys.executable,
            "schedule_display": "0 7 * * *",
        }
        success, output, _final_response, error = scheduler.run_job(job)

        assert success is False, "a non-zero script exit must mark the run failed"
        assert "Script exited with code 3" in (error or ""), error
        assert "NOT run" in output, output

    def test_notice_names_the_exit_code_and_the_declared_stage(self):
        from cron.scheduler import _summarize_cron_failure_for_delivery

        text = "Script exited with code 3\nstdout:\nHEADLINE: secret-ish line\nSTAGE: audio\n"
        notice = _summarize_cron_failure_for_delivery(
            {"id": "6c3ed1007e05", "name": "Morning voice briefing"}, text)

        assert "Script exited with code 3 (audio stage)" in notice, notice
        assert "No model was invoked" in notice, notice
        # The captured output itself never leaves the host.
        assert "HEADLINE" not in notice, notice

    def test_declared_stage_refuses_anything_that_could_carry_a_secret(self):
        from cron.scheduler_failure_copy import declared_stage

        assert declared_stage("STAGE: audio") == "audio"
        assert declared_stage("STAGE: briefing directory") == "briefing directory"
        assert declared_stage("STAGE: sk-AbC123xyz") == ""
        assert declared_stage("STAGE: /Users/chriscoon/.env") == ""


class TestLateDeliveryIsSaidOutLoud:
    def test_late_note_says_how_late_and_when_it_was_due(self):
        from cron.delivery_lateness import late_delivery_note

        job = {"_scheduled_instant": "2026-12-12T07:00:00-08:00"}
        note = late_delivery_note(job, datetime(2026, 12, 12, 11, 2, tzinfo=PST))
        assert note == "⏰ Late: this ran 4h 2m after its 07:00 slot (delivered 11:02).", note

    def test_a_few_minutes_late_says_nothing(self):
        from cron.delivery_lateness import late_delivery_note

        job = {"_scheduled_instant": "2026-12-12T07:00:00-08:00"}
        assert late_delivery_note(job, datetime(2026, 12, 12, 7, 14, tzinfo=PST)) == ""

    def test_a_manual_run_is_never_late(self):
        from cron.delivery_lateness import late_delivery_note

        assert late_delivery_note({"id": "manual", "execution_id": ""}) == ""

    def test_the_delivered_text_carries_the_note(self, cron_env):
        from cron.scheduler import _compose_run_delivery

        due = datetime.now(UTC) - timedelta(hours=4)
        job = {"id": "late0001", "name": "Morning voice briefing",
               "_scheduled_instant": due.isoformat()}
        text, *_ = _compose_run_delivery(
            job, success=True, error=None,
            final_response="You have a one o'clock appointment by video.", output_file=None)
        assert text.startswith("⏰ Late: this ran 4h after its"), text
        assert text.endswith("You have a one o'clock appointment by video."), text

    def test_a_silent_run_stays_silent(self, cron_env):
        """The lateness stamp must never turn a suppressed run into a delivery."""
        from cron.scheduler import _compose_run_delivery

        job = {"id": "late0002", "name": "Morning voice briefing",
               "_scheduled_instant": (datetime.now(UTC) - timedelta(hours=4)).isoformat()}
        text, *_ = _compose_run_delivery(
            job, success=True, error=None, final_response="[SILENT]", output_file=None)
        assert text.strip() == "[SILENT]", text


class TestTheWordsGoOutAsText:
    """The briefing arrives as text too: same words as the voice, no retelling.

    Field gap 2026-12-12: he got the call, hung up before listening, and nothing was left to
    read. A voice-only briefing is a single point of failure for someone who may not be able to
    answer the phone, so the script's own words are what the chat shows.
    """

    WORDS = ("There is an open base event in person today. Two messages are waiting on a reply. "
             "You have a one o'clock appointment by video.")

    def test_the_script_words_are_delivered_not_the_turns_retelling(self, cron_env):
        from cron.scheduler import _compose_run_delivery

        job = {"id": "text0001", "name": "Morning voice briefing", "_script_text": self.WORDS}
        text, *_ = _compose_run_delivery(
            job, success=True, error=None,
            final_response="Here is a summary of your morning, in my own words.", output_file=None)

        assert text == self.WORDS, text

    def test_a_script_without_words_still_delivers_the_turn(self, cron_env):
        """Jobs that declare no words keep the old behaviour -- this must not change them."""
        from cron.scheduler import _compose_run_delivery

        job = {"id": "text0002", "name": "Some other job"}
        text, *_ = _compose_run_delivery(
            job, success=True, error=None, final_response="Done: 3 files synced.",
            output_file=None)

        assert text == "Done: 3 files synced.", text

    def test_a_broken_audio_step_costs_the_voice_never_the_words(self, cron_env):
        """Exit 3 means the audio failed, not the briefing: the words still reach him."""
        from cron.scheduler import _compose_run_delivery

        job = {"id": "text0003", "name": "Morning voice briefing", "_script_text": self.WORDS}
        text, *_ = _compose_run_delivery(
            job, success=False, error="Script exited with code 3\nstdout:\nSTAGE: audio",
            final_response="", output_file=None)

        assert "failed" in text.lower(), text
        assert self.WORDS in text, text
        # The notice first, the briefing under it.
        assert text.index("failed") < text.index("open base event"), text

    def test_the_words_come_out_of_the_script_that_ran(self, cron_env, monkeypatch):
        """End to end through run_job: the block the script printed is what gets composed."""
        (cron_env / "scripts" / "brief.py").write_text(
            "print('HEADLINE: an open base event today')\n"
            f"print('SCRIPT:')\nprint({self.WORDS!r})\nprint('END SCRIPT')\n"
            "raise SystemExit(3)\n")
        from cron import scheduler

        monkeypatch.setattr("cron.scheduler_authority.job_executes_in_gateway", lambda _job: False)
        monkeypatch.setattr("terminal_backends.local._HERMES_BIN_DIR", None)
        monkeypatch.setattr("gateway.status.cli_launcher_names", lambda: frozenset({"hermes"}))
        job = {"id": "text0004", "name": "Morning voice briefing", "prompt": "Brief him.",
               "script": "brief.py", "interpreter": sys.executable,
               "schedule_display": "0 7 * * *"}

        success, _output, _final, error = scheduler.run_job(job)

        assert success is False, "the audio step failed, so the run failed"
        assert "Script exited with code 3" in (error or ""), error
        assert job.get("_script_text") == self.WORDS, job.get("_script_text")

    def test_only_a_declared_block_counts(self):
        """A 'SCRIPT:' inside a sentence is not a block; no block, no words."""
        from cron.scheduler import _script_words

        assert _script_words("no block here\n") == ""
        assert _script_words("see the SCRIPT: marker\nEND SCRIPT\n") == ""
        assert _script_words("SCRIPT:\nhello\nEND SCRIPT\n") == "hello"
        # Trailing stage lines after the block (the shell wrapper's failure path) are ignored.
        assert _script_words("SCRIPT:\nhello\nEND SCRIPT\nSTAGE: audio\n") == "hello"
