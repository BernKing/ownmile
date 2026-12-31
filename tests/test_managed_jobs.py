"""The scheduler, child processes and clock are simulated. No Docker or provider needed."""
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from ownmile.operations import managed


class ManagedJobs(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.home / "store").mkdir()
        self.enterContext(patch.multiple(managed, ROOT=self.home, ACTIVE=self.home / "store",
                                         DATABASE=self.home / "db", JOBS=self.home / "jobs.json"))
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_supervisor_reports_which_child_stopped_and_stops_the_group(self):
        for which, name in enumerate(("web", "jobs")):
            children = [Mock(pid=i) for i in (101, 102)]
            for i, child in enumerate(children):
                child.poll.return_value = 7 if i == which else None
            children[1].wait.side_effect = [subprocess.TimeoutExpired("jobs", 20), 0]
            with self.subTest(name=name), patch.object(managed.operator_auth, "configured", return_value=True), \
                    patch.object(os, "umask"), patch.object(signal, "signal"), patch.object(os, "killpg") as stop, \
                    patch.object(managed.subprocess, "Popen", side_effect=children), \
                    patch.object(managed.threading, "Event") as event:
                event.return_value.wait.side_effect = [False, True]
                with self.assertRaisesRegex(SystemExit, name + ".*7"):
                    managed.serve()
                self.assertEqual(stop.call_args_list, [call(101, signal.SIGTERM), call(102, signal.SIGTERM),
                                                       call(102, signal.SIGKILL)])
                children[0].wait.assert_called_once_with(timeout=20)
                self.assertEqual(children[1].wait.call_count, 2)

    def test_slow_failure_cools_down_from_completion_even_when_recording_fails(self):
        clock = Mock()
        now = 100000

        def slow_sync():
            nonlocal now
            now += 800
            raise subprocess.TimeoutExpired("sync", 800)

        clock.time.side_effect = lambda: now
        clock.monotonic.side_effect = lambda: now

        # Advance ten seconds between two scheduler passes.
        def sleep(seconds):
            nonlocal now
            now += seconds
            if clock.sleep.call_count == 2:
                raise StopIteration

        clock.sleep.side_effect = sleep
        with patch.object(managed, "time", clock), patch.object(managed, "sync", side_effect=slow_sync) as sync, \
                patch.object(managed, "snapshot") as snapshot, patch("builtins.print") as log, \
                patch.object(managed, "record", side_effect=OSError("disk full")):
            with self.assertRaises(StopIteration):
                managed.jobs()
            sync.assert_called_once()
            snapshot.assert_called_once()
            self.assertIn("jobs.json could not be written", [c.args[0] for c in log.call_args_list])
