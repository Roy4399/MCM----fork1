import unittest
from dataclasses import replace

from model.domain.types import Case, Crane, Task, Trip
from model.experiments.cases import rail_case, repair_case
from model.motion.rail import safe
from model.recovery.conflict_cp import conflict_at, solve_conflict_cp
from model.recovery.rolling import recover
from model.recovery.solver import solve


class ConflictCPTests(unittest.TestCase):
    # 作用：与旧算法对照原有四个算例，检查名次、工艺约束和锁定任务。输入：self 测试实例。返回：无。
    def test_hand_cases_match_legacy(self):
        for case in (repair_case(),repair_case(15),repair_case(short_slot=True),
                     repair_case(dependent=True)):
            active={"A","B"}
            old=solve(case,"cps",active)
            new=solve_conflict_cp(case,active)
            self.assertEqual(old["score"],new["score"])
            self.assertEqual(next(t.start for t in new["trips"] if t.task=="C"),35)
        locked_order=solve_conflict_cp(repair_case(),active,k=0)
        self.assertEqual(locked_order["trips"][0].task,"A")

    # 作用：检验两端安全而中途干涉也能定位；输入：self 测试实例。返回：无。
    def test_interior_collision_witness(self):
        cranes=(Crane("L",0,450),Crane("R",2,450))
        case=Case((),cranes,horizon=2,gap=1)
        trip=Trip("sample","R",0,2,((0,2,2,-3,3),),0)
        self.assertEqual(conflict_at(case,(trip,)),("L","R",1.0))
        self.assertFalse(safe(cranes,(trip,),0,2,1))

    # 作用：验证确实学习冲突且输出完整、合规，整表与局部剪枝得到同样的评分。输入：self。返回：无。
    def test_local_and_global_cuts(self):
        case=rail_case()
        active={"A","B","C","D"}
        old=solve(case,"cps",active)
        whole=solve_conflict_cp(case,active,cut="global")
        local=solve_conflict_cp(case,active,cut="local")
        self.assertEqual(old["score"],whole["score"])
        self.assertEqual(old["score"],local["score"])
        self.assertGreater(local["cuts"],0)
        self.assertLess(local["max_cut_terms"],whole["max_cut_terms"])
        self.assertTrue(safe(case.cranes,local["trips"],0,case.horizon,case.gap))

    # 作用：检查停机重叠按并集算、送达可以恰逢复工、超重拒绝。输入：self。返回：无。
    def test_capacity_and_weight(self):
        base=repair_case()
        task=replace(base.tasks[1],station="LF",dwell=4)
        case=replace(base,tasks=(task,),outages=(("LF",10,14),("LF",12,16)))
        self.assertEqual(solve_conflict_cp(case,{"B"})["trips"][0].end,16)
        case=replace(case,tasks=(replace(task,dwell=0),))
        self.assertEqual(solve_conflict_cp(case,{"B"})["trips"][0].end,16)
        case=replace(case,tasks=(replace(task,weight=500),))
        self.assertIsNone(solve_conflict_cp(case,{"B"})["score"])

    # 作用：检验永远无法越过邻车的路线无可行解。输入：self。返回：无。
    def test_stationary_crane_blocks_route(self):
        cranes=(Crane("L",0,450),Crane("R",4,450))
        task=Task("A",0,0,8,"L",0,4,0,("L",))
        case=Case((task,),cranes,horizon=8,gap=1)
        result=solve_conflict_cp(case,{"A"})
        self.assertEqual(result["status"],"infeasible")
        self.assertGreater(result["cuts"],0)
        self.assertFalse(result["trips"])

    # 作用：校验起吊按整数分钟，但允许按非整数时刻空钩出发。输入：self。返回：无。
    def test_fractional_move_keeps_existing_score(self):
        crane=Crane("L",0,450,loaded_speed=2,empty_speed=2)
        jobs=(Task("a",2,2,10,"L",1.5,3.5,0,("L",)),
              Task("b",7,6,11,"L",4,2,0,("L",),parents=("a",)))
        case=Case(jobs,(crane,),horizon=11)
        active={"a","b"}
        self.assertEqual(solve(case,"cps",active)["score"],solve_conflict_cp(case,active)["score"])

    # 作用：验证原入口可切换后端且扩窗后保住锁定任务。输入：self。返回：无。
    def test_recover_optional_backend(self):
        case=repair_case(15,dependent=True)
        result=recover(case,{"A":15},"fixed",width=1,backend="conflict_cp")
        self.assertEqual(result["expansions"],1)
        self.assertEqual(result["trips"][-1].start,35)
        self.assertIsNotNone(result["score"])

    # 作用：验证限时没找到班表不会被当作无解。输入：self 测试实例。返回：无。
    def test_timeout_is_distinct_from_infeasible(self):
        result=solve_conflict_cp(rail_case(),{"A","B","C","D"},seconds=1e-12)
        self.assertEqual(result["status"],"timeout")
        self.assertIsNone(result["score"])


if __name__=="__main__":
    unittest.main()
