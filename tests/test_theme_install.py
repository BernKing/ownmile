"""Install one validated CSS revision from a local working directory."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ownmile.storefront import themes


class ThemeInstall(unittest.TestCase):
    def test_autosave_during_validation_does_not_change_the_installed_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sample.css"
            initial = b"html,body{--t-bg:#fff}"
            src.write_bytes(initial)
            check = themes.check_css

            def check_and_save(css, **options):
                result = check(css, **options)
                src.write_bytes(b"html,body{--t-bg:#ccc}")
                return result

            with patch.object(themes, "check_css", side_effect=check_and_save):
                target = themes.install_theme(src, dest=Path(tmp) / "themes")
            self.assertEqual(target.read_bytes(), initial)
            self.assertNotEqual(src.read_bytes(), initial)
