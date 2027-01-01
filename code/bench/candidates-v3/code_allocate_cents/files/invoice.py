from money import fmt
from split import allocate


def split_bill(total_cents, people):
    """people: {name: weight}. Returns {name: 'x.yy'} using split.allocate (same order as given)."""
    names = list(people)
    parts = allocate(total_cents, [people[n] for n in names])
    return {n: fmt(p) for n, p in zip(names, parts)}
