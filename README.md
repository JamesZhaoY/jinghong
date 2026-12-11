# Auto-workbench

基于 **Camoufox 反指纹浏览器 + 自定义多协议代理池 + 内置双引擎邮箱管理（Hotmail/Outlook + iCloud）+ REA (`reverse-engineer-anything`) 逆向引擎 + 纯 Docker 三容器隔离架构 + 多协议流式 AI 核心** 的一体化自动化研究与逆向工作台。

---

## 核心特性

1. **纯 Docker 三容器一键启动与严格沙盒隔离 (`compose.yaml`)**
   - **`autoworkbench-web` (`127.0.0.1:10000`)**：Web 控制台与 AI 编排控制面，持有 `0600` 密钥库与 SQLite 会话状态（`./data`），不挂载 `docker.sock`。
   - **`autoworkbench-sandbox`（纯内网隔离）**：运行于 `internal: true` Docker 隔离网络，无默认公网网卡路由、无法直连宿主机回环服务、`cap_drop: [ALL]`、以非特权用户 (`uid=1000`) 运行。**彻底移除宿主机外部目录访问权限**，所有工作文件、脚本与抓包产物严格限定在沙盒内部空间 `/sandbox`（`./data/sandbox_root`）内。
   - **`autoworkbench-gateway`**：多协议代理池与沙盒内部通信桥接网关，带私网 SSRF 阻断防护。

2. **Camoufox 1440×900 高清实时屏幕 + 多协议代理池 (`gateway/proxy_pool_server.py`)**
   - 支持自定义导入 `HTTP` / `HTTPS` / `SOCKS5` / `SOCKS5h` / `SOCKS4` / `SOCKS4a` 代理池，支持顺序轮换 / 随机抽取与无代理直连测试模式。
   - 启动浏览器前自动探测出口 GeoIP 与时区并原子化对齐 Camoufox 指纹；右侧实时画面默认收起，点开后无边框自适应显示；遇到人机验证自动暂停进入人工接管模式。

3. **内置双引擎邮箱管理 (`host/maildesk_bridge.py`)**
   - 无需启动外部邮桌服务，原生集成 **Hotmail / Outlook (Microsoft Graph OAuth2 自动轮换 Refresh Token)** 与 **iCloud 邮箱 / 隐藏邮箱 (官方 IMAP SSL 应用专用密码 / 固定取件链接 / 可选 Prime)**，支持收件箱 + 垃圾箱同步取件、自动提取验证码与防提示词注入清洗。

4. **多协议流式 AI 引擎与完整会话管理 (`host/llm_gateway.py`)**
   - 原生支持 `OpenAI Chat`、`OpenAI Responses`、`Anthropic Messages`、`Google Gemini Native` 四大协议实时流式回复、Tool Calling 与一键拉取远端模型清单。
   - 历史会话支持重命名、置顶、归档、恢复、删除与标题搜索过滤。

---

## 快速启动（纯 Docker 一键启动）

```bash
git clone https://github.com/JamesZhaoY/Auto-workbench.git
cd Auto-workbench
docker compose up -d --build
```

或运行附带自动生成随机内部通信 Token 的启动脚本：

```bash
./start.sh
```

启动完成后打开浏览器访问：**http://127.0.0.1:10000**

停止全部容器：

```bash
docker compose down
# 或 ./stop.sh
```
