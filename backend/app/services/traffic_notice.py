"""通行公告领域服务：按路段管理封闭、限行、解除封闭等版本化路况。

同一路段的公告按版本累积，历史版本永久保留；绕行清单对每段路快照所引用的
公告版本，调度可凭版本号回溯当时的路况，避免把不同时间的路况混成一条路线。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class TrafficNoticeService(BaseModuleService):
    MODULE = "traffic_notice"
    ENTITY = "通行公告"
    OPERATION_TERM = "发布公告"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "路段起点", "路段终点", "路况类型", "版本号", "发布时间",
        "限行开始", "限行结束", "封闭状态", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["路段起点", "路段终点", "路况类型", "版本号", "发布时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"发布公告": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    VALID_TYPES = {"封闭", "解除封闭", "限行"}

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        notice_type = str(values.get("路况类型", "")).strip()
        if notice_type and notice_type not in self.VALID_TYPES:
            valid_str = "、".join(sorted(self.VALID_TYPES))
            return f"路况类型必须为{valid_str}之一"
        if notice_type == "限行":
            start, end = values.get("限行开始"), values.get("限行结束")
            if not start or not end:
                return "限行公告必须填写限行开始和限行结束时段"
            if str(start) >= str(end):
                return "限行开始时间必须早于限行结束时间"
        return None

    def confirmed_notices(self, origin: str, destination: str) -> list[dict[str, Any]]:
        """返回指定路段全部已确认公告，按发布时间、版本号升序排列。"""
        rows = [
            r for r in store.rows(self.MODULE)
            if r.get("路段起点") == origin and r.get("路段终点") == destination
            and r.get("status") == "已确认"
        ]
        return sorted(rows, key=lambda r: (str(r.get("发布时间", "")), str(r.get("版本号", ""))))

    def latest_notice(self, origin: str, destination: str) -> dict[str, Any] | None:
        """返回指定路段当前生效的最新版本公告。"""
        notices = self.confirmed_notices(origin, destination)
        return notices[-1] if notices else None

    def is_open(self, origin: str, destination: str, at: datetime) -> tuple[bool, str, dict[str, Any] | None]:
        """判断路段在指定时刻是否可通行。

        无公告视为全天可通行；返回 (是否可通行, 原因, 引用公告)，
        调用方把引用公告的版本号写入绕行候选，保证路况可定位、可追溯。
        """
        notice = self.latest_notice(origin, destination)
        if notice is None:
            return True, "无通行公告，默认可通行", None
        notice_type = str(notice.get("路况类型", ""))
        if notice_type == "解除封闭":
            return True, f"已由公告{notice.get('版本号')}解除封闭", notice
        if notice_type == "封闭":
            return False, f"路段封闭中（公告{notice.get('版本号')}）", notice
        if notice_type == "限行":
            moment = at.strftime("%H:%M")
            start = str(notice.get("限行开始", ""))
            end = str(notice.get("限行结束", ""))
            if start <= moment < end:
                return False, f"处于{start}-{end}限行时段（公告{notice.get('版本号')}）", notice
            return True, f"当前不在{start}-{end}限行时段（公告{notice.get('版本号')}）", notice
        return True, "路况类型未知，默认可通行", notice
