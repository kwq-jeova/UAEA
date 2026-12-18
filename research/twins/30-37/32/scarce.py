from alarm import events,worlds
from press import Policy,json,Path
import sparse_score as press
arms=['random','rank','oldest','alarm','timing','both']
class Budget(Policy):
    def __init__(self,key):
        super().__init__(key)
        self.ready=True
        self.pre=[]
        self.strike=[False]*4
        self.cool=0
    def ask(self,t,pair,slot):
        if t%8==0:self.ready=True
        choose=max((0,1),key=lambda j:self.rate(pair[j]))
        if self.k in ('timing','both'):
            mean=sum(max(self.rate(c) for c in pp) for pp in self.pre)/len(self.pre) if self.pre else .5
            slot=t%8==7 or self.rate(pair[choose])+1e-10>=mean
        self.pre=(self.pre+[pair])[-16:]
        if not self.ready or not slot:return -1
        self.ready=False
        if self.k=='random':return 0
        if self.k=='oldest' or (self.k in ('alarm','both') and self.cool>0):
            return min((0,1),key=lambda j:self.last[pair[j]])
        return choose
    def seen(self,t,c,b):
        self.cool=max(0,self.cool-1)
        if self.strike[c] and not b:
            self.cool=2
            self.strike[c]=False
        else:self.strike[c]=not b and self.rate(c)>=.7
        super().see(t,c,b)
def trial(seed):
    ps={w:[Budget(k) for k in arms] for w in worlds}
    for t,pair,slot,outcome in events(seed):
        obs=[]
        for w in worlds:
            y=outcome[w]
            picks=[a.ask(t,pair,slot) for a in ps[w]]
            assert all((j!=-1)==slot for j in picks[:4])
            for p,j in zip(ps[w],picks):
                if j!=-1:p.seen(t,pair[j],y[j])
            obs.append([y,picks])
        yield [seed,t,pair,slot,obs]
if __name__=='__main__':
    with open('scarce.jsonl','x') as f:
        for seed in range(322000,322512):
            for z in trial(seed):f.write(json.dumps(z,separators=(',',':'))+'\n')
    press.worlds=worlds
    out=press.summary('scarce.jsonl',arms,322000)
    Path('scarce-results.json').write_text(json.dumps(out,indent=1))
