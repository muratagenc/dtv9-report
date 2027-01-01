def page(items, number, size):
    """Page `number` of `items`, `size` items per page. Page numbers start at 1."""
    start = (number - 1) * size
    return items[start:start + size]


def page_count(total, size):
    """Number of pages needed for `total` items (0 items -> 0 pages; a partial last page counts)."""
    return -(-total // size)
