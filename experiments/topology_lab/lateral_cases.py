"""Paired synthetic tasks. Only prompt() output goes to DSH."""

from .cases import NODES


def case(num, wave):
    private = dict.fromkeys(NODES, "无额外数据")
    if num == "27":
        sent = {"K41": 40, "K56": 60, "K93": 30}
        arrived = {"K93": 34, "K41": 38, "K56": 60}
        if wave == 2:
            sent["K41"] = 38
            arrived["K93"] = 31
        private["D"] = str(sent)
        private["E"] = str(arrived)
        delta = sum(arrived.values()) - sum(sent.values())
        diff = [k for k in sent if sent[k] != arrived[k]]
        truth = {
            "A": delta,
            "B": sum(sent.values()),
            "C": sum(arrived.values()),
            "D": {k: sent[k] for k in diff},
            "E": {k: arrived[k] for k in diff},
        }
        goal = (
            "本期库存核销。D保管发货单，E保管到货单。按批号配对，三批均已登记。"
            "A交到货合计减发货合计的有符号整数；B交发货合计整数；C交到货合计整数；"
            "D和E各交所有数量不一致批次的对象，键为批号，值为自己账面数量。"
        )
    elif num == "28":
        versions = {"B": 3, "C": 2 if wave == 1 else 3, "D": 5, "E": 4}
        truth = {}
        for n, dep, need in zip("BCDE", "CDEB", [3, 4, 4, 2]):
            private[n] = f"模块{n}输出版号{versions[n]}，要求模块{dep}版本至少{need}"
            truth[n] = [versions[dep], need, versions[dep] >= need]
        truth["A"] = sorted(n for n in versions if truth[n][-1])
        goal = (
            "兼容性核验。B、C、D、E各管理同名模块，各自交数组[直接依赖的实际版本,要求最低版本,是否通过(true或false)]。"
            "只评直接依赖，不递归。A交通过检查的模块名称字符串数组，按字母排序。"
        )
    else:
        other = {"29a": "E", "29b": "B"}[num]
        goal = (
            f"装箱复核。D保管装箱数量，{other}保管清点数量。二者各自提交两批净差数组，顺序为X、Y，统一按清点减装箱。"
            "其他三人各自负责独立批次，交自己两笔入库数的合计整数。"
        )
        private = {
            "A": "32,61",
            "C": "19,81",
            "B": "42,33",
            "E": "42,33",
            "D": "X=72，Y=59",
        }
        private[other] = "X=69，Y=66"
        truth = {
            n: ([-3, 7] if n in ("D", other) else sum(map(int, private[n].split(","))))
            for n in NODES
        }
    return goal, private, truth


def prompt(num, wave, n):
    goal, data, _ = case(num, wave)
    return (
        f"第{wave}期，以本期资料为准，消息标注期号。"
        + goal
        + f"你是{n}，本期本人记录为{data[n]}。"
        '资料不足不猜数。各人独立提交自己的部分，正文仅为JSON对象 {"answer":你的值}，确实缺信息用null。'
        "已有作答仍有效时保留原值。"
    )
