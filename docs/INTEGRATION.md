# 接入智能体（Hermes / Studio / Codex / 任意 OpenAI 兼容客户端）

网关同时提供 Chat Completions 与 Responses 两套接口，模型 ID 直接使用官方 `model_item_key`
（如 `person-deepseek-v4-1-flash-261017`），不需要改写或映射。

| 项目 | 值 |
| --- | --- |
| Base URL | `http://<网关地址>:18789/v1` |
| Chat 接口 | `POST /v1/chat/completions` |
| Responses 接口 | `POST /v1/responses` |
| 模型列表 | `GET /v1/models` |
| 鉴权 | `Authorization: Bearer <API Key>` 或 `x-api-key` |
| API Key | 在面板「设置」里创建，不是管理员密码 |

## Hermes / Ekko Studio

作为自定义 provider 添加：

- Base URL：`http://<网关地址>:18789/v1`
- API Key：面板里创建的 Key
- 模型：从模型清单里选一个，例如 `person-deepseek-v4-1-flash-261017`
- 优选 `api_mode: chat_completions`；如果客户端使用 Responses（如 Codex 风格），网关同样支持，
  并会用请求里的 `prompt_cache_key` / `metadata.conversation_id` / `x-conversation-id` 作为会话线索。

## 会话与工具说明

- 同一会话的连续请求默认都会携带完整历史创建新会话；「转发策略 → 复用已验证的上游原生会话」是默认关闭的实验开关，开启后也只尝试纯文本请求，工具调用轮次始终新建会话。上游续接失败（710020702）会自动熔断并改用新会话重试一次，不冷却账号。
- 工具调用由网关文本桥接实现：客户端声明 `tools` 后，模型返回工具信封，网关转成标准 `tool_calls` 发给客户端执行。
  工具轮与其他请求一样保持桌面工作模式（`agent_mode=1` 等五元组），不启用豆包云端沙箱，也不让上游调用内置工具；
  工具由客户端执行，网关只解析和校验工具信封。
- 长上下文：模型窗口以模型清单里的「上下文窗口」为准，客户端应自行裁剪或开启自动截断/压缩；
  明显超过窗口的请求会被拒绝（不要带着 20 万 token 的旧会话直接切模型）。
- 风控：账号维度串行节流（默认每账号 3 秒间隔，可在面板「运行配置」调整 0～60 秒；同一账号同一时刻只跑一条上游流）；`710022004` 首次命中时会在
  **同一账号**上自动重试 3 次（间隔 0.8 / 1.5 / 3.0 秒，官方客户端同样会重发），仍被拒才冷却 30 分钟并到期自动探测；
  不会把同一提示词换其他账号重发。`710022002` 访问频繁冷却 3 分钟。冷却期间请求在网关侧直接返回（429，带
  `Retry-After`），不会继续打上游。
- 排队：同一账号已有请求在进行时，后续请求最多等待 60 秒（`DOUBAO_WORK_QUEUE_WAIT_SECONDS`），超时返回
  429 `account_queue_timeout`（`Retry-After: 10`），客户端稍后重试即可，不会无限挂起。
- 长连接：上游 `SSE_HEARTBEAT` 会续期空闲超时（`DOUBAO_WORK_TIMEOUT` 默认 180 秒指网络空闲，不是思考总时长；单流硬上限 1 小时）。
  下游每 15 秒发送 `: ping`；Chat 流式预检有 10 秒宽限，10 秒内首块前失败直接返回真实 HTTP 状态码 + OpenAI 错误体，
  超过 10 秒先提交 HTTP 200 并发送 `: ping`，之后首字前错误以显式 `data: {"error": ...}` + `[DONE]` 返回。
- 流式内容：普通文本确认不是工具信封后逐段增量输出；工具信封与 JSON 结构化输出先缓冲校验，再发标准 `tool_calls`
  或校验后的 JSON。客户端请保持 `stream=true`，总超时至少覆盖整轮任务时长。

## 最小调用示例

```bash
curl http://<网关地址>:18789/v1/chat/completions \
  -H "Authorization: Bearer <API Key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"person-deepseek-v4-1-flash-261017","messages":[{"role":"user","content":"只回复 OK"}]}'
```
