# Auto-workbench

基于 **Camoufox 反指纹浏览器 + GhostProxies 动态住宅代理 + 本机 Maildesk (`127.0.0.1:7777`) + REA (`reverse-engineer-anything`) 逆向引擎 + 强隔离 Docker 沙盒 + 多协议流式 AI 核心** 的一体化自动化研究与逆向工作台。

---

## 核心特性

1. **双容器物理网络与宿主机目录零信任隔离 (`compose.yaml`)**
   - **纯内网沙盒容器 (`autoworkbench-sandbox`)**：运行于 `internal: true` Docker 隔离网络，无默认公网网卡路由、无法直连宿主机回环服务、不挂载 `docker.sock`、`cap_drop: [ALL]`、以非特权用户 (`uid=1000`) 运行，仅挂载专属 `./data/sandbox_root -> /sandbox`。
   - **动态外部目录授权 (`host/mount_broker.py`)**：未经人工批准绝不暴露宿主机外部目录。内置高敏路径硬黑名单（永久拦截 `~/.ssh`、`~/.gnupg`、`~/.aws`、`~/.gemini`、`.maildesk`、`/etc`、`/System` 等）；AI 申请外部路径时自动挂起并在 Web 控制台弹出审批框，批准后自动剥离符号链接并以 `0444` 只读镜像或受控副本投递至 `/sandbox/mounts/<grant_id>`，支持到期自动销毁与一键吊销。

2. **Camoufox + GhostProxies `SOCKS5h` 动态网关 (`gateway/proxy_pool_server.py`)**
   - 在网关容器内提供本地无账密 `HTTP CONNECT` 代理槽位 (`19001..19016`)，异步转发至上游 `socks5h://res-<region>-sid-<id>:<gp_key>@gate.ghostproxies.net:1080`（远端 DNS 解析 + SSRF 私网地址防火墙 + 实时上下行流量统计）。
   - 启动或轮换浏览器上下文前，自动探测出口 IP 的真实国家、时区、语言与经纬度，原子化注入 Camoufox 环境指纹并锁定 WebRTC 代理路由。
   - 内嵌按需展开的无边框暗色 `noVNC` (`1920x1080x24`) 实时桌面（默认收起不占带宽，点开即连），遇到人机验证关卡自动暂停进入 **Human-in-the-Loop** 人工接管状态。

3. **Camoufox ↔ REA 离线证据桥接 (`sandbox/camoufox_driver.py` & `sandbox/rea_client.py`)**
   - 解决 Camoufox (`Firefox Juggler`) 与实时 CDP 工具协议不兼容问题：会话期间实时归档标准 `HAR 1.2` 流量包与前端 `JS / SourceMap / WASM` 构建产物至 `/sandbox/artifacts/`。
   - 容器内常驻 `rea --mcp`（`rea-agents@7.1.0` + `wabt`），内置 `Summary-First` 护栏与 `parent_evidence_id` 分页调阅，支持静态模块调用链逆向、WASM 接口审计、HAR 协议分析以及一键导出 `AgentEnv` 环境包或固化为独立 Python 脚本。

4. **本机 Maildesk (`127.0.0.1:7777`) 最小权限网关 (`host/maildesk_bridge.py`)**
   - 宿主机侧建立 SQLite 独占租约锁（屏蔽删号等高危写接口，避免全量账号列表进入大模型上下文），支持收件箱与垃圾箱双查、确定性提取 OTP 验证码与验证链接，并对邮件正文执行隐藏节点剥离与 `<UNTRUSTED_EMAIL_DATA>` 防提示词注入隔离。

5. **多协议流式 AI 引擎与动态模型拉取 (`host/llm_gateway.py`)**
   - 原生兼容四大主流协议的 **SSE 真实流式输出** 与 **Tool Calling**：
     - `OpenAI Chat Completions` (`/v1/chat/completions`)
     - `OpenAI Responses` (`/v1/responses`)
     - `Anthropic Messages` (`/v1/messages`)
     - `Google Gemini Native` (`/v1beta/models/{model}:streamGenerateContent`)
   - 支持从目标供应商接口一键拉取可用模型清单，API 密钥以 `0600` 权限仅驻留宿主机，绝不传入沙盒容器。

---

## 目录结构

```text
Auto-workbench/
├── compose.yaml                 # 双容器隔离编排 (sandbox 纯内网 + proxy-gateway 出站网关)
├── start.sh                     # 一键初始化环境、构建容器并启动 Web 控制台 (:10000)
├── stop.sh                      # 停止沙盒与网关容器组
├── requirements-host.txt        # 宿主机控制端 Python 依赖
├── pyproject.toml               # 项目元数据与 Pytest 配置
├── docker/
│   ├── Dockerfile.sandbox       # linux/arm64 沙盒镜像 (Camoufox + Xvfb/noVNC + REA 7.1.0 + wabt)
│   ├── Dockerfile.gateway       # 轻量代理与 WebSocket 桥接网关镜像
│   ├── entrypoint-sandbox.sh    # 容器内守护进程启动脚本
│   ├── requirements-sandbox.txt
│   └── requirements-gateway.txt
├── host/                        # 宿主机受控平面 (默认监听 127.0.0.1:10000)
│   ├── app.py                   # FastAPI 路由、WebSocket 事件总线与暗色 noVNC 反代
│   ├── state_db.py              # SQLite WAL 状态库与 0600 宿主机密钥金库
│   ├── mount_broker.py          # 外部目录黑名单拦截、人工审批与去软链安全投递
│   ├── maildesk_bridge.py       # 127.0.0.1:7777 邮桌租约网关与防注入邮件清洗
│   ├── llm_gateway.py           # 四协议统一流式 LLM 网关与远端模型清单发现
│   ├── docker_manager.py        # 容器生命周期与 GhostProxies 会话协调器
│   └── agent_orchestrator.py    # AI 核心状态机、20 项工作台工具与脚本固化器
├── gateway/                     # 网关容器服务
│   ├── app.py                   # HMAC 鉴权内部桥接 API
│   └── proxy_pool_server.py     # 本地 HTTP CONNECT -> SOCKS5h 异步转发、SSRF 防护与 GeoIP 预检
├── sandbox/                     # 隔离沙盒容器服务
│   ├── server.py                # 沙盒内部受控 RPC 服务
│   ├── path_guard.py            # /sandbox 路径越权与符号链接逃逸守卫
│   ├── camoufox_driver.py       # Camoufox 驱动、无障碍快照与实时 HAR/JS/WASM 采集器
│   ├── rea_client.py            # rea --mcp 持久化客户端与证据台账
│   └── code_runner.py           # 非特权沙盒 Python 脚本执行器
├── web/                         # 极简暗色 Web 控制台单页前端
│   ├── index.html
│   ├── styles.css
│   └── app.js
└── tests/
    └── test_workbench_core.py   # 安全边界、SSRF、邮件防注入、流式四协议与 API 单测套件
```

---

## 环境要求

- **操作系统**：macOS（Apple Silicon `arm64` / Intel）或 Linux
- **Python**：3.11+（推荐 3.12）
- **Docker**：Docker Desktop 或 OrbStack（支持 `docker compose`）
- **可选本机服务**：Maildesk 邮箱服务运行于 `http://127.0.0.1:7777`

---

## 快速启动

```bash
git clone https://github.com/JamesZhaoY/Auto-workbench.git
cd Auto-workbench
chmod +x start.sh stop.sh
./start.sh
```

启动完成后访问本地控制台：**http://127.0.0.1:10000**

如果仅需在宿主机启动控制端（稍后在网页内按需拉起 Docker 容器）：

```bash
./start.sh --no-docker
```

---

## 运行测试

```bash
.venv/bin/pytest -v
```
