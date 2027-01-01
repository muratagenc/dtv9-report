import tempfile, unittest
from pathlib import Path
from store import DEFAULTS, load_settings

class TestStore(unittest.TestCase):
    def test_corrupt_recovers_and_backs_up(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.json"
            p.write_text("{corrupt")
            got = load_settings(p)
            self.assertEqual(got, DEFAULTS)
            self.assertTrue(list(Path(td).glob("cfg.json.bad*")))
