"""Synthetic transfer problems. Inputs and observation errors are paired across conditions."""
from random import Random


def pair():
    return "a", "b"


def worlds(seed):
    structure = Random(f"twins42/structure/{seed}")
    bits = [1 << i for i in structure.sample(range(16), 16)]
    shared = sum(bits[:structure.choice((2, 3, 4))])
    other = sum(bits[7:7 + shared.bit_count()])
    original = shared | bits[4]
    neighbor = shared | bits[5]
    unrelated = other | bits[4]
    sign, bridge_sign = structure.getrandbits(1), structure.getrandbits(1)
    # Independent x sampling with replacement, independent streams per phase.
    def tape(label, n):
        r = Random(f"twins42/observations/{seed}/{label}")
        return [(r.getrandbits(16), r.random(), r.getrandbits(1)) for _ in range(n)]

    old, bridge, future = tape("old", 32), tape("bridge", 96), tape("future", 64)

    def emit(rows, mask, offset, rate=.1):
        return [(x, ((x & mask).bit_count() & 1) ^ offset ^ int(u < rate))
                for x, u, _ in rows]

    def fresh(rows):
        return [(x, z) for x, _, z in rows]

    history = emit(old, original, sign)
    lesson = emit(bridge, shared, bridge_sign)
    continuation = emit(future, original, sign)
    return {
        "a": (history.copy(), lesson.copy(), continuation.copy()),
        "b": (history.copy(), lesson.copy(), emit(future, original, 1 - sign)),
        "c": (history.copy(), lesson.copy(), emit(future, neighbor, sign)),
        "d": (history.copy(), emit(bridge, other, bridge_sign), continuation.copy()),
        "e": (fresh(old), lesson.copy(), fresh(future)),
        "f": (emit(old, original, sign, .3), lesson.copy(), continuation.copy()),
    }
