import unittest
from budget import RetryBudget
from pool import Pool


def flaky(fails):
    state = {"n": 0}

    def fn():
        state["n"] += 1
        if state["n"] <= fails:
            raise RuntimeError("boom")
        return state["n"]
    return fn


class HiddenBudget(unittest.TestCase):
    def test_exact_count(self):
        b = RetryBudget(3)
        self.assertEqual([b.take() for _ in range(4)], [True, True, True, False])

    def test_all_retries_usable(self):
        self.assertEqual(Pool(3).client().call(flaky(3)), 4)

    def test_first_attempt_free(self):
        p = Pool(0)
        self.assertEqual(p.client().call(flaky(0)), 1)
