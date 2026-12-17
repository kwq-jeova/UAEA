"""Secondary CPU sensitivity test, separate from the frozen V6 decision trials."""
from fractions import Fraction as F
from itertools import product


def evaluate(q, n=4, delay=1, fee=5):
    # A single binary reading after batch delay, no other feedback.
    # State 0 means unchanged, 1 means changed. Both may give a false reading.
    joint = {(state, signal): p * (q if signal == state else 1-q)
             for state, p in enumerate([F(3,4), F(1,4)]) for signal in range(2)}

    def after(signal, setting):
        return 8 * sum(joint[s,signal] for s in range(2) if s != setting)
    before = 2 * delay
    wait = before + (n-delay)*sum(min(after(k,0), after(k,1)) for k in range(2))
    follow = before + (n-delay)*sum(after(k,k) for k in range(2))
    exhaustive = min(sum(p*8*(delay*(a!=s)+(n-delay)*((b,c)[r]!=s))
                         for (s,r),p in joint.items()) for a,b,c in product(range(2),repeat=3))
    assert wait==exhaustive
    return wait, follow, 'check' if fee<wait else 'tie' if fee==wait else 'wait'


if __name__ == '__main__':
    for delay in range(1,5):
        for i in range(50,101):
            q=F(i,100)
            wait, follow, action=evaluate(q,delay=delay)
            assert wait==2*delay+8*(4-delay)*min(F(1,4),1-q)
            assert wait<=follow
    for q in map(F,['0.5','0.7','0.75','0.8','0.875','0.9','1']):
        wait,follow,a=evaluate(q)
        print(float(q),float(wait),float(follow),a)
