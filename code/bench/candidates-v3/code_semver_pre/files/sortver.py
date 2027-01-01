from functools import cmp_to_key

from ver import compare


def newest(versions, include_pre=False):
    """Highest version by compare(); pre-releases are skipped unless include_pre (None if nothing is left)."""
    pool = [v for v in versions if include_pre or "-" not in v.split("+")[0]]
    return max(pool, key=cmp_to_key(compare)) if pool else None
