# `prototype-v2` 与前端重构方案评审报告

- **评审对象**：`design/prototype-v2/index.html`、`docs/frontend-refactor-plan.md`
- **对照基线**：当前仓库代码（`v1.3.7` + 工作区新增首页/保险库/文档管理/待审核模块）
- **硬约束**：产物输出到 `web/`、Docker 镜像不装 Node、`tools/build_demo.py` 静态演示可运行、`host/app_updater.py` 仅解压 `web/` 原地热更新

---

## 一、总体结论

1. **视觉方向成立**：`prototype-v2` 的暗色层级、信息密度、三态脉搏、推理链折叠、紧凑工具条与空白态聚光灯卡片整体克制统一，适合作为重构后的视觉基调。
2. **功能与契约覆盖不足**：原型仅画了 8 个视图中的 4 个，遗漏了 noVNC 实时画面、任务停止、会话查找/目录/归档、多供应商/代理池/运行时/账户安全等既有核心能力，同时引入了 6 处后端已废弃或不存在的虚构字段。
3. **工程落地存在 5 个会直接翻车的 P0/P1 设计坑**：若按现行方案直接开工，会在热更新兼容（`web/app.js` 强校验）、Demo 构建（Vite 绝对 `base` 与 `build_demo.py` 现状损坏）、`emptyOutDir` 误删静态资产、P0/P1 渐进迁移自相矛盾、`pytest` 静态 DOM 断言大面积失败等处翻车。

---

## 二、功能与 API / WS 契约缺口

### 1. 缺失的既有视图与核心能力
- **4 个一级视图缺失**：`design/prototype-v2/index.html:604-610` 的 `views` 仅映射 `home / chat / vault / settings`，Rail 上的 `space`（工作空间）、`docs`（文档管理）、`review`（待审核）、`mail`（邮箱管理）点击后全部回落到 `v-chat`。
- **首页总览被空白对话态覆盖**：`v-home` 画成了工作台空白页，覆盖了现有 `web/js/home.js` 对接 `GET /api/overview` + `GET /api/proposals?status=pending` 的首页总览（运行中/今日/累计任务、待审核数、知识库与凭据指标、四项健康灯、待处理提案列表、部署版本）。「首页总览」与「新建任务空白态」必须独立存在。
- **noVNC 实时画面整块缺失**：原型 `.inspector` 仅含 `执行 / 用量 / 计划`（`index.html:574`），丢失了 noVNC 画布、居中开机门控（`stagePowerGate`）及单会话多 `browser_id` 切换条（`stageInstanceBar`），与 HITL 卡片文案 *"右侧 Camoucat 画面已接管该会话"*（`index.html:434`）直接矛盾。
- **工作台高频控制缺失**：缺少运行中「停止」按钮（`POST /api/agent/runs/{id}/stop`）、会话内查找 `⌘F`（`chatFindbar`）、侧栏「活跃/归档」Tab、目录折叠树与拖拽归类、会话右键菜单（重命名/智能命名/置顶/归档/分窗/独立窗口/复制 ID/删除）、侧栏收起 `⌘B` 与拖拽调宽，以及 Rail 底部 4 个系统环境状态灯与 `__APP_VERSION__` 更新徽章入口。
- **保险库与系统设置过度简化**：
  - `v-vault` 缺失站点侧栏（`/api/vault/sites`）、搜索与 4 类型分段筛选、「立即锁定」（`POST /api/vault/lock`）及二次确认 + 8 秒倒计时掩码弹窗（后端 `host/app.py:687-690` 强制 `confirm: true`）；
  - `v-settings` 把多供应商表格（四协议、远端拉取模型清单、`max_tokens`、视觉辅助勾选、连通性测试）退化为单 Endpoint 表单，且缺少代理池全量并发测活与策略、Camoucat/REA 安装更新修复与日志、`CHANGELOG.md` 展示、账户安全（改密强度 + 会话列表与单点踢下线）。

### 2. 原型中「后端不存在 / 已废弃」的虚构字段
| 原型位置 | 原型展示 | 代码实证 | 处理建议 |
| :--- | :--- | :--- | :--- |
| `prototype-v2/index.html:397` | `claude-sonnet · 温度 0.3` | `host/state_db.py:771,789` 已显式 `pop("temperature")`，单测锁定请求不含 `temperature` | 删除温度展示，改为展示当前模型或 `max_tokens` |
| `prototype-v2/index.html:450-451` | 输入框「附件」按钮 +「自动模型」芯片 | `/api/agent/start` 无附件上传接口，也无自动模型路由 | 移除附件按钮；芯片改为真实的供应商/模型选择器 |
| `prototype-v2/index.html:437` | HITL「跳过此站点」按钮 | `/api/agent/runs/{id}/resume` 只接受纯文本 `note` | 明确为预设快捷回复文本，不作为后端硬指令 |
| `prototype-v2/index.html:480,487` | 保险库「导入」按钮、「最近读取 2 小时前」 | `host/app.py:647-706` 无 `/api/vault/import` 及最近 reveal 时间接口 | 移除或先补后端接口；顶部辅按钮改为「立即锁定」 |
| `prototype-v2/index.html:596-597` | 用量卡「上下文占用 62%」进度条 | `cached_tokens` 后端已推送（`host/usage.py:46`），但未下发模型上下文窗口与当前轮占比；且 `totals.prompt_tokens` 为多轮累计值，不可直接除以窗口 | 若保留需后端在 `usage` 事件补充 `last_turn_prompt_tokens` 与 `context_window`，否则先去掉该进度条 |
| `frontend-refactor-plan.md:16-18` | 仅列出 20 种事件 `kind`、29 个工具 | 后端新增 `vault_proposal_created`（`host/agent_orchestrator.py:2544`）与 `document_proposal_created`（`host/agent_orchestrator.py:2605`）共 **22 种**事件，且工具清单漏计 `password_generate` | 接入全量 22 种事件，实现提案红点实时更新与对话内联提案跳转卡；按 `get_workbench_tools_schema()` 自动核对全量工具图标 |

---

## 三、布局、视觉与动效评估

### 1. 成立且应保留的设计
- 暗色表面层次（`#08090d / #0d0f15 / #11141b` + 发丝边框）与四语义色分工清晰；
- 三态脉搏（协议 / 浏览器 / 人工接管）、`<details>` 推理链、32px 单行工具条 + Shimmer 光束、空白态点阵 + 聚光灯卡片、`prefers-reduced-motion` 全局降级均成立。

### 2. 不成立或存在交互冲突的设计
1. **固定四列 Grid（`56 + 264 + minmax(460px, 1fr) + 296 = 1076px`）冲突严重**：
   - **noVNC 无法在 296px 内操作**：`1440×900` 画面缩到 296px 仅 20% 比例，验证码无法点击；展开 560–720px 画面时必须自动折叠 264px 会话栏，或以可调宽右抽屉与监视器互斥切换；
   - **非工作台视图仍强占 264px 会话侧栏**：`prototype-v2/index.html:31` `.app.no-ins` 仍保留 264px 列，违背「会话列表仅在工作台展示」的约定，且会与保险库/文档管理的站点侧栏形成双侧栏套娃；
   - **6 路分窗与 ≤820px 移动端完全缺失**：未定义移动端断点与底部导航收敛（现有 9 项底部导航需收敛为「4~5 核心 Tab + 更多抽屉」），也未定义多窗时的列宽降级。
2. **工具调用双处重复渲染**：主对话流（`index.html:424-430`）与右侧 Inspector（`index.html:579-590`）重复展示同一批调用，长任务下信息冗余且 DOM 翻倍。需明确主次分工（如对话流保留紧凑摘要胶囊 + HITL/提案关键卡，右侧集中呈现时间线、参数/结果详情、`evidence_id` 分页、DAG 计划与用量），并修正 `＋ 收起 8 个较早调用` 的符号/文案反向问题。
3. **三态脉搏缺非运行静态态**：需补全 `idle / completed / stopped / error / breaker` 静态态（无呼吸扩散环）。
4. **浅色主题缺失且属性协议不对齐**：原型采用 `<html class="dark">` 并硬编码大量 `rgba(255,255,255,*)` 和亮字色，与现有 `data-theme="dark|light"` + `login.html` + `localStorage["awb.theme"]` 冲突，需补齐完整的浅色 Token 映射。
5. **长任务后台无限动画开销**：`ring` / `beam` 无限 CSS 动画在 `document.hidden` 或非活跃分窗下应暂停，减少持续合成层重绘。

---

## 四、四大硬约束下的工程翻车点

1. **【P0】热更新写死校验 `web/app.js`，老容器升级会全员失败**
   - `host/app_updater.py:48-55` 的 `_REQUIRED_RUNTIME_FILES` 包含 `"web/app.js"`。
   - Vite 打包输出 hash 文件名后若删掉 `web/app.js`，**所有正在运行旧版（如 `v1.3.7`）的容器在执行热更新时都会被旧版校验器拒绝**（`发布包缺少核心文件：web/app.js`）。
   - **对策**：过渡版本必须在 `web/` 保留合法的 `web/app.js`（固定入口或兼容空壳），同时升级新版 `app_updater.py` 改为校验 `web/index.html` 与 `web/assets/`。

2. **【P0】`tools/build_demo.py` 现状已坏，且计划中的 HTML 路径改写在 Vite 下仍会 404**
   - 现状：`tools/build_demo.py:174` 只拷贝了 `web/app.js` 与 `web/styles.css`，未拷贝 v1.3.5 拆分的 `web/js/*.js`，也未 mock 新增的 `/api/overview`、`/api/vault/*`、`/api/documents/*`、`/api/proposals/*`。
   - 新坑：Vite 用 `base: "/static/"` 构建时，JS 动态 `import()` chunk 加载器与 CSS `url()` 都会硬编码 `/static/`，仅改写 `index.html` 里的 `="/static/` 部署到 GitHub Pages 子路径仍会 404 白屏；且顶部 `demo-banner` 直接插进 `<body>` 会把 `100vh` Grid 底部挤出视口。
   - **对策**：线上提交到 `web/` 的产物用 `base: "/static/"`（保证 Docker 镜像与热更新零 Node）；Demo 在 CI（有 Node 环境）用 `VITE_DEMO=1 VITE_BASE=./ npm run build` 单独构建到 `site/`；`lib/api.ts`、`lib/ws.ts`、`lib/novnc.ts` 三处走显式契约钩子，横幅改由应用内组件根据 `window.__DEMO_MODE__` 渲染，并补全全部端点 mock。

3. **【P0】P0 覆写 `web/index.html` 与 P1 逐模块删旧 `web/js/*.js` 自相矛盾，且会打挂 `pytest`**
   - 旧 `web/js/*.js` 依赖 `web/index.html` 内 200+ 个原始 DOM ID，一旦 P0 用 Vite 空白挂载点覆写 `web/index.html`，所有未迁完的视图立刻瘫痪，无法实现“删一个迁一个”的共存态。
   - 同时 `tests/test_workbench_core.py:381-396` 静态断言 `web/index.html` 文本包含 `data-view="space"`、`id="view-space"`、`id="stageInstanceBar"` 等原始 ID，React CSR 空壳会直接让测试失败。
   - **对策**：未完成全量 8 视图前，Vite 先输出到独立预览目录（如 `web-next/` 挂 `/next` 路由，或在特性分支内一次迁完再原子替换 `web/`），并同步将旧静态 HTML 正则测试迁移为 API/契约或构建产物验证。

4. **【P0】Vite `emptyOutDir` 布尔语义、`__APP_VERSION__` 注入与 `login.html` Chunk 隔离**
   - Vite 的 `build.emptyOutDir` 只能是布尔值，无法“只清带 hash 文件”：`true` 会误删 `logo.svg`、`camoucat-avatar.png`、`rea-avatar.png`、`manifest.webmanifest`（必须移入 `frontend/public/`），`false` 会导致旧 hash 文件无限堆积污染 Git 与热更新包；
   - `host/app.py:1683-1693` 在 `/` 与 `/login` 执行 `__APP_VERSION__` 字符串替换，新入口需在 HTML 中注入 `<script>window.__JINGHONG_VERSION__="__APP_VERSION__"</script>` 供 React 读取；
   - `host/auth.py:48` 放行 `/static/` 全前缀，多页构建时 `login.html` 必须与主应用的重型 chunk（Markdown/高亮等）严格隔离。

5. **【P1】全量 `shiki` 撑爆 `web/` 与热更新包 + 保留 6 路 `iframe` 分窗内存翻倍**
   - 全量 `shiki` 会产出数百个语言 chunk 写入 `web/assets/`，直接膨胀 Git 仓库与热更新 tarball（热更新本地保留最近 3 个 release）。应使用 `shiki/core` + JS 正则引擎 + 10 种常用语言白名单（<120KB）或精简高亮器。
   - 迁移到 React + `react-resizable-panels` + 按 `run_id` 分片的 Zustand store 后，**同页多会话分窗应改为同树多 `<ChatPane />` 组件**，共享一份 WS / Store / 高亮器，仅「独立弹窗」保留 `?standalone=1&run=<id>`。
   - 顺带加固 `host/app_updater.py:430-450`：热重载轮询 `sandbox`/`gateway` `/health` 时一并核验 `code_root` 已切换到新 `release_id`，防止 VirtioFS 短暂目录缓存误判。

---

## 五、问题清单（按优先级）

| 优先级 | 模块 | 问题摘要 | 验收标准 |
| :--- | :--- | :--- | :--- |
| **P0** | 热更新 | `app_updater.py` 强校验 `web/app.js`，Vite 构建删除后老容器热更必挂 | 过渡期保留 `web/app.js` 兼容文件 + 新版改为校验 `web/index.html` 与 `web/assets/` |
| **P0** | Demo 构建 | `build_demo.py` 现状已失效；Vite `base="/static/"` 改写 HTML 仍 404 | CI 用 `VITE_BASE=./` 独立构建 Demo，接入 `api/ws/novnc` 契约钩子并补全 90+ 端点 mock |
| **P0** | 迁移策略 | P0 覆写 `web/index.html` 破坏旧 `web/js/*.js` 共存并打挂 `pytest` | 迁移期输出到预览目录/独立分支一次性切换，同步升级静态 DOM ID 测试 |
| **P0** | 构建资产 | `emptyOutDir` 误删静态资源、`__APP_VERSION__` 传递、`login.html` chunk 隔离 | 静态资源迁 `frontend/public/`；HTML 注入版本全局变量；登录页独立轻量 chunk |
| **P0** | 视图覆盖 | 缺 `space / docs / review / mail` 4 视图、缺 noVNC 实时画面、首页总览被覆盖 | 原型补齐 8 完整视图 + 独立空白对话态 + 实时画面/电源门/多实例条 + 停止/查找/归档/目录树 |
| **P1** | 布局响应 | 固定 4 列（1076px）与 noVNC、多分窗、移动端冲突；非工作台视图仍占 264px 会话栏 | 非工作台视图隐藏会话栏；打开 noVNC 自动折叠会话栏；补齐 ≤820px 移动端架构 |
| **P1** | 契约对齐 | 温度 0.3、附件、自动模型、保险库导入/最近读取、上下文占用 % 无后端支持 | 移除已废弃/虚构项，或明确列出需同步新增的后端字段（如 `last_turn_prompt_tokens` / `context_window`） |
| **P1** | 事件与工具 | 漏 2 个提案 WS 事件（共 22 种）及 `password_generate` 等工具覆盖 | 接入全量 22 种事件与全量工具图标，打通「工作台提案卡 ↔ 待审核」与「文档 `cred_xxx` ↔ 保险库」联动 |
| **P1** | 架构与体积 | 6 路 `iframe` 加载 6 份 React；全量 `shiki` 撑爆 `web/` 与热更新包 | 同页分窗改 React 多组件共享 Store；代码高亮按白名单裁剪至 <120KB |
| **P2** | 视觉细节 | 工具调用双处重复渲染；缺浅色主题与 `data-theme`；脉搏缺静态态；`＋ 收起` 反向；后台无限动画 | 明确对话胶囊 vs 右侧详情分工；补齐 `data-theme="light"` Token；补非运行静态态；修正文案并支持后台暂停动效 |
