"""绕行调度业务测试：覆盖绕行清单筛选、公告版本快照、唯一路线确认、下一站上报与卸货预约联动。

场景主线：车辆沪A12345（运单1，上海→武汉）在上海被苏州方向封闭路段挡住，
系统出具绕昆山方案；司机确认前后苏州原路解除封闭，核对两条线路哪条可执行、
谁负责重约卸货。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path


class DetourWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "test.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        from app.store import store, _txn_ctx
        _txn_ctx.set(None)
        store.path = Path(db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        import json
        from app.seed import SEED_ROWS
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        self.tmp.cleanup()

    def _notice(self, origin, destination, ntype, version, published, start="", end=""):
        from app.services.traffic_notice import TrafficNoticeService
        entry, missing = TrafficNoticeService().create_entry({
            "路段起点": origin, "路段终点": destination, "路况类型": ntype,
            "版本号": version, "发布时间": published,
            "限行开始": start, "限行结束": end,
            "备注说明": f"{origin}→{destination}{ntype}{version}",
        })
        self.assertEqual(missing, [])
        result, msg = TrafficNoticeService().run_action(entry["id"], "发布公告")
        self.assertIsNotNone(result, msg)
        return result

    def _issue(self, **kwargs):
        from app.services.detour import DetourService
        defaults = dict(
            waybill_id=1, blocked_origin="上海", blocked_destination="苏州",
            now=datetime(2026, 12, 3, 8, 0),
        )
        defaults.update(kwargs)
        entry, errors = DetourService().issue_detour_list(**defaults)
        return entry, errors

    # ── 1. 封闭时清单只给可通行绕行方案，并按剩余时效排序 ──

    def test_blocked_route_excluded_kunshan_plan_returned(self):
        entry, errors = self._issue()
        self.assertEqual(errors, [])
        self.assertIsNotNone(entry)
        feasible = entry["候选方案"]
        self.assertTrue(feasible)
        # 原路（含上海→苏州封闭段）不得作为可执行候选
        for plan in feasible:
            self.assertNotIn(["上海", "苏州"], [
                [s["起点城市"], s["终点城市"]] for s in plan["路段"]
            ])
        # 绕昆山方案存在且排在首位（时效优先）
        self.assertEqual(feasible[0]["节点序列"][:3], ["上海", "昆山", "无锡"])
        # 被排除的原路保留在排除方案中并给出不可行原因
        excluded_pairs = [
            (s["起点城市"], s["终点城市"])
            for p in entry["排除方案"] for s in p["路段"]
        ]
        self.assertIn(("上海", "苏州"), excluded_pairs)
        self.assertTrue(any(p["不可行原因"] for p in entry["排除方案"]))
        # 清单条目可通过通用资源接口查询
        from app.services.detour import DetourService
        rows, total = DetourService().list_entries()
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["候选方案数"], len(feasible))

    # ── 2. 每个候选路段快照公告版本，路况时点可定位、不混用 ──

    def test_plan_segments_pin_notice_versions(self):
        entry, _ = self._issue()
        plan = entry["候选方案"][0]
        kunshan_seg = next(s for s in plan["路段"] if s["起点城市"] == "昆山")
        self.assertEqual(kunshan_seg["公告版本"], "TN-v1")
        self.assertEqual(kunshan_seg["公告登记编号"], "TNOT-0003")
        self.assertEqual(kunshan_seg["公告路况"], "限行")
        # 无公告路段显式标记为无公告，而不是隐式混用时点
        nanjing_seg = next(s for s in plan["路段"] if s["起点城市"] == "无锡")
        self.assertIsNone(nanjing_seg["公告版本"])

    # ── 3. 双击确认幂等：一辆车只认一份路线，只产生一份卸货预约 ──

    def test_double_click_confirm_keeps_single_route_and_appointment(self):
        from app.services.detour import DetourService
        from app.store import store
        entry, _ = self._issue()
        plan_id = entry["候选方案"][0]["方案编号"]

        first, msg1 = DetourService().confirm_list(entry["id"], plan_id)
        self.assertIsNotNone(first, msg1)
        self.assertEqual(first["status"], "已确认")
        self.assertEqual(first["选定方案"], plan_id)
        self.assertTrue(first["确认公告快照"])

        again, msg2 = DetourService().confirm_list(entry["id"], plan_id)
        self.assertIsNone(again)
        self.assertIn("重复确认", msg2)

        active = [r for r in store.rows("unload_appointment")
                  if str(r.get("关联运单")) == "1" and r.get("预约状态") in ("已预约", "待改期")]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["车辆编号"], "沪A12345")

    # ── 4. 封闭未恢复时不能确认原路；解除封闭后确认时重验并刷新版本 ──

    def test_closed_original_cannot_confirm_then_reopens_with_refresh(self):
        from app.services.detour import DetourService
        entry, _ = self._issue()
        # 清单生成时原路只在排除方案里，候选范围外的方案编号不能确认
        bad, msg = DetourService().confirm_list(entry["id"], "X2")
        self.assertIsNone(bad)
        self.assertIn("不在清单候选范围内", msg)

        # 解除封闭：同一路段发布新版本公告，历史封闭版本保留
        self._notice("上海", "苏州", "解除封闭", "TN-v2", "2026-12-03 09:00")
        # 重新出具清单，此时原路成为候选
        reopened, errors = self._issue()
        self.assertEqual(errors, [])
        plan_ids = {p["方案编号"] for p in reopened["候选方案"]}
        original = next(p for p in reopened["候选方案"] if "苏州" in p["节点序列"])
        self.assertIn(original["方案编号"], plan_ids)
        suzhou_seg = next(s for s in original["路段"] if s["终点城市"] == "苏州")
        self.assertEqual(suzhou_seg["公告版本"], "TN-v2")

        # 模拟确认前又发布限行新版本，确认时应漂移刷新而不是沿用旧快照
        self._notice("上海", "苏州", "限行", "TN-v3", "2026-12-03 09:30",
                     start="17:00", end="19:00")
        result, msg = DetourService().confirm_list(reopened["id"], original["方案编号"],
                                                   now=datetime(2026, 12, 3, 10, 0))
        self.assertIsNotNone(result, msg)
        refreshed_plan = next(p for p in result["候选方案"] if p["方案编号"] == original["方案编号"])
        refreshed = next(s for s in refreshed_plan["路段"] if s["终点城市"] == "苏州")
        self.assertEqual(refreshed["公告版本"], "TN-v3")
        self.assertEqual(result["确认公告快照"]["上海→苏州"], "TN-v3")
        self.assertIn("公告漂移", result["备注说明"])

    # ── 5. 一份清单只认已确认方案：另一线路的下一站上报被拒 ──

    def test_next_stop_must_belong_to_confirmed_plan(self):
        from app.services.detour import DetourService
        entry, _ = self._issue()
        plan_id = entry["候选方案"][0]["方案编号"]
        DetourService().confirm_list(entry["id"], plan_id)

        # 苏州不是昆山方案的节点，不能作为下一站
        result, msg = DetourService().report_next_stop(
            entry["id"], plan_id, "苏州", "2026-12-03 10:00")
        self.assertIsNone(result)
        self.assertIn("不属于已确认方案", msg)

        # 未确认清单不接受上报
        other, _ = self._issue()
        result2, msg2 = DetourService().report_next_stop(
            other["id"], other["候选方案"][0]["方案编号"], "昆山", "2026-12-03 10:00")
        self.assertIsNone(result2)
        self.assertIn("尚未确认", msg2)

    # ── 6. 解除封闭后两条线路并存，核对哪条实际能用、谁负责重约 ──

    def test_two_routes_after_reopen_only_confirmed_one_executable(self):
        from app.services.detour import DetourService
        from app.store import store
        # 先按封闭路况确认绕昆山清单
        first_list, _ = self._issue()
        kunshan_plan = first_list["候选方案"][0]["方案编号"]
        confirmed, _ = DetourService().confirm_list(first_list["id"], kunshan_plan)
        self.assertEqual(confirmed["选定方案"], kunshan_plan)

        # 司机确认后苏州原路解除封闭，同一辆车出现两条可走线路
        self._notice("上海", "苏州", "解除封闭", "TN-v2", "2026-12-03 09:00")
        reopened_list, errors = self._issue()
        self.assertEqual(errors, [])
        self.assertGreaterEqual(len(reopened_list["候选方案"]), 2)

        # 车辆只认已确认的昆山路线，原路方案不能再确认（一车一活跃路线）
        original_plan = next(p for p in reopened_list["候选方案"] if "苏州" in p["节点序列"])
        blocked, msg = DetourService().confirm_list(reopened_list["id"], original_plan["方案编号"])
        self.assertIsNone(blocked)
        self.assertIn("已有生效路线", msg)

        # 按已领取清单上报昆山中转：写入跟踪、刷新ETA、返回预约处置
        result, msg = DetourService().report_next_stop(
            first_list["id"], kunshan_plan, "昆山", "2026-12-03 10:00")
        self.assertIsNotNone(result, msg)
        self.assertFalse(result["重复上报"])
        self.assertIn("运单ETA刷新", msg)
        waybill = store.find("waybill", 1)
        self.assertEqual(waybill["预计到达"], result["运单预计到达"])
        # 已确认到达的昆山中转记录保持原地点
        track = [r for r in store.rows("tracking")
                 if str(r.get("关联运单")) == "1" and r.get("当前坐标") == "昆山"]
        self.assertEqual(len(track), 1)
        self.assertEqual(track[0]["status"], "已确认")

    # ── 7. 重复上报幂等，已到达中转不重复建单、不重复改预约 ──

    def test_duplicate_next_stop_is_idempotent(self):
        from app.services.detour import DetourService
        from app.store import store
        entry, _ = self._issue()
        plan_id = entry["候选方案"][0]["方案编号"]
        DetourService().confirm_list(entry["id"], plan_id)
        first, _ = DetourService().report_next_stop(
            entry["id"], plan_id, "昆山", "2026-12-03 10:00")
        second, msg = DetourService().report_next_stop(
            entry["id"], plan_id, "昆山", "2026-12-03 10:05")
        self.assertTrue(second["重复上报"])
        self.assertIn("重复上报", msg)
        self.assertEqual(second["跟踪记录编号"], first["跟踪记录编号"])
        tracks = [r for r in store.rows("tracking")
                  if str(r.get("关联运单")) == "1" and r.get("当前坐标") == "昆山"]
        self.assertEqual(len(tracks), 1)
        # 历史跟踪记录不被修改，保持首次到达时间
        self.assertEqual(tracks[0]["到达时间"], "2026-12-03 10:00")

    # ── 8. 未恢复封闭的路段不能作为下一站（确认后再次封闭也要拦截） ──

    def test_reclosed_segment_rejected_as_next_stop(self):
        from app.services.detour import DetourService
        # 上海→苏州已封闭，再封闭上海→昆山，上海对外两段全部阻断
        self._notice("上海", "昆山", "封闭", "TN-v9", "2026-12-03 09:30")
        entry, errors = self._issue()
        self.assertIsNone(entry)
        self.assertTrue(any("不能通行" in e or "没有满足" in e for e in errors))

        # 解除昆山封闭后出具并确认清单，随后再次封闭昆山段：上报必须被拦截
        self._notice("上海", "昆山", "解除封闭", "TN-v10", "2026-12-03 09:40")
        ok, errors2 = self._issue()
        self.assertEqual(errors2, [])
        plan = next(p for p in ok["候选方案"] if p["节点序列"][:2] == ["上海", "昆山"])
        DetourService().confirm_list(ok["id"], plan["方案编号"])
        self._notice("上海", "昆山", "封闭", "TN-v11", "2026-12-03 10:30")
        result, msg = DetourService().report_next_stop(
            ok["id"], plan["方案编号"], "昆山", "2026-12-03 11:00")
        self.assertIsNone(result)
        self.assertIn("不能作为下一站", msg)

    # ── 9. 限行时段判定：时段内不可通行，时段外放行 ──

    def test_traffic_window_filtering(self):
        from app.services.traffic_notice import TrafficNoticeService
        svc = TrafficNoticeService()
        # 南京→合肥 07:00-09:00 限行
        blocked, _, notice = svc.is_open("南京", "合肥", datetime(2026, 12, 3, 8, 0))
        self.assertFalse(blocked)
        self.assertEqual(notice["版本号"], "TN-v1")
        open_, _, _ = svc.is_open("南京", "合肥", datetime(2026, 12, 3, 10, 0))
        self.assertTrue(open_)
        # 无公告路段默认放行
        open_default, _, none_notice = svc.is_open("无锡", "南京", datetime(2026, 12, 3, 8, 0))
        self.assertTrue(open_default)
        self.assertIsNone(none_notice)

    def test_window_hit_excludes_plan(self):
        from app.services.detour import DetourService
        # 12:00 出具清单，绕行方案 13:00 进入昆山→无锡，命中 12:00-13:30 限行；
        # 原路仍封闭，全部方案不可行，清单出具失败并逐方案给出原因
        entry, errors = self._issue(now=datetime(2026, 12, 3, 12, 0))
        self.assertIsNone(entry)
        self.assertTrue(any("限行时段" in e for e in errors))
        # 14:00 出具则已过限行时段，全部候选可通行
        entry2, errors2 = self._issue(now=datetime(2026, 12, 3, 14, 0))
        self.assertEqual(errors2, [])
        self.assertTrue(all(p["可通行"] for p in entry2["候选方案"]))
        kunshan_seg = next(
            s for p in entry2["候选方案"] for s in p["路段"] if s["起点城市"] == "昆山"
        )
        self.assertTrue(kunshan_seg["可通行"])

    # ── 10. 剩余时效筛选：ETA 晚于截止时间的方案被排除 ──

    def test_remaining_deadline_filters_plans(self):
        # 截止时间早于任何可行到达时间
        entry, errors = self._issue(deadline="2026-12-03 09:00")
        self.assertIsNone(entry)
        self.assertTrue(errors and "剩余时效" in errors[0])
        # 充裕截止时间放行，并回填剩余时效小时数
        ok, errors2 = self._issue(deadline="2026-12-15 23:59")
        self.assertEqual(errors2, [])
        self.assertTrue(all(p["剩余时效小时"] is not None and p["剩余时效小时"] > 0
                            for p in ok["候选方案"]))

    # ── 11. 卸货预约联动：同小时桶保留，偏离则待改期并指定责任人 ──

    def test_appointment_kept_when_eta_stays_in_slot(self):
        from app.services.detour import DetourService
        from app.services.unload_appointment import UnloadAppointmentService
        entry, _ = self._issue()
        plan_id = entry["候选方案"][0]["方案编号"]
        DetourService().confirm_list(entry["id"], plan_id)
        appt = UnloadAppointmentService().active_for_waybill(1)
        self.assertIsNotNone(appt)
        slot = appt["预约时段"]
        self.assertEqual(slot, "2026-12-03 20:00")
        # 08:48 到达昆山，按剩余 11.3h 重算 ETA=20:06，仍落在 20 点桶，原时段保留
        result, _ = DetourService().report_next_stop(
            entry["id"], plan_id, "昆山", "2026-12-03 08:48")
        self.assertEqual(f"{result['运单预计到达'][:13]}:00", slot)
        self.assertEqual(result["预约状态"], "已预约")
        refreshed = UnloadAppointmentService().active_for_waybill(1)
        self.assertEqual(refreshed["预约状态"], "已预约")
        self.assertEqual(refreshed["重约负责人"], "")

    def test_appointment_marked_rebook_when_eta_leaves_slot(self):
        from app.services.detour import DetourService
        from app.services.unload_appointment import UnloadAppointmentService
        entry, _ = self._issue()
        plan_id = entry["候选方案"][0]["方案编号"]
        DetourService().confirm_list(entry["id"], plan_id)
        # 延迟两天到达昆山，ETA 必然偏离原预约小时桶
        result, _ = DetourService().report_next_stop(
            entry["id"], plan_id, "昆山", "2026-12-05 10:00")
        self.assertEqual(result["预约状态"], "待改期")
        self.assertEqual(result["重约负责人"], entry["负责人"])
        appt = UnloadAppointmentService().active_for_waybill(1)
        self.assertEqual(appt["预约状态"], "待改期")
        self.assertTrue(appt["重约负责人"])

    # ── 12. 运单不存在 / 无可达路网的失败路径 ──

    def test_issue_failures(self):
        from app.services.detour import DetourService
        entry, errors = DetourService().issue_detour_list(
            999, "上海", "苏州", now=datetime(2026, 12, 3, 8, 0))
        self.assertIsNone(entry)
        self.assertIn("不存在", errors[0])
        entry2, errors2 = DetourService().issue_detour_list(
            1, "武汉", "合肥", now=datetime(2026, 12, 3, 8, 0))
        self.assertIsNone(entry2)
        self.assertIn("无需出具", errors2[0])

    # ── 13. 新模块登记校验 ──

    def test_new_module_validation(self):
        from app.services.road_segment import RoadSegmentService
        from app.services.traffic_notice import TrafficNoticeService
        seg, missing = RoadSegmentService().create_entry({
            "起点城市": "苏州", "终点城市": "常州", "标准里程": "90", "常规时效": "1.5",
        })
        self.assertEqual(missing, [])
        self.assertEqual(seg["status"], "草稿")
        bad, missing = RoadSegmentService().create_entry({
            "起点城市": "苏州", "终点城市": "常州", "标准里程": "0", "常规时效": "1.5",
        })
        self.assertIsNone(bad)
        self.assertIn("标准里程", missing[0])

        n, missing = TrafficNoticeService().create_entry({
            "路段起点": "苏州", "路段终点": "常州", "路况类型": "限行",
            "版本号": "TN-v1", "发布时间": "2026-12-03 08:00",
        })
        self.assertIsNone(n)
        self.assertIn("限行开始", missing[0])

        n2, _ = TrafficNoticeService().create_entry({
            "路段起点": "苏州", "路段终点": "常州", "路况类型": "未知",
            "版本号": "TN-v1", "发布时间": "2026-12-03 08:00",
        })
        self.assertIsNone(n2)


class DetourRouterTests(unittest.TestCase):
    """通过路由函数验证 HTTP 层契约（409 冲突与成功响应）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "test.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        from app.store import store, _txn_ctx
        _txn_ctx.set(None)
        store.path = Path(db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        import json
        from app.seed import SEED_ROWS
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        self.tmp.cleanup()

    def test_router_full_flow_and_conflicts(self):
        from fastapi import HTTPException
        from app.routers.detour import (
            IssuePayload, ConfirmPayload, NextStopPayload,
            issue_list, confirm_list, report_next_stop,
        )
        result = issue_list(IssuePayload(
            waybill_id=1, blocked_origin="上海", blocked_destination="苏州",
            deadline="2026-12-15 23:59",
        ))
        self.assertTrue(result.ok)
        list_id = result.entry["id"]
        plan_id = result.entry["候选方案"][0]["方案编号"]

        confirmed = confirm_list(list_id, ConfirmPayload(plan_id=plan_id))
        self.assertTrue(confirmed.ok)

        with self.assertRaises(HTTPException) as ctx:
            confirm_list(list_id, ConfirmPayload(plan_id=plan_id))
        self.assertEqual(ctx.exception.status_code, 409)

        reported = report_next_stop(list_id, NextStopPayload(
            plan_id=plan_id, next_stop="昆山", arrival_time="2026-12-03 10:00",
        ))
        self.assertTrue(reported.ok)
        self.assertIn("运单预计到达", reported.entry)

        with self.assertRaises(HTTPException) as ctx:
            report_next_stop(list_id, NextStopPayload(
                plan_id="P9", next_stop="昆山", arrival_time="2026-12-03 10:00",
            ))
        self.assertEqual(ctx.exception.status_code, 409)
