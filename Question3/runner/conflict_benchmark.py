"""Compare the existing CPS solver, whole-plan cuts and local trajectory cuts."""
import argparse
import json
from dataclasses import asdict, replace
from pathlib import Path
from statistics import median
from time import perf_counter

from model.experiments.cases import rail_case, repair_case
from model.motion.rail import safe
from model.recovery.conflict_cp import solve_conflict_cp
from model.recovery.solver import solve


# 作用：复制既有五车样例，并把跨段车位和工艺前驱接起来。输入：waves 重复段数。返回：可复算的合成快照。
def stress_case(waves):
    if not isinstance(waves,int) or waves<1:
        raise ValueError("波次数必须是正整数")
    base=rail_case()
    tasks=[]
    for i in range(waves):
        tag=f"_{i+1}"
        for t in base.tasks:
            parents=tuple(k+tag for k in t.parents)
            if i and t.name in ("A","B"):
                parents+=(("C" if t.name=="A" else "D")+f"_{i}",)
            tasks.append(replace(t,name=t.name+tag,parents=parents,
                         original=t.original+20*i,ready=t.ready+20*i,due=t.due+20*i))
    return replace(base,tasks=tuple(tasks),horizon=20*waves-1)


# 作用：在同样快照、名次界和每次时限下运行三种算法。输入：seconds 时限，repeats 重复次数。返回：逐例指标及各次时间。
def benchmark(seconds, repeats):
    if repeats<1:
        raise ValueError("重复次数必须 >= 1")
    rows=[]
    for label,case in [("short",repair_case()),("long",repair_case(15)),
                       ("short_slot",repair_case(short_slot=True)),("precedence",repair_case(dependent=True)),
                       ("five_cranes_5_jobs",rail_case()),("five_cranes_10_jobs",stress_case(2)),
                       ("five_cranes_15_jobs",stress_case(3))]:
        active={t.name for t in case.tasks if not t.locked}
        # 同车/同序约束的比较只使用每项任务有唯一合格车的样例。
        assert all(t.eligible==(t.crane,) for t in case.tasks)
        summary={}
        for name in ("legacy","global","local"):
            runs=[]
            best_schedule=[]
            best_score=None
            for _ in range(repeats):
                start=perf_counter()
                answer=(solve(case,"cps",active,seconds=seconds) if name=="legacy"
                        else solve_conflict_cp(case,active,seconds=seconds,cut=name))
                elapsed=perf_counter()-start
                ok=answer["score"] is not None
                if ok:
                    assert len(answer["trips"])==len(case.tasks)
                    assert safe(case.cranes,answer["trips"],case.now,case.horizon,case.gap)
                    assert all(tr.start==t.original for t in case.tasks if t.locked
                               for tr in answer["trips"] if tr.task==t.name)
                    if best_score is None or answer["score"]<best_score:
                        best_score=answer["score"]
                        best_schedule=[asdict(t) for t in answer["trips"]]
                runs.append(dict(seconds=round(elapsed,6),status=answer["status"],
                                 score=answer["score"],candidates=answer.get("candidates"),
                                 cuts=answer.get("cuts"),scope_max=answer.get("max_cut_terms"),
                                 grid_objective_proven=answer.get("grid_objective_proven",False)))
            scores=[r["score"] for r in runs if r["score"] is not None]
            summary[name]=dict(valid=len(scores),best_score=min(scores) if scores else None,
                               median_seconds=round(median(r["seconds"] for r in runs),6),runs=runs,
                               validated_best_schedule=best_schedule)
        rows.append(dict(case=label,cranes=len(case.cranes),jobs=len(case.tasks),methods=summary))
    return dict(limit_seconds=seconds,repeats=repeats,rows=rows)


# 作用：执行对照并输出 JSON。输入：命令行时限、重复次数及输出路径。返回：无。
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds",type=float,default=1.)
    parser.add_argument("--repeats",type=int,default=3)
    parser.add_argument("--output",type=Path)
    args=parser.parse_args()
    report=benchmark(args.seconds,args.repeats)
    body=json.dumps(report,ensure_ascii=False,indent=2)+"\n"
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(body,encoding="utf-8")
    else:
        print(body,end="")


if __name__=="__main__":
    main()
