#include <set>
#include <array>
#include <random>
#include <algorithm>
#include <iostream>
#include <vector>
#include <numeric>
using namespace std;
mt19937 rng;
int cost=4;int mode;array<int,4> signature;
int n(int k){return int(rng()%k);}
struct Frame {int test[3],fee[3];};
using Data=vector<array<Frame,120>>;
Data episodes(int size){
 Data d(size);
 for(auto &row:d){
  int i=0,p=0;
  for(int t=0;t<120;t++){
   if(t==0||n(100)<3){i=n(3);p=array<int,3>{82,92,100}[n(3)];}
   for(int k=0;k<3;k++){
    int acc=k<2&&k==i?p:50;
    row[t].test[k]=k==2?2:int(n(100)<acc);
    int risk=100*(n(100)>=acc);row[t].fee[k]=400*(k<2)+24*((mode&2)?100-acc:risk);
   }
  }
 }
 return d;
}
using Gene=array<array<int,7>,12>;
int score(const Gene &g,const Data &data){
 int loss=0;signature={};
 for(auto &seq:data){
  int st=0;
  for(auto &f:seq){
   auto &r=g[st]; int a=r[0],j=f.test[a];
   int b=r[1+j];
   signature[0]+=a<2;signature[1]+=b<2;signature[2]+=b==0;signature[3]+=j==1;
   loss+=400*(a!=2)+f.fee[b];
   st=r[4+j];
  }
 }
 return loss;
}
int main(int argc,char**argv){
 rng.seed(atoi(argv[1]));
 array<Gene,128> pop{};
 for(auto &g:pop)for(auto &r:g)for(int j=0;j<7;j++)r[j]=n(j<4?3:12);
 for(int epoch=0;epoch<=120;epoch++){
  mode=atoi(argv[2]);
  auto data=episodes(epoch==120?1024:64);
  vector<pair<int,int>> rank;
  array<array<int,4>,128> sigs;
  for(int i=0;i<128;i++){rank.emplace_back(score(pop[i],data),i);sigs[i]=signature;}
  sort(rank.begin(),rank.end());
  cerr<<epoch<<" "<<rank[0].first<<" "<<rank[64].first<<" "<<data.size()<<"\n";
  if(epoch==120){
   for(auto &r:pop[rank[0].second]){for(int x:r)cout<<x<<" ";cout<<"\n";}
   return 0;
  }
  if(mode&1){
   set<array<int,4>> seen;
   vector<pair<int,int>> priority,rest;
   for(auto value:rank){
     auto key=sigs[value.second];
     for(auto &v:key)v=(v*16+3840)/7680;
     if(seen.insert(key).second)priority.push_back(value);else rest.push_back(value);
   }
   priority.insert(priority.end(),rest.begin(),rest.end());
   rank=priority;
  }
  auto prev=pop;
  for(int i=0;i<128;i++){
   auto &g=pop[i];g=prev[rank[i/8].second];
   if(i%8)for(int a=1+n(5);a;a--){int j=n(7);g[n(12)][j]=n(j<4?3:12);}
  }
 }
}
