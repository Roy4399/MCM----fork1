# 三问复现说明

本分支基于队友仓库 `402d524`。保留原来的三问目录、接口和第二问三份 JSON 输入。下面的总入口负责逐项复跑和汇总，各问仍使用自己的模型。

## 一次复跑三问

在仓库根目录运行（Python 3.10+，验收使用 Python 3.12）：

```powershell
python -m pip install -r Question1/requirements.txt -r Question3/requirements.txt
python repro/run_three_checks.py --output repro-results
```

输出目录须尚不存在。查看其中的 `summary.json` 和逐项日志；脚本正常退出表示命令执行完毕，**不等于每个故障场景都已得到可行排班**。

## 第一问全周期班表

`Question1/data/day_lock_cases.zip` 是 v2 交接包的已清洗计划和两个已验收的日期参照结果，分支分别对应异常浇次按 9 月 27 日、9 月 28 日试算。其余明确炉次锁定原计划开浇日。打包保留每个 JSON 的原值；不包含原始 Excel。轨道坐标为题图投影等效量，工位容量和空包作业时长为注明的场景参数。

在 Windows 的 PowerShell 中，只回放第一问的示例：

```powershell
Expand-Archive -LiteralPath Question1/data/day_lock_cases.zip -DestinationPath q1-case
cd Question1
python -m runner.day_lock_delivery --plan-input ../q1-case/plan_input.json --output-dir ../q1-case/results/2026-09-27 --audit-only
```

另一个日期目录可以同样回放。要重新求解，使用 `runner.plan_only_scenario_one`；可加 `--warm-start-root ../q1-case/results --calendar-anchor 2026-09-27 --lock-dates production --buffer-capacity 3`，把结果写到新的目录。

附加试算可独立运行。例如，从同一套班表复跑 60 秒原位交接，再对其做长等待局部试算：

```powershell
python -m runner.colocated_ferry_trial --plan-input ../q1-case/plan_input.json --source ../q1-case/results/2026-09-27 --output-dir ../trial-ferry --service-seconds 60
python -m runner.reduce_long_waits 2026-09-27 --plan-input ../q1-case/plan_input.json --source ../trial-ferry --output ../trial-wait --neighbours 3
```

长等待试算单列，不替换交接包中的正式结果。

## 第二问和第三问

第二问在 `Question2` 中运行 `python -m unittest discover -s tests -v` 和 `python -m runner.experiment_1_timing` 即可复跑默认五炉算例。另有整批评价、分档估时、七个历史窗口等入口，沿用原 README。

第三问在 `Question3` 中保留原策略入口及独立验收；增加局部轨迹冲突剪枝及同条件比较。参考结果 `Question3/conflict_benchmark_reference.json` 的计时来自原试验机器。针对第一问生产班表的验证入口为 `runner.validate_plan_windows`，目前暴露独立求解器无法复现原空车让路的限制。

整合复核还沿用第一问的原轨迹、空车让路和工位预约，分别对两套班表做三个窗口的单包就绪延误注入。两个窗口若请求起点不静止，记录请求和实际起点，向前取最近的静止快照。随后用第二问运动模块重算启停与车距，不将第二问的米制演示参数混入第一问坐标。这是衔接诊断，与第三问独立求解器的结果分开记；也不代替第二问的全套在线派车。
