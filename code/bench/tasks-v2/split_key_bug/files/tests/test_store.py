import unittest
from store import Store


class TestStore(unittest.TestCase):
    def test_spaces_around_equals(self):
        self.assertEqual(Store("name = alpha").get("name"), "alpha")

    def test_comment_and_blank(self):
        s = Store("# c\n\nport=8080")
        self.assertEqual((len(s), s.get("port")), (1, "8080"))
