"""道路路段领域服务：维护城市间有向路段路网，是绕行筛选与时效计算的基础数据。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class RoadSegmentService(BaseModuleService):
    MODULE = "road_segment"
    ENTITY = "道路路段"
    OPERATION_TERM = "维护路段"
    ACTION_HOLD = None
    LIST_FIELDS = ["起点城市", "终点城市", "标准里程", "常规时效", "可通行时段", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["起点城市", "终点城市", "标准里程", "常规时效"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"维护路段": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        try:
            if float(values.get("标准里程", 0)) <= 0:
                return "标准里程必须大于0"
        except (ValueError, TypeError):
            return "标准里程必须为有效数字"
        try:
            if float(values.get("常规时效", 0)) <= 0:
                return "常规时效必须大于0"
        except (ValueError, TypeError):
            return "常规时效必须为有效数字（小时）"
        return None

    def confirmed_segments(self) -> list[dict[str, Any]]:
        """返回所有已确认生效的路段。"""
        return [r for r in store.rows(self.MODULE) if r.get("status") == "已确认"]

    def find_segment(self, origin: str, destination: str) -> dict[str, Any] | None:
        """按起终点查找已确认路段；不存在时返回 None，由调用方改走相邻中转。"""
        return next(
            (r for r in self.confirmed_segments()
             if r.get("起点城市") == origin and r.get("终点城市") == destination),
            None,
        )

    def adjacency(self) -> dict[str, list[str]]:
        """把路段组装成有向图邻接表，供绕行路径枚举使用。"""
        graph: dict[str, list[str]] = {}
        for row in self.confirmed_segments():
            graph.setdefault(row["起点城市"], []).append(row["终点城市"])
        return graph
