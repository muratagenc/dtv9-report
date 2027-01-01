import unittest
from unittest import mock

from dtv9 import runner


class AgyReloginTest(unittest.TestCase):
    def setUp(self):
        runner._AGY_STATE.clear()

    def tearDown(self):
        runner._AGY_STATE.clear()

    def test_relogin_then_ok(self):
        calls = []
        with mock.patch.object(runner, "_agy_usage_ok", side_effect=[False, True]):
            self.assertEqual(runner.agy_signed_in(relogin=lambda: calls.append(1)), (True, "ok"))
        self.assertEqual(calls, [1])

    def test_still_failing_reports(self):
        with mock.patch.object(runner, "_agy_usage_ok", return_value=False):
            ok, why = runner.agy_signed_in(relogin=lambda: None)
        self.assertFalse(ok)
        self.assertIn("automatic sign-in", why)

    def test_ok_skips_relogin(self):
        with mock.patch.object(runner, "_agy_usage_ok", return_value=True):
            self.assertEqual(runner.agy_signed_in(relogin=lambda: self.fail("no relogin")), (True, "ok"))


if __name__ == "__main__":
    unittest.main()
