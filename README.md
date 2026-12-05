# 桥梁结构监测数据总线服务

接收各桥址传感器上报的位移、应变与振动数据，按桥梁分段和采集周期归集，将分析批次结果推送至第三方评估平台。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 设备装机对照表（v2）

桥段主数据自 v2 起每条都带明确的 `桥梁编号` 与 `桩号单位`（mm/cm/m/km）。
交接表分旧文件（v1，仅含段号与起讫桩号）与新版文件（v2，含桥梁编号与单位）两种，
均通过 `POST /api/install-table/import` 导入（也可用 `/legacy`、`/v2` 别名接口，
请求体为 `{"content": "<原文>", "来源文件": "...", "批次编号": "..."}`）。

- 旧文件按行核对归档来源：能唯一确定某桥某段的工位保留原归属并独立可办；
  来源缺失或同名段出现在多桥时标记为 `待补证`，**不会猜测到其他桥梁**。
  桩号必须落在该桥段登记范围内。
- 新版文件必须同时给出桥梁编号与桩号单位，单位须与桥段登记单位一致，
  桩号须落在登记范围内；桥梁同义写法（`桥A`/`Bridge A`/`BR-A`）归到同一处。
- 现场员用 `POST /api/install-table/installs` 以 `交接编号` + `设备编号` 办理装机；
  工位所属桥梁不可改配。同一文件、同一设备重交返回原装机编号。
- `POST /api/intake/sensor` 可只传 `交接编号`（与 `传感器编号`），
  由版本化对照表回填 `安装桥段`、`装机编号` 与 `对照表版本`；`待补证` 工位会被拒绝。
- 升级前的已确认单可用 `GET /api/install-table/reference?交接编号=...`
  或 `.../installs/{装机编号}/reference` 找回原桥段依据。
- 查看：`GET /api/install-table`、`/segments`、`/workstations`、`/installs`。

