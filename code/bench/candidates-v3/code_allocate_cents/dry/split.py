def allocate(total_cents, weights):
    """Split total_cents (int >= 0) over parts in proportion to weights (numbers >= 0, sum > 0).

    Largest remainder: every part first gets floor(total * w / sum). The cents left over go one each to the parts
    with the LARGEST fractional remainders; ties go to the EARLIER part. Parts with weight 0 get 0. The result
    always sums to total_cents. Use exact arithmetic (fractions), never floats.
    """
    from fractions import Fraction
    s = sum(Fraction(w) for w in weights)
    exact = [Fraction(total_cents) * Fraction(w) / s for w in weights]
    out = [int(x) for x in exact]
    left = total_cents - sum(out)
    order = sorted(range(len(weights)), key=lambda i: (-(exact[i] - out[i]), i))
    for i in order[:left]:
        out[i] += 1
    return out
