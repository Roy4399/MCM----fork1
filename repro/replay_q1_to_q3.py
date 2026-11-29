"""Repair Q1 plan windows with the original Q1 trajectory and resource engine."""
import argparse
from bisect import bisect_right
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import perf_counter
import json
import sys

WINDOWS = (
    ("2026-09-26 14:48:15", "118:LF->CC"),
    ("2026-10-02 11:03:15", "580:RH->CC"),
    ("2026-10-05 08:45:00", "798:LF->CC"),
)
ACTIVE_SECONDS = 18*60
NEXT_BOUNDARY = 30*60


# 作用：从第一问的实际交接文件读计划，不读取任何生产实绩。
# 输入：handoff 为案例目录，branch 为日期参照，q1_code 为可选的第一问源码目录。
# 返回：生产快照、已排任务、预约和可复查来源。
def load_context(handoff,branch,q1_code=None):
    code=q1_code or handoff/"code"/"Question1"
    if not (code/"model"/"point_dispatch.py").is_file():
        raise ValueError("找不到第一问交接包的点事件派车模块")
    sys.path.insert(0,str(code))
    from runner.day_lock_delivery import rehydrate, system
    from runner.full_scenario_one import verify_saved
    root=handoff/"results"/branch
    paths={k:root/(k+".json") for k in ("site","production","dispatch")}
    paths["plan_input"]=handoff/"plan_input.json"
    originals={k:p.read_bytes() for k,p in paths.items()}
    data={k:json.loads(raw) for k,raw in originals.items()}
    site,prod,raw=data["site"],data["production"],data["dispatch"]
    _,heavy,returns,feeds=system(data["plan_input"],prod,site)
    verified=verify_saved(site,heavy,returns,feeds,paths["dispatch"])
    full,feed_choice=rehydrate(site,heavy,returns,feeds,paths["dispatch"])
    jobs={j.name:j for j in [*heavy,*(j for pair in returns for j in pair),*feed_choice.values()]}
    assert set(jobs)==set(full.lifts) and verified["missing"]==0
    traces=tuple(tuple(tuple(p) for p in raw["trajectory_knots_by_crane"][str(k)]) for k in site["order"])
    return dict(site=site,production=prod,jobs=jobs,state=full,traces=traces,verified=verified,
                provenance={k:dict(file=str(paths[k].relative_to(handoff)),sha256=sha256(raw).hexdigest())
                            for k,raw in originals.items()})


# 作用：找到同一时刻所有车在原轨迹上停止、且没有吊运跨边界的快照。
# 输入：context、请求开始时刻 stamp、目标任务 target、是否允许向前对齐 align_start。
# 返回：沿用原位置和工位的局部实例，保留请求和实际起点。
def make_window(context,stamp,target,*,align_start=False):
    from model.point_dispatch import position_at
    site=context["site"]
    epoch=datetime.fromisoformat(site["origin"])
    requested_stamp=stamp
    requested=int((datetime.fromisoformat(stamp)-epoch).total_seconds())
    t0=requested
    tracks=context["traces"]
    clock=[tuple(t for t,_ in tr) for tr in tracks]
    all_lifts=context["state"].lifts
    carry_lifts=tuple(all_lifts.values())

    # 作用：判断能否从当前快照接管。输入：原计划绝对秒。返回：是否无在途吊运且五车均停。
    def stopped(at):
        if any(v.pickup<at<v.arrival for v in carry_lifts):
            return False
        for tr,times in zip(tracks,clock):
            i=bisect_right(times,at)-1
            if i<0 or (i+1<len(tr) and tr[i][1]!=tr[i+1][1]):
                return False
        return True

    if not stopped(t0):
        if not align_start:
            raise ValueError(f"{stamp} 仍有行车在运行，无法从静止快照起算")
        t0=next((t for t in range(requested-1,max(-1,requested-601),-1) if stopped(t)),None)
        if t0 is None:
            raise ValueError(f"{stamp} 前十分钟未找到可接管的静止快照")
        stamp=(epoch+timedelta(seconds=t0)).isoformat(sep=" ")
    t1=next(t for t in range(requested+NEXT_BOUNDARY,requested+NEXT_BOUNDARY+8*60) if stopped(t))
    s0=tuple(position_at(tr,t0) for tr in tracks)
    s1=tuple(position_at(tr,t1) for tr in tracks)
    site0=dict(site,initial=s0,origin=stamp)
    raw=[v for v in carry_lifts if t0<=v.pickup<t1]
    names={v.job for v in raw}
    focus={v.job for v in raw if v.pickup<requested+ACTIVE_SECONDS}
    assert target in focus and all(v.arrival<=t1 for v in raw)
    jobs={n:replace(context["jobs"][n],ready=context["jobs"][n].ready-t0,
                    due=context["jobs"][n].due-t0) for n in names}
    lifts={v.job:replace(v,pickup=v.pickup-t0,arrival=v.arrival-t0) for v in raw}
    # 不用一位接收位近似：保留第一问完整的实际模型预约，含跨窗、翻渣、渡车等。
    bookings={key:tuple((a-t0,b-t0,n) for a,b,n in records if a<t1 and b>t0)
              for key,records in context["state"].resources.items()}
    timestamps=[]
    for tr,x,y in zip(tracks,s0,s1):
        timestamps.append(((0,x),*((t-t0,v) for t,v in tr if t0<t<t1),(t1-t0,y)))
    ops=[o for o in context["production"]["operations"] if o["source_row"] in {j.row for j in jobs.values()}]
    return dict(site=site0,jobs=jobs,lifts=lifts,focus=focus,bookings=bookings,span=t1-t0,end=s1,
                original_trace=tuple(timestamps),target=target,anchor=stamp,operations=ops,
                requested_anchor=requested_stamp,anchor_shift_seconds=t0-requested)


# 作用：核验导出的局部班表、过去/未来边界以及冻结的其它吊运。
# 输入：window 原计划窗口；jobs, lifts, tracks, reservations 为候选。返回：原检查器的指标。
def check(window,jobs,lifts,tracks,reservations):
    from model.point_dispatch import position_at, verify
    assert set(lifts)==set(window["lifts"])
    assert all(v==lifts[n] for n,v in window["lifts"].items() if n!=window["target"])
    assert all(position_at(tr,window["span"])==x for tr,x in zip(tracks,window["end"]))
    assert all(tr[-1][0]==window["span"] for tr in tracks)
    metrics=verify(window["site"],list(jobs.values()),lifts,tracks,reservations)
    assert metrics["missing"]==0
    return metrics


# 作用：在全轨让路能力下只重新插入一段故障影响的吊运。
# 输入：window 原快照、delay 为比原起吊时刻晚多少秒才能吊。返回：班表、轨迹及验收或明确未找到。
def recover(window,delay):
    from model.point_dispatch import Reservations
    begin=perf_counter()
    site=window["site"]
    jobs=window["jobs"].copy()
    n=window["target"]
    old=window["lifts"][n]
    if delay==0:
        metrics=check(window,jobs,window["lifts"],window["original_trace"],window["bookings"])
        return dict(status="passed_original",seconds=round(perf_counter()-begin,6),
                    metrics=metrics,trip=asdict(old),ready=jobs[n].ready,
                    traces=window["original_trace"],repair="no_change")
    base=jobs[n]
    new_ready=max(base.ready,old.pickup+delay)
    constraint=replace(base,ready=new_ready,destinations=(old.destination,))
    jobs[n]=constraint
    state=Reservations(site)
    for anchors,x in zip(state.anchors,window["end"]):
        anchors.append((window["span"],x))
    for key,reservations in window["bookings"].items():
        state.resources[key]=[r for r in reservations if r[2]!=n]
    for name,move in window["lifts"].items():
        if name==n:
            continue
        for anchor in state.lift_anchors(move):
            state.anchors[move.car].append(anchor)
        state.loaded[move.car].append((move.pickup,move.arrival,move.job))
        state.lifts[name]=move
    for stack in [*state.anchors,*state.loaded]:
        stack.sort()
    # 目标精炼包未能按时交接，继续保留原来的等待位，避免把它当作凭空消失。
    options=list(state.proposals(constraint,earliest=0,latest=window["span"],
                                 hold_from=base.ready))
    options.sort(key=lambda v:(v.car!=old.car,v.arrival,v.car))
    for ride in options:
        state.add(constraint,ride,hold_from=base.ready)
        try:
            new_tracks=state.trace()
            metrics=check(window,jobs,state.lifts,new_tracks,state.resources)
        except (ValueError,AssertionError):
            state.remove(constraint)
            continue
        return dict(status="passed_repair",seconds=round(perf_counter()-begin,6),
                    metrics=metrics,trip=asdict(ride),ready=new_ready,traces=new_tracks,
                    repair="target_only",unchanged_other_lifts=len(state.lifts)-1)
    return dict(status="no_checked_insertion",seconds=round(perf_counter()-begin,6),
                ready=new_ready,eligible_options=len(options))


# 作用：保存共用生产和轨道输入及逐个故障对照结果。
# 输入：已复核的档案上下文、是否允许对齐起点。返回：可从原值追溯的 JSON 对象。
def run(context,*,align_start=False):
    windows=[]
    for stamp,target in WINDOWS:
        w=make_window(context,stamp,target,align_start=align_start)
        output=dict(anchor=w["anchor"],requested_anchor=stamp,anchor_shift_seconds=w["anchor_shift_seconds"],
                    target=target,window_seconds=w["span"],baseline_lift_count=len(w["jobs"]),
                    initial=w["site"]["initial"],terminal=w["end"],focus=sorted(w["focus"]),
                    site=w["site"],production_operations=w["operations"],
                    nominal_lifts={k:asdict(v) for k,v in sorted(w["lifts"].items())},
                    nominal_jobs={k:asdict(v) for k,v in sorted(w["jobs"].items())},
                    nominal_bookings=w["bookings"],cases={})
        for delay in (0,120,300):
            r=recover(w,delay)
            if r["status"].startswith("passed"):
                raw=r["trip"]
                fmt=datetime.fromisoformat(w["anchor"])
                r["simulated_pickup"]=(fmt+timedelta(seconds=raw["pickup"])).isoformat(sep=" ")
                r["simulated_drop"]=(fmt+timedelta(seconds=raw["arrival"])).isoformat(sep=" ")
                r["delay_to_original_pickup_seconds"]=raw["pickup"]-w["lifts"][target].pickup
                r["delivery_slack_seconds"]=w["jobs"][target].due-raw["arrival"]
                r["original_crane_id"]=w["site"]["order"][w["lifts"][target].car]
                r["crane_id"]=w["site"]["order"][raw["car"]]
            output["cases"][str(delay)]=r
        windows.append(output)
    return dict(provenance=context["provenance"],archived_full_replay=context["verified"],
                model="Q1 uniform-speed geometry and occupancy; Q3 injected release delay with restricted repair",
                assumed_delay_seconds=[0,120,300],unit="projected model travel seconds",
                changed_production_operations=0,windows=windows)


# 作用：从指定第一问交接包运行整合复核。输入：命令行参数。返回：无。
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("handoff",type=Path)
    p.add_argument("--q1-code",type=Path,help="第一问源码目录；默认使用交接包内的 code/Question1")
    p.add_argument("--branch",default="2026-09-27")
    p.add_argument("--align-start",action="store_true",help="在请求起点前十分钟内寻找最近静止快照")
    p.add_argument("--output",type=Path,required=True)
    args=p.parse_args()
    result=run(load_context(args.handoff.resolve(),args.branch,args.q1_code),align_start=args.align_start)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    for w in result["windows"]:
        for delay,r in w["cases"].items():
            print(w["anchor"],w["target"],w["baseline_lift_count"],delay,r["status"],
                  r.get("crane_id"),r.get("delay_to_original_pickup_seconds"),r.get("delivery_slack_seconds"))


if __name__=="__main__":
    main()
