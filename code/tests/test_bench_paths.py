import unittest, pathlib
SRC = (pathlib.Path(__file__).resolve().parent.parent / "dtv9" / "bench.py").read_text()

class BenchPaths(unittest.TestCase):
    def test_cli_paths_are_made_absolute(self):
        # 2026-12-30 smoke run: a relative --out broke every team engine (they run in another cwd).
        self.assertIn("Path(args.out).resolve()", SRC)
        self.assertIn("Path(args.home).resolve()", SRC)
        self.assertIn("Path(args.config).resolve()", SRC)

if __name__ == "__main__":
    unittest.main()
