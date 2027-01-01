import unittest
from api import run


class TestApi(unittest.TestCase):
    def test_set_get_case(self):
        self.assertEqual(run(["SET Name bob", "GET NAME"]), ["bob"])

    def test_del_case(self):
        self.assertEqual(run(["SET Name bob", "DEL name", "GET Name"]), ["true", "nil"])
