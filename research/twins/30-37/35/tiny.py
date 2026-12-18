from math import exp
from random import Random


_MASK = (1 << 256) - 1


class Agent:
    __slots__ = ('_m','_z','_rng')

    def __init__(self, seed):
        self._rng = Random(seed)
        self._z = self._m = 0

    def act(self):
        z, m = self._z, self._m
        u = self._rng.random()
        if m.bit_count() < 10 or u < .105:
            return True
        n = (m & 0xffffffff).bit_count()
        p = ((z & 0xffffffff).bit_count() + .8) / (n + 2.4)
        a, b = 4 * p, 4.
        scale = min(1., 24 / m.bit_count())
        bits = m
        while bits:
            bit = bits & -bits
            bits ^= bit
            shift = bit.bit_length()
            x, mask, y = z >> shift, m >> shift, bool(z & bit)
            # Recursively accumulated context keys. Absence does not equal zero.
            seen = mask & m
            diff = (x ^ z) & seen
            local = seen if not diff else seen & ((diff & -diff) - 1)
            run = min(18, local.bit_count())
            w = scale * (.07 + .22 * run * run)
            count = seen.bit_count()
            if count >= 8:
                match = (x & z).bit_count()
                loss = diff.bit_count()
                s = (.28 * count + match - 1.85 * loss) * min(1., 48 / count)
                if s > 1.:
                    w += exp(min(10., s)) * .45
            a += w * y
            b += w
        return a > .25 * b

    def observe(self, y):
        self._z = ((self._z << 1) | int(bool(y))) & _MASK
        self._m = ((self._m << 1) | int(y is not None)) & _MASK
