<p align="center">
  <img src="assets/banner.jpg" alt="jinghong · 翩若惊鸿，落地无声" width="100%" />
</p>

<h1 align="center">jinghong</h1>

<p align="center">
  <strong>翩若惊鸿，落地无声</strong><br />
  面向隐身自动化与逆向研究的纯 Docker 隔离工作台 · Camoufox × REA × 多协议代理池 × 内置双引擎邮箱 × 多协议流式 AI 核心
</p>

<p align="center">
  <a href="https://github.com/JamesZhaoY/jinghong/releases"><img src="https://img.shields.io/github/v/release/JamesZhaoY/jinghong?include_prereleases&style=flat-square&color=6d7cff" alt="Latest Release" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-35d39b?style=flat-square" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/Docker-3--Container%20Isolated-35d39b?style=flat-square" alt="Docker 3-Container" />
  <img src="https://img.shields.io/badge/Sandbox-Air--Gapped%20Internal%20Net-0d0f14?style=flat-square" alt="Air-Gapped Sandbox" />
</p>

---

## 核心特性

1. **纯 Docker 三容器一键启动与严格沙盒隔离 (`compose.yaml`)**
   - **`jinghong-web` (`127.0.0.1:10000`)**：Web 控制台与 AI 编排控制面，持有 `0600` 密钥库与 SQLite 会话状态（`./data`），不挂载 `docker.sock`。
   - **`jinghong-sandbox`（纯内网隔离）**：运行于 `internal: true` Docker 隔离网络，无默认公网网卡路由、无法直连宿主机回环服务、`cap_drop: [ALL]`、以非特权用户 (`uid=1000`) 运行。所有工作文件、脚本与抓包产物严格限定在沙盒内部空间 `/sandbox`（`./data/sandbox_root`）内。
   - **`jinghong-gateway`**：多协议代理池与沙盒内部通信桥接网关，内置私网 SSRF 阻断防护。

2. **Camoufox & REA 双运行时按需初始化与持久化复用**
   - 镜像构建阶段不打包 1GB+ 浏览器本体或 REA 依赖，重构镜像秒级完成；首次运行或升级时在「系统设置 → 版本与环境」按需拉取至宿主机 `data/` 持久卷（`data/camoufox_cache`、`data/rea_env`），磁盘缓存保留即可跨镜像重建自动加载，REA 支持无重启原子热切换。
   - 内置 **产品版本检查与更新入口**，直接对接 [GitHub Releases](https://github.com/JamesZhaoY/jinghong/releases)，支持一键检查新版本与直达发布页。

3. **Camoufox 1440×900 高清实时屏幕 + 多协议代理池 (`gateway/proxy_pool_server.py`)**
   - 支持自定义导入 `HTTP` / `HTTPS` / `SOCKS5` / `SOCKS5h` / `SOCKS4` / `SOCKS4a` 代理池，支持顺序轮换 / 随机抽取与无代理直连测试模式。
   - 启动浏览器前自动探测出口 GeoIP 与时区并原子化对齐 Camoufox 指纹；右侧实时画面默认收起，点开后无边框自适应显示；遇到人机验证自动暂停并支持内联验证码回填与实时屏幕人工接管。

4. **内置双引擎邮箱管理 (`host/maildesk_bridge.py`)**
   - 无需启动外部邮桌服务，原生集成 **Hotmail / Outlook (Microsoft Graph OAuth2 自动轮换 Refresh Token)** 与 **iCloud 邮箱 / 隐藏邮箱 (官方 IMAP SSL 应用专用密码 / 固定取件链接 / 可选 [iCloud Prime](https://github.com/JamesZhaoY/icloud-prime))**，支持收件箱 + 垃圾箱同步取件、自动提取验证码、一键填入会话与防提示词注入清洗。

5. **多协议流式 AI 引擎与现代交互控制台 (`host/llm_gateway.py`)**
   - 原生支持 `OpenAI Chat`、`OpenAI Responses`、`Anthropic Messages`、`Google Gemini Native` 四大协议实时流式回复、Tool Calling 与一键拉取远端模型清单。
   - 深浅双主题切换（`⌘J`）、全局命令面板（`⌘K`）、按日期分组的历史会话（重命名、置顶、归档、恢复、删除与搜索）。

---

## 快速启动（纯 Docker 一键启动）

```bash
git clone https://github.com/JamesZhaoY/jinghong.git
cd jinghong
./start.sh
```

或直接使用 Docker Compose：

```bash
docker compose up -d --build
```

启动完成后打开浏览器访问：**http://127.0.0.1:10000**

停止全部容器：

```bash
./stop.sh
# 或 docker compose down
```

---

## 版本更新

在 Web 控制台进入 **系统设置 → 版本与环境**（或点击左上角版本号标签 / 按 `⌘K` 搜索「版本与环境」），点击 **检查版本** 即可检测 [GitHub Releases](https://github.com/JamesZhaoY/jinghong/releases) 最新发布，并可同步检查与原地更新 Camoufox 与 REA 运行时。

若仓库设为私有并希望在软件内直接检测 Release，可在 `.env` 中配置 `JINGHONG_GITHUB_TOKEN`（只读 `repo` 权限）。

---

## 免责声明（仅限学习与技术研究）

本项目（`jinghong`）**仅供个人学习、安全研究、自动化测试与逆向工程技术交流使用**，请严格遵守以下约定：

1. **合法合规使用**：使用者必须遵守所在国家及地区的相关法律法规、网络安全法以及目标网站或平台的服务条款（ToS），仅可在获得明确授权的环境、自有测试系统或公开合规范围内使用本工具。
2. **禁止非法用途**：严禁将本项目用于任何未经授权的入侵、恶意爬取、批量滥用、撞库、绕过安全/风控机制、侵犯他人隐私或损害第三方合法权益的行为。
3. **责任自负**：本项目按“现状”（AS IS）提供，作者及贡献者不对因使用或误用本项目所导致的任何直接或间接损失、账号风险、数据损坏或法律责任承担任何担保与赔偿责任；一切使用行为及其后果均由使用者自行承担。
4. **第三方组件**：本项目集成或按需拉取的第三方开源组件（如 Camoufox、REA 等）均遵循其各自的开源协议与使用规范。

下载、部署或使用本项目即视为您已阅读、理解并同意上述全部免责条款。

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
