"""Forecast a single virtual show's delay from four earlier anonymous observations."""
from dataclasses import dataclass
from math import fsum

PRIOR = (.5,.125,.125,.125,.125)
MODES = ('stop','calendar','frozen','passive','periodic','paced','rush')


def validate(bits):
    if len(bits)!=4 or any(type(x) is not int or x not in (0,1) for x in bits):
        raise ValueError('four distinct slots with binary measurements required')


def likelihood(bits):
    validate(bits)
    return (.5,)+tuple(.98 if bit else .02 for bit in bits)


def update(weights, bits, actual):
    if type(actual) is not int or actual not in (0,1):
        raise ValueError('missing target receipt')
    raw = [w*(p if actual else 1-p) for w,p in zip(weights,likelihood(bits),strict=True)]
    total = fsum(raw)
    return tuple(x/total for x in raw)


def fit(pairs):
    weights = PRIOR
    for bits,actual in pairs:
        weights = update(weights,bits,actual)
    return weights


@dataclass(frozen=True)
class Decision:
    action: str
    prediction: int
    p: float
    top: int  # 0 means unrelated; other slots 1 to 4
    weights: tuple


class Borrow:
    def __init__(self, mode, history, allowance):
        if mode not in MODES or type(allowance) is not int or not 0<=allowance<=16:
            raise ValueError('invalid policy or quota')
        self.mode = mode
        self.weights = fit(history) if mode not in ('stop','calendar') else (1.,0.,0.,0.,0.)
        self.online = mode not in ('frozen','stop','calendar')
        self.allowance = allowance
        self.spent = self.night = 0
        self.pending = None

    def choose(self,bits):
        if self.pending is not None:
            raise RuntimeError('pending night')
        bits = tuple(bits)
        rates = likelihood(bits)
        self.night += 1
        if self.online:
            self.weights = tuple(.97*w+.03*q for w,q in zip(self.weights,PRIOR))
        p = fsum(w*r for w,r in zip(self.weights,rates))
        action = 'pause'
        if min(p,1-p)*60<8:
            action = 'direct'
        elif self.spent<self.allowance:
            if self.mode in ('calendar','periodic') and self.night%6==0:
                action = 'check'
            if self.mode in ('paced','rush') and len(set(bits))>1:
                if self.mode=='rush' or self.spent*6<self.night:
                    action = 'check'
        self.spent += int(action=='check')
        self.pending = bits,action
        return Decision(action,int(p>.5),p,self.weights.index(max(self.weights)),self.weights)

    def finish(self,actual):
        if self.pending is None:
            raise RuntimeError('no pending night')
        bits,action = self.pending
        if action=='pause':
            if actual is not None:
                raise ValueError('no observation allowed')
        else:
            posterior = update(self.weights,bits,actual)
            if self.online:
                self.weights = posterior
        self.pending = None
