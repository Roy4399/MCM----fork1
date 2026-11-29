"""Fixed-vehicle CPS repair by CP-SAT and certified local trajectory cuts."""
from collections import defaultdict
from math import ceil, floor, isfinite
from time import perf_counter

from ortools.sat.python import cp_model

from model.domain.types import Trip
from model.motion.rail import move, safe, state
from model.recovery.solver import score

EPS = 1e-8
MOTION_SCALE = 1_000_000


# 作用：定位各相邻车第一个不足间距的连续轨迹检查点。
# 输入：case 现场快照；trips 完整候选班表。返回：(左车名，右车名，冲突时刻) 或 None。
def conflict_at(case, trips):
    paths = {c.name: [] for c in case.cranes}
    for trip in trips:
        paths[trip.crane].extend(trip.motion)
    for path in paths.values():
        path.sort()
    for left, right in zip(case.cranes, case.cranes[1:]):
        lp, rp = paths[left.name], paths[right.name]
        cuts = sorted({case.now, case.horizon, *(t for part in lp+rp for t in part[:2])})
        for lo, hi in zip(cuts, cuts[1:]):
            mid = (lo+hi)/2
            x, u, a = state(lp, left.position, mid)
            y, v, b = state(rp, right.position, mid)
            probes = [lo-mid, hi-mid]
            if abs(b-a) > 1e-10:
                stationary = (u-v)/(b-a)
                if probes[0] < stationary < probes[1]:
                    probes.append(stationary)
            for q in probes:
                if y-x+(v-u)*q+(b-a)*q*q/2 < case.gap-EPS:
                    return left.name, right.name, mid+q
    return None


# 作用：构造保证不重叠的停机区间；同一工位的重叠停机取并集。
# 输入：outages 为(工位、开始、结束)迭代对象。返回：工位对应的不重叠区间列表。
def outage_union(outages):
    by_station = defaultdict(list)
    for station, start, end in sorted(outages):
        if not isinstance(start, int) or not isinstance(end, int) or end < start:
            raise ValueError("停机区间须为有效整数分钟")
        if start == end:
            continue
        rows = by_station[station]
        if rows and start <= rows[-1][1]:
            rows[-1] = (rows[-1][0], max(rows[-1][1], end))
        else:
            rows.append((start, end))
    return by_station


class Master:
    # 作用：建立车号固定的小窗口模型。输入：case 现场快照、active 可改任务、k 名次偏移界。
    # 返回：无；记录任务时刻、同车接续、空驶出发变量及优化目标。
    def __init__(self, case, active, k):
        self.case = case
        self.model = m = cp_model.CpModel()
        self.tasks = tasks = {t.name:t for t in case.tasks}
        self.initial = {c.name:c for c in case.cranes}
        self.queues = {c.name:[] for c in case.cranes}
        self.s, self.end, self.d, self.jit = {}, {}, {}, {}
        self.loaded, self.arcs, self.equalities, self.bounds = {}, {}, {}, {}
        self.plan_ok = True
        if (len(tasks) != len(case.tasks) or len(self.initial) != len(case.cranes)
                or not active <= tasks.keys() or not isinstance(k, int) or k < 0
                or not isinstance(case.now, int) or not isinstance(case.horizon, int)
                or case.horizon < case.now or not isfinite(case.gap) or case.gap < 0):
            raise ValueError("重复编号、未知任务或时间窗、名次界、车距无效")
        for c in case.cranes:
            if not all(isfinite(x) for x in (c.position,c.capacity,c.empty_speed,c.loaded_speed,c.acceleration)):
                raise ValueError("车辆参数必须有限")
        if any(r.position-l.position < case.gap-EPS for l,r in zip(case.cranes,case.cranes[1:])):
            self.plan_ok = False
            return
        fixed = {t.name for t in case.tasks if t.locked or t.name not in active}
        late, shift, empty = [], [], []
        empty_bound = defaultdict(int)
        late_bound, shift_bound = 0, 0
        stations, instant = defaultdict(list), defaultdict(list)
        for t in sorted(case.tasks, key=lambda t:t.original):
            j = t.name
            if t.crane not in self.initial or not set(t.parents) <= tasks.keys():
                raise ValueError("任务引用了不存在的行车或前驱")
            if (not all(isinstance(x, int) for x in (t.ready,t.original,t.due,t.service,t.dwell))
                    or min(t.service,t.dwell)<0 or not all(isfinite(x) for x in (t.origin,t.destination,t.weight))):
                raise ValueError("任务时间须为整数分钟，作业与占用时长不能为负")
            c = self.initial[t.crane]
            if c.name not in t.eligible or t.weight > c.capacity:
                self.plan_ok = False
                return
            self.queues[c.name].append(j)
            path, duration = move(t.origin,t.destination,c.loaded_speed,c.acceleration,0)
            self.loaded[j] = path, duration
            length = ceil(duration-1e-9)+t.service
            lo, hi = max(case.now,t.ready), case.horizon-length
            if j in fixed:
                lo, hi = max(lo,t.original), min(hi,t.original)
            if lo > hi:
                self.plan_ok = False
                return
            self.s[j] = s = m.new_int_var(lo,hi,f"pick_{j}")
            self.end[j] = e = s+length
            self.d[j] = m.new_int_var(case.now,hi,f"launch_{j}")
            self.jit[j] = m.new_bool_var(f"just_in_time_{j}")
            # 正常空驶按整数分钟发车；非整数行程还可贴着起吊时刻到位。
            m.add(self.d[j]==s).only_enforce_if(self.jit[j])
            bound = max(0,hi+length-t.due)
            late_bound += bound
            l = m.new_int_var(0,bound,f"late_{j}")
            m.add_max_equality(l,[0,e-t.due])
            late.append(l)
            bound = max(abs(lo-t.original),abs(hi-t.original))
            shift_bound += bound
            z = m.new_int_var(0,bound,f"shift_{j}")
            m.add_abs_equality(z,s-t.original)
            shift.append(z)
            if t.station and t.dwell:
                stations[t.station].append((e,t.dwell,m.new_fixed_size_interval_var(e,t.dwell,f"station_{j}")))
            elif t.station:
                instant[t.station].append(j)
        for j,t in tasks.items():
            for parent in t.parents:
                m.add(self.s[j]>=self.end[parent])
        for station, spans in outage_union(case.outages).items():
            for a,b in spans:
                stations[station].append((a,b-a,m.new_fixed_size_interval_var(a,b-a,f"outage_{station}_{a}")))
        for station, bookings in stations.items():
            m.add_no_overlap([interval for _,_,interval in bookings])
            for j in instant[station]:
                for a,l,_ in bookings:
                    before = m.new_bool_var(f"before_{j}")
                    m.add(self.end[j]<a).only_enforce_if(before)
                    m.add(self.end[j]>=a+l).only_enforce_if(~before)

        # 每车的虚拟起点为 None；以一条回到虚拟起点的回路代表一串任务。
        for name, queue in self.queues.items():
            if not queue:
                continue
            c = self.initial[name]
            ranks = {}
            for i,j in enumerate(queue):
                change = 0 if j in fixed else k
                ranks[j] = m.new_int_var(max(0,i-change),min(len(queue)-1,i+change),f"rank_{j}")
            node = {j:i for i,j in enumerate([None]+queue)}
            circuit = []
            for a in node:
                for b in node:
                    if a == b:
                        continue
                    on = m.new_bool_var(f"edge_{name}_{node[a]}_{node[b]}")
                    circuit.append((node[a],node[b],on))
                    if b is None:
                        m.add(ranks[a]==len(queue)-1).only_enforce_if(on)
                        self.arcs[name,a,b] = (on,(),0.)
                        continue
                    if a is None:
                        m.add(ranks[b]==0).only_enforce_if(on)
                    else:
                        m.add(ranks[b]==ranks[a]+1).only_enforce_if(on)
                    path, duration = move(c.position if a is None else tasks[a].destination,
                                          tasks[b].origin,c.empty_speed,c.acceleration,0)
                    self.arcs[name,a,b] = (on,path,duration)
                    available = case.now if a is None else self.end[a]
                    rounded = ceil(duration-1e-9)
                    m.add(self.s[b]>=available+rounded).only_enforce_if(on)
                    m.add(self.d[b]>=available).only_enforce_if([on,~self.jit[b]])
                    if path:
                        m.add(self.s[b]>=self.d[b]+rounded).only_enforce_if([on,~self.jit[b]])
                    else:
                        m.add(self.d[b]==available).only_enforce_if(on)
                    if abs(duration-round(duration))<1e-9:
                        m.add(self.jit[b]==0).only_enforce_if(on)
                    coeff = round(duration*MOTION_SCALE)
                    if coeff:
                        empty.append(coeff*on)
                        empty_bound[b] = max(empty_bound[b],coeff)
            m.add_circuit(circuit)

        # 次要目标的上界保证优先顺序不被加权改变；固定车号使载包行程为常数。
        w_move = shift_bound+1
        w_wait = (sum(empty_bound.values())+1)*w_move
        n, span = len(tasks), case.horizon-case.now
        w_late = (n*span+1)*w_wait
        if w_late*(late_bound+1) >= 2**62:
            raise ValueError("当前时间窗过大，不适用本局部模型的整数目标")
        pickups = sum(self.s[j]-case.now for j in tasks)
        m.minimize(w_late*sum(late)+w_wait*pickups+w_move*sum(empty)+sum(shift))

    # 作用：以布尔量表示一个确定的整数取值。输入：变量及值。返回：等价布尔量。
    def eq(self, var, value):
        pair = (var.index,value)
        if pair not in self.equalities:
            flag = self.model.new_bool_var(f"eq_{var.index}_{value}")
            self.model.add(var==value).only_enforce_if(flag)
            self.model.add(var!=value).only_enforce_if(~flag)
            self.equalities[pair] = flag
        return self.equalities[pair]

    # 作用：以布尔量表示整数变量不低于给定值。输入：变量及下界。返回：等价布尔量。
    def ge(self,var,value):
        key=(var.index,value)
        if key not in self.bounds:
            flag=self.model.new_bool_var(f"ge_{var.index}_{value}")
            self.model.add(var>=value).only_enforce_if(flag)
            self.model.add(var<value).only_enforce_if(~flag)
            self.bounds[key]=flag
        return self.bounds[key]

    # 作用：从 CP 结果恢复原程序认得的连续轨迹。输入：已求解的 solver。返回：trips 和每车局部定轨信息。
    def decode(self, solver):
        after = {(name,a):b for (name,a,b),(on,_,_) in self.arcs.items() if solver.boolean_value(on)}
        trips, chain = [], defaultdict(list)
        for name in self.queues:
            a, available = None,self.case.now
            while (b:=after.get((name,a))) is not None:
                on, path, travel = self.arcs[name,a,b]
                pickup = solver.value(self.s[b])
                launch = solver.value(self.d[b])
                just_in_time = solver.boolean_value(self.jit[b])
                depart = pickup-travel if just_in_time else launch
                loaded_path,arrival = move(self.tasks[b].origin,self.tasks[b].destination,
                                           self.initial[name].loaded_speed,self.initial[name].acceleration,pickup)
                end = solver.value(self.end[b])
                motion = tuple((x+depart,y+depart,z,v,acc) for x,y,z,v,acc in path)+loaded_path
                assert depart>=available-EPS and depart+travel<=pickup+EPS
                assert ceil(arrival-1e-9)+self.tasks[b].service==end
                tr = Trip(b,name,pickup,end,motion,travel+arrival-pickup)
                chain[name].append((available,tr,a,on,launch,just_in_time))
                trips.append(tr)
                a,available = b,end
        assert len(trips)==len(self.tasks)
        return tuple(sorted(trips,key=lambda t:(t.start,t.task))),chain

    # 作用：固定决定一台车在冲突时刻位置的局部取值。输入：车名、冲突时刻、已解链条。返回：布尔文字。
    def signature(self, name, time, chain):
        rows = chain[name]
        if not rows:
            return []
        for available,tr,parent,arc,launch,jit in rows:
            if available <= time <= tr.end:
                # 起吊以后直到交付，位置只由本单起吊时刻决定，前序可自由改变。
                j=tr.task
                if time>=tr.start:
                    return [self.eq(self.s[j],tr.start)]
                _,path,travel=self.arcs[name,parent,j]
                dep=tr.start-travel if jit else launch
                mode=self.jit[j] if jit else ~self.jit[j]
                if path and dep<=time<=dep+travel:
                    # 空驶途中只需固定同车接续和发车时刻。
                    return [arc,mode,self.eq(self.s[j],tr.start) if jit else self.eq(self.d[j],launch)]
                if time<dep:
                    # 停在上一落点：只要求上一单已经交付，本单仍未发车。
                    key,value,threshold=(self.s[j],tr.start,ceil(time+travel)) if jit else (self.d[j],launch,ceil(time))
                    launch_after=self.ge(key,threshold) if value>=threshold else self.eq(key,value)
                    before=[arc,mode,launch_after]
                    if parent is not None:
                        duration=ceil(self.loaded[parent][1]-1e-9)+self.tasks[parent].service
                        before.append(~self.ge(self.s[parent],floor(time)-duration+1))
                    return before
                # 空钩已到达、尚未起吊。固定空驶及仍未起吊即可。
                # JIT 理论上不产生这段空档，若落在浮点舍入边界则固定取值。
                if jit:
                    return [arc,mode,self.eq(self.s[j],tr.start)]
                return [arc,mode,self.eq(self.d[j],launch),self.ge(self.s[j],ceil(time))]
        tr = rows[-1][1]
        duration=tr.end-tr.start
        return [self.arcs[name,tr.task,None][0],~self.ge(self.s[tr.task],floor(time)-duration+1)]

    # 作用：为消融对照固定整张候选表。输入：每车已解链条。返回：整表的布尔文字。
    def full_signature(self, chain):
        return [term for rows in chain.values() for _,tr,_,arc,launch,jit in rows
                for term in [arc,self.eq(self.s[tr.task],tr.start),
                             self.jit[tr.task] if jit else ~self.jit[tr.task],
                             *([] if jit else [self.eq(self.d[tr.task],launch)])]]

# 作用：在旧车号、整数起吊及 CPS 名次界内搜索，发现冲突才补局部禁止条件。
# 输入：case 当前快照，active 可改任务，k 最大名次偏移，seconds 总时限，cut 范围。
# 返回：校验过的 trips、原评分 score、状态及冲突剪枝统计；超时无解时不宣称不可行。
def solve_conflict_cp(case, active, k=1, seconds=3, cut="local"):
    if not isfinite(seconds) or seconds<=0 or cut not in ("local","global"):
        raise ValueError("时限必须为正，且剪枝范围只能为 local 或 global")
    deadline=perf_counter()+seconds
    master=Master(case,set(active),k)
    result=dict(trips=(),score=None,status="infeasible",candidates=0,cuts=0,max_cut_terms=0)
    if not master.plan_ok:
        return result
    s=cp_model.CpSolver()
    s.parameters.num_search_workers=1
    while (remaining:=deadline-perf_counter())>0:
        s.parameters.max_time_in_seconds=remaining
        status=s.solve(master.model)
        if status==cp_model.INFEASIBLE:
            return result
        if status==cp_model.MODEL_INVALID:
            raise ValueError(master.model.validate())
        if status not in (cp_model.OPTIMAL,cp_model.FEASIBLE):
            break
        trips, chains=master.decode(s)
        result["candidates"]+=1
        witness=conflict_at(case,trips)
        if witness is None:
            # 最终仍调用既有的全轨迹检查器验收，未通过不交付。
            if not safe(case.cranes,trips,case.now,case.horizon,case.gap):
                raise AssertionError("冲突定位与原轨迹校验不一致")
            return dict(result,trips=trips,score=score(trips,master.tasks),status="feasible",
                        grid_objective_proven=status==cp_model.OPTIMAL)
        left,right,when=witness
        sig=(master.signature(left,when,chains)+master.signature(right,when,chains)
             if cut=="local" else master.full_signature(chains))
        master.model.add_bool_or([~term for term in sig])
        result["cuts"]+=1
        result["max_cut_terms"]=max(result["max_cut_terms"],len(sig))
    return dict(result,status="timeout")
