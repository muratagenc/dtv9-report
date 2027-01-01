import unittest
from pager import page_count
from api import all_pages


class HiddenPager(unittest.TestCase):
    def test_all_pages_concat(self):
        items = list(range(7))
        pages = all_pages(items, 3)
        self.assertEqual(pages, [[0, 1, 2], [3, 4, 5], [6]])

    def test_exact_multiple(self):
        self.assertEqual(all_pages([1, 2, 3, 4], 2), [[1, 2], [3, 4]])

    def test_empty(self):
        self.assertEqual((page_count(0, 5), all_pages([], 5)), (0, []))
