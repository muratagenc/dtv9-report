from pager import page, page_count


def all_pages(items, size):
    """Every page in order; concatenated they equal `items`."""
    return [page(items, n, size) for n in range(1, page_count(len(items), size) + 1)]
