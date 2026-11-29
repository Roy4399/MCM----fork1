from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from importlib.resources import files
import json
from pathlib import Path
from typing import Any


REFINING_ROUTES = {
    "L0": ("LF",),
    "R0": ("RH",),
    "L0R0": ("LF", "RH"),
    "R0L0": ("RH", "LF"),
}


@dataclass(frozen=True)
class Stage:
    kind: str
    candidates: tuple[str, ...]
    planned_start: datetime | None
    planned_end: datetime | None

    # 作用：计算当前工序的计划用时。
    # 传入参数：self：当前工序，含计划开始和结束时刻。
    # 返回值：正的整数秒；端点缺失或时长非正时返回 None。
    @property
    def planned_seconds(self) -> int | None:
        if self.planned_start is None or self.planned_end is None:
            return None
        seconds = int((self.planned_end - self.planned_start).total_seconds())
        return seconds if seconds > 0 else None


@dataclass(frozen=True)
class Heat:
    job_id: str
    heat_id: str
    route_code: str
    batch_id: str
    cast_id: str
    cast_sub_id: str
    cast_sequence: int
    caster: str
    converter: str
    steel_grade: str
    replace_tundish: bool
    rethread: bool
    pack_flag: int
    stages: tuple[Stage, ...]
    source_row: int
    issues: tuple[str, ...]

    # 作用：按本炉工艺顺序列出相邻工序之间的吊运段。
    # 传入参数：self：当前炉次，stages 已按计划路线排列。
    # 返回值：按顺序排列的路线键元组，例如 ("BOF->LF", "LF->CC")。
    @property
    def transport_edges(self) -> tuple[str, ...]:
        return tuple(f"{a.kind}->{b.kind}" for a, b in zip(self.stages, self.stages[1:]))

    # 作用：取得该炉的计划开浇时刻，用于排序与筛选。
    # 传入参数：self：当前炉次，最后一道工序是连铸。
    # 返回值：开浇时刻（datetime）；缺失时抛出 ValueError。
    @property
    def cast_start(self) -> datetime:
        start = self.stages[-1].planned_start
        if start is None:
            raise ValueError(f"{self.job_id} has no planned casting start")
        return start


@dataclass(frozen=True)
class History:
    source_row: int
    heat_id: str
    ladle_id: str | None
    converter: str | None
    lf: str | None
    rh: str | None
    caster: str | None
    gross_tonnes: float | None
    ladle_tare_tonnes: float | None
    events: dict[str, datetime]
    issues: tuple[str, ...]

    # 作用：计算一条历史记录内两个事件的实际间隔。
    # 传入参数：self：当前历史记录；start：起始事件键；end：结束事件键。
    # 返回值：非负整数秒；同一时刻为 0，缺事件或时间倒序为 None。
    def elapsed_seconds(self, start: str, end: str) -> int | None:
        """Return the observed interval only when both endpoints are ordered."""
        if start not in self.events or end not in self.events:
            return None
        seconds = int((self.events[end] - self.events[start]).total_seconds())
        return seconds if seconds >= 0 else None


@dataclass(frozen=True)
class Inputs:
    jobs: tuple[Heat, ...]
    history: tuple[History, ...]
    transport: dict[str, dict[str, Any]]
    transport_samples: tuple[dict[str, Any], ...]
    process_stats: tuple[dict[str, Any], ...]
    weight_stats: tuple[dict[str, Any], ...]
    resources: dict[str, Any]
    transport_rules: tuple[dict[str, Any], ...]
    waiting_rules: tuple[dict[str, Any], ...]
    rejected_plan_rows: tuple[dict[str, Any], ...]
    rejected_history_rows: tuple[dict[str, Any], ...]
    sources: dict[str, Any]

    # 作用：按计划开浇时刻筛选炉次。
    # 传入参数：self：输入数据；start：包含的起点；end：不包含的终点，须晚于 start。
    # 返回值：按计划开浇顺序排列的 Heat 元组；没有匹配时为空元组。
    def jobs_between(self, start: datetime, end: datetime) -> tuple[Heat, ...]:
        """Select by planned casting start in the half-open interval [start, end)."""
        if start >= end:
            raise ValueError("start must precede end")
        return tuple(job for job in self.jobs if start <= job.cast_start < end)

    # 作用：查某台连铸机上的一个连浇批次。
    # 传入参数：self：输入数据；caster：连铸机编号，如 CC3；cast_id：连连浇号。
    # 返回值：同时满足两个条件的计划炉次元组，沿用计划时间顺序。
    def jobs_for_cast(self, caster: str, cast_id: str) -> tuple[Heat, ...]:
        """Select a planned casting series, in planned time order."""
        return tuple(job for job in self.jobs if job.caster == caster and job.cast_id == cast_id)

    # 作用：按炉号查找历史记录，不合并同号记录。
    # 传入参数：self：输入数据；heat_id：要查询的熔炼号。
    # 返回值：全部匹配的 History 对象元组；找不到时为空元组。
    def history_for(self, heat_id: str) -> tuple[History, ...]:
        """Return all observations. Repeated heat IDs are deliberately preserved."""
        return tuple(row for row in self.history if row.heat_id == heat_id)

    # 作用：将指定重包吊运路线的汇总耗时从分钟换算成秒。
    # 传入参数：self：输入数据；edge：路线键，如 BOF->LF；statistic：p10、median（默认）或 p90。
    # 返回值：四舍五入后的整数秒；路线不存在抛出 KeyError，统计项不支持则抛出 ValueError。
    def transport_seconds(self, edge: str, statistic: str = "median") -> int:
        """Look up a loaded-crane interval in seconds. Missing routes raise KeyError."""
        if statistic not in {"p10", "median", "p90"}:
            raise ValueError(f"Unknown transport statistic: {statistic}")
        minutes = self.transport[edge][statistic]
        return int((Decimal(str(minutes)) * 60).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


# 作用：解析输入数据中的时间字段。
# 传入参数：value：ISO 格式的时间字符串，或表示缺失的 None。
# 返回值：datetime 对象；输入为 None 时原样返回 None。
def _datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


# 作用：按路线核对工序顺序，并把计划记录转为炉次对象。
# 传入参数：row：JSON 中的一条计划记录，含路线、工序、计划时间等。
# 返回值：Heat 对象，其中各工序为 Stage 对象。
def _heat(row: dict[str, Any]) -> Heat:
    stages = tuple(
        Stage(s["kind"], tuple(s["candidates"]), _datetime(s["planned_start"]), _datetime(s["planned_end"]))
        for s in row["stages"]
    )
    kinds = tuple(stage.kind for stage in stages)
    if kinds != ("BOF", *REFINING_ROUTES[row["route_code"]], "CC"):
        raise ValueError(f"Route and stages disagree for {row['job_id']}")
    values = {key: value for key, value in row.items() if key not in {"stages", "issues"}}
    return Heat(**values, stages=stages, issues=tuple(row["issues"]))


# 作用：把实际事件时间转为可计算的时间对象。
# 传入参数：row：JSON 中的一条历史记录，含炉号、事件时间和异常标记。
# 返回值：History 对象；events 保留原事件键，值为 datetime。
def _history(row: dict[str, Any]) -> History:
    values = {key: value for key, value in row.items() if key not in {"events", "issues"}}
    events = {key: datetime.fromisoformat(value) for key, value in row["events"].items()}
    return History(**values, events=events, issues=tuple(row["issues"]))


# 作用：读取计划、历史记录和吊运参数，检查数据版本及路线是否完整。
# 传入参数：path：符合本包格式的 JSON 文件路径；省略或传 None 时读取随包 inputs.json。
# 返回值：Inputs 对象；可用 .jobs 访问计划，用 .history 访问实绩。
def load_inputs(path: str | Path | None = None) -> Inputs:
    """Read bundled data by default, or another JSON built with the same schema."""
    source = Path(path) if path is not None else files(__package__).joinpath("data", "inputs.json")
    with source.open(encoding="utf-8") as file:
        data = json.load(file)
    if data.get("schema_version") != 1:
        raise ValueError("Unsupported steel input schema")
    jobs = tuple(sorted((_heat(row) for row in data["jobs"]), key=lambda job: (job.cast_start, job.source_row)))
    if len({job.job_id for job in jobs}) != len(jobs):
        raise ValueError("Duplicate production order IDs")
    transport = data["transport"]
    for job in jobs:
        if missing := set(job.transport_edges) - transport.keys():
            raise ValueError(f"{job.job_id} has no transport statistics for {sorted(missing)}")
    return Inputs(
        jobs=jobs,
        history=tuple(_history(row) for row in data["history"]),
        transport=transport,
        transport_samples=tuple(data["transport_samples"]),
        process_stats=tuple(data["process_stats"]),
        weight_stats=tuple(data["weight_stats"]),
        resources=data["resources"],
        transport_rules=tuple(data["transport_rules"]),
        waiting_rules=tuple(data["waiting_rules"]),
        rejected_plan_rows=tuple(data["rejected_plan_rows"]),
        rejected_history_rows=tuple(data["rejected_history_rows"]),
        sources=data["sources"],
    )
