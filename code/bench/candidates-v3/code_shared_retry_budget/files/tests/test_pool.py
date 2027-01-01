import unittest
from pool import Pool


def flaky(fails):
    state = {"n": 0}

    def fn():
        state["n"] += 1
        if state["n"] <= fails:
            raise RuntimeError("boom")
        return state["n"]
    return fn


class TestPool(unittest.TestCase):
    def test_shared(self):
        p = Pool(3)
        self.assertEqual(p.client().call(flaky(2)), 3)
        with self.assertRaises(RuntimeError):
            p.client().call(flaky(2))
