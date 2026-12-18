"""Finite 16-bit toy feature selector. No old-task access or stored state."""
def discover(examples) -> list[int]:
    # Transpose outcomes so each candidate gets one bit per example.
    columns = [0] * 16
    labels = 0
    n = 0
    for x, y in examples:
        if not 0 <= x < 65536 or y not in (0, 1):
            raise ValueError("expected 16-bit input and binary label")
        flag = 1 << n
        labels |= flag * y
        while x:
            low = x & -x
            columns[low.bit_length() - 1] |= flag
            x -= low
        n += 1
    if not n:
        return []
    # Rank by empirical agreement in either orientation. Break ties by
    # feature simplicity then numeric mask. The caller must infer polarity.
    high = [0]
    low = [labels]
    for i in range(8):
        high += [a ^ columns[i + 8] for a in high]
        low += [a ^ columns[i] for a in low]
    buckets = [[] for _ in range(n + 1)]
    for h, a in enumerate(high):
        offset = h << 8
        for j, b in enumerate(low):
            buckets[(a ^ b).bit_count()].append(offset + j)
    buckets[labels.bit_count()].remove(0)
    output = []
    for d in range(n // 2 + 1):
        group = buckets[d]
        if d != n - d:
            group.extend(buckets[n - d])
        if group:
            group.sort(key=lambda m: (m.bit_count(), m))
            output.extend(group[:8 - len(output)])
            if len(output) == 8:
                break
    return output
