"""共享时空图上的两阶段最优化，CP-SAT 与 HiGHS 共用约束和回放。"""
from collections import defaultdict
from dataclasses import replace
from time import monotonic
from model.problem import Lift, Result, validate
from model.audit import audit


# 作用：用 CP-SAT 解当前二元线性阶段。
# 参数：rows、lower、upper 为约束行与上下界，cost 为目标系数，size 为变量数，remaining 为剩余秒数。
# 返回：求解状态、选中变量下标和最优证明标志。
def _cp_sat(rows, lower, upper, cost, size, remaining):
    from ortools.sat.python import cp_model

    model = cp_model.CpModel()
    variables = [model.new_bool_var(f"x{i}") for i in range(size)]
    for terms, lo, hi in zip(rows, lower, upper, strict=True):
        expr = cp_model.LinearExpr.weighted_sum(
            [variables[i] for i, _ in terms], [c for _, c in terms])
        if lo == hi:
            model.add(expr == lo)
        else:
            if lo is not None:
                model.add(expr >= lo)
            if hi is not None:
                model.add(expr <= hi)
    model.minimize(cp_model.LinearExpr.weighted_sum(
        [variables[i] for i in cost], list(cost.values())))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = remaining
    solver.parameters.num_search_workers = 4
    status = solver.solve(model)
    if status == cp_model.MODEL_INVALID:
        raise ValueError(model.validate())
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return "infeasible" if status == cp_model.INFEASIBLE else "unknown", set(), False
    return "feasible", {i for i, var in enumerate(variables) if solver.value(var)}, status == cp_model.OPTIMAL


# 作用：用 HiGHS 解相同的二元线性阶段。
# 参数：rows、lower、upper 为约束行与上下界，cost 为目标系数，size 为变量数，remaining 为剩余秒数。
# 返回：求解状态、选中变量下标和最优证明标志。
def _highs(rows, lower, upper, cost, size, remaining):
    import numpy as np
    from scipy.optimize import Bounds, LinearConstraint, milp
    from scipy.sparse import coo_matrix

    entries = [(row, col, value) for row, terms in enumerate(rows) for col, value in terms]
    rr, cc, values = zip(*entries) if entries else ([], [], [])
    matrix = coo_matrix((values, (rr, cc)), shape=(len(rows), size)).tocsr()
    objective = np.zeros(size)
    for i, value in cost.items():
        objective[i] = value
    lo = [-np.inf if value is None else value for value in lower]
    hi = [np.inf if value is None else value for value in upper]
    sol = milp(objective, integrality=np.ones(size), bounds=Bounds(0, 1),
               constraints=LinearConstraint(matrix, lo, hi),
               options={"time_limit": remaining, "mip_rel_gap": 0.0})
    if sol.x is None:
        return "infeasible" if sol.status == 2 else "unknown", set(), False
    return "feasible", {i for i, value in enumerate(sol.x) if value > .5}, sol.status == 0


# 作用：解共享时空图上的两阶段约束模型。
# 参数：p 为完整计划，seconds 为两阶段共用秒数，backend 为求解后端。
# 返回：经回放的 Result，optimal 表示两阶段均已证明最优。
def joint(p, seconds=10, *, backend="highs"):
    backends = {"cp_sat": _cp_sat, "highs": _highs}
    if backend not in backends:
        raise ValueError(f"未知求解后端 {backend}")
    engine = backends[backend]
    deadline = monotonic()+seconds
    validate(p)
    tr = p.track
    nodes = [sorted(set(tr.parking) | {x} | {z for edge in edges for z in edge})
             for edges,x in zip(tr.edges,tr.initial)]
    arcs, candidates = {}, {}
    incoming, outgoing = defaultdict(list), defaultdict(list)
    moves, waits = {}, {}
    for k,points in enumerate(nodes):
        for h in range(p.horizon):
            for x in points:
                for y in (x-1,x,x+1):
                    if (x,y) not in tr.edges[k] and not (x == y and x in tr.parking):
                        continue
                    idx = len(arcs)
                    arcs[k,h,x,y] = idx
                    incoming[k,h+1,y].append(idx)
                    outgoing[k,h,x].append(idx)
                    moves[idx] = int(x != y)
    rows,lower,upper = [],[],[]

    # 作用：加入一行线性约束。输入：terms 为(变量列,系数)，lo/hi 为上下界。返回：无。
    def constrain(terms, lo, hi):
        rows.append(list(terms))
        lower.append(lo)
        upper.append(hi)

    for k,points in enumerate(nodes):
        for h in range(p.horizon):
            for x in points:
                rhs = int(h == 0 and x == tr.initial[k])
                constrain([(i,1) for i in outgoing[k,h,x]]+[(i,-1) for i in incoming[k,h,x]],rhs,rhs)
    for k,gap in enumerate(tr.gaps):
        for h in range(1,p.horizon+1):
            constrain([(i,sign*x) for car,sign in ((k,-1),(k+1,1))
                       for x in nodes[car] for i in incoming[car,h,x]],gap,None)

    by_task, busy, occupancy = defaultdict(list),defaultdict(list),defaultdict(list)
    for t in p.tasks:
        length = abs(t.dst-t.src)
        step = 1 if t.dst > t.src else -1
        last = min(t.due-length,t.latest_pick if t.latest_pick is not None else t.due)
        for k in set(t.cars):
            if any((x,x+step) not in tr.edges[k] for x in range(t.src,t.dst,step)):
                continue
            for s in range(t.ready,last+1):
                v = Lift(t.name,k,s,s+length)
                idx = len(arcs)+len(candidates)
                candidates[v] = idx
                by_task[t.name].append((v,idx))
                waits[idx] = s-t.ready
                for offset,x in enumerate(range(t.src,t.dst,step)):
                    constrain([(idx,1),(arcs[k,s+offset,x,x+step],-1)],None,0)
                    busy[k,s+offset].append(idx)
                for resource,a,b in ((t.source,t.upstream,s+t.release_lag),(t.receiver,v.end,t.downstream)):
                    if resource is not None:
                        for h in range(a,b):
                            occupancy[resource,h].append(idx)
        if not by_task[t.name]:
            return Result("infeasible")
        constrain([(i,1) for _,i in by_task[t.name]],1,1)
    for t in p.tasks:
        for parent,lag in t.parents:
            constrain([(i,v.start) for v,i in by_task[t.name]]+
                      [(i,-v.end) for v,i in by_task[parent]],lag,None)
    for indices in busy.values():
        constrain([(i,1) for i in indices],None,1)
    for (key,h),indices in occupancy.items():
        reserved = sum(r == key and a <= h < b for r,a,b in p.bookings)
        constrain([(i,1) for i in indices],None,p.caps[key]-reserved)
    n = len(arcs)+len(candidates)
    if not n:
        if p.horizon:
            return Result("infeasible")
        return Result("optimal",(),(tr.initial,),0,0)

    # 作用：解当前阶段并解码轨迹。输入：cost 为目标系数映射。返回：(状态及可行解, 是否已证明该阶段最优)。
    def stage(cost):
        remaining = deadline-monotonic()
        if remaining <= 0:
            return Result("unknown"),False
        status, selected, proven = engine(rows, lower, upper, cost, n, remaining)
        if status != "feasible":
            return Result(status), False
        lifts = tuple(v for v,i in candidates.items() if i in selected)
        frames = [list(tr.initial) for _ in range(p.horizon+1)]
        for (k,h,x,y),i in arcs.items():
            if i in selected:
                frames[h+1][k] = y
        result = Result("feasible",lifts,tuple(map(tuple,frames)),
                        sum(value for i,value in waits.items() if i in selected),
                        sum(value for i,value in moves.items() if i in selected))
        audit(p,result)
        return result,proven

    first, proven = stage(waits)
    if not first.frames:
        return first
    constrain(waits.items(),first.wait if proven else None,first.wait)
    second, refined = stage(moves)
    if not second.frames:
        return first
    incumbent = min((first,second),key=lambda r:(r.wait,r.movement))
    return replace(incumbent,status="optimal" if proven and refined else "feasible")
