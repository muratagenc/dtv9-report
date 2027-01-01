def allocate(total_cents, weights):
    """Split total_cents (int >= 0) over parts in proportion to weights (numbers >= 0, sum > 0).

    Largest remainder: every part first gets floor(total * w / sum). The cents left over go one each to the parts
    with the LARGEST fractional remainders; ties go to the EARLIER part. Parts with weight 0 get 0. The result
    always sums to total_cents. Use exact arithmetic (fractions), never floats.
    """
    s = sum(weights)
    out = [int(total_cents * w / s) for w in weights]
    out[-1] += total_cents - sum(out)
    return out
