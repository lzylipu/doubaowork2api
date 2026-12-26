# 上游协议与调研结论（v1.4.0）

[返回项目首页](../README.md) · [项目复盘与成果文档](PROJECT_REPORT.md)

本文记录 v1.4.0/v1.4.1 为什么改请求形状、参考了哪些公开项目、保留和删除了什么，以及哪些部分还没有真机验证。v1.4.1 的 710020702 回归根因与恢复步骤见 [V1.4.1_REGRESSION_REPORT.md](V1.4.1_REGRESSION_REPORT.md)。
目标不是“再猜一个字段”，而是让账号、查询参数、请求体和流式处理使用**同一个自洽的桌面工作身份**。

## 一、v1.3.x 面板测试 710020702 的根因

v1.3.x 的账号归一化把所有入口（包括 Windows 抓取包和离线扫描）改写成网页会话身份：

- `client_profile=web`、`app_id=497858`、`pc_version=3.51.3`；
- 资产请求体里又把这些账号切成网页形态：去掉 `agent_mode` / `conversation_mode`，
  `need_deep_think=1` 或 `3`；
- 同时仍发送工作端模型键（`person-deepseek-v4-1-flash-261017` 等）。

这些模型键只在工作端工作面可用，网页形态的请求会被上游当成不存在的模型/会话配置，
返回 `710020702`；面板测试前还会先抓一次官网上下文再次覆盖账号身份，并把 `_probe_mode`
排除在重试之外，所以每次点测试都稳定失败。

另一个被误判为“办法”的是携带 `general_task_param` / `agent_task_param` /
网关本地 Linux workspace：这些字段会让豆包云端工作沙箱挂载一个服务器上并不存在的目录，
探活会先卡住约 35 秒再以 `710020702` 结束。公开项目的共同做法是**保留工作面开关，但不带沙箱任务参数**。

## 二、调研的公开项目与可复用做法

| 项目/资料 | 实际协议与做法 | 本项目采纳 |
| --- | --- | --- |
| npm `dsh-plugin-doubao@0.2.6`（`https://unpkg.com/dsh-plugin-doubao@0.2.6/lib/doubao.js`） | 直接 HTTPS 请求网页同款 `/chat/completion`；`aid=582478`、`channel=win`、`client_platform=pc_client`、`samantha_web=1`；身份为 `device_id` + `fp`；注释提示 `model_item_key` 要在三处重复；`CHUNK_DELTA` 不带 block id，按最近 block 归属 reasoning/answer；超长 prompt 会 invalid param | 取 `aid=582478`、设备/指纹稳定、三处模型键、增量解析；其 `conversation_mode=3` 与另外三份实测不一致，没有采用 |
| `yyydsz/doubao2api`（Go，`https://github.com/yyydsz/doubao2api`） | 工作模式 `agent_mode=1`、`conversation_mode=2`、`mode_id=3`、`need_deep_think=10001`、`use_deep_think=10001`、`support_lazy_fetch_stream=true`；普通 API 模式不带 `general_task_param`；SSE 静默 15 秒向客户端发 `: ping`；账号粘性、冷却、预算；`/v1/chat/completions` 与 `/v1/responses` | 主请求体五元组、SSE 心跳、账号粘滞/冷却策略与现有网关对齐 |
| `Nu0vo1212/doubao2api`（Python，`https://github.com/Nu0vo1212/doubao2api`） | 工作模式 `agent_mode=1/conversation_mode=2/mode_id=3`；普通聊天 `agent_mode=2/conversation_mode=1`；`model_item_key` 三处一致；流式 `CHUNK_DELTA`、`STREAM_MSG_NOTIFY`、`STREAM_CHUNK` 可拼接；`SSE_REPLY_END` 的 `end_type=1` 表示正文结束、`3` 表示整个流结束；模型状态与冷却 | 印证五元组、`end_type` 语义和多通道解析 |
| `LAVARONG/DoubaoWork2API`（`https://github.com/LAVARONG/DoubaoWork2API`） | 2026-12-02 真实电脑端抓包重建：排序的查询参数、18 个真实请求头（无 `x-request-id`/`Origin` 等额外头）、完整 `option`/`ext` 字段；实测 ablation 证明省略 `general_task_param` 不影响对话；`SSE_HEARTBEAT` 会持续上报，客户端超时应看空闲而非总时长；`x-flow-trace` 格式 `04-<32hex>-<16hex>-01` | 采用完整 query/header/body 字段表、`conversation_mode=2`、`need_deep_think=10001`、无沙箱参数、心跳续期与 trace 格式 |
| `wangchuxiaoji-oss/doubao2api`（`https://github.com/wangchuxiaoji-oss/doubao2api`） | `/chat/completion` 可能以 200 返回 JSON 错误；工具调用依赖提示词桥接；多模态附件结构 | 保留非 SSE/JSON 错误识别、工具桥接和图片块 |
| WorkBuddy 转 API 系列（`linguo2625469/workbuddy2api-panel`、`yreidev/workbuddy2api-panel`、`ithtelab/workbuddy-manager`） | 重点不在抓包字段，而在工程稳定性：账号池租约/冷却、会话粘性、下游 SSE 帧重建与心跳、首字/吐字速率观测、配置持久化 | 已有账号池、粘性、日志和心跳继续保留；不引入其 Go 架构和登录方式 |
| `lza6/doubao-2api`、`5201213/doubao-free-api`、`lanqian528/chat2api` | 分别采用 Playwright 生成 `a_bogus/msToken`、包办网页全功能（生图/音乐/导出）、多账号网关与 OpenAI 兼容适配 | 不把签名或网页全功能搬进工作模型主链路；v1.4.0 专注对话/工具/流式稳定，`710022004` 仍需官方客户端人工验证 |

> 结论：`dsh-plugin-doubao` 的 `conversation_mode=3` 与 `need_deep_think` 随模型变化是单一来源的偏早实现；
> 其余三个独立项目（yyydsz、Nu0vo、LAVARONG 真实抓包）互相一致地使用
> `agent_mode=1 / conversation_mode=2 / mode_id=3 / need_deep_think=10001 / use_deep_think=10001`，v1.4.0 采用这套。

## 三、v1.4.0 / v1.4.1 的唯一请求形态

### 3.1 请求体（`/chat/completion`）

- 工作面开关：`option.agent_mode=1`、`option.conversation_mode=2`、`mode_id="3"`、
  `need_deep_think=10001`、`ext.agent_mode="1"`、`ext.use_deep_think="10001"`。
- 模型键一致：`option.conversation_init_ext.model_item_key`、
  `option.model_config.model_item_key`、`option.aggregate_params.model_item_key` 三处相同；
  `reasoning_effort` 在 init_ext/aggregate 为字符串、model_config 为官方整数（`3/4/5/6/7`）。
- 不携带 `general_task_param`、`agent_task_param`、`task_input_json` 或本地 workspace；
  工具调用仍由网关的文本工具桥接完成，豆包内部沙箱不执行任务。
- 每次发送都带新的 `local_<16 位数字>` 形态 `local_conversation_id`（真实桌面抓包前缀，v1.4.1 修正）
  与 UUID v1 形态的 `local_message_id`/`unique_key`；续接会话带真实 `conversation_id`/`last_section_id`、
  `need_create_conversation=false` 且 `sub_conv_firstmet_type="0"`，但仍使用新的 `local_conversation_id`。
- **任何重试都轮换全部请求 ID**（`local_conversation_id`、`local_message_id`、`unique_key`、`block_id`、
  `create_time_ms`）。相同 `local_conversation_id` 再次发送会被上游判为重放（`710020702`，
  `extra.is_replay=true`），因此 v1.4.0 复用 `fresh_payload` 的重试是确定性失败的；v1.4.1 已修复。
- 其他字段与真实客户端抓包一致：`queue_client_state`、`local_permissions`、
  `sse_recv_event_options.support_chunk_delta=true`、`support_lazy_fetch_stream=true`、`is_old_user=true`。

### 3.2 查询参数与请求头

- 查询参数按字母排序，核心值：`aid=582478`、`real_aid=582478`、`client_platform=pc_client`、
  `channel=win`、`device_platform=web`、`doubao_device_platform=desktop`、`web_platform=desktop`、
  `pc_version=2.38.7`（账号抓到 `2.x` 时用抓取值）、`chromium_version=147.0.7727.149`、
  `runtime_version=3.48.1`、`fp=<s_v_web_id 或 verify_device_id>`、`web_tab_id` 按账号稳定。
- 请求头只保留真实捕获的 18 项：`sec-ch-ua*`、`agw-js-conv: str, str`、
  `last-event-id: undefined`、`accept: */*`、`sec-fetch-*`、`referer: https://www.doubao.com/`、
  `accept-language`、`priority`、`user-agent`、`content-type`、`x-flow-trace`。
  删除了 `x-request-id`、`x-lgw-req-sdk-type`、`x-net-sdk-domain-dispatch`、
  `x-ttnet-bypass-decompression`、`Origin` 等真实客户端不存在的额外头。
- 对话 UA 固定为 `SamanthaDoubaoWork/<版本>`；普通 Chrome UA 只用于登录页面，不进入对话请求。
- Cookie 仍由逐账号 `httpx.AsyncClient` 的 cookie jar 注入，并在每次流结束后把 `Set-Cookie` 轮换合并回
  `account.cookies` 加密落盘（v1.4.1），避免“只在内存保留、重启/重建就丢”；显式导入/更新 Cookie 会重建客户端，
  上游响应轮换本身不重建连接池。
- 支持 `DOUBAO_WORK_PROXY` 让聊天、图片 API 与对象存储上传统一出口，降低云主机出口与账号原使用网络不一致的风险。

### 3.3 流式与长连接

- 上游 `SSE_HEARTBEAT` 会重置空闲超时（`DOUBAO_WORK_TIMEOUT` 默认 180 秒是网络空闲，不是思考总时长）；
  另有 1 小时流式硬上限。
- 下游 SSE 每 15 秒发 `: ping`。如果 10 秒内还没有首个可见 token（例如长思考），先提交 HTTP 200 并发送
  `: ping` 保持连接；之后若上游报错会下发显式 OpenAI error 帧，不会伪装成空的成功响应。
- 文本通道保持 v1.3.1 的多通道回溯/去重：`tts_content`、`CHUNK_DELTA`、`STREAM_CHUNK`、
  `STREAM_MSG_NOTIFY`、`FULL_MSG_NOTIFY`，按 1.5 秒宽限与提交基线对账，避免憋字、丢尾段和重复。
- `SSE_REPLY_END` 的 `end_type=1/2/3` 都视为正文结束；读到 `3` 或 `[DONE]` 立即收尾，不等待心跳周期。

### 3.4 账号身份

- 抓取包/离线扫描：保留真实 `device_id`、`web_id`、`client_version=2.x` 与 `SamanthaDoubaoWork` UA；
  删除旧版“转成网页身份”的破坏性逻辑。
- 扫码/浏览器登录/手动 Cookie：登录态仍由 passport 校验；`web_id` 尽量取官网/本地存储值，
  `device_id` 和缺失的 `web_id` 用账号身份确定性生成 16 位数字，跨重启稳定。
- 旧 v1.3.x 已落盘的网页归一化账号：无需重新导入。传输层会忽略其 `profile=web`、`app_id=497858`、
  `pc_version=3.x` 与浏览器 UA，按账号 ID 重用同一个稳定桌面设备号，并直接发送工作模式请求。
- 面板“测试账号”不再刷新官网上下文覆盖身份；账号新增 `identity_source`（`captured` 桌面端抓取 /
  `derived` 稳定派生设备号），面板直接展示，方便判断是否处于“网页 Cookie + 派生桌面设备号”的高风险形态。
- 错误判定以 `extra.decision` 为准：先于外层错误码识别 `type/kind=verify`、`from=shark_admin`、
  `verify_scene/scene`、`subtype`、`log_id`；无论包在 `710022004`、`710020702` 还是其它码/HTTP 状态中，
  都按账号人工验证处理并写入持久化 `verification_required`。`710010702` 是任务运行时不可用，不再标成验证。
- 普通 `710020702`（没有 verify 决策且不是 replay）在无可见输出时轮换 ID 后新会话重试一次，不冷却账号；
  `extra.is_replay=true` 归为 `upstream_replay` 并用全新 ID 重试一次；验证冷却期内面板测试不发送上游请求。
- `STREAM_ERROR` 不再一律吞成固定文案：保留截断且脱敏后的上游 `error_msg`、`is_replay`、`is_retryable`、`log_id`。

## 四、保留 / 删除 / 暂不做

**保留**：Chat Completions 与 Responses、普通/结构化流式、工具桥接、图片输入、账号池/粘滞/并发与冷却、
扫码/浏览器登录/抓取包/离线扫描/导入导出、官方额度与签到、实时模型目录、请求日志与统计。

**删除/停用**：把账号统一改写成网页 `497858 / 3.x` 身份；按 `client_profile` 切换网页形态请求体；
`general_task_param`/`agent_task_param`/本地 workspace 沙箱参数；额外的 `x-request-id`/`x-ttnet-*` 请求头；
面板探活前抓官网上下文覆盖身份；旧 `web_mode` 降级分支（参数保留仅为兼容调用方，不再生效）。

**暂不做**：`a_bogus/msToken` 签名（只在被要求验证码时有意义，不能解除 710022004）；
`curl_cffi` 的 Chrome TLS 指纹模拟（Node 参考插件用普通 HTTPS 也能通过，当前 HTTP/2 + 完整浏览器头已够用，
若后续出现更严格指纹风控再单独评估）；Go 版控制面/多节点调度（当前单实例与账号池满足使用场景）。

## 五、验证边界

- 云主机内没有可用的真实豆包账号，v1.4.0/v1.4.1 的协议字段来自公开项目实测资料与真实客户端抓包，
  并通过本仓库 700+ 条单元/集成测试（含新协议、旧账号自动修复、重放 ID 轮换、verify 决策解析、
  账号验证持久化/冷却保护、Cookie 轮换落盘、心跳续期与预检 `: ping`）。
- 真正的上游验收仍需要在运行实例上用真实账号更新镜像后点击一次「测试账号」并观察流式输出。
  v1.4.1 起若仍报错，面板「最近错误」会保留上游 `error_msg` / `verify_scene` / `log_id` / replay 标记；
  请按 [V1.4.1_REGRESSION_REPORT.md](V1.4.1_REGRESSION_REPORT.md) 第四节完成同一身份验证/重新抓取桌面端 Cookie 后复测。
