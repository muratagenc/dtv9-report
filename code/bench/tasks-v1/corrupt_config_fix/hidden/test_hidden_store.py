import tempfile, unittest
from pathlib import Path
from store import DEFAULTS, load_settings

class HiddenStore(unittest.TestCase):
    def test_missing_returns_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            got = load_settings(Path(td) / "nope.json")
            self.assertEqual(got, DEFAULTS)
    def test_valid_json_is_kept(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.json"
            p.write_text('{"retries": 9, "timeout": 1}')
            self.assertEqual(load_settings(p)["retries"], 9)
