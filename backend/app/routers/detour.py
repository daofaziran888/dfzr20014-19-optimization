"""绕行调度专用接口：出具绕行办理清单、司机确认路线、按清单上报下一站。

通用 /api/{module} 资源接口仍可对四个新模块做查询登记，本路由只承载需要
跨模块事务和业务不变量（唯一可执行路线、公告版本重验、预约幂等）的操作。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.schemas import ActionResult
from app.services.detour import DetourService

router = APIRouter(prefix="/api/detour", tags=["绕行调度"])


class IssuePayload(BaseModel):
    waybill_id: int = Field(description="被阻断车辆对应的运单ID")
    blocked_origin: str = Field(min_length=1, description="阻断路段起点，即车辆当前位置")
    blocked_destination: str = Field(min_length=1, description="阻断路段终点")
    deadline: str | None = Field(default=None, description="剩余时效截止，格式 YYYY-MM-DD HH:MM")


class ConfirmPayload(BaseModel):
    plan_id: str = Field(min_length=1, description="清单内候选方案编号，如 P1")


class NextStopPayload(BaseModel):
    plan_id: str = Field(min_length=1, description="已确认方案编号")
    next_stop: str = Field(min_length=1, description="本次到达的中转/目的节点")
    arrival_time: str = Field(min_length=1, description="到达时间，格式 YYYY-MM-DD HH:MM")


@router.post("/lists", response_model=ActionResult)
def issue_list(payload: IssuePayload) -> ActionResult:
    entry, errors = DetourService().issue_detour_list(
        payload.waybill_id,
        payload.blocked_origin,
        payload.blocked_destination,
        payload.deadline,
    )
    if entry is None:
        raise HTTPException(status_code=409, detail="；".join(errors))
    return ActionResult(ok=True, message="绕行办理清单已出具，候选方案按剩余时效排序", entry=entry)


@router.post("/lists/{list_id}/confirm", response_model=ActionResult)
def confirm_list(list_id: int, payload: ConfirmPayload) -> ActionResult:
    entry, message = DetourService().confirm_list(list_id, payload.plan_id)
    if entry is None:
        raise HTTPException(status_code=409, detail=message)
    return ActionResult(ok=True, message=message, entry=entry)


@router.post("/lists/{list_id}/next-stop", response_model=ActionResult)
def report_next_stop(list_id: int, payload: NextStopPayload) -> ActionResult:
    result, message = DetourService().report_next_stop(
        list_id, payload.plan_id, payload.next_stop, payload.arrival_time,
    )
    if result is None:
        raise HTTPException(status_code=409, detail=message)
    return ActionResult(ok=True, message=message, entry=result)
