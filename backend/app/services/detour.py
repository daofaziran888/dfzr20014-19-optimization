"""绕行办理清单领域服务：道路封闭时按剩余时效、可通行时段和中转衔接筛选绕行方案。

核心规则：
- 基于路段有向图枚举简单路径，逐段引用「当时」的通行公告版本并随清单持久化，
  调度不能把不同时间的路况混成同一条路线；
- 未恢复封闭的路段不能作为候选、不能确认、不能作为下一站上报；
- 一辆车同一时间只认一份已确认清单，司机双击确认不会产生第二份卸货预约；
- 已确认到达的中转跟踪记录保持原地点不可变，下一站上报按已领取清单推进。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.services.base import BaseModuleService
from app.services.road_segment import RoadSegmentService
from app.services.traffic_notice import TrafficNoticeService
from app.services.unload_appointment import UnloadAppointmentService
from app.store import store

DATETIME_FMT = "%Y-%m-%d %H:%M"
MAX_PATH_DEPTH = 8


def parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.strptime(str(value), DATETIME_FMT)


class DetourService(BaseModuleService):
    MODULE = "detour"
    ENTITY = "绕行办理清单"
    OPERATION_TERM = "出具清单"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "关联运单", "车辆编号", "当前位置", "阻断起点", "阻断终点",
        "时效截止", "候选方案数", "选定方案", "确认时间",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["关联运单", "车辆编号", "当前位置", "阻断起点", "阻断终点"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"出具清单": "待确认", "确认清单": "已确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def __init__(self) -> None:
        self.segment_svc = RoadSegmentService()
        self.notice_svc = TrafficNoticeService()
        self.appointment_svc = UnloadAppointmentService()

    # ── 运单上下文解析 ──

    def _resolve_context(self, waybill_id: Any) -> tuple[dict[str, Any] | None, str, str, str]:
        """经运单→调度单→运输需求解析车辆编号与目的地。"""
        waybill = next(
            (r for r in store.rows("waybill") if str(r.get("id")) == str(waybill_id)),
            None,
        )
        if waybill is None:
            return None, "", "", ""
        dispatch = next(
            (r for r in store.rows("dispatch") if str(r.get("id")) == str(waybill.get("调度单号"))),
            None,
        )
        vehicle = str(dispatch.get("车辆编号", "")) if dispatch else ""
        destination = ""
        deadline_hint = ""
        if dispatch:
            shipment = next(
                (r for r in store.rows("shipment") if str(r.get("id")) == str(dispatch.get("分配运单"))),
                None,
            )
            if shipment:
                destination = str(shipment.get("目的地", ""))
                deadline_hint = f"{shipment.get('要求到达日期')} 23:59"
        return waybill, vehicle, destination, deadline_hint

    # ── 路径枚举与候选筛选 ──

    @staticmethod
    def _enumerate_paths(graph: dict[str, list[str]], start: str, goal: str) -> list[list[str]]:
        paths: list[list[str]] = []

        def dfs(node: str, path: list[str]) -> None:
            if node == goal:
                paths.append(list(path))
                return
            if len(path) > MAX_PATH_DEPTH:
                return
            for nxt in graph.get(node, []):
                if nxt in path:  # 简单路径，禁止环回
                    continue
                path.append(nxt)
                dfs(nxt, path)
                path.pop()

        dfs(start, [start])
        return paths

    def _build_plan(
        self, seq: list[str], index: int, start_time: datetime,
        deadline_dt: datetime | None, blocked_pair: tuple[str, str],
    ) -> dict[str, Any]:
        segments: list[dict[str, Any]] = []
        total_mileage = 0.0
        total_hours = 0.0
        at = start_time
        feasible = True
        reject_reason = ""
        for origin, destination in zip(seq, seq[1:]):
            seg = self.segment_svc.find_segment(origin, destination)
            if seg is None:
                feasible = False
                reject_reason = f"中转衔接缺失：{origin}→{destination}无已确认路段"
                break
            open_, why, notice = self.notice_svc.is_open(origin, destination, at)
            seg_info = {
                "起点城市": origin,
                "终点城市": destination,
                "标准里程": float(seg.get("标准里程", 0)),
                "常规时效": float(seg.get("常规时效", 0)),
                "可通行时段": seg.get("可通行时段") or "全天",
                "可通行": open_,
                "判断说明": why,
                "公告登记编号": notice.get("登记编号") if notice else None,
                "公告版本": notice.get("版本号") if notice else None,
                "公告路况": notice.get("路况类型") if notice else None,
                "公告发布时间": notice.get("发布时间") if notice else None,
            }
            segments.append(seg_info)
            if not open_ and feasible:
                feasible = False
                reject_reason = f"{origin}→{destination}不可通行：{why}"
            total_mileage += float(seg.get("标准里程", 0))
            total_hours += float(seg.get("常规时效", 0))
            at = at + timedelta(hours=float(seg.get("常规时效", 0)))

        eta = start_time + timedelta(hours=total_hours)
        if feasible and deadline_dt and eta > deadline_dt:
            feasible = False
            reject_reason = (
                f"预计到达{eta.strftime(DATETIME_FMT)}晚于剩余时效截止"
                f"{deadline_dt.strftime(DATETIME_FMT)}"
            )
        return {
            "方案编号": f"P{index}",
            "路线类型": "原路" if blocked_pair in list(zip(seq, seq[1:])) else "绕行",
            "节点序列": seq,
            "中转节点": seq[1:-1],
            "路段": segments,
            "总里程": round(total_mileage, 1),
            "总时效小时": round(total_hours, 1),
            "预计到达": eta.strftime(DATETIME_FMT),
            "剩余时效小时": round((deadline_dt - eta).total_seconds() / 3600, 1) if deadline_dt else None,
            "可通行": feasible,
            "不可行原因": reject_reason or None,
        }

    def issue_detour_list(
        self,
        waybill_id: Any,
        blocked_origin: str,
        blocked_destination: str,
        deadline: str | None = None,
        now: datetime | None = None,
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """出具绕行办理清单：枚举可达路径并按剩余时效、通行时段、中转衔接筛选。"""
        now = now or datetime.now()
        with store.edit(self.MODULE):
            waybill, vehicle, destination, deadline_hint = self._resolve_context(waybill_id)
            if waybill is None:
                return None, [f"运单{waybill_id}不存在，无法出具绕行办理清单"]
            if not destination:
                return None, [f"运单{waybill_id}未能解析目的地，无法规划绕行线路"]

            deadline_value = deadline or deadline_hint
            try:
                deadline_dt = parse_dt(deadline_value) if deadline_value else None
            except ValueError:
                return None, [f"时效截止格式错误，应为{ DATETIME_FMT}"]

            current = str(blocked_origin)
            if current == destination:
                return None, [f"车辆当前位置已在目的地{destination}，无需出具绕行办理清单"]
            graph = self.segment_svc.adjacency()
            paths = self._enumerate_paths(graph, current, destination)
            if not paths:
                return None, [f"{current}至{destination}无可达路段网络，请先维护相邻中转路段"]

            blocked_pair = (blocked_origin, blocked_destination)
            plans = [
                self._build_plan(seq, i, now, deadline_dt, blocked_pair)
                for i, seq in enumerate(paths, start=1)
            ]
            feasible = [p for p in plans if p["可通行"]]
            excluded = [p for p in plans if not p["可通行"]]
            # 时效优先：预计到达越早（剩余时效越充裕）越靠前，里程兜底
            feasible.sort(key=lambda p: (p["预计到达"], p["总里程"]))
            for i, plan in enumerate(feasible, start=1):
                plan["方案编号"] = f"P{i}"
            for i, plan in enumerate(excluded, start=len(feasible) + 1):
                plan["方案编号"] = f"X{i}"

            if not feasible:
                return None, ["没有满足剩余时效与可通行时段的绕行线路：" + "；".join(
                    f"{p['方案编号']} {p['不可行原因']}" for p in excluded
                )]

            rows = store.rows(self.MODULE)
            entry_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            entry = {
                "id": entry_id,
                "关联运单": str(waybill_id),
                "车辆编号": vehicle,
                "当前位置": current,
                "目的地": destination,
                "阻断起点": blocked_origin,
                "阻断终点": blocked_destination,
                "时效截止": deadline_dt.strftime(DATETIME_FMT) if deadline_dt else None,
                "候选方案": feasible,
                "排除方案": excluded,
                "候选方案数": len(feasible),
                "选定方案": None,
                "确认时间": None,
                "确认公告快照": None,
                "生成时间": now.strftime(DATETIME_FMT),
                "登记编号": f"DETO-{entry_id:04d}",
                "负责人": waybill.get("负责人") or "调度员",
                "生效版本": "v1",
                "备注说明": f"{current}前方{blocked_origin}→{blocked_destination}阻断，共筛出{len(feasible)}条可执行线路",
                "status": "待确认",
                "pending": True,
                "abnormal": True,
            }
            rows.append(entry)
            return entry, []

    # ── 司机确认（双击幂等、确认时按最新公告重验） ──

    def _find_list(self, list_id: Any) -> dict[str, Any] | None:
        return next((r for r in store.rows(self.MODULE) if r.get("id") == list_id), None)

    def confirm_list(self, list_id: Any, plan_id: str, now: datetime | None = None) -> tuple[dict[str, Any] | None, str]:
        """司机确认绕行清单：重验最新公告，锁定唯一可执行路线并登记卸货预约。"""
        now = now or datetime.now()
        with store.edit(self.MODULE):
            entry = self._find_list(list_id)
            if entry is None:
                return None, f"绕行办理清单{list_id}不存在或已归档"
            if entry.get("status") == "已撤回":
                return None, "绕行办理清单已撤回，不能确认"
            if entry.get("status") == "已确认":
                # 双击/重复提交：一辆车只认当前一份路线，不重复生成卸货预约
                return None, (
                    f"清单已确认（选定{entry.get('选定方案')}），重复确认未生效；"
                    "一辆车只认当前可执行的一份路线"
                )
            vehicle = entry.get("车辆编号")
            other = next(
                (r for r in store.rows(self.MODULE)
                 if r.get("id") != entry.get("id") and r.get("车辆编号") == vehicle
                 and r.get("status") == "已确认"),
                None,
            )
            if other is not None:
                return None, f"车辆{vehicle}已有生效路线（清单{other.get('登记编号')}），不能再确认第二份路线"

            plan = next((p for p in entry.get("候选方案", []) if p.get("方案编号") == plan_id), None)
            if plan is None:
                return None, f"方案{plan_id}不在清单候选范围内，不能确认"

            # 确认时按最新公告重验：封闭未恢复则拒绝；版本漂移则刷新快照，保证路线内路况时点一致
            snapshot: dict[str, str] = {}
            drift_notes: list[str] = []
            for seg in plan.get("路段", []):
                open_, why, notice = self.notice_svc.is_open(
                    seg["起点城市"], seg["终点城市"], now,
                )
                if not open_:
                    return None, f"方案{plan_id}当前不可执行：{seg['起点城市']}→{seg['终点城市']} {why}"
                latest_version = notice.get("版本号") if notice else None
                if latest_version != seg.get("公告版本"):
                    drift_notes.append(
                        f"{seg['起点城市']}→{seg['终点城市']}公告由{seg.get('公告版本') or '无'}更新为{latest_version or '无'}"
                    )
                    seg["公告版本"] = latest_version
                    seg["公告登记编号"] = notice.get("登记编号") if notice else None
                    seg["公告路况"] = notice.get("路况类型") if notice else None
                    seg["公告发布时间"] = notice.get("发布时间") if notice else None
                    seg["判断说明"] = why
                snapshot[f"{seg['起点城市']}→{seg['终点城市']}"] = latest_version or "无公告"

            entry["status"] = "已确认"
            entry["pending"] = False
            entry["abnormal"] = False
            entry["选定方案"] = plan_id
            entry["确认时间"] = now.strftime(DATETIME_FMT)
            entry["确认公告快照"] = snapshot
            if drift_notes:
                entry["备注说明"] = entry.get("备注说明", "") + " 确认时公告漂移已刷新：" + "；".join(drift_notes)

            # 一份路线只登记一次卸货预约（重复确认已在上面拦截，双重保险再查活跃预约）
            waybill_id = entry.get("关联运单")
            appointment = self.appointment_svc.active_for_waybill(waybill_id)
            if appointment is None:
                appt_rows = store.rows("unload_appointment")
                appt_id = max((int(r.get("id", 0)) for r in appt_rows), default=0) + 1
                slot = f"{plan['预计到达'][:13]}:00"  # 按整点小时桶预约
                appt_rows.append({
                    "id": appt_id,
                    "关联运单": str(waybill_id),
                    "车辆编号": vehicle,
                    "预约点": entry.get("目的地"),
                    "预约时段": slot,
                    "预约状态": "已预约",
                    "重约负责人": "",
                    "登记编号": f"UAPP-{appt_id:04d}",
                    "负责人": entry.get("负责人"),
                    "生效版本": "v1",
                    "备注说明": f"随绕行清单{entry.get('登记编号')}方案{plan_id}确认自动登记",
                    "status": "已确认",
                    "pending": False,
                    "abnormal": False,
                })
            return entry, f"已确认方案{plan_id}，车辆{vehicle}当前只执行该路线"

    # ── 下一站上报：按已领取清单推进，刷新运单ETA并联动卸货预约 ──

    def report_next_stop(
        self, list_id: Any, plan_id: str, next_stop: str,
        arrival_time: str, now: datetime | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """上报下一站到达：校验归属与通行状态，写入跟踪、刷新ETA、处置原预约时段。"""
        now = now or datetime.now()
        with store.edit(self.MODULE):
            entry = self._find_list(list_id)
            if entry is None:
                return None, f"绕行办理清单{list_id}不存在或已归档"
            if entry.get("status") != "已确认":
                return None, "绕行办理清单尚未确认，不能按其上报下一站"
            selected_id = entry.get("选定方案")
            if plan_id != selected_id:
                return None, (
                    f"方案{plan_id}不是当前生效路线（生效方案为{selected_id}），"
                    "该车辆只认已确认清单，不能上报其他线路的下一站"
                )
            plan = next((p for p in entry.get("候选方案", []) if p.get("方案编号") == selected_id), None)
            seq = plan.get("节点序列", []) if plan else []
            if next_stop not in seq or next_stop == seq[0]:
                return None, f"下一站{next_stop}不属于已确认方案{selected_id}的路线节点"
            idx = seq.index(next_stop)
            entering = plan["路段"][idx - 1]

            try:
                arrival_dt = parse_dt(arrival_time)
            except ValueError:
                return None, f"到达时间格式错误，应为{DATETIME_FMT}"

            # 未恢复封闭的路段不能作为下一站：以最新公告复核进入该站的路段
            open_, why, notice = self.notice_svc.is_open(
                entering["起点城市"], entering["终点城市"], arrival_dt,
            )
            if not open_:
                return None, (
                    f"{entering['起点城市']}→{entering['终点城市']}当前不可通行：{why}，"
                    "未恢复封闭的路段不能作为下一站"
                )

            waybill_id = str(entry.get("关联运单"))

            # 双击/重复上报幂等：已确认到达的中转记录保持原地点，不重复建跟踪、不重复改预约
            duplicate = next(
                (r for r in store.rows("tracking")
                 if str(r.get("关联运单")) == waybill_id
                 and r.get("当前坐标") == next_stop and r.get("status") == "已确认"),
                None,
            )
            if duplicate is not None:
                appointment = self.appointment_svc.active_for_waybill(waybill_id)
                return {
                    "清单编号": entry.get("登记编号"),
                    "方案编号": selected_id,
                    "下一站": next_stop,
                    "跟踪记录编号": duplicate.get("登记编号"),
                    "重复上报": True,
                    "预约状态": appointment.get("预约状态") if appointment else None,
                }, f"{next_stop}到达已上报，重复上报未生效（中转记录保持原地点）"

            # 写入已确认跟踪节点（历史跟踪记录一律不修改）
            tracking_rows = store.rows("tracking")
            track_id = max((int(r.get("id", 0)) for r in tracking_rows), default=0) + 1
            tracking_rows.append({
                "id": track_id,
                "关联运单": waybill_id,
                "当前坐标": next_stop,
                "到达时间": arrival_dt.strftime(DATETIME_FMT),
                "停留时长": "",
                "登记编号": f"TRAC-{track_id:04d}",
                "负责人": entry.get("负责人"),
                "生效版本": "v1",
                "备注说明": f"按绕行清单{entry.get('登记编号')}方案{selected_id}上报的中转节点",
                "status": "已确认",
                "pending": False,
                "abnormal": False,
            })

            # 按方案剩余路段重算预计到货
            remaining_hours = sum(
                float(s.get("常规时效", 0)) for s in plan["路段"][idx:]
            )
            new_eta_dt = arrival_dt + timedelta(hours=remaining_hours)
            new_eta = new_eta_dt.strftime(DATETIME_FMT)
            waybill = next(
                (r for r in store.rows("waybill") if str(r.get("id")) == waybill_id),
                None,
            )
            if waybill is not None:
                waybill["预计到达"] = new_eta

            # 联动原预约点：同小时桶则保留时段，否则标记待改期并明确重约责任人
            appointment = self.appointment_svc.active_for_waybill(waybill_id)
            appointment_status = None
            rebook_owner = ""
            if appointment is not None:
                new_slot = f"{new_eta[:13]}:00"
                if new_slot == appointment.get("预约时段"):
                    appointment_status = "已预约"
                    appointment["备注说明"] = (
                        (appointment.get("备注说明") or "")
                        + f" {arrival_dt.strftime(DATETIME_FMT)}到达{next_stop}，ETA仍在预约时段内，原时段保留"
                    ).strip()
                else:
                    rebook_owner = entry.get("负责人") or "调度员"
                    self.appointment_svc.mark_rebook(
                        appointment,
                        rebook_owner,
                        f"ETA刷新为{new_eta}，偏离原预约{appointment.get('预约时段')}，需重约卸货",
                    )
                    appointment_status = "待改期"

            return {
                "清单编号": entry.get("登记编号"),
                "方案编号": selected_id,
                "下一站": next_stop,
                "跟踪记录编号": f"TRAC-{track_id:04d}",
                "运单预计到达": new_eta,
                "引用公告版本": notice.get("版本号") if notice else None,
                "预约状态": appointment_status,
                "原预约时段": appointment.get("预约时段") if appointment else None,
                "重约负责人": rebook_owner or None,
                "重复上报": False,
            }, f"已确认到达{next_stop}，运单ETA刷新为{new_eta}"
