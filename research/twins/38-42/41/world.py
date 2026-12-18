"""Twins 41. Shared latent draws, no adaptive answers or policy labels."""
from random import Random


def alignment(seed):
    r = Random(f"41/time/{seed}")
    t = r.randrange(240, 337)
    return "a", "b", "c", t, t + r.randrange(40, 73)


def worlds(seed):
    a, b, c, t, end = alignment(seed)
    xgen = Random(f"41/input/{seed}")
    r = Random(f"41/label/{seed}")
    keys = Random(f"41/links/{seed}")
    bits = keys.sample(range(16), 7)
    active = sum(1 << i for i in bits[:keys.choice((1, 2, 3))])
    hidden = sum(1 << i for i in bits[3:])
    offset = keys.getrandbits(1)
    xs = [xgen.getrandbits(16) for _ in range(512)]
    lanes = {k: [] for k in (a, b, c, "d", "e", "f")}
    for i, x in enumerate(xs):
        empty = r.getrandbits(1)
        err = int(r.random() < .10)
        signal = ((x & active).bit_count() & 1) ^ offset ^ err
        outside = ((x & hidden).bit_count() & 1) ^ offset ^ err
        lanes[a].append(empty)
        lanes[b].append(signal if i >= t else empty)
        lanes[c].append(signal if t <= i < end else empty)
        # A familiar rule reappears after a long uninformative gap.
        lanes["d"].append(signal if i < 112 or i >= t else empty)
        # A credible rule reverses just as a short episode would end.
        lanes["e"].append(empty if i < t else signal ^ int(i >= end))
        # Noiseless component is order four, beyond the specified family.
        lanes["f"].append(outside if i >= t else empty)
    return {k: (xs.copy(), ys) for k, ys in lanes.items()}
