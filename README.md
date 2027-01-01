<p align="center">
  <strong>简体中文</strong> · <a href="README.en.md">English</a>
</p>

<p align="center">
  <img src="assets/banner.jpg" width="640" alt="jinghong · 翩若惊鸿，落地无声" />
</p>

<h1 align="center">jinghong · 翩若惊鸿，落地无声</h1>

<p align="center">
  <strong>面向协议逆向、端到端自动化与指纹浏览器隔离执行的自托管 AI 工作台</strong>
</p>

<p align="center">
  <a href="https://github.com/JamesZhaoY/jinghong/releases"><img alt="发布版本" src="https://img.shields.io/github/v/release/JamesZhaoY/jinghong?style=flat-square&amp;label=release&amp;color=5865c5" /></a>
  <a href="https://github.com/JamesZhaoY/jinghong/actions/workflows/ci.yml"><img alt="持续集成" src="https://img.shields.io/github/actions/workflow/status/JamesZhaoY/jinghong/ci.yml?branch=main&amp;style=flat-square&amp;label=CI" /></a>
  <a href="LICENSE"><img alt="MIT 许可证" src="https://img.shields.io/badge/license-MIT-31766b?style=flat-square" /></a>
  <a href="#交流与反馈"><img alt="QQ 交流群" src="https://img.shields.io/badge/QQ%E7%BE%A4-1109587710-4f5bd5?style=flat-square" /></a>
</p>

<p align="center">
  <a href="https://jameszhaoy.github.io/jinghong/"><strong>体验在线演示</strong></a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#工作台指南">工作台指南</a> ·
  <a href="#部署与维护">部署与维护</a> ·
  <a href="#参与开发">参与开发</a> ·
  <a href="#交流与反馈">交流群</a> ·
  <a href="#免责声明与许可">免责声明</a> ·
  <a href="CHANGELOG.md">更新记录</a>
</p>

`jinghong` 是一套自托管、纯 Docker 三容器隔离部署的 AI 逆向与自动化工作台。它将 **Camoucat (Firefox) + Chrome 159 (Patchright) 双引擎指纹浏览器**、**REA 逆向分析引擎与按需扩展工具链**、**多协议代理池与省流分流网关**、**三引擎测试邮箱**、**多协议流式大模型编排（含子代理团队与判断模型）** 以及 **系统看门狗与零明文凭据保险库** 收拢到控制面、代理网关与空气隔离沙盒三层架构中，让你在一个浏览器标签页内完成从协议分析到自动化交付的全链路工作：

> 描述目标 → Agent 制定计划并拆解步骤（复杂分析可并行派生离线子代理团队）→ 优先协议级抓包/逆向分析或启动双引擎指纹浏览器执行 → 判断模型 / 视觉辅助 / 无边框实时画面一键接管 / 飞书远程审批 → 产出可复用的研究文档、参数化源码脚本与加密凭据 → 人工审核签收并按站点持续沉淀。

桌面端支持同页并排打开 **最多 6 个会话**，提供 **Obsidian Ink & Celadon** 全新界面、多套内置浅/深主题与全局字号调节。执行容器默认运行于无公网默认路由的 Docker 内部网络（`internal: true`），所有浏览器画面、代理出口、网络请求与文件读写均经过网关鉴权、路径边界与脱敏控制。适用于自有系统测试、授权范围内的协议逆向研究，以及需要可审计、可复现执行过程的长链路自动化。

> [!TIP]
> 想先看看界面？[在线演示](https://jameszhaoy.github.io/jinghong/)使用与正式版相同的 React 源码，配有模拟数据和事件回放。浏览演示无需安装 Docker 或配置模型密钥。

## 赞助支持

<a href="https://proxylane.dev/go/jinghong" target="_blank" rel="noopener noreferrer">
  <img src="assets/sponsors/proxylane.png" alt="ProxyLane · 98.7% 低风险住宅 IP，专享 7 折优惠码 JINGHONG30" width="100%" />
</a>

**[ProxyLane](https://proxylane.dev/go/jinghong)** · 优惠码：**`JINGHONG30`**（住宅 / 移动 / 原生 ISP 均享 7 折，每账号限用一次，不含试用包）

ProxyLane · 98.7% 低风险住宅 IP（Scamalytics 评级），覆盖 195 国，支持按国家/城市/ISP 定位与最长 72 小时粘性会话，另有原生静态 ISP（不限流量）与 4G/5G 移动代理，HTTP(S) / SOCKS5 直连 jinghong 代理池。付费流量永不过期，中文界面，支持 USDT / 银行卡 / PayPal。使用优惠码 `JINGHONG30` 享 7 折。

## 核心能力

| 模块 | 能力说明 |
| :--- | :--- |
| **逆向分析（REA + 扩展工具链）** | 按需加载 REA 逆向还原环境与架构自适应扩展分析工具（JDK、jadx-headless-mcp、Apktool，x64 另含 Ghidra 与沙盒化 Rizin），支持前端 JS/Bundle 与二进制剖析、HAR 抓包与脱敏检索、协议级 HTTP 复现及沙盒 Python 验证，成果一键沉淀为带生命周期管理的 Markdown 文档与参数化源码脚本。 |
| **双引擎指纹浏览器** | 同时支持 **Camoucat (Firefox)** 与 **Chrome 159 + Patchright** 双引擎按会话隔离并发、默认引擎全局切换与单任务覆盖；Chrome 通道默认 Windows 指纹（可切 Linux/macOS），内置双 CDP 跨 Worker UA/Client Hints 同步、Win11 字体隔离、按出口 IP 绑定的设备身份种子与 88 国 GeoIP 规范化；点击 / 输入 / 滚动 / 验证码点选默认走贝塞尔曲线轨迹与随机化按键时序（`humanize` 可选 `off / balanced / strict`）；提供无边框多标签实时 noVNC 舞台、一键接管与双向剪贴板同步。 |
| **端到端自动化与子代理团队** | 统一接入 OpenAI Chat / OpenAI Responses / Anthropic Messages / Gemini Native 流式协议与聊天框按次思考强度调节；内置 **子代理团队模式** 并行离线分析、按阶段工具挂载与 Prompt Cache 保护、任务模板、权限与预算控制、8 种独立验收规则、交付复盘（时间轴/局部验收/基线对比/定时复核）及 Markdown 技能库。 |
| **验证码决策与人机协同** | 新增 **TypeSafe System One (Jev)** 及通用多模态判断模型协议，提供验证码路径路由与宫格置信度决策，结合 iframe 受控驱动、视觉辅助读题、外部求解器、实时画面一键接管与桌面/移动端/飞书交互卡片审批的多级降级。 |
| **代理池、省流分流与测试邮箱** | 支持 HTTP / HTTPS / SOCKS4 / SOCKS4a / SOCKS5 / SOCKS5h 批量测活、Fake-IP 链式转发与 16 路网关槽位；内置常驻本机出口省流通道（文件下载直连并遇风控自动回退、公共静态 CDN 与自定义域名分流、浏览器遥测拦截及实时省流统计）；集成 Microsoft Graph、iCloud（IMAP / 隐藏邮箱 / iCloud Prime 固定取件）与 Cloudflare 域名邮箱，支持标签防重与验证码自动提取。 |
| **安全隔离、主题定制与运维** | 空气隔离沙盒 + 系统看门狗（出站脱敏/入站来源隔离/动作门禁）+ `0600` 零明文保险库（密码/API Key/TOTP/银行卡）+ 内置多套浅/深主题与全局字号调节 + 加密备份恢复与下载逐跳 SSRF 校验的在线热更新。 |

## 快速开始

准备好 Git、Bash、OpenSSL 和带 Compose v2 的 Docker 环境。仓库已包含编译好的前端，部署时只需构建容器镜像。

### 1. 启动本地服务

```bash
git clone https://github.com/JamesZhaoY/jinghong.git
cd jinghong

if [ ! -f .env ]; then
  (umask 077
   token=$(openssl rand -hex 32) &&
   printf 'WORKBENCH_BIND=127.0.0.1\nWORKBENCH_INTERNAL_TOKEN=%s\n' "$token" > .env)
fi

./start.sh
docker compose ps
```

首次构建需要下载基础镜像和依赖。等待 `workbench`、`proxy-gateway` 和 `sandbox` 三个服务进入运行状态，然后打开 [本地控制台](http://127.0.0.1:10000/)。

### 2. 初始化管理员

全新安装时，在项目根目录执行一次以下命令。它通过容器内的本地接口创建 `admin` 账号，密码由终端隐藏输入，长度为 8 至 256 个字符（建议设置 12 位以上并混合大小写、数字与符号）。已有管理员的部署可直接登录。

```bash
docker compose exec workbench python -c '
from getpass import getpass
import httpx

response = httpx.post("http://127.0.0.1:10000/api/auth/setup",
                      json={"username": "admin", "password": getpass("Admin password: ")})
response.raise_for_status()
print("Administrator account created.")
'
```

> `/api/auth/setup` 默认仅允许容器本机回环直连（如需远程初始化，请在 `.env` 配置一次性 `JINGHONG_SETUP_TOKEN` 并通过请求体 `setup_token` 或请求头 `X-Setup-Token` 传入，也可通过 `JINGHONG_ADMIN_PASSWORD` 预置）；管理员创建完成后该接口自动永久关闭。

登录后，在 **系统设置 → 模型配置 → 新增供应商** 填写服务地址、API 密钥和模型名称，选择匹配的协议并测试连通性。工作台支持 OpenAI Chat、OpenAI Responses、Anthropic Messages、Gemini Native 以及用于验证码结构化决策的 **TypeSafe (System One / Jev)** 判断模型协议。浏览器任务所需的 **Camoucat (Firefox)** 与 **Chrome 159 + Patchright**，以及用于分析前端 JS 包、HAR 抓包与二进制逆向的 **REA 还原环境 / REA 扩展分析工具**，均可在 **系统设置 → 版本与环境** 按需安装（隔离存放于 `data/` 持久卷，运行镜像本身无需预装浏览器或重型逆向工具链）。

### 3. 运行第一个任务

在 **工作台 → 新建任务** 输入以下示例。你可以直接使用这条需求，观察从生成内容到批准入库的完整流程。

> 为内部文档站设计一份发布前检查表，覆盖首页链接、站内搜索和移动端排版。每项写出操作步骤、预期结果和记录位置。整理成 Markdown，提交文档提案供我审核。

打开 **待审核** 核对标题和正文。批准后，进入 **文档管理** 查看或下载 Markdown 文件。

## 工作台指南

**切换语言**：点击左侧导航栏底部、主题按钮旁的语言图标，即可在简体中文和 English 之间切换。手机端打开「更多」，登录页可直接点击右上角的语言按钮。浏览器会记住选择，切换时保留当前会话和草稿，消息与文档保持原文。

| 视图 | 可以完成的工作 |
| --- | --- |
| 首页 | 查看待处理事项、近期任务和按域名归集的站点资产。服务状态与用量统计默认折叠。 |
| 工作台 | 输入目标，按需选择模板、引用资料；在右侧检查器查看工具记录，结束后归档结果或回放步骤。 |
| 工作空间 | 浏览任务目录，预览 Markdown、代码、JSON 和图片，复制路径或下载文件。 |
| 保险库 | 按站点和类型管理凭据。查看密钥需再次确认，明文会在 8 秒后隐藏。 |
| 文档管理 | 从模板创建 Markdown 文档，按站点检索、编辑和导出研究记录。 |
| 源码管理 | 查找、查看和管理已归档的源码与执行记录。 |
| 待审核 | 核对 AI 提交的文档或凭据，编辑、批准或驳回提案。批准时校验内容哈希。 |
| 邮箱管理 | 接入自有 Microsoft Graph 与 iCloud 测试邮箱，查看收件箱与垃圾邮件中的验证通知。 |
| 系统设置 | 配置模型路由（含判断模型）、代理池与省流分流策略、外观主题与全局字号、技能库、双浏览器与 REA 运行环境、看门狗、审计日志与账户安全。 |

### 从一句话到可复用的记录

1. 在 **工作台** 直接描述目标。输入站点域名后，匹配已有资产时可点 **查看历史 → 选择引用**。匹配在浏览器本地完成，输入内容不会作为搜索参数发送。需要重复使用的指令可存为模板，用 {{版本}} 等参数填入新草稿。
2. 在输入框工具栏按需选择 **思考强度**，并在 **任务设置** 中调整执行策略、权限边界与单次任务覆盖的 **浏览器引擎 / Chrome 指纹系统**。只读分析禁用浏览器、网络工具、脚本与凭据，仍会向所选模型发送会话和所选资料。预算与验收规则默认折叠。
3. 任务结束后，点 **归档与复现 → 归档为文档**，核对站点、答复与步骤，移除敏感内容后保存。首页按已有文档、源码和凭据的站点归集；来源任务和标题中明确提到该域名的任务会出现在相关历史中。子域名和端口分开统计。
4. **步骤回放** 展示已留存的事件。**复用为草稿** 将原始目标、步骤摘要及原验收项带入只读草稿，不复制工具参数、凭据授权或浏览器状态，不会自动发送。**高级选项** 包含局部验收、基线对比和定时复核，仅核对本地记录；文件复验检查当前文件。分享交付包前请检查工作区、产物与遗漏告警。
5. **文档管理** 中纳入生命周期的资料只有在已验证且未到复核期、未过期时参与自动推荐。

### 导入与使用技能

在 **系统设置 → 技能库 → 导入技能** 拖入 ZIP，或粘贴公开仓库根地址（如 `https://github.com/owner/repo`，读取默认分支）。压缩包上限 20 MiB。浏览器在根目录及子目录查找 UTF-8 编码的 `SKILL.md`，可一次勾选多个。确认前请核对正文；同名更新须手动勾选。

```markdown
---
name: review-report
description: 核对报告中的结论与来源
---
逐条列出结论及其依据，单独标记缺少来源的内容。
```

名称用小写英文字母、数字和单个连字符连接，最多 64 字符。仅保存选中技能的名称、描述、正文和来源等元数据，不安装附带脚本或资源。工作台输入 `$` 选择技能，或在 **任务设置** 中指定。发送后仅本轮向所选模型提供技能说明，不改变任务权限。

### 引用文档与零明文密钥授权

在工作台输入框中，点击 **引用** 按钮或直接输入 `@` 即可检索并选中已归档的 **研究文档** 或 **保险库条目**：

- **手动引用直接授权**：操作员在发送前选中的目标会附带为本轮预授权引用，AI 读取时不再重复弹窗确认。
- **自主引用需人工审批**：若 AI 自行调用 `document_reference` 或 `vault_reference`，任务会自动暂停并弹出授权卡片，可选择 **拒绝**、**仅本次** 或 **本会话允许**（其中保险库凭据的「本会话允许」严格限定在单条条目，不会解锁整个保险库）。
- **零明文句柄隔离与输出脱敏**：保险库密钥绝不以明文进入对话上下文、事件日志或磁盘文件。模型仅获得 `{{vault:<id>}}` 句柄，且仅限用于受控凭据提交接口 `browser_type` / `protocol_http_request`（严禁传给 `sandbox_run_python` 任意脚本），执行层会在发出前替换真实值并对返回结果与历史接口做全面脱敏；「仅本次」句柄在单次使用或本轮结束后立即失效。

### 查看执行过程

任务运行期间，对话流会按步骤实时流式展示模型的 **思考过程**（带耗时计时、思考完成后自动收拢）、简短的阶段说明以及可点击的行内工具条；任务结束后统一折叠为 **思考与执行过程** 卡片（超长任务自动折叠中间步骤，刷新后完整回放）。

右侧检查器的 **执行** 页签与对话流均按当前中英文界面自适应展示工具作用（如「打开浏览器」、「协议请求」、「运行 Python」），点击对话里的行内工具可直接打开检查器并定位到该次调用，展开后可查看原始工具 ID 并分别复制参数和结果。**计划** 按多轮次记录每轮任务目标、工具调用次数与阶段检查点，**用量** 汇总本次任务的模型请求与 Token 消耗。

在较窄的桌面窗口中，检查器默认收起，点击顶栏的 **执行记录面板** 即可打开。手机端从底部导航进入工作台，点 **更多** 访问其余页面。

| 操作 | macOS | Windows / Linux |
| --- | --- | --- |
| 搜索命令和会话 | `⌘ K` | `Ctrl K` |
| 查找当前会话中的文字 | `⌘ F` | `Ctrl F` |
| 下一个 / 上一个匹配 | `Enter` / `Shift Enter` | `Enter` / `Shift Enter` |
| 切换桌面会话侧栏 | `⌘ B` | `Ctrl B` |
| 切换深浅主题 | `⌘ J` | `Ctrl J` |
| 关闭查找条、命令面板或实时画面 | `Esc` | `Esc` |

### 核对证据与诊断

在工作台打开 **执行记录面板 → 证据**，按 ID、工具、类型或结构摘要检索大结果，展开后可按字段路径分页查看。选择 A/B 对比两份结果，或点 **引用** 把证据 ID 放到输入框，不会自动发送。关联已有文档后，可从文档跳回原任务核对。关联不等于保留：未保留的证据默认保存 7 天，每个任务最多 200 条；删除任务也会清理已保留证据，但不会删除文档。

分析设置从下一轮生效。**自动** 根据结果大小和上下文余量决定是否先发摘要；**两阶段** 更早切换为索引，再按需读取。**深度** 优先核对勾选的证据；**手动** 将证据读取限制在勾选范围内。每次最多选择 6 条。模式不清空已有会话历史。

**诊断** 按调用展示模型、首字延迟、耗时、重试、错误类别与用量，不记录请求或回复正文。费用取决于模型定价和供应商上报的用量；估算校准按供应商、模型和协议隔离，不改变手动设置的上下文窗口。

## 部署与维护

```mermaid
flowchart LR
    UI["浏览器"] -->|HTTP / WebSocket| Web["workbench<br/>控制台与任务编排"]
    Web --> Gateway["proxy-gateway<br/>内部请求与画面转发"]
    Gateway --> Sandbox["sandbox<br/>浏览器与任务执行"]
    Web --> Model["已配置的模型服务"]
    Web --- State[("本地数据库与配置")]
    Sandbox --- Files[("任务文件")]
```

`workbench` 通过 FastAPI 提供页面和 API。`sandbox` 只连接 Docker 内部网络 `sandbox_net`（无默认公网直连），外发流量统一经由同时连接 `sandbox_net` 与 `egress_net` 的 `proxy-gateway` 转发。服务、网络与挂载目录的完整定义见 [compose.yaml](compose.yaml)。

### 配置与数据

| 配置或路径 | 说明 |
| --- | --- |
| `.env` | 控制台监听地址、端口和服务间令牌。更多配置见 [.env.example](.env.example)。 |
| `data/` | 数据库、密钥材料、运行时缓存（含 `camoucat_cache`、`chrome_cache`、`rea_env`，重建镜像后可自动复用）与任务文件。迁移前停止服务，连同 `.env` 一起备份并限制备份访问权限。 |
| `data/sandbox_root/` | 工作空间对应的宿主机目录，包含 `tmp`、`workspace` 和 `artifacts`。 |
| `data/app_runtime/current` | 应用内更新启用后，指向当前加载的发布版本。 |

快速开始将控制台绑定到 `127.0.0.1:10000`。直接使用 Compose 且省略 `WORKBENCH_BIND` 时，端口会绑定到 `0.0.0.0`。通过其他设备访问前，请先完成管理员初始化，并按需配置 [Caddy HTTPS 反向代理](docker/caddy/README.md)。

### 日常运维

| 目的 | 操作 |
| --- | --- |
| 查看服务状态 | `docker compose ps` |
| 排查启动问题 | `docker compose logs --tail=100 workbench proxy-gateway sandbox` |
| 停止服务并保留本地数据 | `./stop.sh` |
| 重新启动 | `./start.sh` |
| 检查版本、应用更新或回滚 | **系统设置 → 版本与环境** |

**更新前请先结束运行中或等待人工处理的任务。** 应用内更新会检查发布包与镜像依赖是否兼容，再依次重载沙盒、网关和控制台。若提示需要重建镜像（例如更新了 `compose.yaml` 或 `docker/` 依赖，如 `v1.9.0` 新增 Patchright 与 Chrome 字体/挂载配置），请先将本地仓库切到目标发布版本，再执行 `docker compose up -d --build`；`data/` 下已安装的 `camoucat_cache`、`chrome_cache` 与 `rea_env` 运行环境会自动保留并复用。

<details>
<summary><strong>重建后仍显示旧界面，如何确认实际加载的版本？</strong></summary>

在 **系统设置 → 版本与环境** 查看当前版本，然后运行 `docker compose logs --tail=100 workbench`，查找 `Starting host.app:app from`。路径为 `/app` 时，服务使用镜像内的代码。路径指向 `app_runtime` 时，服务使用已安装的热更新版本。确认运行目录后再刷新浏览器。

</details>

## 参与开发

CI 使用 Node.js 20 和 Python 3.12。以下命令均从仓库根目录开始执行。

```bash
cd frontend
npm ci
npm run build
cd ..
```

`npm run build` 先运行 TypeScript 类型检查，再由 Vite 生成 `web/`。修改 [前端源码](frontend/src/) 后，请一并提交生成的 `web/`，CI 会重新构建并比对产物。运行镜像直接提供这些静态文件。

```bash
python3 tools/build_demo.py --out /tmp/jinghong-demo
python3 -m http.server 8000 --bind 127.0.0.1 --directory /tmp/jinghong-demo
```

打开 [本地演示](http://127.0.0.1:8000/)。[演示构建脚本](tools/build_demo.py)会清空指定的输出目录，使用相对资源路径重新构建前端，并注入模拟 API 和 WebSocket 事件。

界面回归用无头 Chromium 对演示站逐个视图截图，覆盖桌面/移动端与深/浅主题，并检查控制台错误、404、空白页和横向溢出。首次使用需要安装 `playwright` 与 Chromium：

```bash
python3 tools/ui_screenshot.py --out artifacts/ui-screenshots
```

需要像素级对比时，用 `--update-baseline <目录>` 生成基线，后续以 `--baseline <目录>` 运行；截图与 `report.json` 会输出到 `--out`，CI 也会作为构建产物上传。

后端代码分别位于 [host/](host/)、[gateway/](gateway/) 和 [sandbox/](sandbox/)。在 Python 虚拟环境中运行与 [CI](.github/workflows/ci.yml) 一致的检查。

```bash
python -m pip install fastapi "httpx[socks]" pytest pytest-asyncio websockets "python-socks[asyncio]" ruff==0.8.4
python -m pytest tests/ --ignore=tests/test_workbench_core.py -q
ruff check host sandbox gateway tests --select=F,E9
node --test tests/desktop-shortcuts.test.mjs
```

欢迎提交 [Issue](https://github.com/JamesZhaoY/jinghong/issues) 或 Pull Request。报告问题时请提供应用版本、运行环境、复现步骤和预期结果，并在分享截图或日志前移除密钥、账号信息和会话数据。

## 交流与反馈

欢迎加入 **惊鸿-交流群**（QQ 群号：`1109587710`）交流部署经验、使用反馈与功能建议，也可以通过 [GitHub Issues](https://github.com/JamesZhaoY/jinghong/issues) 提交缺陷报告或需求。

<p>
  <img src="assets/qq-group.jpg" width="220" alt="惊鸿-交流群 QQ 二维码（群号 1109587710）" />
</p>

## 免责声明与许可

> [!IMPORTANT]
> 本项目（`jinghong`）**仅供个人学习、技术研究、自有系统测试及合规自动化工作流验证使用**。下载、部署或使用本项目即视为你已知悉并同意以下条款：

1. **合法与授权使用**：请仅在你拥有所有权或已获得明确书面授权的网站、接口与系统中使用本项目，并严格遵守所在国家/地区的法律法规、网络安全与隐私保护规定以及目标平台的服务条款（ToS）。严禁用于未经授权的访问、恶意爬取、批量滥用、规避安全/风控机制或任何损害第三方合法权益的行为。
2. **风险与责任自负**：本项目按“现状”（AS IS）提供，不附带任何明示或默示的适销性、特定用途适用性或不侵权担保。AI 生成内容与自动化执行可能产生误判或非预期副作用，涉及外部写入、凭据管理或生产环境操作请务必人工复核；使用者应自行妥善保管 `.env`、加密密钥及 `data/` 目录数据。因使用、误用或无法使用本项目造成的任何直接或间接损失、账号受限、数据损毁及法律责任，均由使用者自行承担，作者及贡献者概不负责。
3. **开源许可与第三方组件**：本项目基于 [MIT 许可证](LICENSE) 开源。本项目不提供任何模型 API、代理节点或邮箱账号资源；集成或按需安装的第三方组件（如 Camoucat、Chrome for Testing / Patchright、REA 等）均适用其各自的许可证与使用规范。
