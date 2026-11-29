"""Check whether a Q1/Q3 rail plan still meets promises after Q2-style motion."""
import argparse
from bisect import bisect_right
import json
from math import isclose, isfinite
from pathlib import Path
import sys


# 作用：用第二问运动模块给原轨迹加上启停，保留每一段让路。
# 输入：分段直线轨迹、必须停的事件、速度和加速度假设、第二问运动模块。
# 返回：旧时刻到新时刻映射、每台车分段加速度轨迹。
def smooth(tracks,events,speed,acceleration,motion):
    original={p for rows in tracks for p,_ in rows}
    clocks=sorted(original|set(events))
    indices=[tuple(t for t,_ in tr) for tr in tracks]

    # 作用：对第一问轨迹按原坐标插值。输入：车的列表索引和时刻。返回：轨道坐标。
    def original_x(i,t):
        trace=tracks[i]
        k=bisect_right(indices[i],t)-1
        if k==len(trace)-1:
            return trace[-1][1]
        a,x=trace[k]
        b,y=trace[k+1]
        return x+(y-x)*(t-a)/(b-a)

    clock=0.
    elapsed={0:0.}
    phases=[[] for _ in tracks]
    for a,b in zip(clocks,clocks[1:]):
        xp=[original_x(i,a) for i in range(len(tracks))]
        yp=[original_x(i,b) for i in range(len(tracks))]
        length=max(abs(y-x) for x,y in zip(xp,yp))
        if length>0:
            # 同一个推进比例让每台车沿原位置线性组合；原安全间距在新时钟下仍成立。
            tau=motion.segment(length,0.,0.,speed,acceleration,acceleration)
            for i,(x,y) in enumerate(zip(xp,yp)):
                weight=(y-x)/length
                if not weight:
                    continue
                t,v=clock,0.
                for seconds,acc in zip(tau,(acceleration,0.,-acceleration)):
                    if seconds<=1e-10:
                        continue
                    phase=motion.Phase(t,t+seconds,x,v,weight*acc)
                    phases[i].append(phase)
                    t=phase.end
                    x,v,_=motion.evaluate(phase,t)
                assert isclose(x,y,abs_tol=1e-7) and isclose(v,0.,abs_tol=1e-7)
            clock+=sum(tau)
        else:
            # 保留不早于原计划的约束，允许用原本存在的全轨静止余量吸收前面的启停开销。
            clock=max(clock,b)
        assert clock+1e-7>=b
        elapsed[b]=clock
    return elapsed,[tuple(p) for p in phases]


# 作用：对同源窗口的每个方案检查轨迹连续性、速度、间距和既定交付时限。
# 输入：整合结果、参数假设、第二问运动模块。返回：按窗口和故障种类的诊断。
def validate(source,speed,acceleration,motion):
    result=[]
    for window in source["windows"]:
        site=window["site"]
        reference=window["nominal_lifts"]
        for delay,record in window["cases"].items():
            if not record["status"].startswith("passed"):
                continue
            lifts=dict(reference,**{window["target"]:record["trip"]})
            raw=record["traces"]
            events={lift[k] for lift in lifts.values() for k in ("pickup","arrival")}
            elapsed,phases=smooth(raw,events,speed,acceleration,motion)
            pairs=list(zip(site["initial"],phases))
            min_gaps=[motion.min_gap(left,right) for left,right in zip(pairs,pairs[1:])]
            assert all(found>=expected-1e-7 for found,expected in zip(min_gaps,site["gaps"]))
            for i,ps in enumerate(phases):
                last_end,last_x,last_v=0.,site["initial"][i],0.
                for p in ps:
                    assert p.start>=last_end-1e-7 and isclose(last_x,p.x,abs_tol=1e-7)
                    if p.start>last_end+1e-7:
                        assert abs(last_v)<1e-7 and abs(p.v)<1e-7
                    else:
                        assert abs(last_v-p.v)<1e-7
                    last_x,last_v,_=motion.evaluate(p,p.end)
                    last_end=p.end
                    assert max(abs(p.v),abs(last_v))<=speed+1e-7 and abs(p.a)<=acceleration+1e-7
                assert isclose(last_x,window["terminal"][i],abs_tol=1e-7) and abs(last_v)<1e-7
            reconstructed=[]
            for name,lift in lifts.items():
                car=lift["car"]
                p,d=(elapsed[lift[s]] for s in ("pickup","arrival"))
                pts=site["points"]
                for t,pos in ((p,pts[lift["origin"]]),(d,pts[lift["destination"]])):
                    x,v,_=motion.state_at(*pairs[car],t)
                    assert isclose(x,pos,abs_tol=1e-7) and abs(v)<1e-7
                due=window["nominal_jobs"][name]["due"]
                ready=record["ready"] if name==window["target"] else window["nominal_jobs"][name]["ready"]
                assert p>=ready-1e-7
                length=abs(pts[lift["origin"]]-pts[lift["destination"]])
                minimum_travel=(sum(motion.segment(length,0.,0.,speed,acceleration,acceleration))
                                if length else 0.)
                unavoidable=max(0.,max(0,ready)+minimum_travel-due)
                assert d>=max(0,ready)+minimum_travel-1e-6
                reconstructed.append(dict(name=name,pickup=round(p,6),arrival=round(d,6),
                                          late_seconds=round(max(0,d-due),6),
                                          minimum_motion_seconds=round(minimum_travel,6),
                                          unavoidable_late_at_given_speed_seconds=round(unavoidable,6),
                                          pickup_delay=round(p-lift["pickup"],6)))
            shift=round(elapsed[window["window_seconds"]]-window["window_seconds"],6)
            late=[row for row in reconstructed if row["late_seconds"]>1e-6]
            result.append(dict(anchor=window["anchor"],delay_seconds=int(delay),
                               min_gap=[round(x,6) for x in min_gaps],late_count=len(late),
                               unavoidable_late_count=sum(x["unavoidable_late_at_given_speed_seconds"]>1e-6
                                                          for x in reconstructed),
                               late_seconds=round(sum(x["late_seconds"] for x in late),6),
                               terminal_delay_seconds=shift,tasks=reconstructed,rail_passed=True))
    return dict(parameters=dict(max_speed=speed,acceleration=acceleration,braking=acceleration,
                                units="Q1 projected coordinate units, seconds; not field metres"),
                scope="Conservative synchronized stop-start motion and deadline diagnostic; not Q2 online dispatch or capacity verification.",
                results=result)


# 作用：读取已核验轨迹，用现有第二问模块复查。输入：文件路径和运行参数。返回：无。
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report",type=Path)
    parser.add_argument("q2",type=Path)
    parser.add_argument("--speed",type=float,default=1.)
    parser.add_argument("--acceleration",type=float,default=4/15)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    if not all(isfinite(x) and 0<x<=10 for x in (args.speed,args.acceleration)):
        parser.error("运动参数必须为合理的正数")
    sys.path.insert(0,str(args.q2.resolve()))
    from model.motion import track
    result=validate(json.loads(args.report.read_text(encoding="utf-8")),args.speed,args.acceleration,track)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    for r in result["results"]:
        print(r["anchor"],r["delay_seconds"],r["rail_passed"],min(r["min_gap"]),
              r["late_count"],r["late_seconds"],r["terminal_delay_seconds"])


if __name__=="__main__":
    main()
