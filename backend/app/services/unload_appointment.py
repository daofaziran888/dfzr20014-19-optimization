"""卸货预约领域服务：管理收货点卸货时段，一辆车同一时间只认一份有效预约。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 处于这些状态的预约仍占用卸货时段，重复预约需先改期或取消
ACTIVE_APPOINTMENT_STATES = {"已预约", "待改期"}
TERMINAL_APPOINTMENT_STATES = {"已完成", "已取消"}


class UnloadAppointmentService(BaseModuleService):
    MODULE = "unload_appointment"
    ENTITY = "卸货预约"
    OPERATION_TERM = "预约卸货"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "关联运单", "车辆编号", "预约点", "预约时段", "预约状态",
        "重约负责人", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["关联运单", "车辆编号", "预约点", "预约时段"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"预约卸货": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _on_created(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        entry.setdefault("预约状态", "已预约")
        entry.setdefault("重约负责人", "")

    def active_for_waybill(self, waybill_id: Any) -> dict[str, Any] | None:
        """返回运单当前仍占用时段的预约；同一运单最多一份。"""
        return next(
            (r for r in store.rows(self.MODULE)
             if str(r.get("关联运单")) == str(waybill_id)
             and r.get("预约状态") in ACTIVE_APPOINTMENT_STATES),
            None,
        )

    def mark_rebook(self, entry: dict[str, Any], owner: str, reason: str) -> None:
        """ETA 偏离预约时段时标记待改期并记录重约责任人。"""
        entry["预约状态"] = "待改期"
        entry["重约负责人"] = owner
        note = entry.get("备注说明") or ""
        entry["备注说明"] = f"{note} {reason}".strip()
