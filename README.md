# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 道路封闭绕行调度

固定线路只能按同一起终点查一条记录，道路封闭时在 `road_segment` 路段路网与 `traffic_notice` 版本化通行公告之上提供绕行办理清单，按剩余时效、可通行时段和中转衔接筛选可执行线路：

```sh
# 车辆被挡在苏州前，出具绕行办理清单（原路封闭会进入排除方案，绕昆山方案按时效排在首位）
curl -X POST http://127.0.0.1:8000/api/detour/lists -H 'Content-Type: application/json' \
  -d '{"waybill_id":1,"blocked_origin":"上海","blocked_destination":"苏州","deadline":"2026-12-15 23:59"}'
# 司机双击确认只会生效一次：一辆车只认当前可执行的一份路线，并自动登记一份卸货预约
curl -X POST http://127.0.0.1:8000/api/detour/lists/1/confirm -H 'Content-Type: application/json' -d '{"plan_id":"P1"}'
# 按已领取清单上报下一站：刷新运单预计到货，并通知原预约点保留时段或标记重约责任人
curl -X POST http://127.0.0.1:8000/api/detour/lists/1/next-stop -H 'Content-Type: application/json' \
  -d '{"plan_id":"P1","next_stop":"昆山","arrival_time":"2026-12-03 08:48"}'
```

关键业务约束：

- 每个候选路段都快照所引用的通行公告 `版本号` 与登记编号，确认时按最新公告重验；封闭未恢复的路段不能确认、不能作为下一站，公告漂移会刷新快照并留痕，不同时间的路况不会混成同一条路线。
- 苏州原路解除封闭后重新出具清单会同时出现原路与绕行两套候选，但车辆只执行已确认清单；对其他线路的下一站上报返回 HTTP 409。
- 已确认到达的中转跟踪记录保持原地点不可变，重复上报幂等返回原记录，不会重复建跟踪或重复预约卸货。
- 运单预计到货按方案剩余路段重算；ETA 仍在原预约小时桶则保留时段，偏离则预约置为「待改期」并写入重约负责人。
