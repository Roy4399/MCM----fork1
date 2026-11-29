"""Retiming experiment: bounded local adjustments with the v2 routes and crane orders retained."""

import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timedelta
from itertools import accumulate, pairwise
from math import ceil
from pathlib import Path

from ortools.sat.python import cp_model

from model.point_dispatch import Lift, Reservations
from runner.day_lock_delivery import audit_days, read, system
from runner.full_scenario_one import emit, metrics, verify_saved, write_json


# 作用：取最近秩分位数。参数：values 为非空样本，q 为分位水平。返回：分位值。
def quantile(values, q):
    """Return a nearest-rank quantile from a nonempty sample."""
    return sorted(values)[max(0, ceil(q * len(values)) - 1)]


# 作用：保留原路线和车序，局部调整上游工序及吊运时刻以缩短重包等待。
# 参数：day 为日期参照，bound 为工序可推迟秒数，seconds 为搜索时限，top 为目标等待比例，
#       neighbours 为纳入的同机邻炉数，output 为输出目录，plan_input 为原计划，source 为已验收班表目录。
# 返回：原方案和局部方案的指标与逐项变动。
def optimize(day, bound, seconds, top, neighbours, output, plan_input, source):
    """Read one v2 scenario, solve the local CP-SAT retiming model, audit and save."""
    src = source
    nominal, production, site, old = (read(p) for p in (
        plan_input, src / "production.json", src / "site.json", src / "dispatch.json"))
    branch, heavy, returns, feeds = system(nominal, production, site)
    if branch["anchor"] != day:
        raise ValueError("日期参照必须与所读班表一致")
    assert verify_saved(site, heavy, returns, feeds, src / "dispatch.json")["missing"] == 0
    epoch = datetime.fromisoformat(site["origin"])
    tick = lambda value: int((datetime.fromisoformat(value) - epoch).total_seconds())
    stamp = lambda value: (epoch + timedelta(seconds=value)).isoformat(sep=" ")
    jobs = {row["name"]: row for row in old["movement_tasks"]}
    stages = {(o["source_row"], o["stage"]): o for o in production["operations"]}
    original = {key: tick(op["start"]) for key, op in stages.items()}
    waits = {k: tick(t["due"]) - tick(t["ready"]) - t["motion_seconds"]
             for k, t in jobs.items() if t["kind"] == "loaded"}
    ranked = sorted(waits, key=lambda k: (-waits[k], k))
    focus = set(ranked[:ceil(len(ranked) * top)])
    hot = {jobs[k]["row"] for k in focus}
    machine = defaultdict(list)
    for key, op in stages.items():
        machine[op["equipment"]].append(key)
    if neighbours:
        seeds = set(hot)
        for keys in machine.values():
            ordered = sorted(keys, key=original.__getitem__)
            if ordered[0][1] == "CC":
                continue
            for i, key in enumerate(ordered):
                if key[0] in seeds:
                    hot.update(r for r, _ in ordered[max(0, i - neighbours):i + neighbours + 1])
    model = cp_model.CpModel()

    # 作用：创建有边界的时刻变量并添加初值提示。
    # 参数：lo、hi 为边界，hint 为原时刻，name 为变量名。返回：整数变量。
    def variable(lo, hi, hint, name):
        var = model.new_int_var(lo, hi, name)
        model.add_hint(var, hint)
        return var

    starts = {key: variable(t, t + bound, t, f"start_{key}") if key[0] in hot and key[1] != "CC" else t
              for key, t in original.items()}
    finish = {key: starts[key] + o["duration_seconds"] for key, o in stages.items()}
    for keys in machine.values():
        for one, two in pairwise(sorted(keys, key=original.__getitem__)):
            model.add(finish[one] <= starts[two])

    reservations = defaultdict(list)
    position = site["points"]
    fleet = site["order"]
    gaps = list(accumulate(site["gaps"], initial=0))
    anchors = [[(0, x - g, 0, False, 0)] for x, g in zip(site["initial"], gaps)]
    times, move_penalty, heavy_wait, finish_for_leg = {}, [], {}, {}
    hold = site["ferry_hold_seconds"]
    model_reserves = production["network_adjustment"]["verified_transfer_reserves_seconds"]
    reserves = {f'{x["source_row"]}:{x["from_stage"]}->{x["to_stage"]}': value
                for x, value in zip(production["handover_windows"], model_reserves, strict=True)}

    # 作用：登记候选工位预约并保留原方案区间。
    # 参数：resource 为工位，a、b 为候选端点，old_a、old_b 为原端点。返回：无。
    def reserve(resource, a, b, old_a, old_b):
        if resource:
            reservations[resource].append((a, b, old_a, old_b))

    # Use the complete v2 job sequence, fixing tasks of all other heats and all casting returns.
    for name, job in jobs.items():
        row, kind = job["row"], job["kind"]
        original_pickup, original_drop = tick(job["pickup"]), tick(job["arrival"])
        a0, b0 = tick(job["ready"]), tick(job["due"])
        active = row in hot and kind in ("loaded", "empty_to_bof")
        p = variable(max(0, original_pickup - bound), original_pickup + bound,
                     original_pickup, f"pickup_{name}") if active else original_pickup
        z = p + (original_drop - original_pickup)
        times[name] = (p, z)
        if active:
            shift = variable(0, bound, 0, f"lift_change_{name}")
            model.add_abs_equality(shift, p - original_pickup)
            move_penalty.append(shift)
        car = fleet.index(job["crane_id"])
        anchors[car].extend(((original_pickup, position[job["origin"]] - gaps[car], p, active, 2),
                             (original_drop, position[job["destination"]] - gaps[car], z, active, 1)))
        if kind == "loaded":
            one, two = name.split(":", 1)[1].split("->")
            a, b = finish[row, one], starts[row, two]
            model.add(p >= a)
            model.add(z <= b)
            model.add(b - a >= reserves[name])
            w = b - a - job["motion_seconds"]
            model.add(w <= waits[name])
            heavy_wait[name] = w
            finish_for_leg[name] = (a, b)
            reserve(job["source"], a, p, a0, original_pickup)
            reserve(job["receiver"], z, b, original_drop, b0)
        elif kind == "empty_to_bof":
            b = starts[row, "BOF"]
            model.add(p >= b - stages[row, "BOF"]["duration_seconds"])
            model.add(z <= b)
            model.add(p >= hold)
            reserve(job["origin"], p - hold, p, original_pickup - hold, original_pickup)
            reserve(job["receiver"], z, b, original_drop, b0)
        elif kind == "empty_to_slag":
            reserve(job["source"], a0, original_pickup, a0, original_pickup)
            slag_next = tick(jobs[f"{row}:SLAG->FERRY"]["pickup"])
            reserve("SLAG", original_drop, slag_next, original_drop, slag_next)
        else:
            reserve(job["destination"], original_drop, original_drop + hold, original_drop, original_drop + hold)

    for car in anchors:
        car.sort(key=lambda v: (v[0], v[4]))
        for a, b in pairwise(car):
            if a[3] or b[3]:
                model.add(b[2] - a[2] >= abs(b[1] - a[1]))
    # Shifted coordinates absorb safety gaps. Incompatible anchor positions cannot occur too close in time.
    # Keep the original order of every such pair, including static anchors during a lift.
    range_limit = 2 * bound + site["bounds"][1] - site["bounds"][0]
    pair_constraints = 0
    for left in range(len(anchors) - 1):
        for right in range(left + 1, len(anchors)):
            east, west = anchors[right], anchors[left]
            for current, others, swap in (([a for a in west if a[3]], east, False),
                                          ([a for a in east if a[3]], [a for a in west if not a[3]], True)):
                clocks = [a[0] for a in others]
                for a in current:
                    lo, hi = bisect_left(clocks, a[0] - range_limit), bisect_right(clocks, a[0] + range_limit)
                    for b in others[lo:hi]:
                        w, e = (b, a) if swap else (a, b)
                        separation = w[1] - e[1]
                        shift_range = bound * (1 + int(b[3]))
                        if separation <= 0 or abs(w[0] - e[0]) >= shift_range + separation:
                            continue
                        first, second = (w, e) if w[0] <= e[0] else (e, w)
                        model.add(second[2] - first[2] >= separation)
                        pair_constraints += 1

    for resource, entries in reservations.items():
        if all(isinstance(a, int) and isinstance(b, int) for a, b, _, _ in entries):
            continue
        intervals = []
        for i, (a, b, lo, hi) in enumerate(entries):
            if isinstance(a, int) and isinstance(b, int):
                if b > a:
                    intervals.append(model.new_fixed_size_interval_var(a, b - a, f"{resource}_{i}"))
            else:
                length = variable(0, hi - lo + 2 * bound, hi - lo, f"length_{resource}_{i}")
                intervals.append(model.new_interval_var(a, length, b, f"{resource}_{i}"))
        model.add_cumulative(intervals, [1] * len(intervals), site["buffer_capacities"].get(resource, 1))

    penalty = [var - original[key] for key, var in starts.items() if not isinstance(var, int)] + move_penalty
    score = sum((3 if name in focus else 1) * w for name, w in heavy_wait.items()
                if not isinstance(w, int))
    cost = (bound * len(penalty) + 1) * score + sum(penalty)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = seconds
    solver.parameters.num_search_workers = 4
    if neighbours:
        longest = variable(0, max(waits.values()), max(waits.values()), "longest_wait")
        model.add_max_equality(longest, list(heavy_wait.values()))
        model.minimize(longest)
        status = solver.solve(model)
        if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            print(day, "tail phase", solver.status_name(status), flush=True)
            return None
        print(day, "longest wait phase", solver.value(longest), solver.status_name(status), flush=True)
        model.add(longest <= solver.value(longest))
    model.minimize(cost)
    status = solver.solve(model)
    print(day, "solve", solver.status_name(status), "rail pair constraints", pair_constraints, flush=True)
    if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        return None

    new = deepcopy(production)
    new["dispatch_origin"] = site["origin"]
    changes = []
    for op in new["operations"]:
        key = op["source_row"], op["stage"]
        t = solver.value(starts[key])
        delta = t - original[key]
        if delta:
            changes.append({"row": key[0], "stage": key[1], "heat": op["heat_id"], "equipment": op["equipment"],
                            "old_start": op["start"], "new_start": stamp(t), "change_seconds": delta})
            op.update(start=stamp(t), end=stamp(t + op["duration_seconds"]),
                      ordinary_shift_seconds=op["ordinary_shift_seconds"] + delta)
    for leg in new["handover_windows"]:
        name = f'{leg["source_row"]}:{leg["from_stage"]}->{leg["to_stage"]}'
        a, b = [solver.value(v) for v in finish_for_leg[name]]
        leg.update(upstream_finished=stamp(a), downstream_starts=stamp(b), candidate_window_seconds=b - a)
    new["network_adjustment"]["queue_retiming"] = {"limit_seconds": bound, "selected_fraction": top,
                                                  "adjacent_machine_neighbours": neighbours}
    new["network_adjustment"]["changed_operations_since_prior_plan"] = len(changes)
    all_shifts = [abs(op["ordinary_shift_seconds"]) for op in new["operations"]]
    new["optimization"].update(status="LOCALLY_RETIMED_" + solver.status_name(status),
                               ordinary_shift_seconds=sum(all_shifts),
                               ordinary_changed_operations=sum(bool(x) for x in all_shifts),
                               maximum_operation_shift_seconds=max(all_shifts))
    branch, new_heavy, back, supply = system(nominal, new, site)
    state, choices = Reservations(site), {}

    # 作用：用求解后的时刻还原一段吊运。参数：job 为任务。返回：带原车和路线的吊运。
    def lift(job):
        a, b = [solver.value(v) for v in times[job.name]]
        row = jobs[job.name]
        return Lift(job.name, fleet.index(row["crane_id"]), row["origin"], row["destination"], a, b)

    for job in new_heavy:
        state.add(job, lift(job))
    for one, two in back:
        a, b = lift(one), lift(two)
        state.add(one, a)
        state.add(two, b, hold_from=a.arrival, destination_hold=hold)
        state.resources["SLAG"] = [(x, y, one.name if k == two.name else k)
                                   for x, y, k in state.resources["SLAG"]]
    for options in supply:
        job = next(job for job in options if jobs[job.name]["origin"] == job.origin)
        choices[job.name] = job
        state.add(job, lift(job), departure_hold=hold)
    trace = state.trace()
    result = metrics(site, new_heavy, back, supply, state, choices, trace)
    final = emit(site, new_heavy, back, supply, (state, choices, trace, result, {}))
    output.mkdir(parents=True, exist_ok=False)
    for key, doc in (("production", new), ("site", site), ("dispatch", final)):
        write_json(output / (key + ".json"), doc)
    replay = verify_saved(site, new_heavy, back, supply, output / "dispatch.json")
    days = audit_days(nominal, branch, new, final)
    after = {name: solver.value(w) for name, w in heavy_wait.items()}
    assert all(after[k] <= waits[k] for k in waits)

    # 作用：汇总重包等待。参数：values 为等待秒数。返回：总量、P95 和最大值。
    def stats(values):
        return {"total_seconds": sum(values), "p95_seconds": quantile(values, .95),
                "maximum_seconds": max(values)}

    worst = [{"task": k, "heat": jobs[k]["heat"], "before_seconds": waits[k], "after_seconds": after[k]}
             for k in ranked[:20]]
    report = {
        "calendar": branch, "solver_status": solver.status_name(status), "selected_heats": len(hot),
        "selected_legs": len(focus), "shift_limit_seconds": bound, "machine_neighbours": neighbours,
        "changed_operations": changes,
        "changed_lift_times": sum(solver.value(p) != tick(jobs[j]["pickup"]) for j, (p, _) in times.items()),
        "before": stats(waits.values()), "after": stats(after.values()), "original_worst_legs": worst,
        "before_loaded_wait_by_location": {key: old["metrics"][key].get("loaded", 0) for key in
                                           ("wait_seconds_by_kind", "receiving_wait_seconds_by_kind")},
        "after_loaded_wait_by_location": {key: result[key].get("loaded", 0) for key in
                                          ("wait_seconds_by_kind", "receiving_wait_seconds_by_kind")},
        "before_empty_motion_seconds": old["metrics"]["empty_motion_seconds"],
        "after_empty_motion_seconds": result["empty_motion_seconds"], "dates": days, "replay": replay,
    }
    write_json(output / "summary.json", report)
    print(day, len(changes), report["before"], report["after"], replay, flush=True)
    return report


# 作用：解析长等待试算选项并运行。参数：由命令行提供。返回：无，写出排程和摘要。
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", choices=("2026-09-27", "2026-09-28"))
    parser.add_argument("--bound", type=int, default=3600)
    parser.add_argument("--seconds", type=float, default=20)
    parser.add_argument("--top", type=float, default=.05)
    parser.add_argument("--neighbours", type=int, default=0)
    parser.add_argument("--plan-input", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True, help="已回放的班表目录")
    parser.add_argument("--output", type=Path, required=True, help="新结果目录")
    args = parser.parse_args()
    if not 0 < args.top <= 1 or args.bound <= 0 or args.seconds <= 0 or args.neighbours < 0:
        parser.error("Set a positive bound, runtime and target fraction")
    if args.output.resolve() == args.source.resolve() or args.output.exists():
        parser.error("结果目录须为尚不存在的目录")
    optimize(args.day, args.bound, args.seconds, args.top, args.neighbours, args.output, args.plan_input, args.source)


if __name__ == "__main__":
    main()
