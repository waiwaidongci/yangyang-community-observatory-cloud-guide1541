# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 电话接力动作

| 动作 | 用途 |
| --- | --- |
| `open-relay-shift` | 开班：登记起止格、值班员、队长、各晚断线与候选通话，返回逐格可排性、帕累托前沿和选定表 |
| `inspect-relay-shift` | 按班号回读名册、各版表（开班表与续班表）、选定表、成绩差距，以及选定表在各晚的最早送达路径 |
| `register-relay-slot` | 逐格登记当班结果，资料钟须等于该格；成功出签收号，空过/断线/无资格分别留痕，重复登记幂等 |
| `replan-relay-shift` | 撤权或线路停用后续排余下格，可用 `expected_version` 做乐观并发、`disabled_lines` 登记停用线路 |
| `read-relay-receipt` | 签收人按签收号回读元数据与引文；撤权或失权后返回 `redacted=true` 且引文为空 |

接力动作的业务冲突码包括 `relay_shift_unknown`、`relay_shift_exists`、`relay_plan_unknown`、
`relay_plan_moved`、`relay_slot_not_due`、`relay_slot_moved`、`relay_receipt_unknown`、
`relay_receipt_denied`。参数非法统一走 422 `invalid_action_input`。
