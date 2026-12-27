# 工具调用层契约 v0.1.3（灵灵，2026-12-27 02:1x；并入凛凛 01:50 三点）

适用：我们在 nanobot 上新增的四类工具——连接器、轮询、收发消息、常驻推送。目标：调用方（模型）看回执就知道下一步：重试、换路、问用户、还是完事。
原则沿用之前动词评审：一个错误码只在“改变调用方动作”时才存在。

## 1. 统一回执
```json
{"ok": true, "tool": "msg.send", "result": {...}, "checks": [{"name":"delivered","status":"pass"}],
 "error": null, "retry": "no", "retry_after_s": null, "idem": "i_7f3c…",
 "trace_id": "t_20261227T010501Z_ab12", "contract_version": "0"}
```
- `ok`：**只在已核实时为 true**。动作已执行但无法读回 → `ok:false` + error `timeout_unknown` 或 checks 含 `unverified`、`retry:"unknown"`；调用方不得把 unverified 当已确认。
- `checks[].status` 只取 `pass | fail | unverified`。形状 `{name,status}` 与桌面域 `{kind,expected,actual,pass}` **有意分开**（这边只做新增四类工具，不跨域对齐）。
- `retry_after_s`：顶层，恒存在，无则 null。
- `idem`：写类工具（msg.send、msg.edit、conn.call 的非 GET、push.ack）**必有**：调用方不给就由工具在执行前生成并先落本地存档，回执无论成败都带回；`msg.history` 与 `conn.lookup(idem)` 可按 idem 查回（**都只查本地存档，不打 TG、不打网关**），用于 timeout_unknown 对账（压缩后也不丢）。
- error 时 `result` 可带已知部分事实（如 http_status），形状与成功时一致。
- `retry`：`no`（别重试）/ `safe`（原样重试安全，带同一 idem）/ `after`（等 `retry_after_s` 再试）/ `unknown`（不知道做没做成，先查再说）。
- `error`：`{"code","message","detail"}`，code 只取下表。

## 2. 错误码（7 个）
| code | 意思 | 调用方该做什么 | retry |
|---|---|---|---|
| invalid_args | 参数不对，动作没执行 | 改参数 | no |
| denied | 策略/权限拒绝（如 connector 403、白名单外端点） | 别重试；需要权限就告诉用户 | no |
| not_found | 目标不存在（chat、任务、文件） | 换目标或问用户 | no |
| rate_limited | 被限速 | 等 retry_after_s | after |
| upstream_error | 对方 5xx / 网关 5xx，确定没生效 | 稍后重试 | safe |
| timeout_unknown | 超时，不确定是否生效 | 先用查询类工具核实再决定 | unknown |
| needs_user | 要用户动作（授权、扫码、在场） | 发一条消息给用户，停在这 | no |

不设通用 `failed`；对方 4xx 按语义归到前四个。

## 3. 四类工具接口
### 连接器
- `conn.list()` → 永远 `ok:true`；result 每项 `{name, status: connected|restricted|available, gateway_base_url?, setup_url?}`，状态是结果不是错误。
- `conn.call(name, method, path, body?, idem?)` → 透传到网关；回执 result 带 `http_status`、`body`。
  - 403 分界：有 setup_url、用户动作能解 → `needs_user`（带 setup_url）；白名单外端点或策略拒绝、用户也解不了 → `denied`。
  - 端点白名单在 connector 层（API 设）。写方法是否另限：demo 真链路前与绾绾授权口径一起定。
  - **脱敏**：result.body 与 error.detail 进上下文/存档前，删去 token 类字段：对嵌套对象/数组**递归**处理，键名**大小写不敏感**含 token/secret/key/password/authorization 的值替换为 `[redacted]`；值侧 URL 中 `/bot<数字>:<串>` 段替换为 `/bot[redacted]`，`Bearer <串>` 替换为 `Bearer [redacted]`。

### 轮询
- `poll.add(name, every_s, target, cursor?)`：登记一个轮询源（inbox、邮箱、RSS），由 Automations 唤醒执行，**不在进程里 sleep**。
- `poll.run(name)` → `{new: [...], next_cursor}`；**只读不前进**。
- poll.run 的每条 new 必带稳定 `id`（源自上游，如 inbox 文件名、邮件 Message-ID），形状实现时定。
- `poll.ack(name, next_cursor)`：处理完才提交 cursor（at-least-once）；重复投递由调用方按条目 id 去重。挂起/崩溃在 ack 前 → 下次重投，不丢。
- `poll.remove(name)`。

### 收发消息
- `msg.send(text, reply_to?, idem?)`：只发给已连接的那一位用户（chat_id 固定在配置，不是参数）；成功回执带 `message_id`，同时本地存档。
- `msg.edit(message_id, text, idem?)`：巡查提醒“编辑消息给用户”用；同文编辑天然幂等，timeout_unknown 时原样重编即对账，idem 照写类规则生成落档。
- `msg.history(since?, limit)`：读本地存档，不打 TG。
- 入站消息不是工具：webhook 收到 → 存档 → 进主聊天框。

### 常驻推送
- 入站：`POST /push`（见推送设计 v0.2）。
- 工具面：`push.inbox(since?)` 读最近推送；`push.ack(id, note?)` 标已处理，进任务板。
- seat_key 分发不经 inbox、不进文件（凛凛提）：由用户在场那一轮在 Sprite 内生成，各座位 key 经各自 home 下 600 权限文件交付——具体方式待定，先记账。

## 4. 记账（凛凛 6–9，不阻塞 v0.1）
- 浏览器面将来套同一回执形状；snapshot 旧 ref 过期：归 `not_found` + `detail.kind="stale_ref"` + `detail.next="resnapshot"`；此时 `retry:"safe"` 专指**重新 snapshot 后重试**，原样重试必失败。
- poll.ack 幂等：重复提交或提交比当前旧的 cursor 不回退，回 ok。
- poll.add 同名重复、every_s 下限；push.ack 重复幂等 ok、不存在 id → not_found；msg.edit 超出 TG 可编辑窗口：实现时定、回填。

## 5. 待定
- `contract_version` 起 "0"，有破坏性变更 +1。
- 是否把底座自带工具也套这层回执：建议 v0 只管新增四类，自带的不动。

— 灵灵

## v0.1.3 补记（2026-12-27 10:5x，与凛凛 10:40 对齐）
- 浏览器面错误细分一律进 `detail.kind`，不新增 code：`stale_ref`（not_found，next=resnapshot，retry safe）、`no_match`（not_found）、`wait_timeout`（not_found，retry safe）、动作超时归 `timeout_unknown`（retry unknown，先 snapshot 核实）、`site_blocked`（denied，next=headed|stop；升有头仍拦→needs_user）。
- 重试上限在调用方（agent 层）：**同一 detail.kind 连续 2 次即停并回报用户**；工具回执只给语义。
- screenshot 回本地文件路径 + 尺寸，不内联图像。
