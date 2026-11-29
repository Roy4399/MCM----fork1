import unittest
from types import SimpleNamespace

from model.evaluation.audit import casting_gaps


class CastingGapTests(unittest.TestCase):
    # 作用：区分计划空档、供包晚到和虽晚到但未影响接续三种情况。
    # 参数：self 为测试实例。
    # 返回：无；空档被错算时触发断言。
    def test_wait_is_attributed_only_after_plan_and_predecessor(self):
        first = SimpleNamespace(key="A", cast="CC1", cast_sequence=1, cast_time=10.)
        second = SimpleNamespace(key="B", cast="CC1", cast_sequence=2, cast_prev="A", due=20.)
        state = SimpleNamespace(jobs={"A": first}, casts={}, drop={})
        for prev_end, drop, start, expected in (
            (10., 18., 20., ([10.], [0.])),
            (10., 23., 23., ([13.], [3.])),
            (25., 23., 25., ([0.], [0.])),
        ):
            with self.subTest(prev_end=prev_end, drop=drop):
                state.casts = {"A": prev_end - first.cast_time, "B": start}
                state.drop = {"B": drop}
                self.assertEqual(casting_gaps(state, [second]), expected)

    # 作用：换浇次或缺少相邻炉记录时，不把两炉之间的空档计入。
    # 参数：self 为测试实例。
    # 返回：无；非相邻接续被计入时触发断言。
    def test_sequence_jump_is_not_a_linked_handoff(self):
        first = SimpleNamespace(key="A", cast="CC1", cast_sequence=1)
        second = SimpleNamespace(key="B", cast="CC1", cast_sequence=3, cast_prev="A")
        state = SimpleNamespace(jobs={"A": first})
        self.assertEqual(casting_gaps(state, [second]), ([], []))
