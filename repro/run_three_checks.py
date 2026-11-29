"""逐问复现正式算例：共用一个入口，各问按自己的场景验收。"""

import argparse
import json
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
DATES = ("2026-09-27", "2026-09-28")
UNITS = ("-m", "unittest", "discover", "-s", "tests", "-v")
TIMEOUT_SECONDS = 180


# 作用：在指定问题目录启动独立 Python 进程，避免各问的 model、runner 重名。
# 参数：label 为步骤名，cwd 为执行目录，args 为 Python 参数，output 为日志目录。
# 返回：执行状态、退出码和日志文件名；单步失败不打断其余问题。
def run_step(label, cwd, args, output):
    cmd = [sys.executable, "-B", "-X", "utf8", *map(str, args)]
    log = output / f"{label}.log"
    print(label, flush=True)
    try:
        result = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=TIMEOUT_SECONDS, check=False)
        code, raw = result.returncode, result.stdout
    except subprocess.TimeoutExpired as exc:
        code = None
        raw = (exc.stdout or b"") + f"\n[timeout after {TIMEOUT_SECONDS} seconds]\n".encode()
    log.write_bytes(raw)
    return {"name": label, "passed": code == 0, "exit_code": code, "log": log.name}


# 作用：解压第一问的仓库内置数据，并按各问正式入口组装复现命令。
# 参数：output 为本次新建的结果目录。
# 返回：各问题名至验收步骤列表；第二、三问不读取第一问的结果。
def commands(output):
    q1, q2, q3 = (ROOT / f"Question{i}" for i in (1, 2, 3))
    data = output / "q1_case"
    members = ["plan_input.json"] + [
        f"results/{day}/{name}.json" for day in DATES
        for name in ("baseline", "dispatch", "production", "site", "summary")
    ]
    with ZipFile(q1 / "data" / "day_lock_cases.zip") as pack:
        pack.extractall(data, members=members)
    return {
        "shared_input": [("shared_main", ROOT, ("main.py",)),
                         ("shared_tests", ROOT, ("-m", "unittest", "discover", "-s", "steel_inputs/tests", "-v"))],
        "q1": [("q1_tests", q1, UNITS)]
        + [(f"q1_{name}", q1, ("-m", f"runner.experiment_{name}"))
           for name in ("1_baseline", "2_joint", "3_local")]
        + [(f"q1_audit_{day}", q1, ("-m", "runner.day_lock_delivery",
           "--plan-input", data / "plan_input.json", "--output-dir", data / "results" / day,
           "--audit-only", "--require-complete")) for day in DATES],
        "q2": [("q2_tests", q2, UNITS)]
        + [(f"q2_{name}", q2, ("-m", f"runner.experiment_{name}",
                              "--output", output / f"q2_{name}.json"))
           for name in ("1_timing", "2_scope", "3_motion")]
        + [(f"q2_timing_{group}", q2, ("-m", "runner.experiment_1_timing",
           "--case", group, "--world", "measured", "--output", output / f"q2_timing_{group}.json"))
           for group in ("validation", "holdout")],
        "q3": [("q3_tests", q3, UNITS)]
        + [(f"q3_{name}", q3, ("-m", f"runner.{name}")) for name in ("strategy", "window", "neighbor")],
    }


# 作用：运行独立验收并写出汇总；复现失败时以非零状态退出。
# 参数：命令行 --output 指定尚不存在的目录。
# 返回：0 表示全部通过，1 表示至少有一个步骤失败。
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        parser.error(f"输出目录已经存在：{output}")
    output.mkdir(parents=True)
    summary = {}
    for question, steps in commands(output).items():
        results = [run_step(label, cwd, args, output) for label, cwd, args in steps]
        summary[question] = {"passed": all(r["passed"] for r in results), "steps": results}
    path = output / "summary.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(path)
    return int(not all(result["passed"] for result in summary.values()))


if __name__ == "__main__":
    raise SystemExit(main())
