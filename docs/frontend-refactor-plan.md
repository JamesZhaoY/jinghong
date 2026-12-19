# 前端组件化重构 · 迁移计划（v3 修订）

> 状态：待确认。确认前不改 `web/`、`host/`、`docker/`。
> 配套原型：`design/prototype-v3/`（仅合成数据，不发真实请求）。
> 评审依据：`docs/prototype-v2-review.md`、`docs/prototype-v2-audit.md`。

## 一、目标与红线

1. 运行镜像保持纯 Python：`docker/Dockerfile.web` 不装 Node；源码在 `frontend/`，构建产物落 `web/`。
2. 同源静态 Demo：不维护第二套 UI，CI 内用 `VITE_BASE=./` 独立构建到 `site/`。
3. 功能对等：8 个一级视图、6 分窗、noVNC、全部 88 个 HTTP 端点与 22 种事件语义不变。
4. 发布门禁：旧版能升级到新版、新版能回滚、Demo 能回放、`web/` 产物完整。

## 二、现状事实（以代码为准）

- 视图 8 个：`home / chat / space / vault / docs / review / mail / settings`（`web/index.html:19-69`，移动端另有一套）。
- HTTP：`host/app.py` 声明 88 个方法与路径；`tools/build_demo.py` 的期望表 61 项，口径不同，迁移时按路由自动生成对齐。
- 事件：外层为 `{event, data}`，`event` 只有 `agent_event` 与 `run_meta_updated` 两种。`agent_event` 内的 `kind` 共 22 种：`assistant_delta / assistant_message / reasoning_delta / reasoning / thinking / context_notice / tool_start / tool_end / tool_plan / user_message / usage / status_change / waiting_for_human / human_resumed / task_checkpoint / task_validation / task_completion / failure_breaker / recovery_interrupted / error / vault_proposal_created / document_proposal_created`。`context_notice` 与两种提案事件均实存于 `host/agent_orchestrator.py`。事件载荷**没有** `seq` 或 `event_id`，前端不能假装有序号去重。
- 工具：`get_workbench_tools_schema()` 共 29 个，含 `password_generate`（`host/password_gen.py:258`）、`captcha_driver`、`vision_solve_captcha`、`rea_*` 5 个。
- 热更新：`host/app_updater.py` 的 `_REQUIRED_RUNTIME_FILES` 含 `web/app.js`；解压白名单前缀为 `host/ web/ gateway/ sandbox/ docker/`，另有精确名单 `_ALLOWED_EXTRACT_EXACT = {VERSION, compose.yaml, CHANGELOG.md}`。
- 版本注入：`host/app.py:1683` 在 `/` 与 `/login` 替换 `__APP_VERSION__`（`index.html` 3 处、`login.html` 1 处）。
- noVNC：`/novnc/viewer.html`、`/novnc/*`、`/novnc/websockify` 与 `/websockify` 双路径，cookie 鉴权 + `binary` 子协议。
- 测试：`tests/test_workbench_core.py` 对 `web/index.html` 文本做静态断言（`data-view="space"`、`id="view-space"`、`id="stageInstanceBar"`）。

## 三、发布门禁（先解决，再谈 UI）

### G1 热更新兼容（P0）
- 首个迁移版必须在 `web/` 保留**合法**的 `web/app.js` 兼容入口（真实可加载的模块，或转发到新入口的薄入口），否则老容器执行更新时报 `发布包缺少核心文件：web/app.js`。
- 同一版本升级 `app_updater.py` 校验逻辑：改为「`web/index.html` 存在 且 `web/assets/` 至少一个入口 chunk 且 HTML 引用的资源全部存在」。
- 发布顺序：先发只改校验器的兼容版 → 再发带新产物的版本；回滚路径同样要过双入口校验。
- 热重载后核验 `code_root` 已切到新 `release_id`（在 `app_updater.py` 的重载后健康检查处加 release 断言，具体行号以实际函数为准），避免 VirtioFS 目录缓存误判。

### G2 Demo 构建（P0）
- 线上产物：`base: "/static/"`，输出到 `web/`。
- Demo 产物：CI 内 `VITE_DEMO=1 VITE_BASE=./ npm run build -- --outDir ../site`，所有 chunk 与 CSS `url()` 均为相对路径，GitHub Pages 子路径不会 404。
- 三处契约钩子：`lib/api.ts`（`window.__demoFetch`）、`lib/ws.ts`（`window.__demoSocket`）、`lib/novnc.ts`（`window.__DEMO_VNC__` 占位）。
- mock 覆盖按路由生成，不再靠人工维护 61 项清单；未覆盖的端点必须显式 404 而不是静默回落 index。
- Demo 横幅改为应用内组件（`window.__DEMO_MODE__`），不再插入 `<body>` 顶部，避免把 100vh 布局顶出视口。
- `tools/build_demo.py` 改为**调用 Vite 相对构建**（CI 有 Node）：`VITE_DEMO=1 VITE_BASE=./ npx vite build --outDir <site>`，之后只做 `demo.js` 注入与静态资源复制；**不再改写 HTML 里的 `/static/` 前缀，也不再对业务代码做字符串替换**。本地无 Node 时该脚本直接报错退出，而不是静默产出会 404 的站点。

### G3 迁移与测试（P0）
- 不再「P0 覆写 `web/index.html` + P1 逐模块删旧文件」。改为：在特性分支内一次迁完 8 个视图，构建产物先在 `web-next/` 预览（`/next` 路由，仅本地），验收通过后原子替换 `web/`。
- `tests/test_workbench_core.py` 的静态 DOM 断言同步迁移为：构建产物断言（`assets/` 入口 chunk 存在、HTML 引用的每个资源都能解析、`login.html` 与主入口不共享重型 chunk）+ API 契约测试（88 端点按路由表遍历）。**不能**断言 React CSR 产物 HTML 里出现 `data-view`，那只会落在 JS 里。

### G4 构建与资产（P0）
- 静态资源迁 `frontend/public/`：`logo.svg`、`camoucat-avatar.png`、`rea-avatar.png`、`manifest.webmanifest`，避免 `emptyOutDir` 误删。兼容入口 `web/app.js` 也必须作为 `frontend/public/app.js`（或显式 rollup entry）参与构建，否则 `emptyOutDir: true` 每次都会删掉它。
- 版本注入：`index.html` 内联 `<script>window.__JINGHONG_VERSION__="__APP_VERSION__"</script>`，React 读该全局；`login.html` 同样处理。服务端替换逻辑不变。
- `login.html` 独立多页入口，不得引入 Markdown/高亮等重型 chunk。
- shiki 用 `shiki/core` + 10 种语言白名单，产物 <120KB。

### G5 分窗架构（P1）
- 同页多会话改为 React 同树多 `<ChatPane />`，共享一份 WS 与 zustand store，按 `run_id` 切片订阅。
- 仅「独立窗口」保留 `?standalone=1&run=<id>`。
- 6 分窗上限、刷新恢复、旧链接兼容均需回归。

## 四、目录结构

```
frontend/
  index.html  login.html  vite.config.ts  tsconfig.json  tailwind.css
  public/                 # logo / avatars / manifest
  src/
    main.tsx  login.tsx
    shell/      Rail · Topbar · SessionSidebar · CommandPalette · ThemeToggle
    chat/       Thread · Turn · AssistantMessage · ReasoningChain · ToolCapsule
                HitlCard · ProposalCard · Composer · RunStatusPulse
    sessions/   List · FolderTree · ContextMenu · RunSearch
    panes/      PaneGrid · ChatPane
    stage/      StageDrawer · InstanceBar · PowerGate
    home/ vault/ docs/ review/ mail/ space/ settings/
    components/ui/
    stores/     runs.ts · events.ts · ui.ts · vault.ts · mail.ts
    lib/        api.ts · ws.ts · novnc.ts · demo.ts · markdown.ts · format.ts
```

## 五、视觉与交互（v3 已落地）

- 四列：`56 / 264 / 1fr / 316`；非工作台隐藏会话栏与检查器，避免双侧栏套娃。
- 打开实时画面切换宽抽屉（`min(760px, 72vw)`）并自动折叠会话栏。
- 主对话流只放工具摘要胶囊，参数/结果/DAG/用量集中在右栏，消除双处重复渲染。
- 三态活跃（靛蓝/青绿/琥珀）+ 静态终态（完成/停止/失败/熔断/断线）。
- `data-theme="light|dark"` 双 Token；`prefers-reduced-motion` 与手动「减弱动效」都关闭环、光带与位移。
- 响应式：>1180 四列；980–1180 检查器改抽屉；<980 会话栏改抽屉；<720 底部 4 个核心 Tab + 更多抽屉。

## 六、状态与性能

- `events.ts` 按 `run_id` 分片，`useStore(s => s.byRun[id].turns)` 订阅；`assistant_delta` 16ms 合帧，最终事件落盘前必须 flush，不跨批合并。
- 重连后先拉快照再合并缓冲；服务端事件无 `seq/event_id`，去重只能按 `run_id + kind + ts + msg_id` 这类已有字段做尽力匹配，或在后端补序号后再启用严格去重。
- 已完成轮次用 `@tanstack/react-virtual`；流式尾部保持真实 DOM。

## 七、验收

- `npm run typecheck` 0 error
- `npm run build` 产出 `web/`（`index.html`、`login.html`、`assets/*`、`app.js` 兼容入口）
- `VITE_BASE=./ npm run build -- --outDir ../site` 后本地 HTTP 打开，无 404、无控制台报错、回放可跑完
- `python3 tools/build_demo.py --out /tmp/jinghong-demo` 成功（内部调用 Vite 相对构建；无 Node 时明确报错）
- `pytest tests/ -q` 全绿；`/`、`/login`、`/static/*`、`/ws/events`、`/novnc/*` 手测
- 旧版升级 → 新版回滚各走一遍，`code_root` 断言通过

## 八、覆盖矩阵（按评审 ID）

| ID | 结论 | 落点 |
|---|---|---|
| REL-01 | 已覆盖 | G1：保留 `web/app.js` 兼容入口 + 升级校验器 + 回滚验证 |
| REL-02 | 已覆盖 | G2：`build_demo.py` 直接调用 `VITE_BASE=./` 构建（不再改写 `/static/`）+ 三处钩子 + 路由生成 mock |
| REL-03 | 已覆盖 | G3：分支内一次迁完，`web-next/` 预览后原子替换 |
| FUN-01 | 部分覆盖 | 8 视图与首页总览已齐；space/docs/review/mail 内的多数按钮仍为静态示意，无状态闭环 |
| FUN-02 | 部分覆盖 | 停止/活跃归档/右键菜单/8 秒隐藏已可操作；会话搜索、目录折叠、模型选择、保险库增删改仍为静态 |
| API-01 | 仍缺 | 覆盖矩阵（视图/操作 → 路由 → 入参/返回 → 错误态 → Demo 用例）尚未产出，下一步单独补一份 `docs/api-coverage-matrix.md` |
| WS-01 | 已覆盖 | 22 种 `agent_event.kind` + `run_meta_updated` 已列全；明确事件无 `seq/event_id`，去重降级为尽力匹配 |
| PANE-01 | 部分覆盖 | 分窗按钮已能切换同页两栏示意；旧 `pane` 参数兼容与超 2 窗降级未画 |
| UI-01 | 已覆盖 | 四列 + 1180/980/720 断点；no-side 真正隐藏侧栏；右栏可收起并重新展开；移动端 6 入口 + 更多抽屉 |
| UI-02 | 已覆盖 | 三态活跃 + 5 种静态终态；`reduce-motion` 关环 |
| UI-03 | 部分覆盖 | 胶囊↔右栏高亮、工具详情、DAG、用量分 Tab 已可点；13 种工具卡样式与小屏折叠未覆盖 |
| UI-04 | 已覆盖 | 聚光灯只在工作台空态，点击只填草稿不发送 |

## 九、尚未决策

1. `context_window` 是否由后端补字段（补了才展示上下文占用）。
2. 保险库是否需要批量导入端点（当前无 `/api/vault/import`，原型已移除该按钮）。
3. 移动端是否保留 `mail` 在底部导航（当前方案放「更多」抽屉）。
