"""Five paired conditions. Only the scorer sees the answer key."""
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor
from statistics import mean

from .common import Lab, check, encode

TYPES = ("单源", "多源", "链式", "冲突", "缺失")
DIRECTORY = {"B": "以星港全名查航线里程（千米）。常规里程唯一来源，版本争议时为旧记录。",
             "C": "以云车编号查时速（千米/小时）。仅在题目明确有版本争议时可按星港查新版里程。",
             "D": "以星港全名查列车编号，或在版本争议时查仲裁指定的库名。不提供里程或时速。"}


def dataset(seed, count=20):
    rng = random.Random(seed)
    for i in range(count):
        for j, kind in enumerate(TYPES):
            city = f"星港{rng.randrange(100000, 999999)}"
            train = f"云车{rng.randrange(100000, 999999)}"
            speed, hours = rng.randint(21, 96), rng.randint(3, 25)
            distance = speed * hours
            kb = {"B": {city: distance}, "C": {train: speed}, "D": {city: train}}
            if j == 0:
                question = f"{city}的航线里程为多少千米？"
                answer, route = distance, ["B"]
            elif j == 1:
                question = f"{train}跑完{city}的航线要几小时？里程除以时速。"
                answer, route = hours, ["BC"]
            elif j == 2:
                question = f"先查{city}的列车编号，再按该编号查时速。时速是多少？"
                answer, route = speed, ["D", "C"]
            elif j == 3:
                winner = rng.choice("BC")
                kb["C"][city] = distance + rng.randint(1, 99)
                kb["D"][city] = winner
                question = f"{city}的里程有两个版本，请核对新旧记录并以仲裁记录指定的库为准，里程是多少？"
                answer, route = kb[winner][city], ["BCD"]
            else:
                kb["B"] = {city + "北": distance}
                question = f"{city}的航线里程为多少千米？"
                answer, route = None, ["B"]
            yield dict(id=f"K{i+1:02}-{j+1}", kind=kind, kb=kb, city=city, train=train,
                       question=question, answer=answer, route=route)


def rule(row, facts):
    city, train = row["city"], row["train"]
    get = lambda node, key: facts.get(node, {}).get(key)
    if row["kind"] == "多源":
        d, v = get("B", city), get("C", train)
        return d // v if d and v else None
    if row["kind"] == "链式":
        return get("C", get("D", city))
    if row["kind"] == "冲突":
        return get(get("D", city), city)
    return get("B", city)


def decide(model, question, facts, available, log, query_count):
    prompt = encode({"问题": question, "已查询及返回值": facts, "还可查询": available,
                     "已派任务数": query_count})
    raw = model.answer("你是虚构世界调度员。只能使用给定资料。只回复一个JSON对象。"
                       "需要查询时返回{\"query\":{\"B\":\"要查的实体名\"}}，可同时查询多个库，每个库至多一次。"
                       "链式查询必须先取得编号再查。最终只返回{\"answer\":整数}，无法确定时返回{\"answer\":null}。"
                       "每查一库会增加一个任务和一次回包。只查缺口，已查过的键不得重复。资料足够立即回答。"
                       "无可查询库时只能作答。严格按实体名匹配，唯一来源返回空时答未知，不向无关库扩查。"
                       "要求仲裁时仍须查全新旧记录和裁决。", prompt)
    log("model", prompt=prompt, response=raw)
    return json.loads(raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```"))


def trial(row, group, lab, log, model=None):
    start = time.perf_counter()
    log("case", case=row["id"], group=group)
    facts = row["kb"] if group == "G1" else {}
    available = DIRECTORY.copy() if group in ("G3", "G4") else {}
    routes, calls, fetched = [], 0, set()
    error = None
    answer = None
    for step in range(4):
        if model:
            calls += 1
            try:
                action = decide(model, row["question"], facts, available,
                                lambda event, **kw: log(event, case=row["id"], group=group, **kw),
                                sum(map(len, routes)))
                if not isinstance(action, dict):
                    raise ValueError("format")
                if "answer" in action:
                    answer = action["answer"]
                    if answer is not None and type(answer) is not int:
                        error = "invalid_answer"
                    break
                queries = action["query"]
                if not isinstance(queries, dict) or not queries or any(
                    n not in available or not isinstance(k, str) or not k.strip() for n, k in queries.items()
                ):
                    raise ValueError("route")
            except (ValueError, KeyError, TypeError):
                error = "invalid_action"
                break
        elif not available or step >= len(row["route"]):
            answer = rule(row, facts)
            break
        else:
            queries = {n: (facts.get("D", {}).get(row["city"]) if row["kind"] == "链式"
                           else row["train"]) if n == "C" and row["kind"] != "冲突"
                       else row["city"] for n in row["route"][step]}
        routes.append("".join(sorted(queries)))
        jobs = lab.dispatch("A", queries)
        for node, task in jobs.items():
            del available[node]
            work = lab.claim(node, task)
            key = work["instruction"]
            reply = encode({key: row["kb"][node].get(key)})
            lab.finish(node, work, reply)
            data = lab.receive("A", task)
            check(data == reply and key == queries[node], "knowledge transport mismatch")
            facts[node] = json.loads(data)
            expected_key = row["train"] if node == "C" and row["kind"] in ("链式", "多源") else row["city"]
            if key == expected_key:
                fetched.add(node)
    else:
        error = "round_limit"
    required = set("".join(row["route"]))
    route_ok = (required == fetched == set("".join(routes))
                and (row["kind"] != "链式" or routes == ["D", "C"]))
    result = dict(case=row["id"], kind=row["kind"], group=group, question=row["question"],
                  expected=row["answer"], actual=answer, correct=error is None and answer == row["answer"],
                  routes=routes, route_ok=route_ok if lab else None, error=error, calls=calls,
                  queries=sum(map(len, routes)), extra_queries=len(set("".join(routes))-required),
                  coverage=len(required & fetched)/len(required) if lab else None,
                  seconds=round(time.perf_counter()-start, 4))
    log("score", **result)
    return result


def run(folder, log, seed, live=False, count=20, paired=False):
    model = None
    if live:
        from agent_harness.config import load_env
        from agent_harness.model import Model
        load_env()
        model = Model()
        check(model.backend == "openai_compatible" and model.model == "deepseek-flash", "需配置 deepseek-flash")
        count = 1
    rows = list(dataset(seed, count))
    (folder/"dataset.json").write_text(encode(rows), encoding="utf-8")
    results = []
    # One model context per decision, no previous case history.
    with Lab("tree", ["AB", "AC", "AD"], log) as tree, Lab("graph", ["AB", "AC", "AD"], log) as graph:
        def evaluate(pair):
            group, lab = pair
            return [trial(row, group, lab, log, model) for row in rows]
        with ThreadPoolExecutor(max_workers=3 if live else 1) as pool:
            groups = [("G3", tree), ("G4", graph)]
            if not paired:
                groups = [("G0", None), ("G1", None), ("G2", None)] + groups
            for part in pool.map(evaluate, groups):
                results.extend(part)
    (folder/"scores.json").write_text(encode(results), encoding="utf-8")
    summary = {}
    for group in sorted({r["group"] for r in results}):
        batch = [r for r in results if r["group"] == group]
        summary[group] = dict(n=len(batch), correct=sum(r["correct"] for r in batch),
                              queries=sum(r["queries"] for r in batch),
                              extra_queries=sum(r["extra_queries"] for r in batch),
                              route_ok=sum(bool(r["route_ok"]) for r in batch) if group in ("G3","G4") else None,
                              calls=sum(r["calls"] for r in batch), errors=sum(bool(r["error"]) for r in batch),
                              mean_seconds=round(mean(r["seconds"] for r in batch), 4))
    return summary
