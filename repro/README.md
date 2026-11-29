# 三问复现说明

团队原代码仍按 `Question1`、`Question2`、`Question3` 分开。各问可独立运行。跨场景压力试验和候选算法保留在此前工作副本，复现入口不调用它们。

## 复现正式算例

从仓库根目录运行，推荐 Python 3.12。第二、三问本身只用 Python 标准库。

```powershell
python -m pip install -r Question1/requirements.txt
python repro/run_three_checks.py --output repro-results
```

使用尚不存在的输出目录。先看 `summary.json`，再看各步日志和第二问新生成的 JSON。单项失败会记录下来并继续下一项；全部成功时退出码为 0，有失败时为 1。三问各自的实验条件如下。

## 第一问全周期班表

前三个实验依次是按裕量插单、时空图联合求解、局部动态规划。全周期交接解另用 `runner.day_lock_delivery` 复查生产日、完整任务清单、吊运时序、工位占用与五车轨迹。两组解只对原表日期存在歧义的浇次分别取 9 月 27 日、9 月 28 日作参照，不能视为两批独立实测数据。

只验第一问全周期数据时，从仓库根目录执行：

```powershell
Expand-Archive -LiteralPath Question1/data/day_lock_cases.zip -DestinationPath q1-case
cd Question1
python -m runner.day_lock_delivery --plan-input ../q1-case/plan_input.json --output-dir ../q1-case/results/2026-09-27 --audit-only --require-complete
```

将日期换成 `2026-09-28` 可复查另一组。复查读取存档，不重新求解。如果要生成新解，使用本问 `python -m runner.plan_only_scenario_one --help`，结果写入新目录。轨道距离、工位容量和空包回程作业时长沿用交接包参数。

## 第二问工序波动

进入 `Question2`。运行队友原有的两个命令：

```powershell
python -m unittest discover -s tests -v
python -m runner.experiment_1_timing
```

`runner.experiment_2_scope` 比较只看目标包和整批评价，`runner.experiment_3_motion` 比较均速估时和分档估时。用原五炉样本及同一工时场景比较。统计中区分备包迟到、模拟接续总空档、供包晚到增加的空档，同时报告起吊前和落包后等待。上述统计不会改变派车决策。

## 第三问故障恢复

进入 `Question3`。运行原有测试和 `runner.strategy`、`runner.window`、`runner.neighbor`。比较原序安全顺延、空档回填、有限换序，同时检查窗口边界和邻车约束。数据是带已发布班表的合成故障快照。该结果用于说明恢复机制及其取舍，不代表全生产周期故障恢复已验证。
