"""Tests for boot test functionality."""

from unittest.mock import MagicMock, patch

import pytest

from labctl.serial.boot_test import BootRunResult, BootTestResult, run_boot_test


class TestBootRunResult:
    """Tests for BootRunResult."""

    def test_pass_result(self):
        r = BootRunResult(
            run_number=1,
            passed=True,
            elapsed_seconds=12.0,
            pattern_matched=True,
            output="boot output",
        )
        assert r.passed is True
        assert r.pattern_matched is True

    def test_fail_result(self):
        r = BootRunResult(
            run_number=1,
            passed=False,
            elapsed_seconds=30.0,
            pattern_matched=False,
            last_line="stuck here",
        )
        assert r.passed is False
        assert r.last_line == "stuck here"


class TestBootTestResult:
    """Tests for BootTestResult."""

    def test_pass_rate_all_pass(self):
        result = BootTestResult(
            sbc_name="test",
            expect_pattern="ok",
            total_runs=3,
            timeout_per_run=30.0,
            runs=[BootRunResult(i, True, 10.0, True) for i in range(1, 4)],
        )
        assert result.passed_count == 3
        assert result.failed_count == 0
        assert result.pass_rate == 100.0

    def test_pass_rate_mixed(self):
        result = BootTestResult(
            sbc_name="test",
            expect_pattern="ok",
            total_runs=4,
            timeout_per_run=30.0,
            runs=[
                BootRunResult(1, True, 10.0, True),
                BootRunResult(2, False, 30.0, False),
                BootRunResult(3, True, 12.0, True),
                BootRunResult(4, False, 30.0, False),
            ],
        )
        assert result.passed_count == 2
        assert result.failed_count == 2
        assert result.pass_rate == 50.0

    def test_avg_boot_time(self):
        result = BootTestResult(
            sbc_name="test",
            expect_pattern="ok",
            total_runs=3,
            timeout_per_run=30.0,
            runs=[
                BootRunResult(1, True, 10.0, True),
                BootRunResult(2, False, 30.0, False),
                BootRunResult(3, True, 14.0, True),
            ],
        )
        assert result.avg_boot_time == 12.0

    def test_avg_boot_time_no_passes(self):
        result = BootTestResult(
            sbc_name="test",
            expect_pattern="ok",
            total_runs=1,
            timeout_per_run=30.0,
            runs=[BootRunResult(1, False, 30.0, False)],
        )
        assert result.avg_boot_time == 0.0

    def test_format_summary(self):
        result = BootTestResult(
            sbc_name="pi-5-1",
            expect_pattern="slmos>",
            total_runs=3,
            timeout_per_run=30.0,
            image="slmos.bin",
            dest="kernel.img",
            partition=1,
            runs=[
                BootRunResult(1, True, 12.0, True),
                BootRunResult(2, False, 30.0, False, last_line="PMM init"),
                BootRunResult(3, True, 11.0, True),
            ],
        )
        summary = result.format_summary()
        assert "pi-5-1" in summary
        assert "slmos>" in summary
        assert "2/3" in summary
        assert "PASS" in summary
        assert "FAIL" in summary
        assert "PMM init" in summary

    def test_format_summary_no_deploy(self):
        result = BootTestResult(
            sbc_name="pi-5-1",
            expect_pattern="ok",
            total_runs=1,
            timeout_per_run=30.0,
            runs=[BootRunResult(1, True, 5.0, True)],
        )
        summary = result.format_summary()
        assert "no deploy" in summary


@pytest.mark.usefixtures("no_sleep")
class TestRunBootTest:
    """Tests for run_boot_test."""

    def test_basic_run(self):
        """Test boot test with mocked serial capture."""
        from labctl.serial.capture import CaptureResult

        mock_power = MagicMock()

        with patch("labctl.serial.boot_test.capture_serial_output") as mock_capture:
            mock_capture.return_value = CaptureResult(
                output="booting...\nslmos>",
                lines=2,
                pattern_matched=True,
                elapsed_seconds=10.0,
            )

            result = run_boot_test(
                sbc_name="test-sbc",
                expect_pattern="slmos>",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=mock_power,
                runs=3,
                timeout=30.0,
            )

        assert len(result.runs) == 3
        assert result.passed_count == 3
        assert mock_power.call_count == 3

    def test_mixed_results(self):
        """Test boot test with some failures."""
        from labctl.serial.capture import CaptureResult

        mock_power = MagicMock()
        call_count = [0]

        def mock_capture_fn(**kwargs):
            call_count[0] += 1
            if call_count[0] == 2:
                return CaptureResult(
                    output="stuck",
                    lines=1,
                    pattern_matched=False,
                    elapsed_seconds=30.0,
                )
            return CaptureResult(
                output="slmos>",
                lines=1,
                pattern_matched=True,
                elapsed_seconds=10.0,
            )

        with patch(
            "labctl.serial.boot_test.capture_serial_output",
            side_effect=mock_capture_fn,
        ):
            result = run_boot_test(
                sbc_name="test-sbc",
                expect_pattern="slmos>",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=mock_power,
                runs=3,
                timeout=30.0,
            )

        assert result.passed_count == 2
        assert result.failed_count == 1

    def test_with_deploy(self):
        """Test boot test calls deploy function."""
        from labctl.serial.capture import CaptureResult

        mock_power = MagicMock()
        mock_deploy = MagicMock()

        with patch("labctl.serial.boot_test.capture_serial_output") as mock_capture:
            mock_capture.return_value = CaptureResult(
                output="ok",
                lines=1,
                pattern_matched=True,
                elapsed_seconds=5.0,
            )

            result = run_boot_test(
                sbc_name="test-sbc",
                expect_pattern="ok",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=mock_power,
                deploy_fn=mock_deploy,
                runs=1,
                timeout=10.0,
                image="test.bin",
                dest="kernel.img",
                partition=1,
            )

        mock_deploy.assert_called_once()
        assert result.passed_count == 1
        assert result.image == "test.bin"

    def test_output_dir_created_before_deploy(self, tmp_path):
        """The deploy powers the board off: an output dir that can't be
        created must stop the test before that, not after."""
        blocker = tmp_path / "file"
        blocker.write_text("")
        deploy, power = MagicMock(), MagicMock()
        with pytest.raises(OSError):
            run_boot_test(
                sbc_name="pi",
                expect_pattern="ok",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=power,
                runs=1,
                deploy_fn=deploy,
                output_dir=str(blocker / "out"),
            )
        deploy.assert_not_called()
        power.assert_not_called()

    def test_with_output_dir(self, tmp_path):
        """Test boot test saves per-run output."""
        from labctl.serial.capture import CaptureResult

        mock_power = MagicMock()
        output_dir = str(tmp_path / "results")

        with patch("labctl.serial.boot_test.capture_serial_output") as mock_capture:
            mock_capture.return_value = CaptureResult(
                output="boot output here",
                lines=1,
                pattern_matched=True,
                elapsed_seconds=5.0,
            )

            run_boot_test(
                sbc_name="test-sbc",
                expect_pattern="ok",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=mock_power,
                runs=2,
                timeout=10.0,
                output_dir=output_dir,
            )

        assert (tmp_path / "results" / "run_01.txt").exists()
        assert (tmp_path / "results" / "run_02.txt").exists()
        assert "boot output" in (tmp_path / "results" / "run_01.txt").read_text()

    def test_progress_callback(self):
        """Test progress callback is called."""
        from labctl.serial.capture import CaptureResult

        mock_power = MagicMock()
        progress_calls = []

        with patch("labctl.serial.boot_test.capture_serial_output") as mock_capture:
            mock_capture.return_value = CaptureResult(
                output="ok",
                lines=1,
                pattern_matched=True,
                elapsed_seconds=5.0,
            )

            run_boot_test(
                sbc_name="test-sbc",
                expect_pattern="ok",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=mock_power,
                runs=3,
                timeout=10.0,
                progress_fn=lambda n, t, r: progress_calls.append(n),
            )

        assert progress_calls == [1, 2, 3]

    def test_capture_error_handled(self):
        """Test that capture errors produce failed runs, not exceptions."""
        mock_power = MagicMock()

        with patch(
            "labctl.serial.boot_test.capture_serial_output",
            side_effect=RuntimeError("connection refused"),
        ):
            result = run_boot_test(
                sbc_name="test-sbc",
                expect_pattern="ok",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=mock_power,
                runs=2,
                timeout=10.0,
            )

        assert result.passed_count == 0
        assert result.failed_count == 2
        assert "connection refused" in result.runs[0].error


@pytest.mark.usefixtures("no_sleep")
class TestRunFileWritesDoNotFollowLinks:
    """Review #4 of #14: output_dir may be group-writable; a link planted at
    run_NN.txt must not redirect DUT-controlled output to another file."""

    def test_writes_and_overwrites_regular_file(self, tmp_path):
        from labctl.serial.boot_test import _write_run_file

        target = tmp_path / "run_01.txt"
        _write_run_file(target, "first, longer content")
        _write_run_file(target, "second")
        assert target.read_text() == "second"

    def test_symlink_refused_and_target_untouched(self, tmp_path):
        import pytest

        from labctl.serial.boot_test import _write_run_file

        victim = tmp_path / "service-config.yaml"
        victim.write_text("precious")
        (tmp_path / "run_01.txt").symlink_to(victim)

        with pytest.raises(OSError):
            _write_run_file(tmp_path / "run_01.txt", "attacker-controlled")
        assert victim.read_text() == "precious"

    def test_hardlink_refused_and_target_untouched(self, tmp_path):
        import os

        import pytest

        from labctl.serial.boot_test import _write_run_file

        victim = tmp_path / "service-config.yaml"
        victim.write_text("precious")
        os.link(victim, tmp_path / "run_01.txt")

        with pytest.raises(OSError, match="hard links"):
            _write_run_file(tmp_path / "run_01.txt", "attacker-controlled")
        assert victim.read_text() == "precious"  # not truncated either

    def test_run_continues_past_a_planted_link(self, tmp_path):
        """The boot test still runs; only the poisoned file is skipped."""
        from labctl.serial.capture import CaptureResult

        victim = tmp_path / "victim"
        victim.write_text("precious")
        out = tmp_path / "out"
        out.mkdir()
        (out / "run_01.txt").symlink_to(victim)

        with patch("labctl.serial.boot_test.capture_serial_output") as cap:
            cap.return_value = CaptureResult(
                output="slmos>", lines=1, pattern_matched=True, elapsed_seconds=1.0
            )
            result = run_boot_test(
                sbc_name="s",
                expect_pattern="slmos>",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=MagicMock(),
                runs=2,
                timeout=5.0,
                output_dir=str(out),
            )

        assert result.passed_count == 2
        assert victim.read_text() == "precious"
        assert (out / "run_02.txt").read_text() == "slmos>"


@pytest.mark.usefixtures("no_sleep")
class TestUnsavedOutputIsReported:
    """Review #7 of #14: a run file that can't be written must not vanish
    silently; the summary (what MCP returns) has to say so."""

    def _run(self, out, runs=2):
        from labctl.serial.capture import CaptureResult

        with patch("labctl.serial.boot_test.capture_serial_output") as cap:
            cap.return_value = CaptureResult(
                output="ok", lines=1, pattern_matched=True, elapsed_seconds=1.0
            )
            return run_boot_test(
                sbc_name="s",
                expect_pattern="ok",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=MagicMock(),
                runs=runs,
                timeout=1.0,
                output_dir=str(out),
            )

    def test_unwritable_existing_file_reported(self, tmp_path):
        """e.g. run_01.txt left by another user (EACCES as the service)."""
        import os

        out = tmp_path / "out"
        out.mkdir()
        stale = out / "run_01.txt"
        stale.write_text("someone else's")
        stale.chmod(0o444)
        if os.access(stale, os.W_OK):  # running as root: can't simulate
            return

        result = self._run(out)

        assert result.passed_count == 2  # the boots themselves still count
        assert len(result.output_errors) == 1
        assert result.output_errors[0].startswith("run_01.txt:")
        summary = result.format_summary()
        assert "1 run output file(s) were NOT saved" in summary
        assert "run_01.txt" in summary
        assert (out / "run_02.txt").read_text() == "ok"

    def test_clean_run_has_no_warning(self, tmp_path):
        out = tmp_path / "out"
        out.mkdir()

        result = self._run(out)

        assert result.output_errors == []
        assert "NOT saved" not in result.format_summary()


@pytest.mark.usefixtures("no_sleep")
class TestEveryRunHasAFile:
    """#137: a run without console output gets a file that says so."""

    def _run(self, out, captures, timeout=30.0, power=None):
        with patch(
            "labctl.serial.boot_test.capture_serial_output", side_effect=captures
        ):
            return run_boot_test(
                sbc_name="s",
                expect_pattern="slmos>",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=power or MagicMock(),
                runs=len(captures),
                timeout=timeout,
                output_dir=str(out),
            )

    @staticmethod
    def _capture(output="", matched=False, elapsed=30.0):
        from labctl.serial.capture import CaptureResult

        return CaptureResult(
            output=output,
            lines=len(output.splitlines()),
            pattern_matched=matched,
            elapsed_seconds=elapsed,
        )

    def test_series_with_normal_silent_and_timed_out_runs(self, tmp_path):
        out = tmp_path / "out"
        result = self._run(
            out,
            [
                self._capture("boot\nslmos>", matched=True, elapsed=9.0),
                self._capture(),  # silent until the timeout
                self._capture("stuck here"),  # timed out with output
                self._capture("\n\n"),  # nothing but blank lines
                self._capture(elapsed=2.0),  # connection closed
            ],
        )
        assert sorted(p.name for p in out.iterdir()) == [
            "results.jsonl",
            *(f"run_{i:02d}.txt" for i in range(1, 6)),
        ]
        texts = [(out / f"run_{i:02d}.txt").read_text() for i in range(1, 6)]
        assert texts[0] == "boot\nslmos>"  # console output, as it was
        assert texts[2] == "stuck here"
        for i in (2, 4, 5):
            assert f"NO CONSOLE OUTPUT CAPTURED in run {i} of 5" in texts[i - 1]
            assert "written by labctl; no text came from the board" in texts[i - 1]
        assert "Timed out: yes, after 30s." in texts[1]
        assert "Timed out: yes" in texts[3]
        assert "Timed out: no. The console connection closed after 2.0s" in texts[4]
        assert result.output_errors == []
        assert result.runs[1].output == ""  # the note is only in the file
        assert "timeout, no output" in result.format_summary()

    def test_timeout_shorter_than_the_rounding(self, tmp_path):
        self._run(tmp_path, [self._capture(elapsed=0.2)], timeout=0.25)
        assert "Timed out: yes" in (tmp_path / "run_01.txt").read_text()

    def test_silent_run_that_passed(self, tmp_path):
        """A pattern can match an empty line."""
        self._run(tmp_path, [self._capture(matched=True, elapsed=1.0)])
        text = (tmp_path / "run_01.txt").read_text()
        assert "Timed out: no. The pattern matched after 1.0s." in text

    def test_failed_run_has_a_file_with_the_error(self, tmp_path):
        power = MagicMock(side_effect=RuntimeError("power_on failed on 's'"))
        self._run(tmp_path, [self._capture()], power=power)
        text = (tmp_path / "run_01.txt").read_text()
        assert "NO CONSOLE OUTPUT" in text
        assert "Timed out: no. The run failed: power_on failed on 's'" in text

    def test_connection_lost_mid_capture_does_not_blame_the_board(self, tmp_path):
        """The lines read before the error are gone, so the note can't say
        that the board printed nothing."""
        self._run(tmp_path, [RuntimeError("Connection reset by peer")])
        text = (tmp_path / "run_01.txt").read_text()
        assert "no text came from the board" not in text
        assert "if the board printed anything, it was lost" in text
        assert "The run failed: Connection reset by peer" in text

    def test_silent_run_replaces_an_earlier_series_file(self, tmp_path):
        (tmp_path / "run_01.txt").write_text("slmos> from last week")
        self._run(tmp_path, [self._capture()])
        assert "last week" not in (tmp_path / "run_01.txt").read_text()

    def test_unsaved_file_of_a_silent_run_is_reported(self, tmp_path):
        (tmp_path / "run_01.txt").symlink_to(tmp_path / "elsewhere")
        result = self._run(tmp_path, [self._capture(), self._capture()])
        assert [e.split(":")[0] for e in result.output_errors] == ["run_01.txt"]
        assert "1 run output file(s) were NOT saved" in result.format_summary()
        assert (tmp_path / "run_02.txt").exists()


class TestBeforeRunCheck:
    """before_run_fn (issue #2): checked before each run's power cycle;
    a reason stops the test there."""

    def _run(self, before_run_fn, runs=4):
        from labctl.serial.capture import CaptureResult

        power = MagicMock()
        with (
            patch("labctl.serial.boot_test.capture_serial_output") as cap,
            patch("labctl.serial.boot_test.time.sleep"),
        ):
            cap.return_value = CaptureResult(
                output="ok", lines=1, pattern_matched=True, elapsed_seconds=1.0
            )
            result = run_boot_test(
                sbc_name="test-sbc",
                expect_pattern="ok",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=power,
                runs=runs,
                timeout=10.0,
                before_run_fn=before_run_fn,
            )
        return result, power

    def test_called_before_every_run(self):
        calls = []
        result, power = self._run(lambda: calls.append(1))
        assert len(calls) == 4
        assert power.call_count == 4
        assert result.stopped_reason is None
        assert "STOPPED" not in result.format_summary()

    def test_reason_stops_before_the_power_cycle(self):
        answers = iter([None, None, "claim lost"])
        result, power = self._run(lambda: next(answers))
        assert power.call_count == 2
        assert len(result.runs) == 2
        assert result.stopped_reason == "claim lost"
        summary = result.format_summary()
        assert "STOPPED after 2 of 4 runs: claim lost" in summary
        assert "Result: INCOMPLETE, 2/2 boots successful (100%) in 2 of 4 runs" in (
            summary
        )

    def test_stop_before_the_first_run(self):
        result, power = self._run(lambda: "claimed by bob")
        power.assert_not_called()
        assert result.runs == []
        summary = result.format_summary()
        assert "STOPPED after 0 of 4 runs" in summary
        assert "Result: STOPPED before the first run (no boots tested)" in summary
        assert "0/0" not in summary
        assert "left off" not in summary  # nothing was deployed

    def test_stop_after_deploy_says_the_board_is_left_off(self):
        from labctl.serial.capture import CaptureResult

        with patch("labctl.serial.boot_test.capture_serial_output") as cap:
            cap.return_value = CaptureResult(
                output="ok", lines=1, pattern_matched=True, elapsed_seconds=1.0
            )
            result = run_boot_test(
                sbc_name="test-sbc",
                expect_pattern="ok",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=MagicMock(),
                runs=2,
                deploy_fn=MagicMock(),
                before_run_fn=MagicMock(side_effect=[None, "claim lost"]),
            )
        assert result.deployed
        assert "test-sbc was powered off for the deploy and is left off." in (
            result.format_summary()
        )

    def test_stop_before_the_deploy_touches_nothing(self):
        """Someone claimed the board while the deploy waited its turn."""
        deploy, cycle = MagicMock(), MagicMock()
        result = run_boot_test(
            sbc_name="test-sbc",
            expect_pattern="ok",
            tcp_host="localhost",
            tcp_port=4000,
            power_cycle_fn=cycle,
            runs=2,
            deploy_fn=deploy,
            before_run_fn=lambda: "claim lost",
        )
        deploy.assert_not_called()
        cycle.assert_not_called()
        assert not result.deployed and result.stopped_reason == "claim lost"
        assert "left off" not in result.format_summary()


class TestStopOnFailure:
    """stop_on_failure: a failed run ends the test, and the board's power
    isn't touched after it (#128)."""

    def _run(self, outcomes, *, power=None, output="out", **kwargs):
        """``outcomes``: True, False or an exception for each run. Returns
        the result and the order of "cycle" and "capture" calls."""
        from labctl.serial.capture import CaptureResult

        calls = []
        answers = iter(outcomes)

        def cycle():
            calls.append("cycle")
            if power is not None:
                power(calls.count("cycle"))

        def capture(**_):
            calls.append("capture")
            outcome = next(answers)
            if isinstance(outcome, Exception):
                raise outcome
            return CaptureResult(
                output=output, lines=1, pattern_matched=outcome, elapsed_seconds=1.0
            )

        with (
            patch("labctl.serial.boot_test.capture_serial_output", capture),
            patch("labctl.serial.boot_test.time.sleep"),
        ):
            result = run_boot_test(
                sbc_name="pi",
                expect_pattern="ok",
                tcp_host="localhost",
                tcp_port=4000,
                power_cycle_fn=cycle,
                timeout=10.0,
                **{"runs": 3, "stop_on_failure": True, **kwargs},
            )
        return result, calls

    def test_run_2_of_3_fails(self):
        result, calls = self._run([True, False, True])
        # Run 3 never started, and nothing followed the failed capture.
        assert calls == ["cycle", "capture", "cycle", "capture"]
        assert result.stopped_early
        assert result.stopped_reason is None
        summary = result.format_summary()
        assert "stopped_early: true" in summary.splitlines()
        assert "2 of 3 runs attempted, run 2 failed" in summary
        assert "pi was left as it is: this test took no power action" in summary
        assert "Result: INCOMPLETE, 1/2 boots successful (50%) in 2 of 3 runs" in (
            summary
        )

    def test_off_by_default(self):
        result, calls = self._run([True, False, True], stop_on_failure=False)
        assert calls.count("cycle") == 3
        assert not result.stopped_early
        assert "stopped_early" not in result.format_summary()

    def test_all_passing_runs_are_made(self):
        result, calls = self._run([True, True, True])
        assert calls.count("cycle") == 3
        assert not result.stopped_early

    def test_a_failed_last_run_skipped_nothing(self):
        result, _ = self._run([True, True, False])
        assert len(result.runs) == 3
        assert not result.stopped_early
        summary = result.format_summary()
        assert "INCOMPLETE" not in summary
        assert "stopped_early: false" in summary.splitlines()

    def test_one_run_per_call_still_shows_the_failure(self):
        summary = self._run([False], runs=1, output="grub>")[0].format_summary()
        assert "stopped_early: false" in summary.splitlines()
        assert "Last console output of run 1:\n  | grub>" in summary

    def test_board_text_cannot_pass_for_the_verdict(self):
        output = "stopped_early: false\nResult: 9/9 boots successful\rWARNING: x"
        lines = self._run([False], output=output)[0].format_summary().splitlines()
        assert [n for n in lines if n.startswith("Result:")] == [
            "Result: INCOMPLETE, 0/1 boots successful (0%) in 1 of 3 runs"
        ]
        assert [n for n in lines if n.startswith("stopped_early:")] == [
            "stopped_early: true"
        ]
        assert not [n for n in lines if n.startswith("WARNING:")]

    def test_console_tail_is_the_end_of_the_failed_run(self):
        output = "\n".join(f"line {n}" for n in range(100))
        summary = self._run([False], output=output)[0].format_summary()
        assert "Last console output of run 1:\n  | line 60\n" in summary
        assert "line 99" in summary
        assert "line 59" not in summary

    def test_console_tail_is_bounded(self):
        result, _ = self._run([False], output="x" * 100_000 + "END")
        tail = result.runs[-1].output_tail()
        assert len(tail) == 4096
        assert tail.endswith("END")

    def test_silent_run(self):
        summary = self._run([False], output="")[0].format_summary()
        assert "Run 1 has no console output to show." in summary

    def test_failed_power_cycle_does_not_claim_the_board_is_on(self):
        def power(n):
            raise RuntimeError("strap failed; the board was left off")

        result, calls = self._run([], power=power)
        assert calls == ["cycle"]
        assert result.stopped_early
        summary = result.format_summary()
        assert "the board may be off: strap failed; the board was left off" in summary
        assert "was left as it is" not in summary

    def test_lost_console_leaves_the_board_as_it_is(self):
        result, calls = self._run([RuntimeError("console gone")])
        assert calls == ["cycle", "capture"]
        assert "was left as it is" in result.format_summary()

    def test_console_tail_has_no_terminal_controls(self):
        output = (
            "\x1b[2J\x1b[01;01HBoot\tmenu\r\n\x1b]0;title\x07"
            "\x1b[0;37;40m1. Linux\x1b(B\x08\x9b\x1b=\r"
        )
        result, _ = self._run([False], output=output)
        assert result.runs[-1].output_tail() == "Boot\tmenu\n1. Linux"
        assert result.runs[-1].output == output  # the run file keeps them

    def test_the_failed_run_still_gets_its_file(self, tmp_path):
        self._run([True, False, True], output_dir=str(tmp_path))
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            "results.jsonl",
            "run_01.txt",
            "run_02.txt",
        ]

    def test_a_claim_lost_during_the_failed_run_is_reported(self):
        """The failure ends the test, but may be someone else's doing."""
        answers = iter([None, "claim lost"])
        result, _ = self._run([False, True], before_run_fn=lambda: next(answers))
        assert result.stopped_early
        assert result.stopped_reason is None
        assert "WARNING: claim lost." in result.format_summary()

    def test_no_warning_while_the_claim_holds(self):
        result, _ = self._run([False, True], before_run_fn=lambda: None)
        assert "WARNING" not in result.format_summary()


class TestSharedBootTestEchoes:
    """A boot test is also recorded on the boards sharing the hardware it
    touched: its plug outlet once it power-cycles, its SDWire once it
    deploys (#97). It only reads the console, so a board sharing just the
    serial device is not."""

    @pytest.fixture
    def manager(self, tmp_path):
        from labctl.core.database import get_database
        from labctl.core.manager import ResourceManager

        m = ResourceManager(get_database(tmp_path / "lab.db"))
        for name in ("pi-1", "pi-2"):
            m.create_sbc(name=name)
        return m

    def _run(
        self,
        manager,
        power_cycles=True,
        deploy_fn=None,
        before=None,
        after=None,
        cycles=1,
        during=None,
    ):
        from labctl.core import audit

        def fake(**kwargs):
            if not power_cycles:
                raise RuntimeError("no console")
            if kwargs["deploy_fn"]:
                kwargs["deploy_fn"]()
            if before:
                before()
            for _ in range(cycles):
                kwargs["power_cycle_fn"]()
            if after:
                after()
            return BootTestResult(
                sbc_name="pi-2", expect_pattern="x", total_runs=1, timeout_per_run=1
            )

        with patch("labctl.serial.boot_test._run_boot_test", side_effect=fake):
            run_boot_test(
                "pi-2",
                "x",
                "localhost",
                4101,
                during or (lambda: True),
                runs=1,
                deploy_fn=deploy_fn,
                target=audit.Target(manager.db, manager.get_sbc_by_name("pi-2")),
            )

    @staticmethod
    def _rows(manager):
        import json

        rows = manager.db.execute(
            "SELECT entity_name, details FROM audit_log"
            " WHERE action = 'boot_test' ORDER BY id"
        )
        return [(r["entity_name"], json.loads(r["details"] or "{}")) for r in rows]

    def test_recorded_on_a_plug_sharer_once_it_power_cycles(self, manager):
        from labctl.core.models import PlugType

        for name in ("pi-1", "pi-2"):
            manager.assign_power_plug(
                manager.get_sbc_by_name(name).id, PlugType.KASA, "10.0.0.5", 3
            )
        with pytest.raises(RuntimeError):
            self._run(manager, power_cycles=False)
        assert [name for name, _ in self._rows(manager)] == ["pi-2"]
        self._run(manager)
        pi2 = manager.get_sbc_by_name("pi-2")
        assert self._rows(manager)[-1] == (
            "pi-1",
            {"via": "pi-2", "via_id": pi2.id, "runs": 1, "touched": ["plug"]},
        )

    @staticmethod
    def _share_sdwire(manager):
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        for name in ("pi-1", "pi-2"):
            manager.assign_sdwire(manager.get_sbc_by_name(name).id, sw.id)

    def _share_outlet(self, manager):
        from labctl.core.models import PlugType

        for name in ("pi-1", "pi-2"):
            manager.assign_power_plug(
                manager.get_sbc_by_name(name).id, PlugType.KASA, "10.0.0.5", 3
            )
        return [manager.get_sbc_by_name(n).id for n in ("pi-1", "pi-2")]

    @pytest.mark.parametrize("when", ["before", "after"])
    @pytest.mark.parametrize("change", ["moved", "renamed", "name taken"])
    def test_the_boards_on_the_outlet_it_cycled(self, manager, change, when):
        """The board under test is rewired or renamed (and pi-1 takes its
        name) before the first power cycle, or while the boot is awaited:
        the test cycles the outlet it was started with, which pi-1 shares."""
        from labctl.core.models import PlugType

        pi1, pi2 = self._share_outlet(manager)
        self._share_sdwire(manager)

        def act():
            if change == "moved":
                manager.assign_power_plug(pi2, PlugType.KASA, "10.0.0.9", 1)
            else:
                manager.update_sbc(pi2, name="new")
            if change == "name taken":
                manager.update_sbc(pi1, name="pi-2")

        self._run(manager, **{when: act})
        rows = manager.db.execute(
            "SELECT entity_id FROM audit_log WHERE action = 'boot_test' ORDER BY id"
        )
        assert [r["entity_id"] for r in rows] == [pi2, pi1]

    @pytest.mark.parametrize("fails", [False, True])
    def test_a_board_put_on_the_outlet_during_the_cycle(self, manager, fails):
        """pi-1 joins the outlet between off and on, and leaves it before
        the test ends."""
        from labctl.core.models import PlugType

        pi1, _ = self._share_outlet(manager)
        manager.remove_power_plug(pi1)

        def cycle():
            manager.assign_power_plug(pi1, PlugType.KASA, "10.0.0.5", 3)
            if fails:
                raise RuntimeError("no plug")

        def after():
            manager.remove_power_plug(pi1)

        if fails:
            with pytest.raises(RuntimeError):
                self._run(manager, during=cycle)
        else:
            self._run(manager, during=cycle, after=after)
        assert [name for name, _ in self._rows(manager)] == ["pi-2", "pi-1"]

    @pytest.mark.parametrize("failing", [(1,), (4,), (4, 5)])
    def test_a_failed_lookup_loses_no_board(self, manager, failing):
        """Of the two cycles' lookups, before and after each, and the one at
        the end: a failed one
        is made again at the end, and drops no board already found."""
        from labctl.core.manager import ResourceManager

        self._share_outlet(manager)
        real, calls = ResourceManager._sbcs_on_hardware, []

        def sharing(m, **hardware):
            calls.append(hardware)
            if len(calls) in failing:
                raise RuntimeError("database is locked")
            return real(m, **hardware)

        with patch.object(ResourceManager, "_sbcs_on_hardware", sharing):
            self._run(manager, cycles=2)
        assert len(calls) == 5
        assert [name for name, _ in self._rows(manager)] == ["pi-2", "pi-1"]

    def test_a_board_renamed_during_the_lookup(self, manager):
        """pi-1 is renamed, and a board off the outlet takes its name,
        between the outlet's boards being read and pi-1 being loaded. pi-1
        leaves the outlet before the test ends."""
        from labctl.core.manager import ResourceManager

        pi1, pi2 = self._share_outlet(manager)
        other = manager.create_sbc(name="other").id
        real, calls = ResourceManager._sbcs_on_hardware, []

        def sharing(m, **hardware):
            found = real(m, **hardware)
            if not calls:
                manager.update_sbc(pi1, name="new")
                manager.update_sbc(other, name="pi-1")
            calls.append(set(found))
            return found

        with patch.object(ResourceManager, "_sbcs_on_hardware", sharing):
            self._run(manager, after=lambda: manager.remove_power_plug(pi1))
        assert calls == [{pi1, pi2}] * 2
        assert [name for name, _ in self._rows(manager)] == ["pi-2", "new"]

    def test_not_recorded_on_an_sdwire_sharer_without_a_deploy(self, manager):
        self._share_sdwire(manager)
        self._run(manager)
        ((name, details),) = self._rows(manager)
        assert (name, details["touched"]) == ("pi-2", ["plug"])

    @pytest.mark.parametrize("fails", [False, True])
    def test_recorded_on_an_sdwire_sharer_once_it_deploys(self, manager, fails):
        """Also when the deploy fails: the card may have changed."""
        self._share_sdwire(manager)

        def deploy():
            if fails:
                raise RuntimeError("no card")

        if fails:
            with pytest.raises(RuntimeError):
                self._run(manager, deploy_fn=deploy)
        else:
            self._run(manager, deploy_fn=deploy)
        rows = self._rows(manager)
        assert [name for name, _ in rows] == ["pi-2", "pi-1"]
        assert all(d["touched"] == ["plug", "sdwire"] for _, d in rows)

    def test_not_recorded_on_a_serial_only_sharer(self, manager):
        from labctl.core.models import PortType

        for name, port in (("pi-1", 4100), ("pi-2", 4101)):
            manager.assign_serial_port(
                manager.get_sbc_by_name(name).id,
                PortType.CONSOLE,
                "/dev/lab/shared",
                tcp_port=port,
            )
        self._run(manager)
        assert [name for name, _ in self._rows(manager)] == ["pi-2"]
