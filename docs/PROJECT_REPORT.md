# 项目复盘与成果固化：DoubaoWork2API v1.4.0

[返回项目首页](../README.md) · [协议字段对照](PROTOCOL.md) · [版本说明](../CHANGELOG.md)

本文把 DoubaoWork2API 从“能跑但反复报错”到 v1.4.0 稳定可用的过程、调研来源、踩过的坑、
当前成品的完整执行逻辑和验证边界固化下来。后续维护者不必再靠翻聊天记录猜设计意图。

## 一、当前状态

- **版本**：v1.4.1（本文主体记录 v1.4.0 的调研与重构，v1.4.1 回归修复见第十节），Python 3.10+，FastAPI + httpx，默认监听 `127.0.0.1:18789`。
- **定位**：自部署的豆包工作模型 → OpenAI 兼容网关，提供 Chat Completions、Responses、账号池、
  多 API Key、Web 管理面板、官方额度/签到和请求日志。
- **实际使用反馈**：v1.4.0 更新后轻量使用基本正常；此前 v1.3.x 面板测试稳定报 `710020702`、
  长任务断流和长时间不吐字的问题不再复现。长期稳定性仍以实际使用和日志观测为准。
- **本地验证**：v1.4.0 时全量测试 `712 passed, 1 skipped`；v1.4.1 全量测试 `719 passed, 1 skipped`（均不连接真实账号上游）。`node --check doubao_work2api/web/app.js`、
  `node tests/test_web.js` 和 `git diff --check` 全部通过。自动测试不连接真实账号上游。
- **重要边界**：v1.4.0 的协议来自公开项目源码、真实客户端抓包和本仓库回归测试，不是官方文档或官方合作接口。
  上游字段或风控策略变化时仍可能需要更新默认客户端版本或请求参数。

## 二、问题是怎么一步步暴露的

1. **早期版本**先把网关主体跑通：OpenAI 接口、思考流、账号池、Cookie 导入、管理面板和 Docker 部署。
2. **v1.3.0 / v1.3.1** 做了一轮端到端审计，修了故障转移、多通道正文去重、工具信封拦截和保活等流程级问题；
   但面板「测试账号」和真实智能体调用仍出现 `710020702`、长任务断流或首字长时间空白。
3. **根因不在某一个错误码**：之前把“统一账号身份”理解错了，把账号改成网页会话身份并向工作面发送网页形态的请求体；
   同时携带了桌面工作端的 `general_task_param` 和服务器 Linux 工作目录。身份、请求体、查询参数、请求头和探活流程互相矛盾，
   所以局部补一个字段无法解决。
4. **v1.4.0** 停止猜测，先调研多个公开转 API 项目和真实抓包，再按“账号—请求体—查询参数—请求头—流式—重试—保活”
   全链路重构为同一套桌面工作协议，并让旧版已保存账号运行时自动修复、无需重新导入。

## 三、调研来源与采纳结论

调研对象是公开 GitHub 仓库、npm 包源码和第三方公开的真实客户端抓包文档；只提取协议与工程模式，不复制账号、
个人配置或界面资源。详细字段对照见 [PROTOCOL.md](PROTOCOL.md)。

| 来源 | 关键事实 | 本项目采纳 |
| --- | --- | --- |
| [`dsh-plugin-doubao@0.2.6`](https://unpkg.com/dsh-plugin-doubao@0.2.6/lib/doubao.js) | 直接 HTTPS 调 `/chat/completion`；`aid=582478`、`channel=win`、`client_platform=pc_client`、`samantha_web=1`；三处 `model_item_key` 必须一致；`device_id + fp` 保持稳定；账号触发安全验证时才需要 `a_bogus/msToken` | 采用 aid、设备号/指纹稳定策略、三处模型键和增量解析；其 `conversation_mode=3` 与三个独立实现冲突，未采用 |
| [`yyydsz/doubao2api`](https://github.com/yyydsz/doubao2api) | 工作模式 `agent_mode=1`、`conversation_mode=2`、`mode_id=3`、`need_deep_think=10001`、`use_deep_think=10001`、`support_lazy_fetch_stream=true`；普通模式不带 `general_task_param`；15 秒 `: ping`；号池冷却与会话粘性 | 采用五元组、下游心跳和账号串行/冷却策略；本项目已有 Python 实现，不引入其 Go 服务 |
| [`Nu0vo1212/doubao2api`](https://github.com/Nu0vo1212/doubao2api) | 区分工作模式与普通聊天模式开关；流式 `CHUNK_DELTA` / `STREAM_MSG_NOTIFY` / `STREAM_CHUNK` 拼接；`end_type=1` 正文结束、`3` 整个流结束 | 采用五元组、`end_type` 语义和多通道流式解析思路 |
| [`LAVARONG/DoubaoWork2API`](https://github.com/LAVARONG/DoubaoWork2API) | 基于 2026-12-02 真实桌面客户端抓包：排序的查询参数、18 个真实请求头、完整 `option/ext/client_meta` 字段；实测省略 `general_task_param` 不影响问答；`SSE_HEARTBEAT` 持续上报；`x-flow-trace` 格式为 `04-<32hex>-<16hex>-01` | 作为 v1.4.0 请求形态的主要依据：无沙箱任务参数、真实请求头、查询参数排序、心跳续期与 trace 格式 |
| [`wangchuxiaoji-oss/doubao2api`](https://github.com/wangchuxiaoji-oss/doubao2api) | `/chat/completion` 可能以 200 返回普通 JSON 错误；工作模型没有原生工具调用，需要提示词桥接；图片需先走官方上传通道 | 保留 JSON 错误识别、工具桥接和图片上传链路 |
| [`linguo2625469/workbuddy2api-panel`](https://github.com/linguo2625469/workbuddy2api-panel)、[`yreidev/workbuddy2api-panel`](https://github.com/yreidev/workbuddy2api-panel)、[`ithtelab/workbuddy-manager`](https://github.com/ithtelab/workbuddy-manager) | 工程层面成熟做法：号池权重与冷却、在途租约、粘性会话、SSE 帧重建、首字耗时/吐字速率观测 | 保持本项目已有账号池、粘性和观测能力；不移植其 Go 架构和登录方案 |
| [`lza6/doubao-2api`](https://github.com/lza6/doubao-2api)、[`5201213/doubao-free-api`](https://github.com/5201213/doubao-free-api)、[`lanqian528/chat2api`](https://github.com/lanqian528/chat2api) | Playwright 生成 `a_bogus/msToken`；包装网页全功能（生图/音乐/导出）；多账号 OpenAI 适配参考 | 不作为工作模型主链路；签名无法绕过 `710022004` 安全验证，遇验证码再单独评估 |
| 本项目历史文档与依赖声明 | 早期协议适配参考 `yyydsz/doubao2api`、`3294798852/doubao-work-gateway` 的功能与扫码流程 | 已在 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md) 保留来源与许可说明 |

**交叉验证原则**：只信单一项目的单个字段不可靠；同一字段至少在两个独立实现或真实抓包中出现再采用。
例如 `conversation_mode` 在 `dsh-plugin` 中是 `3`，但 `yyydsz`、`Nu0vo1212` 和真实抓包均为 `2`，最终采用 `2`。

## 四、踩坑复盘

| 坑 | 现象 / 根因 | 现在的处理 |
| --- | --- | --- |
| 把工作账号统一转成网页身份 | `client_profile=web`、`app_id=497858`、`pc_version=3.x`、浏览器 UA，但请求的是工作端 `person-*` 模型，上游返回 `710020702` | 所有账号统一桌面工作身份；旧版网页归一化账号运行时自动修复；网页启动上下文不再写入对话账号 |
| 把服务器路径塞进云端沙箱参数 | `general_task_param` / `agent_task_param` 带网关容器的 Linux workspace，豆包云端沙箱挂载不到目录，探活卡 35～60 秒后报 `710020702` | 彻底移除沙箱任务参数和本地 workspace；工具执行由网关文本桥接交给客户端 |
| 请求头“越多越像浏览器” | 旧版附带 `Origin`、`x-request-id`、`x-lgw-req-sdk-type`、`x-net-sdk-domain-dispatch`、`x-ttnet-bypass-decompression` 等真实客户端不发送的头 | 只保留真实抓包的 18 项头，UA 与账号桌面版本一致；Cookie 仍按账号独立 jar 注入并保留 `Set-Cookie` 轮换 |
| 面板测试前覆盖身份 | 探活前抓 `window._ROUTER_DATA` 并 `pool.update_context`，把刚修好的桌面身份再次改成网页身份 | 删除探活前的上下文刷新；探活只做登录校验与上游请求 |
| 探活遇到瞬时错误不重试 | `710020702` 重试条件写了 `not request._probe_mode`，面板测试一次都不重试 | 无可见输出且未产生内容时，探活同样允许换新会话重试一次；持续失败最多两次且不冷却账号 |
| 上游心跳不续期导致长思考超时 | 上游一直发 `SSE_HEARTBEAT`，但读超时按总时长计算，思考超过 180 秒被误杀 | `SSE_HEARTBEAT` 重置空闲超时；180 秒仅表示两次数据之间的网络空闲；另设单流硬上限 |
| 客户端长时间等不到首包 | 流式预检要等首个可见块才返回 HTTP 200；长思考时客户端只看到空白 | 10 秒宽限：10 秒内首块仍快速返回错误/正常 SSE；超过 10 秒先发 200 + `: ping`，之后每 15 秒续 ping，首字前错误走显式 SSE error 帧 |
| 备用正文通道吞字/重复/憋整段 | 网页/工作端会同时发 `tts_content`、`CHUNK_DELTA`、`STREAM_MSG_NOTIFY`、patch blocks 和完整快照，通道顺序不固定 | 先等 1.5 秒权威通道宽限；提交后按统一已输出正文做前缀与尾部重叠去重，允许其他通道续写；推理相同切片按同一通道判重 |
| 工具拦截误伤普通代码块 | 工具轮为防止泄露工具 JSON 信封，整段缓冲到结束，普通 Markdown 代码块也被憋住 | `ToolEnvelopeStreamGate` 在确认不是工具信封后立即放行普通代码块/文本，只扣留裸 JSON 或围栏 JSON 工具信封 |
| 故障转移后反复取到失败账号 | 本地账号失败不冷却，轮转指针未前进，下一轮仍 `acquire` 到同一个 A 账号后退出循环 | `AccountPool.acquire` 支持 `exclude_ids`，同一请求内 A 失败后切到 B；同账号 fresh 重试仍有次数上限 |
| 在途请求期间刷新上下文打断共享客户端 | `pool.update_context` 修改账号 revision，`transport` 关闭旧 `httpx.AsyncClient`，正在进行的流被断开 | 账号有在途请求/持锁时拒绝修改上下文；面板测试跳过刷新而不是改字段 |
| 图片上传绕过限速且 UA 不一致 | 图片请求不占账号节流锁，还可能使用浏览器 UA 访问桌面上游 | 图片上传纳入账号串行节流与最小间隔，统一使用桌面 UA |
| 流式成功日志早于终止帧 | 先记成功再 `yield finish_reason`，客户端看到终止帧就断开时不拉 `[DONE]`，被误记为未完成 | 在发送终止帧之前完成 usage 与成功记录 |
| 每请求创建空 workspace 目录 | `_workspace()` 每次 `mkdir` 一个永不清理的空目录 | 不再创建目录，仅保留发送到上游的路径字符串（现已不发送） |
| 旧账号兼容 | 用户已经导入的一批 v1.3.x 账号不想重新扫码/抓取 | 传输层和导入层都能识别 `profile=web`、`497858`、`3.x`、浏览器 UA 并派生稳定 16 位桌面设备号；重复导入幂等 |

## 五、当前成品的执行逻辑

### 1. 总链路

```text
客户端（DSH / Hermes / 任意 OpenAI 客户端）
  │  Authorization: Bearer <API Key>
  ▼
FastAPI 路由层（app.py）
  ├─ /admin/*            管理面板、账号导入、测试、设置、日志
  ├─ /v1/models          官方实时模型目录 + 内置快照
  ├─ /v1/chat/completions
  └─ /v1/responses
  ▼
请求校验与转换（request_contract.py / compatibility.py / history.py / responses.py）
  ├─ Chat ↔ Responses 历史与工具调用转换
  ├─ 图片 URL/Base64 校验、SSRF 防护、官方上传
  ├─ JSON Schema / 输出预算 / 停止序列
  └─ 工具定义转换为提示词信封
  ▼
账号选择与排队（affinity.py / accounts.py / pool）
  ├─ 会话亲和 + 粘性，优先切换未尝试账号
  ├─ 每账号串行锁 + 最小间隔（默认 3 秒）+ 队列等待上限
  ├─ 冷却/登录失效/风控验证状态过滤
  └─ API Key 权限、模型白名单、并发限制
  ▼
请求组装（protocol.upstream_payload + transport.py）
  ├─ 固定桌面工作模式五元组与完整 option/ext/client_meta
  ├─ 三处 model_item_key 与 reasoning_effort 对齐
  └─ 真实查询参数、18 项请求头、独立 Cookie jar
  ▼
上游 /chat/completion（SSE 或普通 JSON）
  ▼
流式解析（sse.py / upstream_text.py / service.py）
  ├─ SSE_HEARTBEAT / SSE_ACK / SSE_REPLY_END 状态机
  ├─ tts_content 权威通道 + CHUNK_DELTA/patch/快照回退
  ├─ 多通道去重、宽限窗口、推理块与正文块分离
  └─ end_type=1/2/3 与 [DONE] 收尾
  ▼
输出（tool_bridge.py / responses.py / app.py）
  ├─ 工具信封拦截 → OpenAI tool_calls
  ├─ JSON 结构化输出缓冲校验
  └─ 下游 SSE：role 帧、正文/思考增量、usage、finish_reason、[DONE]
  ▼
日志与统计（usage.py / logs.py）→ SQLite 元数据 + 面板
```

### 2. 身份与账号导入

- **唯一原则**：账号身份、查询参数、请求体、UA、版本号必须属于同一套**桌面工作端**配置。
- 抓取包/离线扫描保留真实 `device_id`、`web_id`、`2.x` `client_version` 和 `SamanthaDoubao*` UA。
- 扫码/独立浏览器登录/手动 Cookie：passport 校验登录态，官网页面只辅助拿 `web_id`；缺失的 `device_id`/`web_id`
  用 `hashlib.sha256(seed)` 生成 16 位、以 `7` 开头的稳定数字，账号重启不变。
- 账号文件使用 AES-256-GCM 加密，密钥 `accounts/.account-vault.key` 单独保存；导出 JSON 为可读迁移格式，
  不应上传到公开仓库或聊天工具。面板测试不再改写账号身份。
- 登录态接口 `passport/account/info/v2/` 只确认 Cookie 对应用户；对话请求不再读取官网 `aid/pc_version/UA`。

### 3. 上游请求固定形态

| 项目 | 值 |
| --- | --- |
| 端点 | `POST https://www.doubao.com/chat/completion`（可用 `DOUBAO_WORK_UPSTREAM` 改域名） |
| 工作面五元组 | `agent_mode=1`、`conversation_mode=2`、`mode_id="3"`、`need_deep_think=10001`、`use_deep_think="10001"` |
| 流式开关 | `support_lazy_fetch_stream=true`、`is_old_user=true`、`sse_recv_event_options.support_chunk_delta=true` |
| 模型键 | `conversation_init_ext`、`model_config`、`aggregate_params` 三处相同 `model_item_key` |
| 思考档位 | `low/medium/high/xhigh/max` → 官方整数 `3/4/5/6/7`；init/aggregate 用字符串，`model_config` 用整数 |
| 会话字段 | 新会话 16 位数字 `local_conversation_id`、UUIDv1 形态 `local_message_id`；续接带真实 `conversation_id/last_section_id` |
| 禁止字段 | 不发送 `general_task_param`、`agent_task_param`、`task_input_json`、本地 workspace、`ext.fp` |
| 查询参数 | `aid/real_aid=582478`、`channel=win`、`client_platform=pc_client`、`device_platform=web`、`doubao_device_platform=desktop`、`web_platform=desktop`、`pc_version=2.38.7`（账号抓取值优先）、`runtime_version=3.48.1`、`chromium_version=147.0.7727.149`、`version_code=20800`、`samantha_web=1`、`use-olympus-account=1`；按 key 排序编码 |
| 请求头 | 真实抓包的 18 项：`sec-ch-ua*`、`agw-js-conv: str, str`、`last-event-id: undefined`、`accept: */*`、`sec-fetch-*`、`referer`、`accept-language`、`priority`、`user-agent`、`content-type`、`x-flow-trace`；不含 `Origin`、`x-request-id`、`x-ttnet-*` |
| Cookie | 每账号独立 `httpx.AsyncClient` cookie jar；不手工拼 Cookie 头，保留上游 `Set-Cookie` 轮换 |

默认值集中在 `doubao_work2api/transport.py` 和 `config.py`：`CHAT_AID="582478"`、`DEFAULT_PC_VERSION="2.38.7"`、
`DEFAULT_RUNTIME_VERSION="3.48.1"`、`DEFAULT_CHROMIUM_VERSION="147.0.7727.149"`、`DESKTOP_PRODUCT="SamanthaDoubaoWork"`。

### 4. 流式保活、重试与错误语义

- **上游空闲超时**：`DOUBAO_WORK_TIMEOUT` 默认 180 秒，指两次收到上游数据之间的空闲；`SSE_HEARTBEAT` 会重置该计时。
  单流硬上限为 `max(空闲超时, 3600 秒)`。
- **下游保活**：所有流式响应每 15 秒发送 `: ping\n\n`。Chat Completions 预检有 10 秒宽限：
  10 秒内首块到达则按旧逻辑快速报 HTTP 错误或开始正常输出；10 秒后仍无首块则先提交 HTTP 200 发 `: ping`，
  之后首字前错误以 `data: {"error": ...}` + `[DONE]` 返回，不再出现 200 空响应。
- **结束判定**：`SSE_REPLY_END` 的 `end_type=1` 正文结束、`2` 兼容处理、`3` 整个流结束，均按完成收尾。
- **710020702**：会话/身份类拒绝。没有可见输出且未产生内容时，换新会话 fresh 重试一次（含探活）；持续失败最多两次，
  不冷却账号，并允许服务层切换下一个账号。
- **710022004**：账号级安全验证。同账号短重试 3 次（0.8/1.5/3.0 秒）仍失败则冷却 30 分钟并到期探测；
  重新导入 Cookie 不解除，必须在官方客户端/官网完成验证。
- **401 / 710012001**：登录失效，自动停用账号；重新扫码或导入新 Cookie 自动启用。
- **429**：冷却中、队列超时或并发上限；带 `Retry-After` 与明确错误码。
- **空响应 / 流不完整**：请求级失败，不整体冷却账号。
- **原生会话复用**：默认关闭的实验能力；工具调用轮始终新建会话并携带完整历史。

### 5. 工具、结构化输出与图片

- 工具调用是**文本桥接**：工具定义转成提示词，模型输出约定 JSON 信封，网关解析并校验为 OpenAI `tool_calls`；
  工具由客户端执行，再以 `role: "tool"` 返回。上游不具备原生函数协议，不执行模型返回的代码。
- 工具信封和 JSON 结构化输出先缓冲校验后再发送；普通文本与确认不是工具信封的 Markdown 代码块实时增量输出。
- 图片支持 URL/Base64，PNG/JPEG/WebP/GIF，每次最多 8 张、单张 10 MiB、总计 20 MiB；
  远程 URL 只允许公网 80/443，拒绝内网地址、登录凭证和指向内网的重定向。
- 图片先上传到豆包官方存储并注册到当前账号，再随聊天请求发送；授权和图片 URI 不在账号间共享；
  图片只在内存处理不落盘。图片上传同样受账号串行节流约束。

### 6. 管理面板与持久化

- 面板页面：**总览、账号、用量、自动化、设置、日志**；模型清单在总览底部，可实时同步官方目录并逐模型测试。
- 数据目录 `data/`：`settings.json`（密码哈希、Key 哈希与运行配置）、`requests.sqlite3`（请求元数据与 30 天历史）、
  `response-replay.key`（思考/压缩回放加密）、`benefits.json`（签到记录）、`routing.json`（转发策略与预算）。
- `accounts/`：加密账号文件与 `.account-vault.key`，备份必须同时保留；日志不保存提示词、正文或 Cookie，API Key 只存哈希。

## 六、保留 / 删除 / 暂不实现

| 类别 | 内容 |
| --- | --- |
| **保留** | Chat Completions、Responses、普通/结构化流式、工具桥接、图片输入、思考回放与压缩、账号池/粘滞/冷却/并发限制、扫码/浏览器登录/Windows 抓取包/离线扫描/导入导出、官方额度与签到、实时模型目录、请求日志与统计、Web 面板 |
| **删除 / 停用** | 网页 `497858 / 3.x` 身份归一化；按 `client_profile` 切换网页请求体；`general_task_param` / `agent_task_param` / 本地 workspace；多余 `x-request-id`、`x-ttnet-*`、`Origin` 等头；探活前抓官网覆盖身份；旧 `web_mode` 分支 |
| **暂不做** | `a_bogus/msToken` 签名（只在触发验证码时有意义，且不能解除 710022004）；`curl_cffi` TLS 指纹模拟（当前普通 HTTP/2 + 完整浏览器头在实际使用中基本正常，出现更严风控再评估）；原生工具调用（上游不提供）；生图/生视频/内置联网/Anthropic Messages/后台 Responses |

## 七、配置速查

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DOUBAO_WORK_HOST` / `DOUBAO_WORK_PORT` | `127.0.0.1` / `18789` | 监听地址与端口（首次初始化生效） |
| `DOUBAO_WORK_ADMIN_PASSWORD` | `admin` | 面板管理员密码，首次初始化生效；生产必须修改 |
| `DOUBAO_WORK_API_KEY` | `sk-local-change-me` | 首个模型 API Key，首次初始化生效；生产必须修改 |
| `DOUBAO_WORK_TIMEOUT` | `180` | 上游网络空闲超时秒数，`SSE_HEARTBEAT` 会续期 |
| `DOUBAO_WORK_MIN_INTERVAL_SECONDS` | `3.0` | 同账号上游请求最小间隔初始默认值，可在面板修改 0～60 |
| `DOUBAO_WORK_QUEUE_WAIT_SECONDS` | `60` | 同账号排队等待上限秒数 |
| `DOUBAO_WORK_COOLDOWN_SECONDS` | `60` | 普通限流/故障冷却秒数 |
| `DOUBAO_WORK_CHALLENGE_COOLDOWN_SECONDS` | `1800` | `710022004` 验证失败冷却秒数 |
| `DOUBAO_WORK_PC_VERSION` | `2.38.7` | 桌面工作请求默认 `pc_version`（账号抓到 `2.x` 时优先用账号值） |
| `DOUBAO_WORK_RUNTIME_VERSION` | `3.48.1` | 桌面工作请求 `runtime_version` |
| `DOUBAO_WORK_APP_ID` | 空（实际 `582478`） | 显式覆盖工作端 `aid`；网页值 `497858` 会被忽略 |
| `DOUBAO_WORK_DEFAULT_MODEL` | `person-deepseek-v4-1-flash-261017` | 初始默认模型 |
| `DOUBAO_WORK_DATA_DIR` / `DOUBAO_WORK_ACCOUNTS_DIR` | `data` / `accounts` | 数据与加密账号目录 |
| `DOUBAO_WORK_UPSTREAM` | `https://www.doubao.com` | 上游域名；只影响聊天请求，passport 校验仍访问官方域名 |

运行配置（默认模型、超时、最小间隔、冷却等）首次读取环境变量，后续在面板保存并持久化到 `data/settings.json`。

## 八、部署与升级

推荐 Docker 部署：

```bash
cp .env.example .env
# 编辑 .env：设置强管理员密码、强 API Key；按需调整端口和目录
docker compose pull
docker compose up -d
```

- 默认仅映射宿主机 `127.0.0.1:18789`；需要远程访问时放在 HTTPS 反向代理后，不要直接把端口裸露公网。
- 已有 `accounts/`、`data/` 直接复用；v1.4.0 会自动兼容旧版网页归一化账号，无需重新导入。
- 升级后验收：① 面板「账号 → 测试账号」不再报 `710020702`；② DSH/Hermes 发起一轮长任务，观察 `: ping`、逐段吐字、
  工具调用轮与收尾正常；③ 若仍有错误，记录完整 `error_msg`、耗时、发生在首字前还是流中，以及同时间容器日志中的账号记录。
- 不要把 `accounts/`、`data/`、`.env`、账号导出 JSON、运行日志上传到 GitHub；`.gitignore` 已忽略这些路径。

## 九、维护原则与验证边界

1. **先调研再改协议**：至少对照两个独立实现或真实抓包；不要因为一个模型/审查说“很完美”就直接上生产。
2. **单一事实来源**：身份、查询参数、请求体、UA 版本、流式解析必须自洽；改默认版本时同步检查 `transport.py`、`config.py`、
   `.env.example`、文档与测试。
3. **端到端验证优先**：单次 HTTP 成功不代表智能体任务能完成；至少覆盖长思考首字、工具轮、JSON 结构化和一轮完整任务。
4. **真机边界如实说明**：CI 与本地测试使用模拟上游，不能代替真实账号；没有真机结果时不要宣称“已彻底解决”。
5. **上游变化应对**：若官方客户端升级后出现新拒绝码，先抓包对比 `pc_version/runtime_version/chromium_version` 与请求头，
   不要盲目增加 `general_task_param` 或恢复网页身份；`710022004` 走官方验证流程，不做绕过。

相关文档：[账号与导入](ACCOUNTS.md)、[API 与配置](API.md)、[接入智能体](INTEGRATION.md)、
[部署与备份](DEPLOYMENT.md)、[Windows 抓取](CAPTURE.md)、[协议字段对照](PROTOCOL.md)、[版本说明](../CHANGELOG.md)。

## 十、v1.4.1 后续修复（2026-12）

v1.4.0 上线约一天后（2026-12-26 10 点左右）再次出现持续 `710020702`。复核公开实现与本仓库代码后确认，
v1.4.0 在重试时复用了同一组 `local_conversation_id`/`local_message_id`/`unique_key`/`block_id`，并把
`local_conversation_id` 误写成纯 16 位数字（真实抓包带 `local_` 前缀）；上游会把相同 ID 的再次发送判为重放
（`710020702`，`extra.is_replay=true`）。同时，风控验证决策 `extra.decision` 可能包在 `710020702` 等任意外层码里，
v1.4.0 只按外层 `710022004` 判断，且验证状态与派生/桌面身份来源没有持久化区分，面板探活还会绕过冷却直接打上游。

v1.4.1 已针对上述确定性缺陷做回归修复：所有重试/续接轮换全套请求 ID、按 `extra.decision` 判定验证并持久化、
`identity_source` 区分桌面端抓取与派生设备号、Cookie 轮换加密写回、新增 `DOUBAO_WORK_PROXY`、冷却期测试不发请求、
`710010702` 不再误标验证、保留脱敏后的上游错误信息。完整根因、改动文件、用户升级恢复步骤与引用来源见
[docs/V1.4.1_REGRESSION_REPORT.md](V1.4.1_REGRESSION_REPORT.md)。

## 十一、v1.4.2 补充修复（2026-12）

v1.4.1 只在“验证决策 + `710020702` 外壳”下立即暂停账号；当上游把 `extra.decision.type=verify` 包在
`710022004` 外层时，错误码恰好等于 `710022004`，会误入“同账号短重试 3 次”路径，对已要求人工验证的账号
连发 4 次被拒请求、放大风控。v1.4.2 给 `UpstreamChallengeError` 增加 `from_decision` 标志，凡来自解析出的
verify 决策（任意外层码）一律立即暂停；纯 `710022004`（无决策）仍保留短重试。同时把 `api_key` 设为
`repr=False`，与 `admin_password`/`proxy` 一致，避免配置 repr 泄露网关 Key。全量测试 `721 passed, 1 skipped`。
