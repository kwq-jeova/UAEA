import press
from press import Policy,episodes,random,json,Path
worlds=press.worlds+['down','up','partial']
arms=press.arms+['spare','alarm','both']
class Change(Policy):
    def __init__(self,k):
        super().__init__(k if k in press.arms else 'price')
        self.name=k
        self.until=-1
        self.first=[False]*4
    def choose(self,t,pair,probe):
        j=super().choose(t,pair,probe)
        if j==-1 and ((probe and self.name in ('spare','both')) or (t<=self.until and self.name in ('alarm','both'))):
            return min((0,1),key=lambda i:self.last[pair[i]])
        return j
    def see(self,t,c,y):
        if not y and self.first[c]:
            self.until=t+8
            self.first[c]=False
        else:self.first[c]=not y and self.rate(c)>=.7
        super().see(t,c,y)
def events(seed):
    r=random.Random(seed)
    hi=r.sample(range(4),2)
    lo=sorted(set(range(4))-set(hi))
    for t,pair,probe,truth in episodes(seed):
        for k,change in [('down',hi),('up',lo),('partial',[hi[0],lo[0]])]:
            truth[k]=[truth['switch' if c in change else 'stable'][j] for j,c in enumerate(pair)]
        yield t,pair,probe,truth
def run(seed):
    agents={w:[Change(k) for k in arms] for w in worlds}
    for t,pair,probe,truth in events(seed):
        out=[]
        for w in worlds:
            picks=[p.choose(t,pair,probe) for p in agents[w]]
            y=truth[w]
            for p,j in zip(agents[w],picks):
                if j>=0:p.see(t,pair[j],y[j])
            out.append([y,picks])
        yield [seed,t,pair,probe,out]
def score():
    press.worlds=worlds
    d=press.summary('alarm.jsonl',arms,321000)
    Path('alarm-results.json').write_text(json.dumps(d,indent=1))
if __name__=='__main__':
    with open('alarm.jsonl','x') as f:
        for seed in range(321000,321512):
            for line in run(seed):f.write(json.dumps(line,separators=(',',':'))+'\n')
    score()
