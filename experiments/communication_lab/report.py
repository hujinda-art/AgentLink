"""Generate the Markdown report and a self-contained timeline from saved measurements."""
import json
from html import escape


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


NAMES = ["G0 单体无资料", "G1 集中资料", "G2 禁通信", "G3 Tree", "G4 Graph"]
LABELS = {"serial": "Tree 串行", "sync": "Tree 同步", "tree_async": "Tree 异步", "graph_async": "Graph 异步"}


def render(folder):
    cfg = read(folder/"config.json")
    lines = ["# Agent 通信实验报告", "", f"随机种子 {cfg['seed']}，Python {cfg['python']}。"
             "每种拓扑使用隔离的 SQLite 和项目 SessionExchange。计时包括本地调用开销，不含桌面适配器。", ""]
    for name in cfg["cases"]:
        path = folder/name
        if (path/"error.txt").exists() or not (path/"metrics.json").exists():
            lines.extend([f"**{name} 实验未通过或未完成，请检查事件日志。**", ""])
            continue
        data = read(path/"metrics.json")
        if name == "transport":
            lines.extend(["## 1　基础通信", "", f"每种拓扑 {cfg['rounds']} 轮，7 节点，6 条任务边双向并发。"
                          "丢失按消息 ID 计，乱序按顺序与预期不符的方向批次计。广播和回包单列。", "",
                          "|拓扑|入队|读取|丢失|重复|内容不符|误投|乱序批次|重试|拒绝越权|回包|广播接收|",
                          "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"])
            for k, m in data.items():
                lines.append("|"+k+"|"+"|".join(str(m.get(key,0)) for key in
                    "sent read missing duplicate corrupted wrong_route order_errors retries blocked results broadcast_reads".split())+"|")
        elif name == "hybrid":
            lines.extend(["## 6　混合拓扑权限对照", "",
                          "四节点，Tree 为 A→B、A→C、B→D。Hybrid 增加 C↔D，Graph 将这四条边全部设为双向。",
                          "逐一检查全部有序节点对，合法派单须领取并原样回包。统计仅代表路由权限与交付。", "",
                          "|拓扑|派单尝试|正确回包|正确拒绝|", "|---|---:|---:|---:|"])
            for mode, row in data.items():
                lines.append(f"|{mode}|{row['attempts']}|{row['completed']}|{row['denied']}|")
        elif name == "faults":
            rows = data["rows"]
            lines.extend(["## 4　故障注入与恢复", "", f"通过 {data['passed']}/{len(rows)} 项。"
                          "每项独立建库，超时采用虚拟时钟。通过包含正确拒绝、取消和明确中断。", "",
                          "|场景|Tree|Graph|", "|---|---|---|"])
            for title in dict.fromkeys(r["title"] for r in rows):
                results = [r["error"] or "通过" for r in rows if r["title"] == title]
                lines.append("|"+"|".join([title,*results])+"|")
        elif name == "pressure":
            if cfg.get("mixed"):
                lines.extend(["本次压力测试使用模拟节点，轮换登记 Codex、DeepSeek Harness 和 OpenCode 三种后端。", ""])
            lines.extend(["## 5　突发回包与流量控制", "",
                          f"{len(data['rows'])} 组次共接收 {data['delivered']} 份回包，其中 {data['buffered']} 份先暂存后送达。",
                          "节点数含接收者。回包全部提交后开始消费，延迟从提交起算至确认返回，吞吐量含排队和消费。"
                          "正文使用 ASCII。每组结束检查收件箱已恢复 ready 且暂存为空。", "",
                          "|拓扑|轮|节点|容量|字节|消费间隔 ms|暂存|回包/秒|P50 ms|P95 ms|P99 ms|",
                          "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"])
            for row in data["rows"]:
                lines.append("|"+"|".join(str(row[k]) for k in
                    "mode wave nodes capacity bytes delay_ms buffered per_second p50_ms p95_ms p99_ms".split())+"|")
        elif name in ("knowledge","live","paired"):
            live = name != "knowledge"
            lines.extend(["## 2　分布式知识协作 · "+("deepseek-flash 抽测" if live else "规则基线"), "",
                          ("每类首题各测一次。模型选择查询和作答，库节点精确匹配键名。"
                           "无可用库时请求查库也计作无效动作。样本只用于检查流程。"
                           if live else "按预设路径查询和计算。无资料时返回未知，故能答对缺失题。"),
                          "G2 屏蔽全部查询，与 G0 的可见信息相同。严格路由要求查到全部必要实体、无多查库且链式顺序正确。",
                          "", "|组别|答对|严格路由|查询次数|额外查询|无效动作或格式|模型调用|平均耗时（秒）|","|---|---:|---:|---:|---:|---:|---:|---:|"])
            for group, item in data.items():
                label = NAMES[int(group[1:])]
                route = "—" if item["route_ok"] is None else str(item["route_ok"])
                lines.append(f"|{label}|{item['correct']}/{item['n']}|{route}|{item.get('queries','—')}|{item.get('extra_queries','—')}|{item['errors']}|{item['calls']}|{item['mean_seconds']}|")
            if live:
                columns = ["题型","问题","标准"] + [NAMES[int(g[1:])] for g in data]
                lines.extend(["","|"+"|".join(columns)+"|","|"+"---|"*len(columns)])
                scores = read(path/"scores.json")
                for q in read(path/"dataset.json"):
                    answers = []
                    for r in scores:
                        if r["case"] == q["id"]:
                            value = r["error"] or ("未知" if r["actual"] is None else str(r["actual"]))
                            answers.append(value+" "+" → ".join(r["routes"]))
                    lines.append("|"+"|".join([q["kind"],q["question"],str(q["answer"] or "未知"),*answers])+"|")
        else:
            lines.extend(["## 3　异步并行", "", f"缩放倍率 {cfg['scale']}，每组 {cfg['repeats']} 次。"
                          "A、B、C 分别模拟 30、60、40 秒可分段工作。由 C 开始派发计至 X 读取最终回包。", "",
                          "|方式|中位秒数|相对串行加速比|各轮秒数|","|---|---:|---:|---|"])
            html = ['<!doctype html><meta charset="utf-8"><title>并行实验</title>',
                    '<style>body{font:16px system-ui;max-width:940px;margin:auto}p{background:#edf1f6}b{display:block;background:#116b66;color:white;padding:4px 0;text-align:center}summary{cursor:pointer}</style>',
                    '<h1>各轮工作区间与消息时间点</h1>']
            maximum = max(r["X_read"] for m in data.values() for r in m["runs"])
            for k,m in data.items():
                seconds = ", ".join(f"{r['X_read']:.3f}" for r in m["runs"])
                lines.append(f"|{LABELS[k]}|{m['median_seconds']:.3f}|{m['speedup']}×|{seconds}|")
                for i,r in enumerate(m["runs"],1):
                    html.append(f"<h3>{LABELS[k]}　{i} · {r['X_read']:.3f} s</h3>")
                    for node in "ABC":
                        a,b = r[node+"_start"],r[node+"_done"]
                        html.append(f'<p><b style="margin-left:{100*a/maximum}%;width:{100*(b-a)/maximum}%">{node} {a:.2f}–{b:.2f}s</b></p>')
                    html.append("<details><summary>查看事件</summary><pre>"+escape("\n".join(
                        f"{t:8.4f} s  {event}" for event,t in sorted(r.items(),key=lambda x:x[1])))+"</pre></details>")
            (folder/"timeline.html").write_text("".join(html),encoding="utf-8")
            lines.extend(["","[查看各轮时间线](timeline.html)","",
                          "异步组在可控检查点读取补充、提问和答复，并验证 C 读取 A 时 B 仍运行。计时结果不代表真实模型推理加速。"])
        lines.extend(["",f"[指标]({name}/metrics.json) · [事件记录]({name}/events.jsonl)", ""])
    (folder/"report.md").write_text("\n".join(lines),encoding="utf-8")
