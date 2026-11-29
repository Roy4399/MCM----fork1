from dataclasses import replace
from math import isfinite
from time import perf_counter
from model.propagation.window import affected
from model.recovery.solver import solve


# 作用：处理就绪更新，保护窗口外预约，必要时扩窗。输入：case 快照，updates 就绪更新，mode 窗口规则，width 固定窗长度，backend 求解后端，seconds 时限。返回：派工结果和窗口统计。
def recover(case,updates,mode='graph',width=10,*,backend='legacy',seconds=3):
    if mode not in ('fixed','graph','no_neighbor'):
        raise ValueError(mode)
    if not set(updates)<={t.name for t in case.tasks}:
        raise ValueError('未知任务')
    if backend not in ('legacy','conflict_cp') or not isfinite(seconds) or seconds<=0:
        raise ValueError('未知求解后端或非法时限')
    if backend=='conflict_cp':
        from model.recovery.conflict_cp import solve_conflict_cp
    deadline=perf_counter()+seconds
    current=replace(case,tasks=tuple(replace(t,ready=updates.get(t.name,t.ready)) for t in case.tasks))
    active=({t.name for t in current.tasks if t.original<case.now+width} if mode=='fixed'
            else affected(current,neighbors=mode=='graph'))
    active.update(updates)
    active -= {t.name for t in current.tasks if t.locked}
    count=len(active)
    # 作用：在选定窗口内调用后端。输入：names 可调任务集合。返回：求解结果。
    def search(names):
        if backend=='legacy':
            return solve(current,'cps',names,seconds=seconds)
        remaining=deadline-perf_counter()
        if remaining<=0:
            return dict(trips=(),score=None,status='timeout',cuts=0,candidates=0,max_cut_terms=0)
        return solve_conflict_cp(current,names,seconds=remaining)
    result=search(active)
    expansions=0
    if result['score'] is None:
        expanded={t.name for t in current.tasks if not t.locked}
        if expanded!=active and (backend=='legacy' or deadline>perf_counter()):
            expansions=1
            active=expanded
            first=result
            result=search(active)
            if backend=='conflict_cp':
                for metric in ('cuts','candidates'):
                    result[metric]+=first[metric]
                result['max_cut_terms']=max(result['max_cut_terms'],first['max_cut_terms'])
    return dict(result,initial_count=count,final_count=len(active),expansions=expansions)
