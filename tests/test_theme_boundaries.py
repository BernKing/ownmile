"""External themes stay self-contained through validation and embedding."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ownmile.storefront import styles, themes


class ThemeBoundaries(unittest.TestCase):
    def test_only_complete_allowed_url_tokens_are_embedded(self):
        for value in ("url(data:image/png;base64,AAAA", "url(https://cdn.shopify.com/a.png",
                      "url(data:image/png,/*comment*/)", 'url("https://cdn.shopify.com/a.png" extra)',
                      'image("relative.png")', 'image-set("relative.png" 1x)', 'src("relative.png")',
                      'url(https://assets.example.test/a.png)'):
            with self.subTest(value=value):
                self.assertFalse(themes.check_css(".card{background:" + value + "}").ok)
        for value in ('url( "data:image/svg+xml,<svg viewBox=\'0 0 1 1\'/>" )',
                      "URL(https://cdn.shopify.com/a.png)", "url(data:image/gif;base64,AAAA)"):
            with self.subTest(value=value):
                self.assertTrue(themes.check_css(".card{background:" + value + "}").ok)

    def test_oversize_file_stops_before_lexing(self):
        with tempfile.TemporaryDirectory() as tmp:
            css = Path(tmp) / "over.css"
            css.write_text(" " * (themes.MAX_BYTES + 1))
            with patch.object(themes, "_strip", wraps=themes._strip) as scan:
                self.assertFalse(themes.check_file(css).ok)
                scan.assert_not_called()

    def test_install_writes_only_the_bytes_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sample.css"
            style = "html,body{color:navy}"
            src.write_text(style)
            check = themes.check_css

            def validate(css, **kwargs):
                src.write_text("body{color:olive}")
                return check(css, **kwargs)

            with patch.object(themes, "check_css", side_effect=validate):
                dest = themes.install_theme(src, dest=Path(tmp) / "themes")
            self.assertEqual(dest.read_text(), style)

    def test_rem_conversion_leaves_long_numeric_tokens_untouched(self):
        number = "1" * 40 + "rem"
        css = ".card{margin:.5rem 1rem 1.25rem -2rem;--label:" + number + "}"
        self.assertIn("margin:8px 16px 20px -32px;--label:" + number, styles._scoped(css))
