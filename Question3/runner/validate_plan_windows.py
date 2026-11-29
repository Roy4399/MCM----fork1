"""Replay Q1-derived local windows with hypothetical readiness delays."""
import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import datetime
import hashlib
import json
from math import ceil, floor
from pathlib import Path
from statistics import median
from time import perf_counter

from model.domain.types import Case, Crane, Task, Trip
from model.motion.rail import safe
from model.recovery.conflict_cp import solve_conflict_cp
from model.recovery.solver import score, solve

TICK = 15
CORE_SECONDS = 18 * 60
GUARD_SECONDS = 12 * 60
EPS = 1e-8
SLICES = (
    ("2026-09-26 14:48:15", "118:LF->CC"),
    ("2026-10-02 11:03:15", "580:RH->CC"),
    ("2026-10-05 08:45:00", "798:LF->CC"),
)


# 作用：读取已经通过第一问回放的排程，截取三段可独立比较的任务窗口。
# 输入：source 是包含 dispatch.json、site.json 的目录。返回：案例、取数与时间换算信息。
def load_windows(source):
    raw_plans=(source/"dispatch.json").read_bytes()
    dispatch=json.loads(raw_plans)
    raw_site=(source/"site.json").read_bytes()
    site=json.loads(raw_site)
    epoch=datetime.fromisoformat(site["origin"])

    # 作用：转换第一问时刻。输入：ISO 字符串。返回：从档案起点起算的整秒。
    def seconds(value):
        return int((datetime.fromisoformat(value)-epoch).total_seconds())

    jobs=sorted((seconds(t["pickup"]),seconds(t["arrival"]),t["name"],t)
                for t in dispatch["movement_tasks"] if t["status"]=="ASSIGNED")
    starts=[entry[0] for entry in jobs]
    fleet=list(zip(site["order"],site["limits"]))
    gap,=set(site["gaps"])
    knots_by_crane=dispatch["trajectory_knots_by_crane"]
    knot_times={k:[n[0] for n in rows] for k,rows in knots_by_crane.items()}

    # 作用：查询第一问原轨迹上的确切点。输入：车号和档案时刻。返回：原始坐标。
    def archive_position(car,at):
        k=str(car)
        knots=knots_by_crane[k]
        i=bisect_right(knot_times[k],at)-1
        assert i>=0
        if i==len(knots)-1:
            return knots[i][1]
        a,x=knots[i]
        b,y=knots[i+1]
        return x+(y-x)*(at-a)/(b-a)

    windows=[]
    for stamp, target in SLICES:
        t0=seconds(stamp)
        lo,hi=bisect_left(starts,t0),bisect_left(starts,t0+CORE_SECONDS)
        core=jobs[lo:hi]
        # 旧版/新版均要求快照开始时没有已经起吊或仍在行驶的车。
        assert not any(end>t0 for start,end,_,_ in jobs[:lo] if start<t0)
        assert all(end<=t0+CORE_SECONDS for _,end,_,_ in core)
        assert any(name==target for _,_,name,_ in core)
        active_fleet={t["crane_id"] for _,_,_,t in core}
        guards={}
        for entry in jobs[hi:]:
            s,_,_,raw=entry
            if s>t0+CORE_SECONDS+GUARD_SECONDS:
                break
            if raw["crane_id"] in active_fleet:
                guards.setdefault(raw["crane_id"],entry)
        assert len(core)>=5 and len(guards)>=2
        selected=core+list(guards.values())
        assert len({raw["row"] for _,_,_,raw in selected})==len(selected), "同炉跨段须另外接工序时长"
        cranes=[]
        for name,rating in fleet:
            knots=knots_by_crane[str(name)]
            i=bisect_right(knot_times[str(name)],t0)-1
            assert i>=0 and (i==len(knots)-1 or knots[i][1]==knots[i+1][1]),(stamp,name)
            cranes.append(Crane(str(name),knots[i][1]/TICK,rating,
                                empty_speed=1.,loaded_speed=1.,acceleration=4.))
        tasks=[]
        detail=[]
        for pickup,arrival,name,raw in selected:
            k=str(raw["crane_id"])
            assert raw["crane_id"] in raw["cars"]
            original=ceil((pickup-t0)/TICK)
            ready=ceil((seconds(raw["ready"])-t0)/TICK)
            due=floor((seconds(raw["due"])-t0)/TICK)
            locked=name in {r[2] for r in guards.values()}
            x,y=(site["points"][raw[key]]/TICK for key in ("origin","destination"))
            # 验收窗中均沿用第一问已通过资格校验的车。包重缺失不伪造；
            # 用既有合格车白名单表示载重资格，明确数值才传入重量。
            weight=raw["tonnes"] if raw["tonnes"] is not None else 0.
            tasks.append(Task(name,original,ready,due,k,x,y,0,(k,),station=raw["destination"],
                              dwell=1,weight=weight,locked=locked))
            detail.append(dict(name=name,heat=raw["heat"],kind=raw["kind"],crane=k,origin=raw["origin"],
                               destination=raw["destination"],archive_pickup=raw["pickup"],
                               archive_arrival=raw["arrival"],archive_ready=raw["ready"],
                               archive_due=raw["due"],original_tick=original,ready_tick=ready,
                               due_tick=due,frozen=locked))
        # 本版只沿任务取放点直达。每车的位置必在其初位及各取放点的最小—最大范围内。
        # 只要另一车执行业务必须超出这个范围允许的安全边界，本版就不可能排通。
        reach={c.name:[(int(round(c.position*TICK)),stamp,"initial")] for c in cranes}
        for _,_,name,raw in selected:
            for station,key in (("origin","pickup"),("destination","arrival")):
                reach[str(raw["crane_id"])].append((site["points"][raw[station]],raw[key],name))
        witnesses=[]
        for l,r in zip(cranes,cranes[1:]):
            top_left=max(reach[l.name])
            top_right=max(reach[r.name])
            bottom_left=min(reach[l.name])
            bottom_right=min(reach[r.name])
            for source,other,entry,cap,sign in (
                (l.name,r.name,top_left,top_right[0],1),
                (r.name,l.name,bottom_right,bottom_left[0],-1),
            ):
                x,at,job=entry
                need=x+sign*gap
                if sign*(need-cap)>0:
                    archived=archive_position(other,seconds(at))
                    assert sign*(archived-need)>=-EPS and abs(archive_position(source,seconds(at))-x)<EPS
                    witnesses.append(dict(task=job,original_time=at,task_crane=source,
                                          task_position=x,neighbor=other,neighbor_limit=cap,
                                          required_neighbor_position=need,archive_neighbor_position=archived,
                                          direction="at_least" if sign>0 else "at_most"))
        horizon=ceil((max(x[1] for x in selected)-t0+120)/TICK)
        windows.append((stamp,target,Case(tuple(tasks),tuple(cranes),horizon=horizon,gap=gap/TICK),detail,witnesses))
    return windows,dict(dispatch_sha256=hashlib.sha256(raw_plans).hexdigest(),
                        site_sha256=hashlib.sha256(raw_site).hexdigest(),tick_seconds=TICK,
                        max_speed_model_units_per_second=1,acceleration_model_units_per_second_squared=4/TICK,
                        destination_dwell_ticks=1,core_window_seconds=CORE_SECONDS,
                        next_commitment_max_lead_seconds=GUARD_SECONDS)


# 作用：独立验收返回班表并复算便于对比的耗时指标。
# 输入：case 是共同的测试快照；result 是求解器结果。返回：指标字典，无候选时为 None。
def audit(case,result):
    if result["score"] is None:
        assert not result["trips"]
        return None
    lookup={t.name:t for t in case.tasks}
    timetable={x.task:x for x in result["trips"]}
    assert len(timetable)==len(result["trips"])==len(lookup)
    assert set(timetable)==set(lookup)
    assert safe(case.cranes,result["trips"],case.now,case.horizon,case.gap)
    stations=defaultdict(list)
    fleet=defaultdict(list)
    for name,x in timetable.items():
        t=lookup[name]
        assert x.crane==t.crane and x.start>=max(case.now,t.ready) and x.end<=case.horizon
        assert not t.locked or x.start==t.original
        if t.station:
            stations[t.station].append((x.end,x.end+t.dwell))
        fleet[x.crane].append((x,x.motion[0][0] if x.motion else x.start))
    for spans in stations.values():
        assert all(b[0]>=a[1] for a,b in zip(sorted(spans),sorted(spans)[1:]))
    for records in fleet.values():
        records.sort(key=lambda r:r[0].start)
        assert all(b[1]>=a[0].end-EPS for a,b in zip(records,records[1:]))
    assert score(result["trips"],lookup)==tuple(result["score"])
    changed=[x for name,x in timetable.items() if not lookup[name].locked]
    return dict(tasks=len(timetable),late_lifts=sum(x.end>lookup[x.task].due for x in timetable.values()),
                late_seconds=result["score"][0]*TICK,
                wait_seconds_since_input_ready=result["score"][1]*TICK,
                crane_moving_model_seconds=round(result["score"][2]*TICK,2),
                last_core_drop_seconds_after_anchor=max(x.end for x in changed)*TICK,
                last_drop_including_frozen_seconds_after_anchor=max(x.end for x in timetable.values())*TICK)


# 作用：在同一批任务上做无故障、短修、长修的配对比较。
# 输入：source 为第一问结果目录，seconds 每次预算，repeats 每个方案重复次数。返回：带班表的试验记录。
def validate(source,seconds,repeats):
    inputs,metadata=load_windows(source)
    out=[]
    for stamp,target,base,detail,witnesses in inputs:
        active={t.name for t in base.tasks if not t.locked}
        records=[]
        for delay in (0,120,300):
            case=replace(base,tasks=tuple(replace(t,ready=max(t.ready,t.original+delay//TICK))
                                         if delay and t.name==target else t for t in base.tasks))
            methods={}
            for method in ("legacy","conflict_cp"):
                runs=[]
                for _ in range(repeats):
                    start=perf_counter()
                    ans=(solve(case,"cps",active,seconds=seconds) if method=="legacy"
                         else solve_conflict_cp(case,active,seconds=seconds))
                    elapsed=perf_counter()-start
                    runs.append(dict(seconds=round(elapsed,6),status=ans["status"],score=ans["score"],
                                     cuts=ans.get("cuts"),grid_objective_proven=ans.get("grid_objective_proven",False),
                                     metrics=audit(case,ans),trips=[asdict(t) for t in ans["trips"]]))
                ok=[r for r in runs if r["metrics"] is not None]
                best=min(ok,key=lambda r:r["score"]) if ok else None
                methods[method]=dict(valid=len(ok),median_seconds=round(median(r["seconds"] for r in runs),6),
                                     best_metrics=best["metrics"] if best else None,runs=runs)
            records.append(dict(delay_seconds=delay,methods=methods))
        out.append(dict(anchor=stamp,fault_task=target,nominal=detail,case=asdict(base),runs=records,
                        incompatible_fixed_vehicle_envelopes=witnesses))
    return dict(configuration=metadata,budget_seconds=seconds,repeats=repeats,windows=out)


# 作用：从指定第一问目录执行测试并保存结果。输入：命令行参数。返回：无。
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source",type=Path)
    parser.add_argument("--seconds",type=float,default=1.)
    parser.add_argument("--repeats",type=int,default=3)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    if args.seconds<=0 or args.repeats<1:
        parser.error("预算和重复次数须为正")
    report=validate(args.source,args.seconds,args.repeats)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    for w in report["windows"]:
        for witness in w["incompatible_fixed_vehicle_envelopes"]:
            print(w["anchor"],"physical witness:",witness)
        for r in w["runs"]:
            print(w["anchor"],r["delay_seconds"],
                  {k:(v["valid"],v["median_seconds"],v["best_metrics"]) for k,v in r["methods"].items()})


if __name__=="__main__":
    main()
