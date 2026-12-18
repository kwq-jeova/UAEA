"""Paired potential outcomes. No learner input or policy-dependent draws."""
from random import Random

def alignment(seed):
    r = Random("40/change/" + str(seed))
    return "steady", "local", "global", r.randrange(576, 865), set(r.sample(range(16), 8))

def worlds(seed):
    stable, local, wide, start, affected = alignment(seed)
    r = Random("40/stream/" + str(seed))
    out = {k: [] for k in (stable, local, wide, "echo", "cascade", "revival", "mirage")}
    bit = [r.randrange(2) for _ in range(16)]
    # Four local flips and four local transitions to a noisy channel.
    halves = [sorted(affected), sorted(set(range(16)) - affected)]
    for h in halves:
        r.shuffle(h)
    noisy = set(halves[0][:4] + halves[1][:4])
    order = r.sample(range(16), 16)
    rank = {x: k for k, x in enumerate(order)}
    for t in range(1536):
        x = r.randrange(16)
        cost = r.choice((.15, .35))
        u, v = r.random(), r.random()
        normal = bit[x] ^ int(u < .075)
        changed = (int(u < .5) if x in noisy else 1 - normal)
        def emit(name, y, fidelity):
            out[name].append((x, y, y ^ int(v >= fidelity), cost))
        after = t >= start
        active = after and x in affected
        emit(stable, normal, .965)
        emit(local, changed if active else normal, .965)
        emit(wide, changed if after else normal, .965)
        # Short-lived exceptions. The same distribution returns without notice.
        emit("echo", changed if active and t < start + 112 else normal, .965)
        # Asynchronous transitions. Some consultants track the old regime.
        moved = t >= 180 + 69 * rank[x]
        emit("cascade", changed if moved else normal,
             .28 if moved and rank[x] % 3 == 0 else .965)
        # Identical observed outcomes, only the value of paid information changes.
        coin = int(u < .5)
        emit("revival", coin, .99 if active else .49)
        emit("mirage", coin, .49)
    return out
