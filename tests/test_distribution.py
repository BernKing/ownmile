"""Release checks with fictional files and no network or container dependencies."""
from io import BytesIO
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from tools import manage, package


class DistributionTests(unittest.TestCase):
    def test_only_stable_versions_are_candidates_for_automatic_updates(self):
        state = {"highest": "1.0.0-beta.1"}
        tags = "abc\trefs/tags/v1.0.0-beta.2\ndef\trefs/tags/v2.0.0-beta.1\n"
        with tempfile.TemporaryDirectory() as tmp, patch.object(manage, "PRIVATE", Path(tmp)), \
                patch.object(manage, "command", return_value=tags) as command, patch("builtins.print"):
            (manage.PRIVATE / "source").write_text("https://updates.example.test/repo")
            (manage.PRIVATE / "allowed_signers").touch()
            manage.automatic(state)
            command.assert_called_once()
            self.assertEqual(command.call_args.args[:2], ("git", "ls-remote"))

    def test_failed_switch_restores_the_original_image_and_keeps_recovery_state(self):
        old = dict(image="original", version="1.0.0")
        candidate = dict(image="candidate", version="1.0.1")
        for failure in (OSError("could not start Compose"), subprocess.CalledProcessError(1, ["docker"])):
            with self.subTest(failure=type(failure)), tempfile.TemporaryDirectory() as tmp, \
                    patch.multiple(manage, PRIVATE=Path(tmp), STATE=Path(tmp) / "state.json"), \
                    patch.object(manage, "compose", side_effect=[None, failure, None]) as compose, \
                    patch("builtins.print"):
                state = dict(current=old, highest=old["version"])
                with self.assertRaises(type(failure)):
                    manage.switch(state, candidate)
                self.assertEqual([(c.args[1], c.args[2]) for c in compose.call_args_list],
                                 [("original", "exec"), ("candidate", "up"), ("original", "up")])
                self.assertEqual(json.loads(manage.STATE.read_text()), dict(current=old, highest=old["version"]))

    def test_interrupted_switch_can_retry_rollback_after_compose_recovers(self):
        old = dict(image="original", version="1.0.0")
        candidate = dict(image="candidate", version="1.0.1")
        with tempfile.TemporaryDirectory() as tmp, patch("builtins.print"), \
                patch.multiple(manage, PRIVATE=Path(tmp), STATE=Path(tmp) / "state.json"), \
                patch.object(manage, "compose", side_effect=[None, OSError(), OSError(), None]) as compose:
            with self.assertRaises(OSError):
                manage.switch(dict(current=old), candidate)
            state = json.loads(manage.STATE.read_text())
            self.assertEqual(state["pending"], candidate)
            manage.restore(state)
            self.assertEqual(compose.call_args.args[1], "original")
            self.assertEqual(json.loads(manage.STATE.read_text()), dict(current=old))

    def test_manual_beta_upgrade_order(self):
        releases = ["0.9.9", "1.0.0-beta.1", "1.0.0-beta.2", "1.0.0-beta.10", "1.0.0", "1.0.1-beta.1"]
        self.assertEqual(sorted(reversed(releases), key=manage.version), releases)
        for bad in ("v1.0.0", "01.0.0", "1.0.0-beta.0", "1.0.0-beta", "1.0.0-beta.01"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                manage.version(bad)

    def check_archive(self, extra, *, link=False, omit=None):
        with ZipFile(BytesIO(), "w") as archive:
            for name in ("LICENSE", "setup.html", "pyproject.toml", "ownmile/assets/Montserrat-OFL.txt"):
                if name != omit:
                    archive.writestr("ownmile/" + name, b"")
            item = ZipInfo("ownmile/" + extra)
            if link:
                item.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(item, b"sample")
            package.check_source(archive)

    def test_release_requires_both_licenses(self):
        for license_file in ("LICENSE", "ownmile/assets/Montserrat-OFL.txt"):
            with self.subTest(license_file=license_file), self.assertRaisesRegex(RuntimeError, "Missing license"):
                self.check_archive("README.md", omit=license_file)

    def test_runtime_state_never_enters_source_archive(self):
        self.check_archive("examples/.env.example")
        self.check_archive("examples/stores.example.json")
        with self.assertRaisesRegex(RuntimeError, "Unexpected path"):
            self.check_archive("examples/.env.example", link=True)
        for name in (".runtime/state.json", "state/orders", "store/credentials.json", "stores.json", ".env",
                     "pending-123", "sample.sqlite3-wal", "backups/snapshot", "job.log", "dist/old.zip",
                     "orders.sqlite-journal", "config.env.old", "private.KEY", "copy.sql.gz", "site.p12",
                     ".writeback-state.example.json", ".token-cache-example", "store.sql", "demo/setup.html"):
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "Unexpected path"):
                self.check_archive(name)
