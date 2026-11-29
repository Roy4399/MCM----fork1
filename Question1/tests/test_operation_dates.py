import unittest

from model.production import operation_day_bounds


class OperationDatesTest(unittest.TestCase):
    # 作用：验证只锁开工日时允许跨午夜完工。
    # 参数：self 为单元测试实例。
    # 返回：无。
    def test_lock_opening_date_allows_overnight_finishing(self):
        cast = {"kind": "CC", "target": 86390, "duration": 20}
        self.assertEqual(operation_day_bounds(cast, "production"), (0, 86399))
        self.assertEqual(operation_day_bounds(cast, "casting"), (86381, 86399))

    # 作用：验证半开时段终点在午夜的归日规则。
    # 参数：self 为单元测试实例。
    # 返回：无。
    def test_midnight_endpoint_occupies_the_earlier_day(self):
        cast = {"kind": "CC", "target": 86390, "duration": 10}
        self.assertEqual(operation_day_bounds(cast, "casting"), (0, 86390))
        self.assertEqual(operation_day_bounds({"kind": "LF", "target": 0, "duration": 1}, "production"), (0, None))


if __name__ == "__main__":
    unittest.main()
