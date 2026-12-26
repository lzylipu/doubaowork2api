# 部署与备份

## 运行环境

支持 Python 3.10+，适用于 Windows、macOS 和 Linux。
服务器导入账号后可以直接请求上游，不需要豆包桌面客户端、浏览器或 Playwright 常驻。
官方账号、模型权限和验证要求仍由豆包决定。

## 本机启动

按根目录 README 创建虚拟环境、安装依赖并设置环境变量，然后运行：

```bash
python -m doubao_work2api
```

默认面板地址为 `http://127.0.0.1:18789/`，模型 Base URL 为 `http://127.0.0.1:18789/v1`。
管理员密码用于面板，API Key 用于模型调用，两者独立。
首次初始化时读取环境变量，后续管理密码、API Key 和运行配置以本地保存值为准。

也可使用 `scripts/start.ps1` 或 `scripts/start.sh`；启动脚本要求依赖已安装。
Python 入口不会自动读取 `.env`，需要在终端或进程管理器中设置环境变量。

## Docker

```bash
cp .env.example .env
# 编辑 .env，设置自己的管理员密码与 API Key。
docker compose pull
docker compose up -d
```

Compose 默认使用 `lzylipu/doubaowork2api:latest` 预构建镜像，同时保留 `build: .`；
需要本地构建时执行 `docker compose up -d --build`。升级版本直接 `docker compose pull && docker compose up -d`，
原有 `accounts/` 和 `data/` 会继续复用；v1.4.0 会自动兼容旧版网页归一化账号，无需重新导入。

Compose 自动读取 `.env`。默认仅将端口映射到宿主机 `127.0.0.1:18789`，
容器以 UID 10001 运行，宿主机 `accounts/` 和 `data/` 目录需允许该用户读写。

服务器可以通过 HTTPS 反向代理暴露需要的入口。模型客户端使用 API Key；
面板管理接口使用独立 Cookie 会话，不接受模型 Key 代替管理员认证。
不要将账号目录、数据目录或账号导出文件作为静态资源发布。

## 导入账号

支持在面板使用官方扫码、独立浏览器登录、手动粘贴 Cookie/JSON、上传 Windows 抓取包 JSON，以及同机（仅 Windows）离线扫描。
**推荐顺序、每种方式的前提、抓哪些 Cookie 与字段规则，统一见 [ACCOUNTS.md](ACCOUNTS.md)。**

要点：

- 扫码和独立浏览器登录由服务端直接完成官方校验，最省事；无图形桌面的服务器优先扫码或上传抓取包 JSON。
- Windows 抓取包在已登录豆包电脑版的机器上运行，可把 JSON 上传到远端网关；同机离线扫描只能读取当前 Windows 用户的数据，不能把客户端数据库拷到别的机器解密。
- 无论哪种入口，导入后都会校验登录态并使用桌面工作身份；抓取包/离线扫描保留真实桌面设备号、版本与 UA，其余入口稳定派生缺失字段。`.env` 中的 `DOUBAO_WORK_UPSTREAM` 不会改变账号校验访问的官方 `https://www.doubao.com`。
- 手动导入默认要求在线校验；网络不可用时会报错，而不是保存未验证账号。

## 数据与备份

| 路径 | 内容 | 备份方式 |
| --- | --- | --- |
| `accounts/*.json` | AES-256-GCM 加密的账号资料 | 与同目录 `.account-vault.key` 一起备份 |
| `accounts/.account-vault.key` | 账号加密密钥 | 丢失后无法解密原账号文件 |
| `data/settings.json` | 密码哈希、Key 哈希和运行配置 | 保留原文件，避免丢失配置 |
| `data/requests.sqlite3` | 请求元数据和历史用量 | 停止服务后备份整个 `data/` 目录，包含可能存在的 WAL 文件 |
| `data/response-replay.key` | 思考和压缩回放加密密钥 | 原密钥丢失后旧回放令牌失效 |
| `data/benefits.json` | 签到计划与提交/回查记录 | 一并保留，避免丢失当日提交状态 |
| `data/routing.json` | 原生会话和大请求预算设置 | 一并保留 |

日志保留 30 天，记录模型、账号标识、Key 标识、状态、时间和用量，不保存提示词、
模型正文或 Cookie。API Key 只保存哈希，完整值仅创建时显示一次。
账号导出的迁移 JSON 包含可读凭证，导入后内部文件重新加密；不要上传这些备份。

## 自动化与错误处理

签到计划默认关闭，使用北京时间；启用后程序需保持运行。
只有官方详情确认今日已签到才显示成功，结果未知时只回查。
若收到 `710010702`，面板显示「需官方签到」；请在官方客户端活动页处理后回查，
本版本不保证纯 HTTP 签到在所有账号上可用。

v1.4.1 起风控判定以错误体里的 `extra.decision`（`from=shark_admin`、`type/kind=verify`，可能带 `verify_scene`/`log_id`）
为准，外包错误码可能是 `710022004`，也可能表现为 `710020702` 或其它码：命中后账号持久化 `verification_required`，
暂停接单 30 分钟并到期自动探测；710022004 仍会先在同账号短重试。**冷却期内面板「测试」不会发送上游请求**；
验证与账号所带 `device_id/fingerprint/出口` 绑定，请在网关所用同一官方身份环境（桌面抓取账号就在对应豆包电脑版）
完成验证，然后用该客户端最新 Cookie 在面板「更新 Cookie」——这会清除本地验证标记并立即允许一次探测；若上游身份仍被标记，
下一次请求还会再次进入验证。`710010702` 是工作任务运行时不可用，不是账号验证；签到接口的 710010702 仍按上文回查处理。
`710020702` 如果带 verify decision 按验证处理；如果 `extra.is_replay=true` 按重放处理并换全新请求 ID 重试一次；
否则保留脱敏后的上游 `error_msg` 并按普通流错误处理。`710012001`/401 登录失效会自动停用账号，重新扫码或重新导入新 Cookie
即可自动重新启用（手动停用的账号不会被自动启用）。
普通限流与暂时故障按冷却设置恢复，不会将所有错误都当成登录失效。
若网关出口与账号平时使用网络不同（如云主机 vs 家宽/本机电脑版），可在 `.env` 设置 `DOUBAO_WORK_PROXY` 走同一代理出口；
不要将含密码的代理写入 Git 或公开渠道。详见 [V1.4.1 回归修复说明](V1.4.1_REGRESSION_REPORT.md)。

## 开发验证

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
node --check doubao_work2api/web/app.js
node tests/test_web.js
```

以上命令在本地运行；全量测试不会自动调用真实账号上游，Windows 离线扫描的真机检查没有客户端数据时会跳过。
容器镜像由仓库的 GitHub Actions 在 `main` 更新时构建并推送到 Docker Hub。
