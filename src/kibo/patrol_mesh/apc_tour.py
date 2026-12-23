"""单向航线的局部改序。用 2-opt，连接成本来自本地三维格图。"""
from heapq import heappush, heappop
from math import hypot, inf


def improve(graph, path, stops, schedule, score, cautions, *, rounds=10, budget=100):
    """保持入口与第一站，容许改变尾站。用有障碍的最短路替换两条接边。

    反转中段仅适用于 edges() 产生的无向图。重新计算全部交接高度后才接受。
    查询次数固定，避免按电脑速度产生不同结果。
    """
    required = frozenset(stops)
    if not path or not required.issubset(path):
        raise ValueError("缺少入口或目标")
    paths = {}
    def join(a,b):
        if (a,b) in paths:
            return paths[a,b]
        if len(paths) >= 2*budget:
            return None
        # A* 的下界只用平移时间，危险区和换高都只增加费用。
        heap=[(0.,0.,a)]
        best={a:0.}
        previous={}
        while heap:
            _,g,p=heappop(heap)
            if g!=best[p]:
                continue
            if p==b:
                chain=[p]
                while chain[-1]!=a:
                    chain.append(previous[chain[-1]])
                paths[b,a]=chain
                paths[a,b]=chain[::-1]
                return paths[a,b]
            for q,weight,_ in graph[p]:
                new=g+weight
                if new<best.get(q,inf):
                    previous[q]=p
                    best[q]=new
                    heappush(heap,(new+lower(q,b),new,q))
        raise ValueError("不可达的扫描位")

    def lower(a,b):
        return hypot(a[0]-b[0],a[1]-b[1])*8./9.

    def risk(route):
        return sum(p in cautions for p in route)

    path=list(path)
    spans=schedule(graph,path)
    current=score((path,spans))
    for _ in range(rounds):
        seen=set()
        cuts=[]
        distance=[0.]
        for i,p in enumerate(path):
            if i:
                distance.append(distance[-1]+lower(path[i-1],p))
            if p in required and p not in seen:
                seen.add(p)
                cuts.append(i)
        if len(cuts)<3:
            break
        # i、j 为两条被替换的接边索引。j 等于末站时只接一条边。
        swaps=[]
        for i in range(len(cuts)-2):
            a,b=cuts[i:i+2]
            for j in range(i+2,len(cuts)):
                c=cuts[j]
                gain=distance[b]-distance[a]-lower(path[a],path[c])
                if j+1<len(cuts):
                    d=cuts[j+1]
                    gain+=distance[d]-distance[c]-lower(path[b],path[d])
                if gain>1e-6:
                    swaps.append((-gain,i,j))
        winner=None
        cap=risk(path)
        for _,i,j in sorted(swaps)[:10]:
            a,b=cuts[i:i+2]
            c=cuts[j]
            left=join(path[a],path[c])
            if left is None:
                break
            new=path[:a]+left+path[c-1:b-1:-1]
            if j+1<len(cuts):
                d=cuts[j+1]
                right=join(path[b],path[d])
                if right is None:
                    break
                new+=right[1:]+path[d+1:]
            if risk(new)>cap or not required.issubset(new):
                continue
            heights=schedule(graph,new)
            value=score((new,heights))
            if value+1e-6<current:
                current=value
                winner=new,heights
        if winner is None:
            break
        path,spans=winner
    return path,spans

