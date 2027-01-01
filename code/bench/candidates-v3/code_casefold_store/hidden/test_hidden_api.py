import unittest
from api import run
from keys import norm


class HiddenApi(unittest.TestCase):
    def test_has_case(self):
        self.assertEqual(run(["SET Color red", "HAS COLOR", "HAS color"]), ["true", "true"])

    def test_casefold(self):
        self.assertEqual(norm(" Straße "), "strasse")
        self.assertEqual(run(["SET Straße 1", "GET STRASSE"]), ["1"])

    def test_del_missing(self):
        self.assertEqual(run(["DEL x"]), ["false"])
