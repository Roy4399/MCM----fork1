"""统一运行三问的验收与衔接诊断；各问的求解器仍各自运行。"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile


HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
BRANCHES = ("2026-09-27", "2026-09-28")


# 作用：在隔离的 Python 进程中运行一个验收步骤，并保留完整输出。
# 输入：label 步骤名，cwd 工作目录，args Python 参数，output 结果目录，
#       pythonpath 可选补充导入路径。返回：状态、退出码和日志路径。
def invoke(label, cwd, args, output, pythonpath=None):
    env = dict(os.environ)
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    cmd = [sys.executable, "-B", "-X", "utf8", *map(str, args)]
    log = output / f"{label}.log"
    print(f"运行 {label}", flush=True)
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=180, check=False)
        code, raw = proc.returncode, proc.stdout
    except subprocess.TimeoutExpired as exc:
        code = None
        raw = (exc.stdout or b"") + b"\n[timeout after 180 seconds]\n"
    log.write_bytes(raw)
    return dict(name=label, ok=code == 0, code=code, log=log.name, cwd=str(cwd),
                command=cmd, pythonpath=str(pythonpath) if pythonpath else None)


# 作用：提取可以直接核对的衔接数量，保留提前接管的起止时间信息。
# 输入：repair 和 motion 为对应的 JSON 文件。返回：两阶段验收数量与迟到明细。
def summarize(repair, motion):
    a = json.loads(repair.read_text(encoding="utf-8"))
    b = json.loads(motion.read_text(encoding="utf-8"))
    windows = a["windows"]
    checks = [c for w in windows for c in w["cases"].values()]
    states = b["results"]
    return dict(full_replay=a["archived_full_replay"], windows=len(windows),
                nominal_passed=sum(c["status"] == "passed_original" for c in checks),
                injected_passed=sum(c["status"] == "passed_repair" for c in checks),
                rail_passed=sum(s["rail_passed"] for s in states),
                motion_cases_checked=len(states),
                on_time_after_motion=sum(s["late_count"] == 0 for s in states),
                late_tasks=sorted({t["name"] for s in states for t in s["tasks"] if t["late_seconds"] > 0}),
                anchors=[{k: w[k] for k in ("target", "requested_anchor", "anchor", "anchor_shift_seconds")}
                         for w in windows], repair=repair.name, motion=motion.name)


# 作用：依次检查官方版、全周期班表和题间衔接，单项失败不打断其余检查。
# 输入：official 为 GitHub 解压目录，handoff 为第一问交接包根目录，
#       trial 为第三问试验目录，output 为新的输出目录。
# 返回：各步骤结果、题间诊断和数据来源。
def check_all(official, handoff, trial, output):
    tests = ("-m", "unittest", "discover", "-s", "tests", "-v")
    q1, q2, q3 = (official / f"Question{i}" for i in (1, 2, 3))
    steps = [
        invoke("shared_input", official, ("main.py",), output),
        invoke("q1_tests", q1, tests, output),
        invoke("q2_tests", q2, tests, output),
        invoke("q2_timing_five_heats", q2, ("-m", "runner.experiment_1_timing"), output),
        invoke("q2_timing_validation", q2,
               ("-m", "runner.experiment_1_timing", "--case", "validation", "--world", "measured"), output),
        invoke("q2_timing_holdout", q2,
               ("-m", "runner.experiment_1_timing", "--case", "holdout", "--world", "measured"), output),
        invoke("q2_scope_five_heats", q2, ("-m", "runner.experiment_2_scope"), output),
        invoke("q2_motion_five_heats", q2, ("-m", "runner.experiment_3_motion"), output),
        invoke("q3_tests", q3, tests, output),
    ]
    if trial != q3:
        steps.append(invoke("q3_trial_tests", trial, tests, output))
    steps.append(invoke("q3_direct_on_q1", trial,
                        ("-m", "runner.validate_plan_windows", handoff / "results" / BRANCHES[0],
                         "--repeats", "1", "--seconds", "1", "--output", output / "q3_direct_on_q1.json"),
                        output))
    integration = {}
    full = q1
    for branch in BRANCHES:
        suffix = branch[-2:]
        steps.append(invoke(f"q1_full_audit_{suffix}", full,
                            ("-m", "runner.day_lock_delivery", "--plan-input", handoff / "plan_input.json",
                             "--output-dir", handoff / "results" / branch, "--audit-only"), output))
        report = output / f"q1_based_fault_replay_{suffix}.json"
        motion = output / f"q2_motion_diagnostic_{suffix}.json"
        steps.append(invoke(f"bridge_repair_{suffix}", HERE,
                            (HERE / "replay_q1_to_q3.py", handoff, "--q1-code", full, "--branch", branch,
                             "--align-start", "--output", report), output))
        if steps[-1]["ok"]:
            steps.append(invoke(f"bridge_motion_{suffix}", HERE,
                                (HERE / "check_q2_motion_on_q1.py", report, q2, "--output", motion), output))
            if steps[-1]["ok"]:
                integration[branch] = summarize(report, motion)
    return dict(official_checkout=str(official), q1_handoff=str(handoff),
                q3_trial=str(trial), steps=steps, integration=integration,
                scope="题间回放调用第一问的修复逻辑及第二问的运动模块，不代表正式的线上串联。")


# 作用：校对命令行输入、创建新的报告目录并写入总结。
# 输入：官方仓库路径以及可选的本地交接目录。返回：全部命令正常退出时为 0，否则为 1。
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("official", type=Path, nargs="?", default=PROJECT, help="包含 Question1/2/3 的仓库根目录")
    parser.add_argument("--handoff", type=Path, help="可选：外部第一问交接数据目录；默认解压仓库内置案例")
    parser.add_argument("--q3-trial", type=Path, help="可选：外部第三问试验目录；默认使用仓库的 Question3")
    parser.add_argument("--output", type=Path, required=True, help="必须是尚不存在的目录")
    args = parser.parse_args()
    official = args.official.resolve()
    checked = [official / f"Question{i}" for i in (1, 2, 3)]
    if args.handoff is not None:
        checked.append(args.handoff)
    if args.q3_trial is not None:
        checked.append(args.q3_trial)
    for path in checked:
        if not path.is_dir():
            parser.error(f"目录不存在：{path}")
    output = args.output.resolve()
    if output.exists():
        parser.error(f"为保留此前结果，输出目录不能已存在：{output}")
    output.mkdir(parents=True, exist_ok=False)
    handoff = args.handoff.resolve() if args.handoff else output / "q1_case"
    if args.handoff is None:
        archive = official / "Question1" / "data" / "day_lock_cases.zip"
        entries = ["plan_input.json"]
        for branch in BRANCHES:
            entries.extend(f"results/{branch}/{name}.json"
                           for name in ("baseline", "dispatch", "production", "site", "summary"))
        with ZipFile(archive) as bundle:
            bundle.extractall(handoff, members=entries)
    trial = args.q3_trial.resolve() if args.q3_trial else official / "Question3"
    result = check_all(official, handoff, trial, output)
    path = output / "summary.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(path, flush=True)
    return int(not all(step["ok"] for step in result["steps"]))


if __name__ == "__main__":
    raise SystemExit(main())
