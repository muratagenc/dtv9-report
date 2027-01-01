import unittest
from prices import set_price, price_cents
from ledger import Ledger


class HiddenLedger(unittest.TestCase):
    def test_cents_rounding(self):
        set_price("book", 19.99)
        self.assertEqual(price_cents("book"), 1999)

    def test_cents_rounding_small(self):
        set_price("clip", 0.29)
        self.assertEqual(price_cents("clip"), 29)

    def test_total_after_change(self):
        set_price("cup", 4.10)
        lg = Ledger()
        lg.add("cup", 2)
        set_price("cup", 4.35)
        self.assertEqual(lg.total_cents(), 870)

    def test_unknown_item(self):
        with self.assertRaises(KeyError):
            Ledger().add("nothing-here", 1)
