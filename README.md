> ## ⚠️ 本项目已停止维护（Discontinued）
>
> **DoubaoWork2API 已于 2026-12 停止更新与维护，仓库转为只读存档，不再发布新版本、不再处理 issue / PR，也不再提供技术支持。**
>
> 停止原因：豆包官方对网页 / 工作模式的账号风控持续收紧，自部署转发方案会反复触发人工验证（如 `710022004`），并可能导致账号被限制或封禁，无法做到稳定可靠。为避免误导使用者，项目正式终止。
>
> - 代码仅供学习与逆向研究参考，**请勿用于生产环境**。
> - 已部署的实例请自行停止使用，相关账号请及时处理。
> - 本项目不再接受任何形式的更新与协作。

---

# DoubaoWork2API

将豆包工作模型接入 OpenAI 兼容客户端的自部署网关，提供账号池和 Web 管理面板。

**当前 v1.4.2** · [版本说明](CHANGELOG.md) · [项目复盘与成果文档](docs/PROJECT_REPORT.md) · [v1.4.1 回归修复说明](docs/V1.4.1_REGRESSION_REPORT.md) · **Python 3.10+** · **Windows / macOS / Linux**

导入自己的账号后，网关直接请求豆包官方上游，不需要桌面客户端或浏览器常驻。
管理员密码与模型 API Key 独立，账号凭证加密保存在本地。
v1.4.1 在 v1.4.0 桌面工作端协议基础上修复了重试重放、验证决策识别、Cookie 轮换回写与冷却绕过问题；v1.4.2 进一步修复“验证决策包在 `710022004` 外层时仍连发 3 次重试”的风控放大问题，并把 API Key 从配置 repr 中隐藏。详细原因、修复范围和恢复步骤见
[v1.4.1 回归修复说明](docs/V1.4.1_REGRESSION_REPORT.md)，协议调研背景见
[项目复盘与成果文档](docs/PROJECT_REPORT.md)。

## 功能

- **协议接入**：所有模型统一按豆包桌面工作端 `/chat/completion` 工作模式请求（`agent_mode=1 / conversation_mode=2 / mode_id=3 / need_deep_think=10001`，不带云端沙箱任务参数）；支持 Chat Completions、Responses、流式与非流式返回。
- **模型能力**：文本、图片输入、可见思考、函数工具桥接和结构化 JSON 输出校验。
- **多轮对话**：完整历史转换、Responses 回放与压缩、账号粘滞；原生会话复用为默认关闭的实验能力（工具调用轮始终新建会话），优先保证长任务稳定完成。
- **账号管理**：官方扫码、独立浏览器登录、Windows 一键抓取包、手动 Cookie/JSON 导入导出与同机离线扫描；所有入口统一校验登录态，抓取包/离线扫描保留真实桌面设备号、版本与 UA 并标记为「桌面端抓取」，其余入口生成稳定的派生设备号并标记「派生设备号」。旧版网页归一化账号运行时自动兼容。支持搜索、错误码筛选、批量启停和定向测试；验证冷却期内测试不会发送上游请求。
- **访问控制**：多 API Key、账号/模型白名单、Key 并发限制和账号并发设置。
- **长连接**：上游心跳会续期空闲超时；下游每 15 秒 `: ping`，10 秒内无首字也先保持连接；`710020702` 在无可见输出时会**轮换全部请求 ID** 后新会话重试一次（不再原样重发），并按 `extra.decision` 识别风控验证、保留脱敏后的上游真实错误摘要。
- **用量观察**：官方额度查询、请求耗时与首字、可用的官方 Token 数据或明确标记的估算；30 天历史日志和统计。
- **自动化**：北京时间签到计划、手动执行和官方结果回查，明确展示未确认或需人工处理的状态。

面板包含 **总览、账号、用量、自动化、设置、日志** 六个页面；模型清单位于总览底部，支持实时同步官方目录及逐模型测试。

## 快速开始

从 [Releases](https://github.com/lzylipu/doubaowork2api/releases) 下载源码包，或克隆仓库。

### Windows

```powershell
git clone https://github.com/lzylipu/doubaowork2api.git
cd doubaowork2api
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
$env:DOUBAO_WORK_ADMIN_PASSWORD = "your-admin-password"
$env:DOUBAO_WORK_API_KEY = "sk-your-api-key"
python -m doubao_work2api
```

### macOS / Linux

```bash
git clone https://github.com/lzylipu/doubaowork2api.git
cd doubaowork2api
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
export DOUBAO_WORK_ADMIN_PASSWORD='your-admin-password'
export DOUBAO_WORK_API_KEY='sk-your-api-key'
python -m doubao_work2api
```

打开 `http://127.0.0.1:18789/`，使用管理员密码登录，然后导入账号。
客户端填写 Base URL `http://127.0.0.1:18789/v1`，使用 API Key 调用模型。
首次初始化读取环境变量，后续管理密码、Key 与设置保存在本地；Python 入口不会自动加载 `.env`。

### 导入账号怎么选

推荐按下面的顺序选，越靠前越省事、字段越完整：

1. **Windows 一键抓取包（最稳）**：网关跑在服务器/NAS/Docker 且手边有登录了豆包电脑版的 Windows 时，运行面板下载的 `capture-windows.cmd`，把生成的 JSON 上传回面板；会保留真实客户端的 `device_id`、`web_id`、桌面版本与 UA，面板「身份」显示「桌面端抓取」，风控下最接近官方客户端。
2. **官方扫码**：面板「账号 → 扫码添加账号」，不复制 Cookie，服务端直接完成官方登录并生成稳定的派生桌面身份；省事，但面板「身份」显示「派生设备号」。
3. **独立浏览器登录**：服务所在机器有图形桌面时，点「浏览器登录」在临时 Chrome/Edge 窗口完成登录；同样属于派生身份。
4. **手动粘贴网页 Cookie**：从已登录的 `www.doubao.com` 浏览器开发者工具复制完整 Cookie；至少包含 `sessionid` 或 `sessionid_ss`，其余桌面设备标识由导入流程稳定生成；同样属于派生身份。
5. **同机离线扫描**：网关本身运行在登录过豆包电脑版的同一台 Windows 上，点「离线扫描」（建议先退出客户端）；保留真实桌面身份。

抓谁的、抓哪些 Cookie、每个字段怎么应用到上游，详见 [账号凭据、抓取与导入](docs/ACCOUNTS.md)。

Release 提供源码压缩包和 `v1.4.1` 说明，不捆绑 wheel；需要 wheel 时可在仓库目录自行构建：
`python -m pip wheel . -w dist`，然后 `python -m pip install dist/doubaowork2api-<版本号>-py3-none-any.whl`。
安装依赖需要联网，wheel 不捆绑 Python 运行时。

### Docker

```bash
cp .env.example .env
# 编辑 .env，设置自己的管理员密码与 API Key。
docker compose pull
docker compose up -d
```

Compose 使用 `lzylipu/doubaowork2api:latest` 镜像，同时保留本地 `build` 配置（需要自己构建时用 `docker compose up -d --build`）。
默认只映射宿主机回环端口；升级时执行 `docker compose pull && docker compose up -d`，会复用原有 `accounts/` 与 `data/`。
服务器部署、目录权限、备份和迁移见 [部署文档](docs/DEPLOYMENT.md)。

## 调用示例

```bash
curl http://127.0.0.1:18789/v1/models \
  -H "Authorization: Bearer sk-your-api-key"

curl http://127.0.0.1:18789/v1/chat/completions \
  -H "Authorization: Bearer sk-your-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "person-deepseek-v4-1-flash-261017",
    "messages": [{"role": "user", "content": "只回复 OK"}],
    "reasoning_effort": "low"
  }'
```

Responses 客户端使用 `POST /v1/responses`：

```json
{
  "model": "person-deepseek-v4-1-flash-261017",
  "input": "只回复 OK",
  "reasoning": {"effort": "low"},
  "stream": true
}
```

模型 ID 使用官方原始 `model_item_key`，例如 DeepSeek Flash / Pro、豆包 Lite、Kimi、GLM。
实际目录、倍率、窗口和思考档位以账号当前官方配置为准，不将未知模型静默映射到其他模型。

## 数据与边界

- 内部账号文件使用 AES-256-GCM 加密，备份时需同时保留 `accounts/.account-vault.key`。导出的迁移 JSON 含可读凭证。
- 请求日志保留模型、账号/Key 标识、状态与用量等元数据，不保存提示词、回复正文或 Cookie；API Key 只保存哈希。
- 工具调用由文本桥接实现，工具由客户端执行；JSON Schema 由网关提示并校验，不代表上游具备原生约束解码。网关不启用豆包云端工作沙箱，也不会把服务器本地路径传给上游。
- 上游请求形状与公开项目调研依据见 [协议与调研结论](docs/PROTOCOL.md)。
- 上游有标准 Token 字段时采用官方值，否则明确标为估算；未提供的缓存、积分数据保持未知。
- 常见采样、缓存提示、服务档位和摘要偏好参数接收但忽略；不会因此启用相应上游能力。详细兼容规则见 [API 文档](docs/API.md)。
- 不提供 Anthropic Messages、生图、生视频、后台 Responses 或内置网页搜索工具。
- 签到是否可用取决于官方活动及账号状态；`710010702` 会提示在官方客户端处理后回查，本版本不承诺所有账号都能纯 HTTP 自动签到。

## 文档

- [项目复盘与成果文档：调研过程、踩坑与当前成品逻辑](docs/PROJECT_REPORT.md)
- [v1.4.1 回归修复说明：710020702 重放/验证判定与恢复步骤](docs/V1.4.1_REGRESSION_REPORT.md)
- [上游协议与调研结论](docs/PROTOCOL.md)
- [账号凭据、抓取与导入](docs/ACCOUNTS.md)
- [API 与配置](docs/API.md)
- [部署、账号导入与备份](docs/DEPLOYMENT.md)
- [Windows 一键抓取凭据](docs/CAPTURE.md)
- [接入智能体](docs/INTEGRATION.md)
- [版本说明](CHANGELOG.md)
- [来源与许可](THIRD_PARTY_NOTICES.md)

## 第三方许可与独立声明

参考项目的来源说明和完整 MIT 许可原文统一放在 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 与 `licenses/` 目录中。
本项目是独立第三方工具，与豆包官方及上述项目没有隶属、合作或担保关系。
