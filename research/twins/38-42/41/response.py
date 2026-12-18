class Agent:
    def __init__(self):
        self.rule=None
        self.delay=2
        self.sleep=0
        self.hits=[]
        self.proved=False
        self.n=0
    def act(self,x):
        if self.rule is None:p=0
        else:
            m,b=self.rule
            p=((x&m).bit_count()&1)^b
        self.p=p
        return p,self.n>=12 and self.sleep<=0
    def learn(self,y,proposal):
        self.n+=1; self.sleep-=1
        if self.rule:
            self.hits=(self.hits+[int(self.p==y)])[-12:]
            if len(self.hits)>=8 and sum(self.hits)>=.8*len(self.hits):
                self.proved=True
            if self.proved:
                if sum(self.hits[-5:])<=1:
                    self.proved=False
                    self.sleep=0;self.delay=3
                else:self.sleep=1
        if proposal is not None:
            if not self.proved:self.delay=min(56,self.delay*2)
            self.rule=proposal;self.hits=[];self.sleep=self.delay-1;self.proved=False
