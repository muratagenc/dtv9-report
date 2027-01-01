import unittest
from prices import set_price
from ledger import Ledger


class TestLedger(unittest.TestCase):
    def test_price_change_applies(self):
        set_price("pen", 2)
        lg = Ledger()
        lg.add("pen", 3)
        set_price("pen", 3)
        self.assertEqual(lg.total_cents(), 900)
