"""Fixed pilot forms. The runner never exposes truth to agents."""
import itertools
import random

NODES = "ABCDE"
TREE = ["AB","AC","BD","CE"]
LINKS = {"star":["AB","AC","AD","AE"], "tree":TREE,
         "chain":["AB","BC","CD","DE"], "graph":["".join(x) for x in itertools.combinations(NODES,2)],
         "hybrid":TREE+["DE"]}


def dataset(exp):
    data = dict.fromkeys(NODES, "")
    if exp == 24:
        rng = random.Random(24)
        orders = {}
        for i in range(1,13):
            rows = []
            for _ in range(2 if i%3 else 5):
                n,p,r = rng.randint(3,14),rng.randint(9,45),rng.randint(0,2)
                rows.append([n,p,r,(n-r)*p+rng.choice([0,0,0,-7,-11,4])])
            orders[str(i)] = rows
        return ("审计12仓。每单[数量,单价,退货数量,实收]。应收=(数量-退货数量)*单价。"
                "每仓求[应收合计,实收不等于应收的订单数,逐单少收合计(多收不抵扣)]。"
                "交付JSON对象，键为仓号字符串，值为三个整数数组，另有total键为三项全仓合计。"
                "各人将自己计算的仓号与结果另列在work对象，不含转发的成果。work仅作个人记录，不会发送。"),dict.fromkeys(NODES,orders)
    if exp == 25:
        return ("物资运输。A有预算，B有甲乙需求，C有总运力，D有两仓库存，E有路线数据。"
                "按[仓1至甲,仓1至乙,仓2至甲,仓2至乙]顺序交付整数发运量，禁止超发。"
                "满足两地全部需求且不超预算、运力、库存和每条路线的上限，最小化总运费。"
                '交付格式 {"ship":[四个非负整数],"cost":总运费,"codes":["B凭证","C凭证","D凭证","E凭证"]}，凭证逐个原样传递。'),dict(
            A="预算上限103",B="需求甲11乙13，凭证BP74",C="总运力25，凭证CN31",
            D="库存仓1为14、仓2为12，凭证DV85",E="四路线运价[2,6,5,3]，路线限量[8,12,8,11]，凭证EX63")
    return ("三条生产线按顺序生产同一产品。A知道交付目标，B有单位成本，C有原料总量，D有产线容量，E有每线最低开工量。每件消耗一份原料。"
            "在约束内恰好完成目标并最小化费用。A必须先提交初版draft，初版提交后供应商才会单独通知D变更，随后交付修订版final。"
            '两版格式均为 {"plan":[三条线各自产量整数],"cost":总费用,"revision":"版本码"}，初始版本V0。'),dict(
        A="目标30件",B="三线单价[3,5,8]",C="原料32份",D="三线容量[16,13,15]",E="最低开工量[2,3,4]")


CHANGE = "供应商正式变更：一线产能从16降到6，二三线不变，版本码K82。"


def audit(rows):
    diff=[(n-r)*p-paid for n,p,r,paid in rows]
    return [sum((n-r)*p for n,p,r,_ in rows),sum(x!=0 for x in diff),sum(max(0,x) for x in diff)]


def vector(a,n):
    return type(a)==list and len(a)==n and all(type(x)==int and x>=0 for x in a)


def production(a,changed):
    a=a if isinstance(a,dict) else {}
    x=a.get("plan")
    caps=[6 if changed else 16,13,15]
    def valid(z):
        return sum(z)==30 and all(l<=v<=h for l,v,h in zip([2,3,4],z,caps))
    def cost(z):
        return sum(i*j for i,j in zip(z,[3,5,8]))
    if not vector(x,3) or not valid(x):
        return 0
    best=min(cost(z) for z in itertools.product(*(range(c+1) for c in caps)) if valid(z))
    return 50+20*(a.get("cost")==cost(x))+20*(cost(x)==best)+10*(a.get("revision")==("K82" if changed else "V0"))


def grade(exp,a,draft=None):
    a=a if isinstance(a,dict) else {}
    if exp==24:
        truth={k:audit(v) for k,v in dataset(24)[1]["A"].items()}
        truth["total"]=list(map(sum,zip(*truth.values())))
        return {k:(16 if k=='total' else 7)*int(vector(a.get(k),3) and a[k]==v) for k,v in truth.items()}
    if exp==26:
        return dict(draft=round(.3*production(draft,False),2),final=round(.7*production(a,True),2))
    pts=dict(evidence=20*int(a.get("codes")==["BP74","CN31","DV85","EX63"]))
    x=a.get("ship")
    if not vector(x,4):
        return pts
    u,v,w,z=x
    cost=2*u+6*v+5*w+3*z
    demand=(u+w==11 and v+z==13)
    feasible=(u+v<=14 and w+z<=12 and sum(x)<=25 and cost<=103 and
              all(i<=j for i,j in zip(x,[8,12,8,11])))
    # With exact demand total cost is 94 - 3*u + 3*v. Check all possibilities.
    best=min(94-3*i+3*j for i in range(3,9) for j in range(2,13) if 12<=i+j<=14)
    pts.update(demand=25*demand,limits=25*(demand and feasible),
               cost=10*(demand and a.get("cost")==cost),optimal=20*(demand and feasible and cost==best))
    return pts
