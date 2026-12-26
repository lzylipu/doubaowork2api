# 版本说明

## v1.4.2 · 2026-12-26

- **修复风控验证决策被包在 `710022004` 外层时仍被连发 3 次重试**：v1.4.1 只在“验证决策 + `710020702` 外壳”下立即暂停；当上游把 `extra.decision.type=verify` 包在 `710022004` 里时，错误码恰好等于 `710022004`，会走进“同账号短重试 3 次”路径，等于对已要求人工验证的账号再连发 4 次被拒请求、放大风控。现在 `UpstreamChallengeError` 携带 `from_decision` 标志，凡来自解析出的 verify 决策（任意外层码）一律立即暂停账号，不再重试；纯 `710022004`（无决策）仍保留短重试。
- **API Key 不再出现在 `Settings` 的 repr 中**：`transport` 用 `repr(settings)` 参与客户端缓存版本计算，而 `api_key` 此前未像 `admin_password`/`proxy` 一样设置 `repr=False`，属于泄露隐患；已统一隐藏。
- 新增回归测试：`test_verify_decision_inside_710022004_does_not_retry`、`test_bare_710022004_without_decision_still_retries`；全量测试 `721 passed, 1 skipped`。

## v1.4.1 · 2026-12-26

这一版针对 v1.4.0 运行约一天后再次出现 `710020702` 的回归做**会话重放、风控判定与身份一致性修复**。重点不是放宽重试，而是先消除网关自己制造的重放，再把上游真实的风控决策读出来并按账号级验证处理。完整说明见 [docs/V1.4.1_REGRESSION_REPORT.md](docs/V1.4.1_REGRESSION_REPORT.md)。

- **修复重试把同一个请求原样再发一次（字节级重放）**：v1.4.0 的 `fresh_payload` 只是 `copy.deepcopy(payload)`，`710020702` 重试时 `local_conversation_id`、`local_message_id`、`unique_key`、`block_id`、`create_time_ms` 全都相同；`710022004` 同账号重试也会复用旧的 `unique_key`/`local_message_id`。上游会把相同 `local_conversation_id` 的再次请求判为 `710020702 system error`（`extra.is_replay=true`），导致“越重试越失败”。现在每次发送与重试（新会话、续接、挑战重试、`710020702` 重试）都通过 `rotate_payload_ids()` 轮换全部请求 ID，续接只保留 `conversation_id/section_id`。
- **修复 `local_conversation_id` 格式**：按真实桌面抓包恢复为 `local_<16 位数字>` 前缀；v1.4.0 错发成纯 16 位数字，且续接时置空。
- **按 `extra.decision` 识别风控验证，而不是只认 `710022004`**：`STREAM_ERROR` / HTTP 错误体中的 `extra.decision`（JSON 字符串或对象，支持 `type/kind=verify`、`from=shark_admin`、`verify_scene/scene`、`subtype`、`log_id`）现在先于外层错误码判断；即便上游把验证包在 `710020702` 或其它码里，也按风控验证处理，不再当作普通流错误反复重试或换账号扩散。`710010702` 修正为任务运行时不可用，不再误标账号“需官网验证”。
- **账号验证状态真正落盘并防止越测越风控**：账号新增 `verification_required` 持久化字段；任何 verify 决策都会暂停账号并进入冷却。面板「测试」在冷却期内直接提示剩余时间且**不发送上游请求**（此前可用恢复探针绕过 30 分钟冷却，验证后连续点测试等于继续硬撞）；更新 Cookie 或清除冷却后才会重新探测。
- **保留可操作的上游错误摘要并脱敏**：不再把 `STREAM_ERROR` 一律吞成 `upstream stream error`；保留截断后的 `error_msg`（如“当前对话人数过多”）、`is_replay`、`is_retryable`、`log_id`，同时正则擦除 `sessionid/sid_tt/ttwid/msToken/a_bogus/s_v_web_id/odin_tt` 等敏感值，方便面板和日志直接看到真实原因。
- **Set-Cookie 轮换真正回写并加密落盘**：此前注释声称保留轮换，但 Cookie 只存在内存 `httpx` jar 中，重载/重建客户端就丢。现在每次流结束把 jar 合并回账号、更新加密账号文件（不因轮换重建连接池，显式导入仍会重建）。
- **身份来源透明化**：账号新增 `identity_source`（`captured` 桌面端真实抓取 / `derived` 派生设备号），面板「设备信息」直接显示。Windows 抓取包/离线扫描保留真实桌面 `device_id/UA` 标为 captured；扫码、浏览器登录、纯 Cookie 导入标为 derived，提醒这类账号更容易在风控上被按“设备号不真实”识别。
- **可选统一出口代理**：新增 `DOUBAO_WORK_PROXY`（聊天、图片 API、对象存储上传均复用），供云主机/机房部署账号走与平时官方客户端相同出口；代理值含密码时不会出现在配置 repr/日志中。
- 新增 `tests/test_v1_4_1.py` 7 条回归测试（ID 轮换、重放重试、verify 决策、账号验证持久化与冷却保护、Cookie 轮换落盘、身份来源、代理客户端）并更新旧重试/协议断言；全量测试通过。

## v1.4.0 · 2026-12-25

这一版是对照多个公开转 API 项目与真实客户端抓包做的**上游协议与连接层重构**，目标是解决 v1.3.x 面板「测试账号」与智能体请求持续报 `710020702`、长任务断流、首字长时间空白的问题。完整调研对照见 [docs/PROTOCOL.md](docs/PROTOCOL.md)。

- **修正账号身份与请求形状互相矛盾**：v1.3.x 把账号强制归一化为网页身份（`client_profile=web`、`app_id=497858`、`pc_version=3.x`、浏览器 UA、`device_id=web_id`），请求体却仍使用工作端模型键并切换为网页聊天形态，导致上游工作面拒绝。v1.4.0 起所有账号统一使用桌面工作端请求：
  - 请求体固定 `agent_mode=1`、`conversation_mode=2`、`mode_id="3"`、`need_deep_think=10001`、`use_deep_think="10001"`、`support_lazy_fetch_stream=true`、`is_old_user=true`；三处 `model_item_key` 与 `reasoning_effort`（init/aggregate 字符串、model_config 官方整数）保持一致。
  - 删除请求体中的 `general_task_param`、`agent_task_param`、`task_input_json` 与服务器本地 Linux workspace，网关不再把豆包云端沙箱指向不存在的目录；工具调用继续由网关文本桥接执行。
  - 补齐真实客户端 `option`/`ext`/`client_meta`/`queue_client_state`/`local_permissions` 字段，保留新会话与续接会话、图片块插入。
- **查询参数与请求头按真实抓包重建**：`aid/real_aid=582478`、`channel=win`、`client_platform=pc_client`、`device_platform=web`、`doubao_device_platform=desktop`、`web_platform=desktop`、`pc_version=2.38.7`（默认，可环境变量配置）、`runtime_version=3.48.1`、`chromium_version=147.0.7727.149`、`version_code=20800`、`samantha_web=1`、`use-olympus-account=1`，查询参数按字母序编码；`web_tab_id` 按账号稳定，`x-flow-trace` 按真实 `04-<32hex>-<16hex>-01` 形态生成。请求头收敛为真实客户端的 18 项，移除 `Origin`、`x-request-id`、`x-lgw-req-sdk-type`、`x-net-sdk-domain-dispatch`、`x-ttnet-bypass-decompression`、`x-tt-passport-csrf-token` 等额外头；对话 UA 优先保留抓取到的 `SamanthaDoubao*` 桌面 UA，缺失时使用 `SamanthaDoubaoWork/<版本>`。
- **账号导入不再破坏桌面身份**：`identity.complete_import_document` 只调用 passport 校验登录态，不再抓官网 `/chat/` 页面并用网页上下文覆盖账号。Windows 抓取包/离线扫描保留真实 `device_id`、`web_id`、`2.x` 客户端版本与 Samantha UA；扫码/浏览器登录/手动 Cookie 及旧版 `profile=web / 497858 / 3.x` 账号使用按账号身份确定性生成的 16 位桌面设备号（重复导入幂等、跨重启稳定），网页启动上下文不再进入对话账号。
- **面板「测试账号」不再覆盖身份，并允许一次 fresh 重试**：移除测试前 `_fetch_web_context` + `pool.update_context` 覆盖；`710020702` 在无可见输出时允许换新会话重试一次（包括探活），持续失败最多 2 次且不冷却账号；`710022004` 仍进入官方验证冷却。
- **长连接保活补齐**：
  - 上游 `SSE_HEARTBEAT` 现在会重置网络空闲超时（`DOUBAO_WORK_TIMEOUT` 默认 180 秒仅指两次数据之间的空闲，不是模型思考总时长），并设置 1 小时单流硬上限。
  - 下游流式预检增加 10 秒宽限：10 秒内拿到首块仍按原逻辑快速返回 HTTP 错误或开始 SSE；长思考超过 10 秒先提交 HTTP 200 并发送 `: ping`，随后每 15 秒继续 `: ping`，后续首字前错误以显式 SSE error 帧返回，不再出现 200 空响应或长时间无首包。
  - `SSE_REPLY_END` 的 `end_type=1/2/3` 均视为完成；保留 v1.3.1 的多通道正文回溯/去重和工具轮代码块渐进流式。
- **文档与界面同步**：新增 [docs/PROJECT_REPORT.md](docs/PROJECT_REPORT.md) 固化从反复报错到 v1.4.0 的调研过程、引用来源、踩坑记录与当前完整执行逻辑；新增 `docs/PROTOCOL.md` 作为字段级对照。更新 README、账号/API/抓取/部署/接入文档、账号导入页提示与模块注释，删除旧“网页会话身份”描述；`docker-compose.yml` 增加预构建镜像名，支持 `docker compose pull && docker compose up -d` 升级。
- 新增 `tests/test_v1_4_0.py` 9 条回归测试，并更新旧协议/身份相关断言以匹配桌面工作端契约；全量测试通过。

## v1.3.1 · 2026-12-25

这一版是 v1.3.0 之后的**全盘第三视角代码审计**修复，重点不是加功能，而是把几处会让智能体仍表现“时好时坏”的
真实流程缺陷补上，并补了 11 条回归测试：

- **多账号故障转移真正生效**：`AccountPool.acquire` 新增 `exclude_ids`，服务层把本轮已尝试过的账号排除。
  此前亲和账号失败后（请求级 `710020702` 不冷却账号，轮转指针又没前进）下一轮会再次拿回同一个已失败账号并
  直接退出循环，备用账号永远得不到尝试；现在 A 失败（含同账号 fresh 重试一次）后会正常切到 B。
- **备用正文回退更稳、更完整**：
  - 宽限窗口严格生效：`CHUNK_DELTA` / `text_block` 即使超过 24 字或带句末标点，也不再绕过 1.5 秒宽限提前
    锁定回退；服务主循环在等待上游时每 0.2 秒唤醒检查一次宽限期（不会取消上游流），上游静默也能按时分段输出。
  - 提交后的回退流不再锁定单一来源：delta / patch blocks / snapshot 可以交错续写，按统一已输出正文做前缀、
    尾部重叠去重；后续切片来自另一通道或延迟全量快照时只吐新增部分，既不丢尾段也不重复整段。
  - 推理通道（`CHUNK_DELTA _thinking` / text_block）改为按“同一通道连续完全相同切片”判重，不再用
    `previous.endswith(text)` 误吞合法重复尾字（如 `abc` 后继续 `c`）。
- **工具轮普通 Markdown 代码块恢复渐进流式**：`ToolEnvelopeStreamGate` 只在围栏开头和正文首字符尚无法排除
  工具信封时缓冲；一旦确认是普通代码块（如 ` ```python `）就立刻逐段放行，不再整块憋到流结束。裸 JSON 信封
  与围栏 JSON 工具信封仍然完整扣住，交由 `parse_tool_response` 统一消费，不泄露原始 `{"type":"tool_calls"}`。
- **修复在途请求期间刷新账号上下文打断共享 HTTP 客户端**：`update_context` 在账号有在途请求/持有锁时拒绝
  修改（面板「测试账号」会跳过刷新而不是改字段）。此前流式请求期间修改 `web_id/app_id/...` 会让
  `transport._client_for` 判定 revision 变化并 close 掉正在被该请求使用的共享 `httpx.AsyncClient`，表现为
  莫名为 DSH 断流/网络错误。
- **图片上传纳入账号限速串行并统一 UA**：`upload_image` 现在与聊天/元数据请求共用 `_pace_locks` 与
  `_next_allowed` 间隔，且按账号画像使用浏览器 UA（网页账号不再发桌面工作端 UA），修复图片请求绕过
  “同一账号任意时刻只发一个上游请求”与身份 UA 混用的风险。
- **流式成功日志时序**：在 yield 终止 `finish_reason` 帧之前完成 usage/成功记录。客户端看到 finish_reason
  就停止读取（不拉 `[DONE]`）时不再被误记为 `request ended before completion`。
- **去掉每请求空目录泄漏**：`_workspace()` 只生成发送给上游的路径字符串，不再每次请求 `mkdir` 一个永不清理的
  空目录。
- 新增 `tests/test_v1_3_1.py`（11 条）并更新 `tests/test_v1_3_0.py` 中依赖“超额立即提交”的旧断言；
  既有 `test_v1_0_13.py` 的权威 `tts_content` / 回退完整性断言继续通过。

## v1.3.0 · 2026-12-25

- **修复“上游失败被吞成 200 空回复”，DSH 不再报 `returned a completed response with no content`**：
  `/v1/chat/completions`（以及 `/v1/responses`）流式响应在收到上游 `SSE_ACK` / `SSE_HEARTBEAT` 时不再提前提交
  HTTP 200，也不再发送空的 `role: assistant` 帧；必须等首个真实正文、思考或工具调用到达才提交 200 并开始输出。
  在此之前发生 `710020702`、断流或账号错误时，直接返回真实 HTTP 错误码和 OpenAI 错误 JSON，客户端可以准确重试。
- **修复无 `tts_content` 时死憋整段不吐字**：备用 `CHUNK_DELTA` / `text_block` 通道先等待 1.5 秒宽限窗口；
  若权威 `tts_content` 未出现，达到 24 字符、句末标点且不少于 8 字符、或宽限超时且不少于 8 字符时，立即提交并
  逐段增量输出（期间仍轮询等待权威通道）。提交后锁定单一来源、快照只吐新增后缀、忽略迟到 `tts_content`，避免重复
  （v1.3.1 起收紧为统一 1.5 秒宽限窗口、支持跨通道续流，不再按长度/标点抢跑，也不再锁定单一来源）；
  短回复仍在结束时由 `finish()` 完整兜底。
- **请求最小间隔可在面板配置**：`min_request_interval_seconds` 纳入运行配置（`0～60` 秒，默认由 `1.5` 调为 `3.0`），
  面板「运行配置」可直接修改并持久化，重启后生效；`.env` 的 `DOUBAO_WORK_MIN_INTERVAL_SECONDS` 仍是初始默认值。
  同一账号严格串行、同一时刻只向上游发送一个请求的约束不变。
- 旧 `settings.json` 自动补齐 `min_request_interval_seconds`，不会重置已有管理员密码、API Key 或其他运行配置。
- 新增 `tests/test_v1_3_0.py` 回归：心跳后上游失败返回真实 HTTP 错误、宽限/长度/快照后缀增量回退、迟到 tts 不重复、
  上游未结束前分段吐字；更新 `test_v1_0_12.py` 旧“心跳即发 role”断言。

## v1.2.2 · 2026-12-25

- **修复网页会话账号仍携带桌面工作客户端任务参数，导致所有请求约 35 秒后报 `710020702`**：v1.1.0 把导入账号统一成网页身份
  （`client_profile=web`、`app_id=497858`、浏览器 UA、网页查询参数），但请求体仍带桌面工作端的 `general_task_param` /
  `agent_task_param`、Linux 沙箱工作区和 `agent_mode=1`。混合身份下上游工作沙箱初始化约 35 秒后失败，即使只是“只回复 OK”。
- 网页画像账号现在发送浏览器形态请求体（与官方网页 `/chat/completion` 一致）：移除 `general_task_param`、`agent_task_param`、
  沙箱工作区、`agent_mode` 等桌面工作模式字段；`need_deep_think` 按档位使用网页模式的 `1`（思考）/ `3`（深度），
  保留 `model_config`、`conversation_init_ext`、`aggregate_params` 中的模型选择与 `reasoning_effort`，并携带 `ext.fp`。
- 桌面画像账号仍保留原来的工作端请求体，避免影响旧桌面导入账号。
- 新增 `tests/test_v1_2_0.py` 回归用例：网页画像请求体不得再包含任何工作沙箱/代理任务字段。

## v1.2.1 · 2026-12-25

- **修复面板测试卡 116 秒后报 `710020702`、并把同时运行的 DSH 拖到超时**：无工具请求此前仍带
  `agent_mode=1`，会让豆包云端工作沙箱尝试挂载网关容器里的 Linux 工作目录；网页会话身份下这个沙箱起不来，
  约 60 秒后返回 `710020702`，重试一次后共占用账号 110 多秒。期间 DSH 只能在账号锁后排队，其客户端约 90 秒超时，
  于是日志出现 `request ended before completion`。
- 所有发往 `/chat/completion` 的请求统一设 `agent_mode=0`（含面板测试、纯文本聊天、工具轮）。网关自己负责工具桥接，
  不再让豆包内置工作代理启动沙箱；普通回应仍走 `need_deep_think=10001` 的深度思考通道。
- 面板探测请求遇到 `710020702` 时不再二次重试，失败立即释放账号，避免一次测试锁住账号两分钟。
- 更新 `tests/test_native_tools.py` 的纯文本断言；新增 `tests/test_v1_2_0.py` 两条回归（纯文本请求禁用上游 agent mode、
  探测不重试且不冷却账号）。

## v1.2.0 · 2026-12-25

- **修复智能体“没跑两句话就报 710020702”**：v1.0.13 让工具调用轮也复用豆包原生会话，实测上游续接会在约 35 秒后返回
  `710020702 系统错误`，随后账号被误冷却 5 秒，客户端快速重试又连续收到 429。
- 工具调用轮（带 `tools` 的请求）、图片请求与探测请求现在**始终创建新会话并发送完整历史**；
  「复用已验证的上游原生会话」改为默认关闭的实验开关，仅对纯文本请求生效。
- `710020702` 按流级/系统错误处理：不再冷却或停用账号；若发生在复用的原生分支上，自动丢弃该分支、对该模型熔断原生复用 30 分钟，
  并在没有可见输出/缓冲内容时改用新会话重试一次；新会话出现 `710020702` 且无可见输出时同样自动重试一次。已输出部分内容时不重试，避免重复输出。
- 面板「转发策略」与 README、接入文档、账号文档同步说明实验开关与 710020702 行为。
- 更新 `tests/test_native_tools.py` 期望工具轮不复用；新增 `tests/test_v1_2_0.py`（5 条）覆盖默认关闭、复用分支 710020702 回退新会话、
  新会话 710020702 重试、部分输出不重试且不冷却账号、工具请求永不原生复用。

## v1.1.0 · 2026-12-25

- **账号身份入口收口**：新增 `doubao_work2api/identity.py`，统一完成登录态校验与网页会话身份补全
  （`client_profile=web`、`app_id=497858`、官网 `pc_version`/`web_id`、浏览器 UA、`fingerprint`、`identity_id`）。
  手动粘贴、JSON/抓取包导入、更新 Cookie、扫码、浏览器登录与同机离线扫描现在走同一套规则。
- **修复同机离线扫描绕过归一化**：此前 `/admin/accounts/scan-offline` 直接把电脑版身份写入账号池，
  与「导入后统一转网页身份」不一致，可能触发 `710022004`；现在必须先归一化成功再落库，失败返回 409 且不保存。
- 修复 Windows 离线扫描 Cookie 密钥重复 DPAPI 解密，并兼容 `%LOCALAPPDATA%\DoubaoWork\User Data`
  与旧版 `%LOCALAPPDATA%\Doubao\User Data` 两个客户端数据目录。
- **去复刻标志与元数据同步**：`pyproject.toml` 改为动态读取包版本，作者与仓库 URL 改为 `lzylipu`；
  清除 README、网页仓库链接与页面内的 `1.0.0` 硬编码；保留 `THIRD_PARTY_NOTICES.md` 与 `licenses/` 中的第三方 MIT 许可声明。
- 新增 `docs/ACCOUNTS.md`：统一说明「抓谁的 Cookie、去哪里抓、抓哪些字段、导入后如何应用、导出与稳定使用」；
  README、API、部署、抓取文档与面板导入弹窗同步更新，移除过时的 `__tea_cache_tokens_1044603` 说明与虚假跨平台 CI 声明。
- 面板导入弹窗补充推荐顺序（扫码 → Windows 抓取脚本 → 手动 Cookie）、扫码快捷入口与 Cookie 必含字段提示；
  账号级并发帮助文案改为「在途请求数」，明确同账号上游始终串行、不会因调高上限而并发压榨。
- 新增 `tests/test_v1_1_0.py`（9 条），覆盖网页身份归一化、登录态拒绝、离线扫描归一化/失败不落库、旧目录兼容、元数据一致性。

## v1.0.13 · 2026-12-25

- **修复“回答只说一句就被截断”**：豆包工作模式会同时推送三路正文，其中 `STREAM_CHUNK` 的
  `patch_object=111 / patch_value.tts_content` 才是完整逐帧正文，`CHUNK_DELTA` 与 `text_block` 可能只是缺开头/缺段落的切片。
  网关现在以 `tts_content` 为主通道实时输出；主通道未出现时先缓存备用切片，流结束后一次性补发最完整候选，不再把残缺切片当成完整回答。
- 原生会话缓存支持同一亲和键下保留多个分支（默认每键 8 条），按最长历史前缀复用，避免多分支/重试来回覆盖导致反复新建豆包会话；
  失败时只失效当前分支，不影响同键其他会话。
- Chat Completions 现在真正使用 `prompt_cache_key`、`session_id`、`conversation_id`、`metadata.conversation_id/session_id`
  与 `x-conversation-id` 作为会话线索（仅本地使用，不转发上游）；请求日志记录匿名会话哈希与输出上限便于排查。
- 超时、流不完整、空回答、上游解码/网络抖动等请求级失败不再把账号冷却 60 秒并触发连锁 429；只有明确的限流/验证/登录失效才冷却或停用。
  已产生部分正文后不再重试或换账号重发，并先刷新已缓存正文避免丢失。
- 兼容旧版 `SSE_REPLY_END end_type=1`（携带 `msg_finish_attr.brief`）收尾；`end_type=2` 保留短暂用量帧等待窗口。
- 工具参数 JSON 增加窄范围修复（未转义换行、尾逗号、双重编码字符串），仍拒绝非 JSON/非对象参数；
  工具协议说明移除容易诱导模型复述的 `Function not found` 字样。
- 新增 `tests/test_v1_0_13.py`；全量 660 passed, 1 skipped（Windows DPAPI 实机项）。

## v1.0.12 · 2026-12-24

- 凭据导入不再“假成功”：官网明确返回未登录、上下文解析失败或网络失败时，`complete_context=true` 的导入直接报错；
  只有显式设置 `complete_context=false` 才允许离线/未验证导入。更新 Cookie 始终验证新登录态，手动停用账号不会被重新启用。
- 710022004 重试收敛到 `_fragments()`：只对错误码 710022004 做最多 3 次同账号短重试，HTTP 403/412、710010702 不再误重试；
  重试复用同一消息 ID，已 ACK 会话时继续原会话，不重复创建对话；已产生模型正文/推理后仍不重试。
- 挑战冷却与客户端提示一致：首次耗尽重试和冷却中的后续请求都返回 429，并按实际剩余冷却时间返回 `Retry-After`；
  普通冷却和会话/账号排队超时也使用可重试的 429，不再先提示 15 秒、实际卡 30 分钟。
- 新增逻辑会话级异步锁：同一 API Key + 模型 + 会话标识的请求串行执行，避免两个并发请求同时创建上游会话；
  后续完整历史仍按原规则复用原生会话，不同会话不受影响。
- `httpx.ConnectError`、读写超时等网络异常统一转换为 502 OpenAI 错误体，按 `network_error`/`upstream_timeout` 等具体错误码记账，不再裸 500；
  `/v1` 的 Pydantic 参数校验错误也改为 OpenAI `invalid_request_error` 结构。
- 不完整网页账号的默认值统一为 `aid/app_id=497858`、`pc_version=3.51.3` 和浏览器 UA，避免查询参数与请求体身份混用。
- 上游接受流后先发出内部 ready 信号：JSON/Schema 等需要完整缓冲的输出也能先返回 assistant 首帧，之后沿用 15 秒 SSE 心跳；
  提前关闭流会级联关闭上游生成器并释放账号容量。
- 签到、额度、模型目录等元数据请求与聊天共用账号串行锁和请求间隔，避免管理面板查询绕过节流。
- 新增 `tests/test_v1_0_12.py`；全量 651 passed, 1 skipped（Windows DPAPI 实机项），前端测试通过。

## v1.0.11 · 2026-12-24

- 710022004 处理更贴近官方客户端：同一请求首次命中时在同一账号上自动重试 3 次（0.8 / 1.5 / 3.0 秒），
  仍被拒才进入 30 分钟验证冷却（到期自动探测）；已输出内容后不重试；验证失败不再换其他账号重发同一提示词。
- 流式请求不再先回 200 再报错：`/v1/chat/completions` 在返回响应前先取首块，建连前失败（无可用账号 503、
  710022004 429、401、模型无权 403 等）直接返回真实 HTTP 状态码；首块之后中途出错仍在流内返回错误帧 + `[DONE]`。
- 错误体与重试语义：`UpstreamChallengeError` 改为 429 + `Retry-After: 15`；`AccountBusyError`/`UpstreamRateLimitError`
  带 `Retry-After`；`/v1/*` 上的 `ValueError`/`KeyError`/模型无权限改为 OpenAI 错误结构（后两者不再返回 `{"detail":...}`）。
- 同账号串行排队不再无限等待：单账号锁等待超过 `DOUBAO_WORK_QUEUE_WAIT_SECONDS`（默认 60 秒）返回 429
  `account_queue_timeout`；默认账号间隔由 1.0 秒调整为 1.5 秒，与官方网页节奏和文档一致。
- 修复被 401/710012001 自动停用的账号在重新导入/更新 Cookie 后仍然 `enabled=false` 的问题（手动停用的不受影响）。
- 修复 `710010702`（需人工签到）在 5 处写错成 `712010702` 导致无法识别的问题。
- 导入统一走网页身份：`/admin/accounts/import` 的 `complete_context` 默认改为 `true`；抓取包/旧桌面账号导入时
  强制使用浏览器 UA；官网上下文网络异常时保留已有 device_id/web_id 的账号不丢；扫码登录写入浏览器 UA。
- 修复共享账号池默认 `app_id` 兜底为桌面端 `582478`；网页画像默认 aid 为 `497858`、桌面画像为 `582478`。
- 移除上游请求里的 `last-event-id: undefined` 头；`complete()` 空响应标记 `code=empty_response`；
  推理-only 轮次也会更新原生会话前缀，避免下轮重复发送上一轮内容。
- 文档：补充「怎么抓 Cookie / 推荐顺序」（扫码 > Windows 抓取脚本 > 手工粘贴）、风控与排队/重试说明。
- 测试：新增 `tests/test_v1_0_11.py`（16 条）；全量 638 passed, 1 skipped。

## v1.0.10 · 2026-12-24

- 修复用 Windows 抓取包导入后“一用就 710022004”：导入补全逻辑此前在建档已带 device_id/web_id 时直接跳过官网刷新，
  导致桌面客户端 cookie 带着空 app_id、desktop 画像和客户端版本发出请求。现在即使已有 device_id/web_id 也会刷新
  官网网页上下文（app_id=497858、pc_version、client_profile=web、fingerprint=当前 s_v_web_id），并把抓取包的
  客户端设备号换成官网 web_id，后续请求按网页会话身份发出。
- 网页画像查询参数对齐官方网页真实请求：新增 `os=windows`，移除仅桌面端才有的 `chromium_version`、`channel`、
  `client_platform`、`runtime`、`runtime_version`（多余字段是风控信号）。
- 导入时自动补 identity_id（user_id:enterprise_type）。
- 新增测试：桌面抓取导入对齐网页身份、网页请求参数与官网一致；抓取/风控/传输 39 passed。
- 说明：710022004 是账号级 shark_admin verify，网页端同账号发消息也会被拒（response 同样 710022004），
  需要在该账号的豆包客户端/官网完成一次安全验证后才会解除，网关侧无法绕过。

## v1.0.9 · 2026-12-24

- 抓取脚本内置纯 Python AES-256-GCM 实现（零第三方依赖）：Windows 没装 `cryptography` 也能离线解密
  Chromium `v10/v11` Cookie，不再出现整屏“解密失败：需要 cryptography 库”。
- 抓取脚本定位客户端 exe 增强：读取运行中进程路径（PowerShell）、扫描 `%LOCALAPPDATA%\Doubao\Application\*`、
  匹配任何名字含 doubao 的 exe（排除 uninst），找不到数据目录之外的安装位置也能走 CDP 抓取。
- 离线抓取失败时自动改用调试口（CDP）重启客户端抓取，不再依赖特定报错文本触发。
- 新增测试：用伪造的 Chromium v10 密文（含 32 字节 host 前缀）验证纯 Python 解密与篡改 tag 拒绝；
  `tests/test_capture_integration.py` 7 passed。

## v1.0.8 · 2026-12-24

- 修复抓取脚本“数据目录已经找到，却提示没有 Cookie 数据库”：`_has_cookies()` 误把 profile 目录当成数据根目录，
  检查 `Default/Default/Network/Cookies` 永远失败；现在按 profile 目录检查 `Network/Cookies`（兼容旧版 `Cookies`）。
- 抓取脚本支持直接粘贴 profile 目录（`...\User Data\Default`）；exe 探测补充 `Program Files\Doubao` 等安装位置，
  方便 `--relaunch` / CDP 抓取。
- Windows 上读取被客户端独占锁定的 Cookie 库改用 `CreateFileW(FILE_SHARE_ALL)` 共享读（与 doubao-gw 同法），
  客户端开着也能离线抓取，不再强制先退出。
- 新增测试：合成 `User Data/Default/Network/Cookies` 目录结构，断言自动探测与 profile 定位正确。

## v1.0.7 · 2026-12-24

- 修复 Windows 一键抓取脚本无法运行：`capture-windows.cmd` 原为 UTF-8 + LF 换行，中文 Windows 的 cmd.exe
  按 GBK 解析后把中文当成命令执行（大量“不是内部或外部命令”）。现改为纯 ASCII + CRLF，中文提示通过
  PowerShell 输出（base64 解码），Python 输出为主。
- 批处理增强：依次探测 `py -3`、`python`、`%LOCALAPPDATA%\Programs\Python\Python3*`、`%ProgramFiles%\Python3*`，
  并实际执行 `import sys` 校验（避开 Microsoft Store 的空壳 `python.exe`）。
- 抓取脚本：未提供路径时先自动探测数据目录，找不到才提示粘贴；离线解密缺少 `cryptography` 时自动改用
  CDP 重启客户端抓取，无需先手动装库。
- 文档 `docs/CAPTURE.md` 补充两种方式说明与常见问题（乱码/无 Python/找不到导出文件）。
- 测试 `tests/test_capture_integration.py` 增加断言：压缩包内 `.cmd` 必须纯 ASCII 且为 CRLF。

## v1.0.6 · 2026-12-24

- 新增 Windows 一键抓取脚本 `scripts/windows/capture-windows.cmd` + `capture_windows.py`：粘贴安装目录自动探测，优先调试口（CDP）取全量含 HttpOnly Cookie，其次离线解密（DPAPI+AES-GCM），并读取 `client_device_info` 的 device_id、web_id、客户端版本、Chromium 版本、渠道、UA，导出 JSON 或直接 `--upload` 上传网关。
- 管理面板「导入账号」增加「从抓取文件导入 JSON」文件选择与「下载 Windows 一键抓取脚本」（`GET /admin/capture/windows.zip`），并支持 `{account:{...}}` 包裹的抓取导出格式；概览页新增复制 Base URL / 模型 ID 与接入提示。
- 离线扫描补齐客户端版本、UA、`s_v_web_id` 指纹，并优先从 `localStorage` 读取设备号。
- Responses 接口把 `prompt_cache_key` 用作账号粘滞与原生会话线索（不转发上游），Hermes/Studio 等客户端的会话复用因此能命中。
- 新增文档 `docs/CAPTURE.md`、`docs/INTEGRATION.md`；Dockerfile 一并打包 `scripts/`。
- 修复 Responses 流式请求在正常结束后被记录为 `request ended before completion` 的问题：在输出终止帧 `[DONE]` 之前完成日志记为成功。

## v1.0.5 · 2026-12-24

- 修复请求身份错配（710022004 的主要诱因）：`web_context` 不再把官网 `web_id` 覆盖成 `device_id`；更新 Cookie、复测账号时保留已绑定的 `device_id`，只从官网刷新 `web_id` / `app_id` / `pc_version`。
- 浏览器登录导入时从页面 `localStorage.client_device_info.deviceId` 读取真实设备号，读不到才退回 `web_id`。
- `chromium_version` 跟随浏览器 User-Agent 的主版本，不再固定 147 与 UA 不一致。
- 请求节流：同一账号的上游流串行执行，两轮之间默认间隔 1 秒（`DOUBAO_WORK_MIN_INTERVAL_SECONDS`），避免并发流触发风控。
- 区分两类风控：`710022002`（访问频繁）按限流处理，冷却至少 180 秒后自动恢复；`710022004`（人机验证）改为挑战冷却 30 分钟（`DOUBAO_WORK_CHALLENGE_COOLDOWN_SECONDS`），冷却到期后下一次真实请求自动探测一次，不再永久卡在“需人工验证”。
- 「复测账号」前先从官网刷新网页会话上下文（`web_id`、`app_id`、`pc_version`、当前会话指纹）。

## v1.0.4 · 2026-12-24

- 带工具的请求也复用同一个豆包原生会话：首轮写入工具协议，后续工具结果作为新消息追加，不再每轮新建一个豆包对话。
- 原生会话历史校验按逻辑轮次分组，兼容客户端把工具调用轮次写成单条消息或正文+工具调用两条消息的两种形态；工具集变化时自动新开会话。
- 仅在实际返回转换校验成功后记录会话，解析失败的响应不会污染复用状态。
- 带工具的请求关闭豆包自带的工作模式（`agent_mode=0`）：之前上游会把客户端声明的工具当成它内置的桌面工具（terminal 等）在沙箱里自己执行，导致请求长时间挂起或只回一句“我来执行”；关闭后模型只按文本协议返回工具信封。
- 上游只发心跳、长期没有有效事件时按请求超时中止（`upstream_timeout`），不再无限挂起。

## v1.0.3 · 2026-12-24

- 工具桥接同时接受 `{"name","arguments"}` 与 `{"id","type":"function","function":{...}}` 两种调用写法，夹在正文或与其他信封重复时都能正确提取、去重。
- 模型吐出残缺或无法解析的工具信封时不再把原始 JSON 当正文输出给用户，而是返回可重试的 `invalid_tool_response` 错误。

## v1.0.2 · 2026-12-24

- 工具桥接解析支持模型把工具调用信封夹在正文中间、重复输出多个信封或包在 Markdown 代码块里的情况：提取全部合法调用并去重，保留正文，去掉 `content:null` 等碎片行。
- 带工具的流式请求改为边生成边输出正文，只暂存可能开始工具信封的片段，不再等整段回答结束才一次性返回。
- 工具调用解析失败时保留原有正文流；纯文本回复不再被缓冲延迟。
- 账号面板改为表单式多行导入（Cookie 必填，其余可选）并新增「更新 Cookie」弹窗。
- 修复更新 Cookie 后仍沿用旧会话指纹 `fp` 导致上游持续返回 `710022004` 的问题：指纹随当前 `s_v_web_id` 同步，请求固定使用当前会话指纹。

## v1.0.1 · 2026-12-24

- 修复上游工作模式同时通过 `CHUNK_DELTA` 与 `STREAM_CHUNK` 块补丁交错输出正文时，解析器误判为“上游修订了已输出文本”并中断请求的问题。
- 快照与流式增量统一按到达顺序对账并去重；真正发生快照回写时保留已输出文本并记录警告，不再让整个请求失败。
- 工具桥接提示明确声明无原生函数调用通道，避免模型尝试不存在的原生工具调用。

## v1.0.0 · 2026-11-14

DoubaoWork2API 首个正式版本：提供可自部署的 OpenAI 兼容网关、账号池与 Web 管理面板。

### 模型与协议

- Chat Completions 与 Responses，支持流式及非流式文本、图片输入和上游可见思考。
- 函数工具定义、调用和结果历史转换，支持工具选择、并行开关及参数校验；工具由调用方执行。
- JSON / JSON Schema 输出提示及校验、输出预算、停止序列和完整轮次上下文裁剪。
- Responses 的响应查询、输入项查询、previous_response_id、加密思考回放和摘要压缩。
- SSE 消息/块级快照与增量去重，区分答案与整次回复结束，异常断流明确报错。
- 常见客户端附加参数兼容；忽略未实现的采样、缓存、服务档位和摘要提示，不伪造对应能力。

### 账号与调度

- 官方扫码、独立 Chrome/Edge 登录、Windows 离线扫描及账号 JSON 批量导入导出。
- 账号搜索、状态/错误码筛选，多选启停、删除、导出、解除冷却和指定账号测试。
- 账号按请求隔离 HTTP 会话、Cookie 容器和上传资源；区分登录失效、人工验证和普通冷却。
- 多 API Key，独立账号/模型白名单、Key 并发与账号并发设置。
- 账号粘滞；原生会话按账号、凭证、API Key、模型、参数和精确历史校验后复用。
- 大请求阈值、每账号滑动窗口预算及分流，均可在设置页调整。

### 面板、用量与自动化

- 总览、账号、用量、自动化、设置、日志六页控制台，支持浅深主题及窄屏布局。
- 总览实时模型目录与逐模型指定账号测试；官方额度按独立窗口展示。
- 有标准字段时透传官方 Token、缓存和思考细项，缺失时显示带标记的本地估算。
- SQLite 请求元数据与 30 天历史统计，支持按模型、账号、API Key 和北京时间日期查询；不保存对话正文。
- 北京时间签到计划、手动执行和官方详情回查，领取前记录提交状态，结果未知时不重复提交。

### 本地数据与交付

- 账号资料使用 AES-256-GCM 加密，旧可读账号文件原子迁移；导入导出保持 JSON 迁移能力。
- 管理密码与模型 API Key 独立，密码及 Key 以哈希保存，管理入口使用 HttpOnly Cookie 会话。
- Python 3.10+，Windows/macOS/Linux；提供 wheel、通用源码包和 Docker 配置，不捆绑账号或运行数据。
- 配置六组跨平台 CI：三种系统 × Python 3.10/3.12，包含测试、前端校验及安装包构建。

### 验证与限制

- 本地自动化测试：588 通过、2 跳过；JavaScript 校验及测试、wheel 构建通过。
- 当前账号两次真实短对话均返回 OK，第二轮确认复用上游会话；重启后历史记录仍保留。
- 独立浏览器真实启动/取消关闭通过；身份验证与导入流程另有隔离模拟测试。
- 远端三系统 CI 结果以 GitHub Actions 实际运行记录为准。
- 官方签到返回 710010702 的账号仍需官方客户端处理后回查；不承诺纯 HTTP 签到全面可用。
- 本次实测上游未提供标准 Token 和逐请求积分账单，仍使用明确标记的估算；不以额度差值推算成本。
- 不提供 Anthropic Messages、生图、生视频、后台 Responses 和内置搜索工具。
