# Windows 一键抓取凭据

豆包电脑版（`%LOCALAPPDATA%\DoubaoWork\User Data` 或 `%LOCALAPPDATA%\Doubao\User Data`）保存了网页登录 Cookie、
设备号与客户端版本。网关自身可以在同机直接点「离线扫描」，但如果网关跑在 NAS / 服务器 / Docker 里，
就在 Windows 电脑上跑本抓取脚本，再把导出的 JSON 上传到面板即可。

> 完整的导入方式对比、抓哪些 Cookie、字段如何统一应用，见 [ACCOUNTS.md](ACCOUNTS.md)。

## 步骤

1. 在管理面板「账号 → 导入账号」点 **下载 Windows 一键抓取脚本**，得到 `doubao-capture-windows.zip`（也可以直接用仓库里的 `scripts/windows/`）。
2. 解压后双击 `capture-windows.cmd`（需要 Python 3.10+）。
3. 粘贴豆包电脑版的安装目录（例如 `C:\Program Files\Doubao` 或 `%LOCALAPPDATA%\DoubaoWork`），直接回车也可以自动探测。
4. 脚本会自动：
   - 在安装目录 / 数据目录里查找 `Local State`、`Default\Network\Cookies`、`Local Storage\leveldb`；
   - 解密 Cookie（DPAPI + AES-256-GCM，包含 HttpOnly 的 `sessionid`、`ttwid`、`s_v_web_id`）；
   - 读取 `client_device_info`、`samantha_web_web_id`、`client_brand_info` 里的 `device_id` / `web_id` / 客户端版本 / Chromium 版本 / 渠道 / UA；
   - 生成 `doubao-account-export.json`。
5. 在面板「导入账号 → 从抓取文件导入 JSON」上传该文件；或在运行脚本时加参数直接上传：

```cmd
capture-windows.cmd --upload http://192.168.1.10:18789 --password 管理员密码
```

## 两种抓取方式

| 方式 | 适用 | 说明 |
| --- | --- | --- |
| 离线解密（默认） | 客户端开着或关着都行 | 读取 `Network/Cookies` + `Local State` + `Local Storage/leveldb`；脚本自带 AES-256-GCM，**不需要安装任何第三方库** |
| 调试口 CDP（`--cdp` / `--relaunch`） | 离线解密失败时的自动兜底 | 通过 `--remote-debugging-port=30813` 启动客户端，用 `Network.getAllCookies` 和页面 `localStorage` 取全量 HttpOnly Cookie 与设备号 |

脚本会优先尝试已开启的调试口，其次离线解密；离线解密失败（例如 Cookie 被新版加密）时会自动改用调试口重启客户端抓取。
客户端占用数据库时脚本用 Windows 共享读绕过占用，无需先退出客户端。

## 常见问题

- `'"' 不是内部或外部命令` / 一堆乱码：旧版压缩包里的 `.cmd` 是 UTF-8 换行，中文 Windows 的 cmd 解析不了。
  请重新从面板下载（v1.0.6 之后的 `.cmd` 为纯 ASCII + CRLF，中文提示由 PowerShell/Python 输出）。
- 提示没有 Python 3：到 https://www.python.org/downloads/ 安装 Python 3.10+，安装时勾选 **Add python.exe to PATH**，再双击 `capture-windows.cmd`。
- 抓完不知道文件在哪：脚本会打印绝对路径（默认是脚本所在目录的 `doubao-account-export.json`）。

## 注意

- 导出的 JSON 含登录凭证，请勿外发，导入后建议删除。
- Cookie 与 `device_id`、`web_id`、UA、版本号是一套身份，缺一项或混用会触发 `710022004`。
  导入时不要把不同浏览器的 Cookie 拼到同一个账号上，也不要在更新 Cookie 时改动 `device_id`。
- `s_v_web_id`（会话指纹 `fp`）会随 Cookie 一起更新，网关已自动同步。
- 抓取包里的电脑版身份（`app_id=582478`、`SamanthaDoubao` UA、`client_device_info` 设备号）只用于证明登录态；
  导入后网关会统一转成网页会话身份（`app_id=497858`、官网 `pc_version`、浏览器 UA、`device_id=web_id`）再发请求。
  因此不要手工把电脑版字段再写回账号，也不要把桌面 UA 单独改回去。
- 如果账号已在官网/客户端被要求安全验证（`710022004`），重新抓取或重新登录都不会解除，需要先在官方客户端完成验证。
