# 更新记录

本文件记录 `jinghong` 的版本变更。每次发布同时在 GitHub Releases 打标签，
应用内的「版本与环境 → 版本更新日志」会读取本文件。

## v1.9.7 · 2027-01-02

**推出五大核心功能模块：可视化浏览器环境管理、源码批量并发作业与真 Cron 定时调度、实时浏览器网络抓包检查器与一键逆向、账号资产统一台账（支持一键脱敏导入导出）以及 LLM 故障切换/按角色路由与成本看板；补齐 Agent 读取源码库正文（`source_reference`）与对话「引用 → 源码」能力，加固首轮工具表稳定性、空跑循环熔断及「产出凭据直存保险库」全链路体验。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已部署实例可直接在「版本与环境」内热更新至 `v1.9.7`，或执行 `docker compose up -d --build workbench` 重建工作台镜像。

### 五大新功能模块

- **可视化浏览器环境管理（[host/browser_profiles_manager.py](host/browser_profiles_manager.py)、[host/routes/browser_profiles.py](host/routes/browser_profiles.py)、[frontend/src/profiles/](frontend/src/profiles/)、[frontend/src/chat/TaskControls.tsx](frontend/src/chat/TaskControls.tsx)）**：
  - 新增独立「浏览器环境」管理视图，支持创建、编辑、克隆、批量删除浏览器环境档案，支持 JSON / Netscape 格式 Cookie 导入导出，以及关联站点、引擎与代理地区配置。
  - 在工作台「任务设置」中开放「绑定浏览器环境档案」选择器，Agent 启动浏览器时自动按档案恢复登录态、Cookie 与环境参数。
- **源码批量并发作业与真 Cron 定时调度（[host/source_batch_jobs.py](host/source_batch_jobs.py)、[host/routes/source_jobs.py](host/routes/source_jobs.py)、[host/source_runner.py](host/source_runner.py)、[frontend/src/sources/SourceBatchPanel.tsx](frontend/src/sources/SourceBatchPanel.tsx)、[frontend/src/sources/SourceCronEditor.tsx](frontend/src/sources/SourceCronEditor.tsx)）**：
  - 源码管理新增批量并发作业引擎：支持按数量循环或 CSV/JSON 参数矩阵分批执行、并发度控制、单任务状态追踪、失败重试、中止作业与结果汇总。
  - 新增标准 5 段式 Cron 表达式定时调度器与常用预设（含未来 5 次触发时间实时预览）。
  - 修正 [host/app.py](host/app.py) 中 `source_jobs` 与 `assets` 路由挂载顺序，避免 `/api/sources/{source_id}` 遮蔽 `/api/sources/batch-jobs`。
- **实时浏览器网络检查器与一键逆向（[host/network_inspector.py](host/network_inspector.py)、[host/routes/network_inspector.py](host/routes/network_inspector.py)、[frontend/src/chat/NetworkInspectorPanel.tsx](frontend/src/chat/NetworkInspectorPanel.tsx)）**：
  - 在工作台检查器新增「网络」Tab，支持按关键字/方法/状态码实时筛选活跃浏览器抓包请求、查看请求/响应详情与脱敏载荷，并支持一键生成 `curl` / `curl_cffi` Python 协议复现代码或发送到对话框继续逆向。
- **账号资产统一台账与一键导入导出（[host/asset_ledger.py](host/asset_ledger.py)、[host/routes/asset_ledger.py](host/routes/asset_ledger.py)、[frontend/src/vault/AssetLedgerView.tsx](frontend/src/vault/AssetLedgerView.tsx)、[frontend/src/vault/LedgerImportDialog.tsx](frontend/src/vault/LedgerImportDialog.tsx)、[frontend/src/vault/LedgerExportDialog.tsx](frontend/src/vault/LedgerExportDialog.tsx)）**：
  - 在保险库新增「账号资产台账」视图，按站点聚合凭据、关联邮箱、浏览器环境、TOTP 与来源任务，修复历史已删除任务引用导致列表 500 报错的问题。
  - 支持一键批量导入（多分隔符 / JSON 文本与文件上传、导入前实时脱敏预览与冲突策略）及一键导出（默认脱敏预览、CSV / JSON / TXT 格式导出）。
- **LLM 故障切换、按角色路由与成本看板（[host/llm_routing.py](host/llm_routing.py)、[host/llm_analytics.py](host/llm_analytics.py)、[host/routes/llm_routing.py](host/routes/llm_routing.py)、[frontend/src/settings/LlmRoutingAndCostTab.tsx](frontend/src/settings/LlmRoutingAndCostTab.tsx)）**：
  - 在系统设置新增「路由与成本」Tab，支持启用模型故障切换链（遇到 429 / 5xx / 连接超时且尚未流式输出时自动切换备选节点）、为 `compact` / `subagent` / `summary` 角色独立配置模型，以及 7d / 30d / 90d 费用、Token 用量、Prompt Cache 命中率与故障接管统计看板。

### Agent 源码读写闭环、稳定性与产出直存保险库增强

- **Agent 支持读取源码库正文与对话框「引用 → 源码」（[host/orchestrator_tools/asset_tools.py](host/orchestrator_tools/asset_tools.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/task_policy.py](host/task_policy.py)、[frontend/src/chat/ReferencePicker.tsx](frontend/src/chat/ReferencePicker.tsx)、[frontend/src/chat/ReferenceCard.tsx](frontend/src/chat/ReferenceCard.tsx)）**：
  - 新增 `source_reference(source_id, offset, limit)` 工具，支持分页读取源码正文、CLI 参数与元信息（不暴露加密 `schedule_params`），并对齐文档引用的预授权 / 人工授权卡片与只读策略放行；彻底解决 Agent 分析已有源码时因读不到正文而被迫重写的问题。
  - 对话输入框「引用」新增「源码」Tab，手动点选即预授权本轮直接读取，消息内引用标签点击可直达源码管理对应脚本。
- **首轮工具表固定下发与空跑循环熔断（[host/orchestrator_tool_schema.py](host/orchestrator_tool_schema.py)、[host/orchestrator_models.py](host/orchestrator_models.py)、[host/workflow_governor.py](host/workflow_governor.py)）**：
  - 将 `source_propose_code` 与 `document_propose_archive` 固定在首轮核心工具表（25 个工具 / 26KB 以内，仍由服务端 `_operator_requested_write()` 严格拦截未要求时的写入），解决部分上游代理冻结首轮工具表导致后续「提交代码库」时模型看不到写入工具的问题，并避免中途增删工具击穿 Prompt Cache。
  - 新增 AST 级空跑 Python 循环熔断器（`workflow_noop_loop`），自动拦截连续 3 次以上仅含 `print(...)` / `pass` 的无意义内联 `sandbox_run_python` 空转。
- **「产出凭据直存保险库」体验与提示补强（[host/source_runner.py](host/source_runner.py)、[host/orchestrator_prompt.py](host/orchestrator_prompt.py)、[frontend/src/sources/SourcesView.tsx](frontend/src/sources/SourcesView.tsx)）**：
  - 提示词与 `source_propose_code` 描述明确引导 Agent 在产出账号 / API Key / Token 的脚本中调用 `jinghong_runtime.save_credential(...)` 与 `emit_output(...)`。
  - 加固 `vault/save` 桥接异步落库、常见 `kind` 别名归一化与失败计数保护；源码运行面板新增 `save_credential` 接入徽标，并在开启直存但脚本未调用 `save_credential()` 时展示明确提示与日志提醒。

### 验证

- 全量自动化回归合计 **1,673 项通过**：后端 `pytest` **1,463 passed**（1 skipped，0 failed）、前端 Vitest **177 passed**（32 files）、桌面快捷键 **33 passed**、Ruff（`F,E9`）、Python `compileall`、TypeScript / Vite 生产构建与 `web/` 产物零差异比对、静态 Demo 构建、`git diff --check`，以及本地 Docker 实机全链路浏览器自动化验收（涵盖五大新功能、源码直存保险库与日志脱敏、引用源码 Tab 等）全部通过。

## v1.9.6 · 2027-01-02

**全面提速 iCloud 邮箱取件与 30,000+ 账号池查询、系统加固 IMAP 协议边界与容错重试；落地 SQLite WAL 自动切换/在线压缩、路由线程池异步化、LLM HTTP/2 多路复用与失效运行缓存自动清理；前端首屏包体积缩减 64% 并引入长对话虚拟滚动与上下文 Token 拆解视图；完善浏览器拟人化档位配置与核心模块结构化重构。**

> 本版本更新了 `docker/requirements-web.txt`（新增 `httpx[socks,http2]` 以启用 LLM 网关 HTTP/2 多路复用，`compose.yaml` 未变更）。推荐升级时执行 `docker compose up -d --build workbench sandbox` 重建工作台与沙盒镜像；若通过「版本与环境」热更新，未安装 `h2` 的旧镜像会自动平滑降级至 HTTP/1.1。

### 邮箱取件提速与 IMAP 协议加固

- **iCloud 取件全链路优化（[host/maildesk_bridge.py](host/maildesk_bridge.py)、[host/state_mail.py](host/state_mail.py)）**：
  - 优先直连 `icloud_prime` `/api/inbox` 接口并增加失败冷却回退；验证码轮询引入动态 `days`/`folders` 快路径与原生线程安全 `_ImapConnPool` 连接复用及探活机制。
  - 优化 30,000+ 级邮箱池列表、筛选、覆盖索引与租约分配查询，消除高数据量下的列表卡顿。
  - 移除 Apple IMAP 易触发 `NO [UNAVAILABLE]` 与 6 秒限速惩罚的 `OR` 搜索，改为独立的索引 `TO`、`HEADER X-iCloud-HME` 与有界近期 `SINCE` 联合去重合并，避免旧直投/HME 邮件遮蔽更新的 HME 或转发邮件（`X-Original-To` / `Delivered-To` / `Cc` / `X-Forwarded-To`）。
  - 将主题（MIME 解码）与发件人（含 Apple HME 中继解码）关键词过滤前置至 `[:top]` 截断之前，避免最新无关邮件占满 `top=1` 返回名额。
- **IMAP 文件夹级错误聚合与批量拉取补齐（[host/maildesk_bridge.py](host/maildesk_bridge.py)）**：
  - 按文件夹独立聚合 `SELECT`、`SEARCH`（`TO`/`HEADER`/`SINCE`/`ALL`）与单封 `BODY.PEEK[]` 的 `NO`/`BAD`/`IMAP4.error` 错误：无匹配结果时直接上抛触发连接池丢弃重连并标记邮箱为 `error`（不再被空 `Junk` 文件夹或同目录其他不匹配邮件掩盖）；跨文件夹或同文件夹已有有效命中时保留结果并输出部分失败诊断日志。
  - 当批量 `HEADER.FIELDS` 不可用时，采用 4–8 封小批次、命中 `top` 即停的渐进扫描（保持 80 封召回上限并复用 `seen_nonmatching_uids` 避免重复下载）；当批量 `HEADER.FIELDS` 或 `BODY.PEEK[]` 返回不完整 `OK` 响应时，复用已有响应并按最新优先顺序自动补取缺失 UID。

### 性能、存储与运行资源治理

- **数据库与路由异步化（[host/state_db.py](host/state_db.py)、[host/routes/](host/routes/)）**：
  - 在原生文件系统自动启用 SQLite WAL 模式（VirtioFS 环境自动安全回退），补齐备份 WAL checkpoint；在系统设置新增数据库碎片指标与在线压缩（`POST /api/system/db/compact`），并在连接池换库/压缩路径补齐 `try/finally` 异常恢复，防止损坏库导致连接池永久挂起。
  - 将 40+ 同步 SQLite 与加解密路由卸载至 `asyncio.to_thread()`，降低高并发下事件循环阻塞。
- **LLM HTTP/2 与失效运行缓存治理（[host/llm_gateway.py](host/llm_gateway.py)、[host/resource_monitor.py](host/resource_monitor.py)、[sandbox/runtime_cache.py](sandbox/runtime_cache.py)、[frontend/src/settings/ResourcesTab.tsx](frontend/src/settings/ResourcesTab.tsx)）**：
  - LLM 网关启用 HTTP/2 多路复用并支持协议异常自动降级至 HTTP/1.1。
  - 新增 `runtime_caches` 资源巡检与 fail-closed 安全清理：在确认活动版本不被并发切换影响的前提下自动回收 Chrome / Camoucat / REA 失效版本缓存目录。

### 前端体验与浏览器拟人化修复

- **首屏减重 64%、虚拟列表与事件驱动刷新（[frontend/src/](frontend/src/)）**：
  - 优化代码分包使首屏入口体积缩减 64%，并新增对话上下文 Token 分项拆解可视化。
  - 对话输入区的 `ReferencePicker` / `SkillPicker` 改为按需懒加载，超过 40 轮长对话启用 `@tanstack/react-virtual` 虚拟滚动，证据/诊断面板改为事件驱动防抖刷新。
- **浏览器拟人化双层叠加修复与配置闭环（[host/task_policy.py](host/task_policy.py)、[host/orchestrator_tools/browser_tools.py](host/orchestrator_tools/browser_tools.py)、[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[sandbox/chrome_driver.py](sandbox/chrome_driver.py)、[sandbox/server.py](sandbox/server.py)、[frontend/src/chat/TaskControls.tsx](frontend/src/chat/TaskControls.tsx)）**：
  - 移除 Camoucat 原生与自研拟人化输入叠加问题，并在系统设置与任务控制面板开放拟人化档位配置。
  - 基于 Pydantic `model_fields_set` 区分省略字段与显式清空（选择「跟随系统默认」可正确清除上一轮 `humanize` / `chrome_os` / `browser_engine` 覆盖），在浏览器复用与 `/browser/start` 路由中始终传递明确档位并在驱动锁内更新 `_humanize_level`。

### 架构模块化重构

- 将 3,080 行 `AgentOrchestrator._execute_tool` 拆分为 [host/orchestrator_tools/](host/orchestrator_tools/) 下 5 个领域处理器模块，抽离 [host/orchestrator_context.py](host/orchestrator_context.py) 与 [host/orchestrator_fork.py](host/orchestrator_fork.py)。
- 抽离共享的 [sandbox/browser_driver_base.py](sandbox/browser_driver_base.py) 统一 Camoucat / Chrome 会话池公共逻辑（净减约 800 行重复代码），模块化拆分 [sandbox/artifact_collector.py](sandbox/artifact_collector.py)、[sandbox/browser_overrides.py](sandbox/browser_overrides.py)、[sandbox/x11_display.py](sandbox/x11_display.py) 及 [frontend/src/mail/MailImportDialog.tsx](frontend/src/mail/MailImportDialog.tsx)，并消除测试中的未等待协程告警。

### 验证

- 全量自动化回归合计 **1,568 项通过**：后端 `pytest` **1,398 passed**（1 skipped，0 failed，含 [tests/test_icloud_mail_magic_links.py](tests/test_icloud_mail_magic_links.py)、[tests/test_runtime_cache_pruning.py](tests/test_runtime_cache_pruning.py)、[tests/test_human_input.py](tests/test_human_input.py)、[tests/test_sandbox_captcha_mail_proxy_perf.py](tests/test_sandbox_captcha_mail_proxy_perf.py) 等全量回归）、前端 Vitest **137 passed**（26 files）、桌面快捷键 **33 passed**、Python `compileall`、Ruff（`F,E9`）、TypeScript / Vite 生产构建与 `web/` 产物零差异比对、静态 Demo 构建、`git diff --check` 及本地容器重建冒烟验证全部通过。

## v1.9.5 · 2027-01-01

**新增双引擎浏览器拟人化输入体系（贝塞尔曲线轨迹与随机按键/滚轮时序），全面升级工作台交互体验（双屏联动工作坞、首页启动台、Radix 弹层与视觉打磨），推出多技能组合、历史轮次分支（Fork）与跨任务文件引用、独立资源监控与沙盒产物两阶段安全治理，以及应用级审核撤销栈与邮箱多格式文件安全导入。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已部署实例可直接在「版本与环境」内热更新至 `v1.9.5`，或执行 `docker compose up -d --build workbench sandbox` 重建工作台与沙盒镜像。

### 新增与体验升级

- **双引擎浏览器拟人化输入（[sandbox/human_input.py](sandbox/human_input.py)、[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[sandbox/chrome_driver.py](sandbox/chrome_driver.py)、[sandbox/captcha_frame_driver.py](sandbox/captcha_frame_driver.py)、[sandbox/server.py](sandbox/server.py)、[host/api_models.py](host/api_models.py)、[host/orchestrator_tool_schema.py](host/orchestrator_tool_schema.py)、[host/routes/agent_sandbox.py](host/routes/agent_sandbox.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)）**：
  - 点击、键入、滚轮与验证码控件操作默认启用 `balanced` 拟人化策略：通过二次贝塞尔曲线与随机抖动模拟真人鼠标轨迹、Fitts 定律动态计算移动耗时与安全内缩落点、二元组差异化击键节奏与词间停顿、以及非均匀分段滚轮触发。
  - 支持 `off`（高速直达）、`balanced`（默认均衡）与 `strict`（强风控慢速）三档配置，按「单次请求 > 浏览器 Profile 指纹 > 系统默认」优先级生效；验证码驱动默认继承当前会话档位，并对非法 `humanize` 参数返回 HTTP 422。
- **工作台交互与 UI 全面打磨（[frontend/src/components/ui/](frontend/src/components/ui/)、[frontend/src/shell/](frontend/src/shell/)、[frontend/src/home/HomeView.tsx](frontend/src/home/HomeView.tsx)、[frontend/src/chat/](frontend/src/chat/)、[frontend/src/stores/ui.ts](frontend/src/stores/ui.ts)、[frontend/src/settings/AuditTab.tsx](frontend/src/settings/AuditTab.tsx)）**：
  - 新增「实时浏览器 + 审查器」双屏联动工作坞模式，全面打通 `⌘K` 命令面板、快捷键、证据跳转与浏览器自动弹出入口，双屏切换保持实时浏览器连接不中断。
  - 统一引入 Radix UI（Popover / Tooltip / Switch）与 Motion 原语体系（支持系统减弱动效），精简左侧导航轨并新增首页快捷启动台；系统优化深浅色主题对比度、移动端布局、顶栏按钮去重以及安全审计日志分类列防溢出与多语言标签。
- **多技能组合与轮次分支 Fork（[host/skill_library.py](host/skill_library.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/state_runs.py](host/state_runs.py)、[host/routes/agent_sandbox.py](host/routes/agent_sandbox.py)、[frontend/src/chat/SkillPicker.tsx](frontend/src/chat/SkillPicker.tsx)、[frontend/src/chat/TurnCard.tsx](frontend/src/chat/TurnCard.tsx)、[frontend/src/chat/ReferencePicker.tsx](frontend/src/chat/ReferencePicker.tsx)）**：
  - 单轮对话支持同时组合引用最多 6 个技能（组合正文上限 24,000 字符，向下兼容旧单技能 32,000 字符上限），支持同版本保序去重与同 ID 跨版本 422 拦截，实时消息与历史回放均展示完整技能版本徽标。
  - 支持从任意历史轮次创建分支会话（Fork）：基于完整 `messages` 切分并校验工具调用配对，使用 SQLite `IMMEDIATE` 事务原子写入新会话与审计日志，默认零文件复制并保留来源横幅；同时支持在 `@` 引用选择器中跨任务显式引用来源任务沙盒文件（`run_file`）且在待发队列刷新后持久保留。
- **独立资源监控面板与沙盒产物磁盘治理（[host/resource_monitor.py](host/resource_monitor.py)、[sandbox/path_guard.py](sandbox/path_guard.py)、[sandbox/server.py](sandbox/server.py)、[frontend/src/settings/ResourcesTab.tsx](frontend/src/settings/ResourcesTab.tsx)、[frontend/src/space/SpaceView.tsx](frontend/src/space/SpaceView.tsx)）**：
  - 资源泄漏巡检升级为系统设置独立「资源监控」Tab，侧边导航栏新增三态角标直达（正常隐藏 / 泄漏琥珀 / 巡检异常红标），提供预览倒计时与按真实协议字段统计的回收历史。
  - 新增工作空间产物目录清理与后台过期产物自动治理，采用全深度 `dir_fd + O_NOFOLLOW` 安全遍历计算真实最新修改时间（保护深层刚更新产物与非托管目录），并统一修正目录大小截断原因提示。
- **应用级审批撤销队列与邮箱多格式文件导入（[frontend/src/stores/reviewUndoQueue.ts](frontend/src/stores/reviewUndoQueue.ts)、[frontend/src/stores/reviewDrafts.ts](frontend/src/stores/reviewDrafts.ts)、[frontend/src/review/ReviewView.tsx](frontend/src/review/ReviewView.tsx)、[host/state_mail.py](host/state_mail.py)、[host/routes/mail.py](host/routes/mail.py)、[frontend/src/mail/MailView.tsx](frontend/src/mail/MailView.tsx)）**：
  - 审核队列的批准/驳回撤销升级为应用级 Zustand 队列：切换页面不中断倒计时、连续审核每条独立倒计时与撤销入口、提交开始即原子转入 `inflight` 阻止虚假撤销、跨视图保留未提交载荷草稿与驳回备注、增加请求序号防乱序回写及键盘 `ev.repeat` 防连击保护。
  - 邮箱管理精简顶栏重复入口并新增多文件导入（支持 CSV / TSV / JSON / TXT 混合批量上传、UTF-8 BOM、单文件故障隔离及部分失败保留弹窗与异常行号定位）。

### 稳定性与数据一致性加固

- **两阶段沙盒产物清理与取消墓碑机制**：Host 与 Sandbox 引入能力协商、任务级恢复互斥租约、超时操作状态对账轮询及带 1 小时 TTL 的取消墓碑（Cancel Tombstone），彻底消除 RPC 超时后延迟 `commit` 误删已恢复活跃任务产物的竞态窗口。
- **任务启动原子回滚与并发删除串行化**：任务启动前完成来源文件校验、多附件两阶段批量校验/绑定回滚、策略与预算准备，并延迟中间事件广播与异步持久化至正式提交；按 `run_id` 串行化并发 `DELETE` 并校验创建代次（`_run_create_gen`），防止旧删除误删新建同 ID 会话。
- **邮箱解析与凭据完整性防覆盖保护**：严格区分有效表头 / 数据行 / 重复规范化表头 / 未知表头，拦截多余列、未闭合引号、超长字段及默认跨类型账号覆盖冲突；JSON 解析改用 `object_pairs_hook` 拒绝重复键，且对所有已识别凭据字段强制要求非空字符串（拒绝 `null`、空串、布尔与数字覆盖已有账号）。

### 验证

- 全量自动化回归合计 **1,495 项通过**：后端 `pytest` **1,334 passed**（1 skipped，0 failed，含 [tests/test_human_input.py](tests/test_human_input.py)、[tests/test_mail_import_formats.py](tests/test_mail_import_formats.py)、[tests/test_workspace_storage.py](tests/test_workspace_storage.py)、[tests/test_v200_r2_fixes.py](tests/test_v200_r2_fixes.py) 等全量回归）、前端 Vitest **128 passed**（25 files）、桌面快捷键 **33 passed**、Ruff（`F,E9`）、TypeScript / Vite 生产构建与 `web/` 产物零差异比对、静态 Demo 构建、36 场景 Playwright UI 截图巡检及容器内 Chrome / Camoucat 双引擎拟人化输入端到端实测全部通过。

## v1.9.4 · 2026-12-31

**全面加固鉴权/初始化/WebSocket/代理校验与沙盒文件系统安全边界，新增六类资源泄漏后台巡检与精确快照回收体系，修复浏览器并发租约与代理槽位误回收隐患，并优化聊天技能引用显示与运行态插话工具栏。**

> 本版本更新了 `compose.yaml`（补齐 `JINGHONG_ADMIN_USERNAME`、`JINGHONG_ADMIN_PASSWORD`、`JINGHONG_SETUP_TOKEN`、`JINGHONG_TRUSTED_PROXIES`、`WORKBENCH_ENV` 与 `JINGHONG_AUTH_DISABLED=0` 透传），建议在升级至 `v1.9.4` 时同步最新 `compose.yaml` 并执行 `docker compose up -d --build` 重建全部容器。

### 安全加固

- **首次管理员初始化防抢注与鉴权护栏（[host/auth.py](host/auth.py)、[host/routes/auth_system.py](host/routes/auth_system.py)、[host/app.py](host/app.py)、[host/routes/realtime.py](host/routes/realtime.py)、[compose.yaml](compose.yaml)、[README.md](README.md)、[README.en.md](README.en.md)）**：
  - 保留 `0.0.0.0` 默认监听，同时将 `/api/auth/setup` 限制为仅允许直连本机回环地址（拒绝转发头伪造）或校验一次性 `JINGHONG_SETUP_TOKEN`（首次启动生成）；通过文件锁保证并发注册原子性，初始化完成后永久关闭 setup 路由；Compose 透传并校验预置管理员环境变量 `JINGHONG_ADMIN_USERNAME` / `JINGHONG_ADMIN_PASSWORD`。
  - `JINGHONG_AUTH_DISABLED=1` 收敛为显式开发/测试模式双门禁（需同时满足 `WORKBENCH_ENV=development|test` 且非生产容器环境），生产模式开启直接拒绝启动。
  - WebSocket Origin 校验改为严格比对规范化后的 `scheme + host + port`，仅在显式配置 `JINGHONG_TRUSTED_PROXIES` 时信任 `X-Forwarded-Proto`/`Host` 代理头，杜绝 HTTP/HTTPS 跨协议 CSWSH 绕过。
- **网关槽位输入校验与沙盒文件系统 `dir_fd + O_NOFOLLOW` 抗 TOCTOU 加固（[gateway/app.py](gateway/app.py)、[gateway/proxy_pool_server.py](gateway/proxy_pool_server.py)、[host/sandbox_fs.py](host/sandbox_fs.py)、[host/routes/agent_sandbox.py](host/routes/agent_sandbox.py)、[sandbox/path_guard.py](sandbox/path_guard.py)、[sandbox/server.py](sandbox/server.py)）**：
  - 网关槽位配置 `mode` 收敛为 `Literal["disabled", "custom_proxy", "direct_egress"]`，并在修改槽位内存状态前统一完成代理 URL 与协议校验，校验失败保持原槽位零污染。
  - 宿主机与沙盒文件读写、下载、目录列表、大小统计与 ZIP 打包统一迁移至 `dir_fd + O_NOFOLLOW` 相对打开机制；文件下载改用 RFC 5987 `filename*=UTF-8''...` 编码修复中文文件名 500 与文件描述符泄漏；目录遍历与 ZIP 导出改为按需打开子目录的惰性 DFS（限制并发 FD 数量），将受限目录写入 `ARCHIVE_MANIFEST_WARNINGS.txt` 并为深层目录大小统计显式输出 `size_complete` / `size_truncated`。

### 新增与稳定性修复

- **六类资源泄漏后台巡检、健康报告、审计留痕与精确快照回收（[host/resource_monitor.py](host/resource_monitor.py)、[host/routes/auth_system.py](host/routes/auth_system.py)、[host/api_models.py](host/api_models.py)、[host/llm_gateway.py](host/llm_gateway.py)、[host/docker_manager.py](host/docker_manager.py)、[host/maildesk_bridge.py](host/maildesk_bridge.py)、[host/cf_temp_email.py](host/cf_temp_email.py)、[host/yescaptcha.py](host/yescaptcha.py)、[host/remote_approval.py](host/remote_approval.py)、[sandbox/code_runner.py](sandbox/code_runner.py)、[sandbox/rea_client.py](sandbox/rea_client.py)、[sandbox/protocol_client.py](sandbox/protocol_client.py)、[frontend/src/settings/RuntimesTab.tsx](frontend/src/settings/RuntimesTab.tsx)）**：
  - 新增后台每 5 分钟自动巡检，覆盖 **超时子进程（Python / SourceExec / REA）、已结束任务孤立浏览器 / VNC、未释放代理槽位、空闲/泄漏 HTTP 连接池、过期远程审批记录、无事件卡死运行任务** 六大类别；巡检结果同步写入 `/api/health`、`/api/system/status`、`/api/system/resources/leaks` 与去重审计日志，并在「版本与环境」提供可视化监控卡片与回收预览确认弹窗。
  - 全 6 类资源均支持基于一次性、限时有效 `preview_id` 快照的精确回收（含 `snapshot_mode` 标注与过期 `409` 自动刷新预览）：子进程按 `(kind, pid/exec_id, started_at)`、浏览器按 `(instance_id, generation)` 且严禁异常降级到无保护 `/browser/close`、代理槽位按 `(generation, owner_run_id, owner_exec_id, activity_seq, require_idle)` 条件释放并在恢复连接时返回 `409` 保活、HTTP 连接池按稳定 `entry_id + last_used`、远程审批按精确 `token_id` 与 `rate_limit_key`、卡死任务在停止前复核 `execution_id` 与最新事件时间；期间状态恢复项自动跳过并计入 `skipped_state_changed`。
  - 修复代理槽位归属误判（显式传递 `owner_run_id`/`owner_exec_id`、兼容含 `__` 的旧版任务 ID、按 `max(last_activity_at, updated_at)` 计算空闲时长）及 `default::default` 手动浏览器、`created`/`starting`/`failed` 完整生命周期判定。
- **浏览器操作原子租约与后台空闲回收/淘汰忙碌保护（[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[sandbox/chrome_driver.py](sandbox/chrome_driver.py)、[sandbox/server.py](sandbox/server.py)）**：
  - 为浏览器会话管理器新增 `_active_ops` 操作租约与池级 `acquire_session()` 原子获取机制，并在 `_run_with_browser_session()` 中将动作登记提前至会话获取之前，闭合查找管理器与开始执行动作之间的回收竞态窗口。
  - 后台 `reap_idle_sessions()`、最大会话数 oldest-session 淘汰及同会话引擎切换均接入统一的 `_is_session_busy()` 忙碌保护（检查 `_active_ops`、`_lock`/`_op_lock`、生命周期状态及 `_active_action_tasks`），避免在长动作执行期间误关活跃浏览器。
- **技能引用可见性与运行态输入框工具栏优化（[frontend/src/chat/Composer.tsx](frontend/src/chat/Composer.tsx)、[frontend/src/chat/ReferencePicker.tsx](frontend/src/chat/ReferencePicker.tsx)、[frontend/src/chat/SkillPicker.tsx](frontend/src/chat/SkillPicker.tsx)、[frontend/src/chat/TurnCard.tsx](frontend/src/chat/TurnCard.tsx)、[frontend/src/stores/events/parsers.ts](frontend/src/stores/events/parsers.ts)、[frontend/src/stores/events/replay.ts](frontend/src/stores/events/replay.ts)、[host/routes/agent_sandbox.py](host/routes/agent_sandbox.py)）**：
  - 聊天输入框支持通过 `$` 或 `@`「技能」标签页引用已启用技能并在顶栏持久展示引用胶囊；发送后在实时消息流与历史回放气泡中均清晰展示已引用技能名称与版本徽标（不泄露技能正文）。
  - 修复任务运行中底部输入工具栏同时渲染两个「插话」按钮/徽标的问题，统一保留明确的「排队 / 插话 / 停止」主操作区。

### 验证

- 全量自动化回归合计 **1,396 项通过**：后端 CI `pytest` **1,263 passed**（1 skipped，0 failed，含 [tests/test_security_review_hardening.py](tests/test_security_review_hardening.py)、[tests/test_resource_leak_monitor.py](tests/test_resource_leak_monitor.py)、[tests/test_v194_stability_fixes.py](tests/test_v194_stability_fixes.py)、[tests/test_v194_round2_fixes.py](tests/test_v194_round2_fixes.py) 与 [tests/test_v194_round3_fixes.py](tests/test_v194_round3_fixes.py) 共 30 项新增专项回归测试）、前端 Vitest **100 passed**（19 files，含 [events.parity.test.ts](frontend/src/__tests__/events.parity.test.ts) 与全量 i18n 校验）、桌面快捷键测试 **33 passed**、Python `compileall`、Ruff（`F,E9`）、TypeScript / Vite 生产构建与静态 Demo 构建全部通过；三容器 Docker 重建与在线冒烟验证通过。

## v1.9.3 · 2026-12-31

**新增单供应商多模型可视化选择（上下文长度按模型独立绑定）、单账号多 Key 可视化密钥池管理，以及源码库多文件 / ZIP / JSON 批量导入与冲突预检能力。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已部署实例可直接在「版本与环境」内热更新至 `v1.9.3`，或执行 `docker compose up -d --build workbench` 重建工作台镜像。

### 新增与优化

- **单供应商多模型选择与按模型独立上下文长度绑定（[host/state_schema.py](host/state_schema.py)、[host/state_db.py](host/state_db.py)、[host/state_providers.py](host/state_providers.py)、[host/routes/providers_proxies.py](host/routes/providers_proxies.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/backup_manager.py](host/backup_manager.py)、[frontend/src/settings/ProviderModelPicker.tsx](frontend/src/settings/ProviderModelPicker.tsx)、[frontend/src/settings/ProvidersTab.tsx](frontend/src/settings/ProvidersTab.tsx)、[frontend/src/chat/Composer.tsx](frontend/src/chat/Composer.tsx)）**：
  - 数据库 `ai_providers` 幂等扩展 `models_json`、`model_configs_json`、`vision_model`、`utility_model`、`judge_model` 字段，通过 `provider_id::model_id` 复合标识支持同一供应商下多模型共享密钥池并独立解析各自的 `context_window`、`max_tokens` 与思考强度档位；主模型、视觉辅助、轻量辅助与判断模型均可独立指向同一供应商下的不同模型；加密备份/恢复完整保留并重映射复合引用。
  - 上下文长度彻底改为按模型独立绑定（不再作为供应商公共参数）：新增按厂商分组的多模型胶囊选择器（支持 `免费`/窗口徽标、星标默认模型、`显示其余 N 个` 折叠、`*glm*` 通配符与 `re:...` 正则筛选、手动添加模型 ID 及重新拉取自动回填），点击胶囊上下文徽标或在下方「模型上下文长度」区可为每个已选模型单独配置 `128k`/`200k`/`256k`/`1M`/`自动` 或精确 Token 数；切换默认模型与 `test_provider` 自动回填均严格隔离到对应模型。
  - 对话输入框模型切换器按供应商分组展示全部已启用模型，支持键盘上下选择与按模型独立记忆思考强度。
- **单账号多 Key 可视化密钥池管理（[host/llm_key_pool.py](host/llm_key_pool.py)、[host/llm_gateway.py](host/llm_gateway.py)、[host/state_providers.py](host/state_providers.py)、[host/routes/providers_proxies.py](host/routes/providers_proxies.py)、[frontend/src/settings/ProviderKeyManager.tsx](frontend/src/settings/ProviderKeyManager.tsx)）**：
  - 新增 `GET/POST /api/providers/{id}/keys`、`PATCH/DELETE /api/providers/{id}/keys/{key_id}`、`POST .../reset-cooldown` 与 `POST .../test` 等可视化密钥管理接口；明文密钥仍仅加密保存在本机 `secrets.json`，所有只读接口仅返回脱敏值与单向哈希 ID（`key_<sha256[:12]>`）。
  - 支持行内备注编辑、单条启用/停用、首选置顶（`is_primary` 优先调度）、按模型范围限定（`allowed_models`）、并发上限/余额备注/消费上限标注、单条替换密钥、单条连通性测试、冷却倒计时与手动重置冷却、折叠展示与单条/多行批量追加密钥；编辑既有供应商修改 Base URL 或协议时保留重填密钥防外泄校验。
- **源码库多文件 / ZIP / JSON 批量导入（[host/state_sources.py](host/state_sources.py)、[host/api_models.py](host/api_models.py)、[host/routes/assets.py](host/routes/assets.py)、[frontend/src/sources/SourceImportDialog.tsx](frontend/src/sources/SourceImportDialog.tsx)、[frontend/src/sources/SourcesView.tsx](frontend/src/sources/SourcesView.tsx)）**：
  - 新增 `POST /api/sources/import`，支持多文件上传、JSON 源码导出包解包及 `.zip` 压缩包安全解压（8MB 压缩 / 16MB 解压 / 100 文件上限，自动过滤 `__MACOSX`、`.git`、`node_modules`、符号链接、`..` 路径穿越、二进制与超 512KB 文件），导入自动静态解析 CLI 参数并支持 `dry_run` 预检与三种同名冲突策略（`rename` 自动加序号、`overwrite` 覆盖并保留历史版本快照、`skip` 跳过）。
  - 源码管理顶栏与空态新增「导入源码」弹窗，支持拖拽/多选文件与粘贴源码/JSON，实时展示参数识别与冲突预检表。

### 验证

- 全量自动化回归合计 **1,365 项通过**：后端 CI `pytest` **1,233 passed**（1 skipped，0 failed，含 [tests/test_provider_multimodel_and_source_import.py](tests/test_provider_multimodel_and_source_import.py) 多模型与按模型上下文隔离、可视化密钥池与脱敏防泄露、加密备份恢复往返与源码批量/ZIP/JSON 导入测试）、前端 Vitest **99 passed**（19 files，含 [multiModelAndImport.test.ts](frontend/src/__tests__/multiModelAndImport.test.ts) 与全量 i18n 校验）、桌面快捷键测试 **33 passed**、TypeScript / Vite 生产构建、静态 Demo 构建与 Ruff（`F,E9`）0 错误；工作台镜像重建与在线接口/数据库迁移冒烟验证通过。

## v1.9.2 · 2026-12-30

**切回原生架构官方 Google Chrome Stable 内核并修复 Patchright 异常 `no-cache` 请求头，新增 Agent 本地邮箱列表/标签/站点占用读取与聊天 `@` 快速引用，修复看门狗脱敏邮件 Magic-Link 导致无法打开验证链接的问题，并强化 Agent 规划提示词的任务拆分与终态验收约束。**

> 若从 `v1.9.1.beta` 升级，未变更 `docker/` 与 `compose.yaml`，可直接热更新；若从 `v1.9.0` 及更早版本升级（包含 `v1.9.1.beta` 新增的沙盒字体与 EWMH 桌面规则），请执行 `docker compose up -d --build` 重建镜像，并在「版本与环境」重新安装官方 Chrome Stable 运行时。

### 新增与优化

- **官方 Google Chrome Stable 运行时与反检测/网络链路优化（[host/chrome_provisioner.py](host/chrome_provisioner.py)、[sandbox/chrome_driver.py](sandbox/chrome_driver.py)、[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[gateway/proxy_pool_server.py](gateway/proxy_pool_server.py)、[frontend/src/settings/NetworkPanel.tsx](frontend/src/settings/NetworkPanel.tsx)）**：
  - 彻底移除第三方 Moltskin 与 Chrome for Testing 内核残留，改为直接从官方 Google APT 仓库按架构（`arm64` / `amd64`）拉取 `google-chrome-stable` `.deb`（带 SHA-256 校验与纯 Python 解包），原生保留 `Google Chrome` 品牌标识、Widevine 支持与存储配额。
  - 修复 Patchright 注册 `context.route(...)` 时强制下发 CDP `Network.setCacheDisabled(true)` 导致所有请求附带异常 `Cache-Control: no-cache` / `Pragma: no-cache` 头的反风控暴露问题：仅在启用重媒体/追踪拦截时注册路由，并将代理追踪拦截收口至网关层执行。
  - 启动层忽略 Patchright 默认注入的 `--disable-field-trial-config` 与 `--disable-blink-features=AutomationControlled`，补齐语言包自适应与 `Preferences` `accept_languages` 落盘、Linux 原生零额外 CDP UA 覆盖、ANGLE SwiftShader WebGL、共享 Xvfb 自愈（非 Xvfb 宿主安全降级）以及网关代理分流策略。
- **Agent 本地邮箱列表、标签与站点占用读取及聊天 `@` 快速引用（[host/orchestrator_tool_schema.py](host/orchestrator_tool_schema.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/state_mail.py](host/state_mail.py)、[host/maildesk_bridge.py](host/maildesk_bridge.py)、[host/routes/mail.py](host/routes/mail.py)、[frontend/src/chat/ReferencePicker.tsx](frontend/src/chat/ReferencePicker.tsx)）**：
  - 新增只读工具 `mail_list_accounts`（返回本地邮箱、全部标签及数量、渠道统计与站点占用摘要，支持按标签、`site_key`、`unused_for_site`、`usage_status`、`purpose` 筛选及 `include_site_usages=true` 返回完整站点列表）、`mail_list_site_usages`（按邮箱/站点/状态分页查询完整站点占用明细）与 `mail_read_messages`（直接读取收件箱与垃圾箱最新邮件，自动汇总验证码与验证链接）；`mail_lease_address` 新增 `specific_email` 指定本地邮箱绑定；并通过 `mail_ext` 渐进工具分组保持核心工具集精简。
  - 聊天输入框 `@` 引用选择器新增「邮箱」标签页，支持按标签筛选、一键引用单个本地邮箱或 `#标签`，并直接展示各邮箱的 `未占用` / `占用 N` 状态与最近占用站点徽标；后端在操作员引用邮箱时自动附带标签与站点占用上下文，并预注册到当前运行 `WatchdogScope`。
- **看门狗邮件 Magic-Link 同源受控还原与安全边界加固（[host/watchdog/service.py](host/watchdog/service.py)、[host/watchdog/outbound.py](host/watchdog/outbound.py)、[host/watchdog/policy.py](host/watchdog/policy.py)、[host/watchdog/inbound.py](host/watchdog/inbound.py)、[host/orchestrator_watchdog.py](host/orchestrator_watchdog.py)）**：
  - 修复看门狗将邮件内 JWT、`?token=` / `?sig=` / `?oobCode=` / Firebase `apiKey` / URL 编码签名 / 路径验证码及内嵌邮箱脱敏为不可还原占位符导致无法打开验证链接的问题。
  - 继续保证模型上下文零明文泄露（仅见 `[TOKEN_*]` / `[EMAIL_*]` / `[OTP_*]` 与使用提示），同时按验证链接自身源站绑定注册至当前运行内存作用域：当调用 `browser_goto` / `browser_open_session(initial_url=...)` / `browser_new_tab` / `protocol_http_request` 访问同源 `http(s)` URL 时，宿主在执行边界自动还原完整原始链接；对第三方域、`javascript:` 协议、`browser_type`、`sandbox_run_python` 与宿主机基础设施密钥仍严格拒绝还原。
  - 同步补齐下划线命名验证码输入框（如 `verification_code` / `otp_code`）识别，并确保未绑定站点的本地邮箱 OTP 输入不被链接 `allowed_origins` 误收窄。
- **代理供应商清理与文档同步（[host/state_providers.py](host/state_providers.py)、[gateway/proxy_pool_server.py](gateway/proxy_pool_server.py)、[frontend/src/settings/ProxiesTab.tsx](frontend/src/settings/ProxiesTab.tsx)、[README.md](README.md)、[README.en.md](README.en.md)）**：
  - 清理已下线代理供应商 `ghostproxies` 配置与展示残留，同步中英文 README 的 ProxyLane 赞助说明。
- **Agent 结构化规划与反自由发挥约束（[host/orchestrator_prompt.py](host/orchestrator_prompt.py)、[tests/test_orchestrator_prompt_rules.py](tests/test_orchestrator_prompt_rules.py)）**：
  - 多步骤任务先通过 `task_plan` 建立有依赖、成功标准和回退路径的工作清单；工具调用必须绑定步骤，禁止静默扩展目标、使用关键字段占位执行或绕过范围门禁。
  - 并行任务、子代理委派、失败切换和网页/邮件提示注入均纳入计划约束；收尾前必须以真实 `evidence_tool_call_id` 完成 `task_validate` 与 `task_checkpoint`，存在阻塞步骤时不得宣称成功。

### 验证

- 全量自动化回归合计 **1,355 项通过**：后端 CI `pytest` **1,225 passed**（1 skipped，0 failed，含 [tests/test_watchdog.py](tests/test_watchdog.py) Magic-Link `protect`/`strict` 同源还原与跨源防泄露测试、[tests/test_mail_tags_and_site_usage.py](tests/test_mail_tags_and_site_usage.py) 邮箱列表/站点占用/快速引用测试与 [tests/test_chrome_engine.py](tests/test_chrome_engine.py) 官方 Chrome Stable 校验）、前端 Vitest **97 passed**（18 files，含 [mailTagsAndUsage.test.ts](frontend/src/__tests__/mailTagsAndUsage.test.ts) 与全量 i18n 校验）、桌面快捷键测试 **33 passed**、TypeScript / Vite 生产构建、静态 Demo（63 files）构建与 Ruff（`F,E9`）0 错误；三容器重建与在线冒烟验证通过。

## v1.9.1.beta · 2026-12-28

**Chrome 159 Linux/Windows 底层指纹深度加固（Pixelscan 全绿、Fingerprint.com 无 Bot/无篡改、BrowserScan 100%）、按 Profile 收敛 Linux 桌面字体隔离，以及内置浏览器预览卡片动态引擎识别。**

> 本版本更新了 `docker/Dockerfile.sandbox` 与 `docker/entrypoint-sandbox.sh`（新增 Ubuntu/Linux 桌面核心字体包与 EWMH 任务栏工作区窗口规则），已有部署升级至 `v1.9.1.beta` 后请执行 `docker compose up -d --build` 重建沙盒与工作台镜像。

### 新增与优化

- **Chrome Xvfb EWMH 任务栏工作区与通知权限原生对齐（[sandbox/_x11_strut.py](sandbox/_x11_strut.py)、[sandbox/chrome_driver.py](sandbox/chrome_driver.py)、[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[docker/entrypoint-sandbox.sh](docker/entrypoint-sandbox.sh)、[sandbox/desktop.py](sandbox/desktop.py)）**：
  - 新增独立轻量级 X11 EWMH Dock 辅助子进程 `sandbox/_x11_strut.py`，原生设置 `_NET_WM_STRUT_PARTIAL` 保留按操作系统区分的桌面任务栏/顶栏高度（Windows 底部 40px、Linux 顶部 27px、macOS 顶部 25px），通过 Fluxbox 原生计算 `_NET_WORKAREA` 消除无头检测 `noTaskbar`，零 JS 注入；同时配合 `WM_NORMAL_HINTS` 锁定尺寸、`_NET_WM_STATE_BELOW`、`[Layer] {12}` 与 `apps` 例外规则防止黑屏遮挡。
  - 移除预置 `notifications = 2` 拒绝项，保留原生默认通知权限语义，消除 CreepJS `notificationIsDenied`（Headless 评分由 63% 降至 44%、`0% headless`、`0% stealth`）。
  - 诊断模块新增 `expected_work_area` 识别，避免任务栏工作区高度触发误报 `window_screen_mismatch`；在 `_get_libx11()` 初始化 `XInitThreads()` 与非致命 `XSetErrorHandler`，防止瞬态 X11 `BadWindow` 导致沙盒主进程退出。
- **Linux 桌面核心字体齐备与按 Profile 收敛去重（[docker/Dockerfile.sandbox](docker/Dockerfile.sandbox)、[sandbox/chrome_driver.py](sandbox/chrome_driver.py)、[sandbox/browser_fingerprint.py](sandbox/browser_fingerprint.py)）**：
  - 沙盒镜像补齐 Ubuntu/Linux 桌面字体集（含 `Ubuntu`、`Sarai` 等全部 97 个 Linux 核心字体），Pixelscan Linux 字体一致性校验由红转全绿（`osFontsStatus=true`）。
  - Chrome `os="linux"` 启动时按 `profile_id`（无 profile 时按 `session_id:exit_ip`）通过原生 Fontconfig `<selectfont>` 生成隔离 `chrome-fonts.conf`：完整保留 97 个核心字体并确定性抽选 10–22 个常见 Ubuntu/GNOME/CJK 桌面字体，直接从 FreeType/Skia 层屏蔽 250+ 冷门服务器字体（如 `aakar`、生僻语系字体），将总命中字体从 402 收敛至 ~120–130 且不同 profile 字体哈希彼此独立、同 profile 长期稳定。
  - 同步补齐 `OS_FONT_WHITELIST["linux"]`（修复 `tlwg typewriter` 拼写并覆盖全部 137 个精选字体）与 `fingerprint.fonts` 控制字符校验。
- **Chrome 媒体设备槽位与 WebRTC 策略落盘修复（[sandbox/chrome_driver.py](sandbox/chrome_driver.py)）**：
  - 启动参数追加 `--use-fake-device-for-media-stream`（不绕过权限 UI），在无硬件容器中原生提供桌面端标准 3 路未授权媒体设备槽位（空 `label`/`deviceId`），消除 WebRTC `devices: blocked`。
  - 替换 Chrome 159 中已失效的 `--force-webrtc-ip-handling-policy` 命令行参数，改为写入 `Default/Preferences` 的 `webrtc.ip_handling_policy = "disable_non_proxied_udp"`（并对非字典旧值安全覆写）。
- **聊天内置浏览器预览卡片动态引擎识别（[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/orchestrator_browser.py](host/orchestrator_browser.py)、[host/routes/agent_sandbox.py](host/routes/agent_sandbox.py)、[frontend/src/chat/MiniBrowserCard.tsx](frontend/src/chat/MiniBrowserCard.tsx)、[frontend/src/stores/events/reducer.ts](frontend/src/stores/events/reducer.ts)）**：
  - 后端全链路追踪并随 `browser_frame` 事件、`/browser-preview` 与 `browser_open_session` 结果透传实际浏览器引擎（`chrome` / `firefox`），带 `_browser_engine_gen` 并发代际防竞态与关闭/删除/锁库全量清理；前端迷你预览卡与右侧展开同步条动态显示 `Chrome · b1` / `Camoucat · b1`，不再写死 `Camoucat`。

### 验证

- 全量自动化回归通过：后端 CI `pytest` **1,220 passed**（1 skipped，含 [tests/test_chrome_engine.py](tests/test_chrome_engine.py) 23 项与 [tests/test_bank_card_vault.py](tests/test_bank_card_vault.py) 时间戳防碰撞修复）、前端 Vitest **96 passed**（18 files，含 [antigravityBrowser.test.ts](frontend/src/__tests__/antigravityBrowser.test.ts) 10 项）、TypeScript / Vite 生产构建、静态 Demo 构建、桌面快捷键测试（33 passed）与 Ruff（`F,E9`）0 错误；沙盒容器内完成 X11 像素级可见性、Linux 97/97 核心字体与跨 Profile 哈希隔离、WebRTC 设备/首选项端到端实测。

## v1.9.0 · 2026-12-28

**全面升级 Obsidian Ink & Celadon 设计系统与主题字号体系，新增 Chrome 159 + Patchright 双浏览器引擎（默认 Windows 指纹可切换）及跨层指纹/下载安全全链路加固。**

> 本版本更新了 `compose.yaml`、`docker/Dockerfile.sandbox` 与 `docker/requirements-sandbox.txt`（新增 Patchright 依赖、Windows 字体环境与 `chrome_cache` 数据卷挂载），已有部署升级至 `v1.9.0` 后请执行 `docker compose up -d --build` 重建容器镜像。

### 新增与优化

- **Obsidian Ink & Celadon 设计系统、内置主题与全局字号调节（[frontend/src/styles/tokens.css](frontend/src/styles/tokens.css)、[frontend/src/styles/themes.ts](frontend/src/styles/themes.ts)、[frontend/src/styles/scalableFontCss.ts](frontend/src/styles/scalableFontCss.ts)、[frontend/src/settings/TokensTab.tsx](frontend/src/settings/TokensTab.tsx)）**：
  - 全量迁移 9 个一级视图与系统设置全部子页至统一的 `--jh-*` 语义变量体系，引入公共 `EmptyState` 与 `PaginationBar` 组件，统一保险库、邮箱、代理池、审计日志、看门狗账本分页与空态交互，移除侧栏底部冗余状态圆点。
  - 「系统设置 → 外观与主题」新增多套内置浅/深配色主题与全局字号缩放（85%–125%、4 档预设 + 滑块 + 实时预览），在启动 HTML 首屏预注入主题与字号变量，消除刷新闪烁（FOUC）。
- **Chrome 159 + Patchright 双浏览器引擎与按需运行环境管理（[host/chrome_provisioner.py](host/chrome_provisioner.py)、[sandbox/chrome_driver.py](sandbox/chrome_driver.py)、[frontend/src/settings/RuntimesTab.tsx](frontend/src/settings/RuntimesTab.tsx)、[frontend/src/chat/TaskControls.tsx](frontend/src/chat/TaskControls.tsx)）**：
  - 「系统设置 → 版本与环境」新增「Chrome 159 + Patchright」运行时卡片（自动按架构从 Chrome for Testing 官方源按需下载至持久化卷 `data/chrome_cache`，零镜像膨胀、无需 License），支持安装、更新、自检修复与实时执行日志。
  - 新增「默认浏览器引擎」切换（`Firefox (Camoucat)` / `Chrome + Patchright`）与「Chrome 默认指纹系统」切换（默认 `Windows`，支持按需切换 `Linux x86_64` / `macOS`），同时支持在工作台「任务设置」与 `browser_open_session` 工具参数中按单次任务覆盖引擎与系统指纹；同一会话切换引擎自动回收旧内核并无缝共享 Xvfb/noVNC 画面槽位。
- **Chrome 跨层指纹一致性与 GeoIP 区域对齐（[sandbox/chrome_driver.py](sandbox/chrome_driver.py)、[sandbox/browser_fingerprint.py](sandbox/browser_fingerprint.py)、[gateway/proxy_pool_server.py](gateway/proxy_pool_server.py)）**：
  - 引入双浏览器级 CDP 会话（监听 + 控制，带 `Target.receivedMessageFromTarget` 完成确认），同步伪装 Window、Dedicated Worker、Shared Worker 与 Service Worker 的 UA、Client Hints、`navigator.platform`、时区、语言与硬件并发数，消除跨上下文平台与内存自相矛盾。
  - 构建独立 Win11 字体隔离配置（零 Linux/HoloLens 字体混入）、预置通知权限首选项消除 Window/Worker 权限分歧、引入按出口 IP 绑定的确定性 Canvas/WebGL/Audio/ClientRects 设备身份种子，并移除与 `--lang` 冲突的 Playwright `locale`/`user_agent` 覆盖以消除语言失配扣分。
  - 扩充网关 GeoIP 语言映射至 88 个国家/地区并规范化单时区国家与 IANA 别名（如越南 `Asia/Ho_Chi_Minh` / `vi-VN`、阿联酋 `ar-AE`），避免上游 IP 库邻国时区漂移。

### 修复与安全加固

- **Chrome 下载 SSRF 防护与状态机一致性（[host/chrome_provisioner.py](host/chrome_provisioner.py)、[host/camoucat_provisioner.py](host/camoucat_provisioner.py)、[host/routes/auth_system.py](host/routes/auth_system.py)）**：
  - 版本检查与安装包下载全面禁用自动重定向（`follow_redirects=False`），对初始地址与每一跳重定向执行逐跳 DNS/SSRF 安全校验（含 IDNA / Unicode 点号规范化、单标签主机、混淆 IPv4 与内网地址拦截）；同时加固分段 `HTTP 206` 续传、跨主机重定向状态重置、永久 `4xx` 快速失败与非法版本号返回 HTTP 400。
  - 修复 Chrome 安装/更新/自检期间状态快照与进度卡片短暂不一致问题，统一磁盘态 `mode` 归属、保留启动探测失败后的错误态，并在前后端（`RuntimesTab` 引导确认 + `PUT /api/system/settings` HTTP 400 校验）禁止将默认浏览器引擎切换到尚未安装完成的运行时。
- **运行环境统计、邮箱状态与列表交互修复（[host/routes/auth_system.py](host/routes/auth_system.py)、[frontend/src/stores/systemStatus.ts](frontend/src/stores/systemStatus.ts)、[host/maildesk_bridge.py](host/maildesk_bridge.py)、[frontend/src/mail/MailView.tsx](frontend/src/mail/MailView.tsx)、[frontend/src/vault/VaultView.tsx](frontend/src/vault/VaultView.tsx)）**：
  - 系统状态运行环境统计纳入 Chrome（`total_count=3`）并纳入首次自动更新检查；浏览器就绪状态严格按当前默认引擎判定，避免默认引擎未装却误报就绪。
  - iCloud Prime 已绑定固定 `pickup_url` 或专用密码的账号改为准确展示绿色「可取件」状态，不再在网页 Cookie 失效时误导提示无法取件。
  - 修复保险库跨页全选误删与深链定位未滚动、看门狗分页竞态与空页回退、`@layer components` 样式层级及双主题对比度问题。

### 测试

- 全量自动化验证合计 **1,345 项通过**：后端 CI `pytest` 1,218 passed（1 skipped，含 [tests/test_chrome_engine.py](tests/test_chrome_engine.py) 21 项与 [tests/test_icloud_prime_settings.py](tests/test_icloud_prime_settings.py) 专项回归测试）、前端 Vitest 94 passed（18 files，含 [appearanceAndFontScale.test.ts](frontend/src/__tests__/appearanceAndFontScale.test.ts) 与 [systemStatusBrowserReady.test.ts](frontend/src/__tests__/systemStatusBrowserReady.test.ts)）+ TypeScript / Vite 生产构建与 `web/` 静态资源引用零缺失、桌面快捷键 33 passed、Ruff（`F,E9`）0 错误、Playwright 36 组桌面/移动双主题 UI 实测全过。

## v1.8.15 · 2026-12-27

**新增 TypeSafe 判断模型（System One / Jev）支持与结构化验证码决策工作流，完成出站脱敏、多 Key 轮询、协议角色隔离与宫格置信度全链路加固。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已有部署可直接在应用内「版本与环境」一键热更新至 `v1.8.15`，无需重建 Docker 镜像。

### 新增与优化

- **TypeSafe System One（Jev）判断模型接入（[host/judge_client.py](host/judge_client.py)、[host/llm_gateway.py](host/llm_gateway.py)、[host/orchestrator_captcha.py](host/orchestrator_captcha.py)）**：
  - 新增 `typesafe_systemone` 协议客户端，支持 `POST /v1/systemone` 的纯文本 JSON 与带图 `multipart/form-data`（`<image:...>` 资产占位符）结构化问答，统一归一 `noul` / `choice` / `score` / `box` 返回；同时支持任意通用多模态模型通过严格 JSON 契约担任判断模型。
  - 在 `captcha_driver(action="solve")` 中内置判断模型路由与宫格选块链路：先决策 `direct` / `vision` / `external` / `human` 处置路径，再对未选图块逐块输出概率并按边界确信度自动跳过或触发视觉辅助模型复核；新增独立 `judge_captcha` 工具（支持 `yes_no` / `choice` / `tiles`），纳入看门狗入站隔离与工具 DAG 编排。
  - 通过 `UnifiedLLMGateway.systemone_complete()` 统一收口判断请求：复用连接池、接入多 Key 轮询与 401/402/403/429/5xx 故障切换、记录 Diagnostics 诊断指标并将用量汇入任务总计（不覆盖主模型上下文窗口）。
- **模型配置 UI 与加密备份支持（[frontend/src/settings/ProvidersTab.tsx](frontend/src/settings/ProvidersTab.tsx)、[frontend/src/chat/Composer.tsx](frontend/src/chat/Composer.tsx)、[frontend/src/chat/toolMeta.ts](frontend/src/chat/toolMeta.ts)、[host/backup_manager.py](host/backup_manager.py)）**：
  - 「系统设置 → 模型配置」新增 `TypeSafe` 协议（默认预填 `https://api.typesafe.ai` 与 `jev-latest`，隐藏无关配置）、供应商列表 `判断` 徽章与 4 列「模型路由 → 判断模型」单选配置；对话选择器与默认/视觉/轻量路由自动隔离纯判断协议。
  - 补齐 `judge_captcha` 工具结果摘要、中英文 i18n、静态 Demo `is_judge` 单选持久化与加密备份导出/合并同步。

### 修复与安全加固

- **出站安全与凭据保护**：对 `questions`（含 `criteria` 字典键与值）与 `state` 递归执行 Watchdog 出站脱敏与保险库密文替换；传输与 HTTP 异常统一清洗所有 API Key 与代理 URL 密码。
- **决策正确性与边界加固**：修正通用判断模型 `value=false` 低置信度概率反转问题；缺失任意未选图块回答时不再按 `confidence=1.0` 盲点提交而是立即回退视觉模型；统一使用 `min(abs(p - 0.5) * 2)` 判定是否需要视觉复核；修复非 `is_vision` 通用多模态判断模型静默丢图、历史 `direct` 覆盖宫格 `vision` 判定、`choice` 越界选项未校验、`upsert_provider` 局部更新误清 `is_judge` 与 Data URI base64 解码损坏等问题。

### 测试

- 全量自动化验证合计 **1,313 项通过**：后端 CI `pytest` 1,196 passed（1 skipped，含 [tests/test_judge_model.py](tests/test_judge_model.py) 24 项专项与回归测试）、前端 Vitest 84 passed（16 files，含 [frontend/src/__tests__/judgeModel.test.ts](frontend/src/__tests__/judgeModel.test.ts) 与 i18n 校验）+ TypeScript / Vite 生产构建与 `web/` 60 文件字节级一致、桌面快捷键 33 passed、Ruff（`F,E9`）0 错误、静态 Demo 62 文件构建通过。

## v1.8.14 · 2026-12-27

**全链路代理流量优化：文件下载默认直连本机出口、公共静态 CDN 网关级分流、浏览器后台遥测/追踪拦截与 GeoIP 探测瘦身，大幅降低付费代理池带宽消耗。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已有部署可直接在应用内「版本与环境」一键热更新至 `v1.8.14`，无需重建 Docker 镜像。

### 新增与优化

- **网关常驻本机出口通道与静态 CDN 分流（[gateway/proxy_pool_server.py](gateway/proxy_pool_server.py)、[gateway/app.py](gateway/app.py)、[host/docker_manager.py](host/docker_manager.py)）**：
  - 在 `proxy-gateway` 新增常驻本机出口监听端口（默认 `http://proxy-gateway:19000`），公网 DNS 下直连并执行严格 SSRF 主机与内网 IP 校验，Fake-IP/TUN 环境下自动经宿主机本地出口转发，不占用代理池槽位与付费流量。
  - 付费代理槽位在 CONNECT / HTTP 层透明将公共静态 CDN（`fonts.gstatic.com`、`cdnjs.cloudflare.com`、`cdn.jsdelivr.net`、`unpkg.com`、`objects.githubusercontent.com`、`files.pythonhosted.org`、`registry.npmjs.org` 等）及自定义直连域名分流至本机出口，不计入代理池已用配额并统计已节省字节数；严格豁免验证码、风控、支付及 IP 检测域，直连异常时无缝回退代理。
  - 新增 `POST /traffic-policy` 动态策略同步接口并在 `GET /slots` / `GET /api/proxies` 返回 `direct_egress` 实时省流统计；GeoIP 探测启用 `Accept-Encoding: gzip` 与精简字段过滤。
- **文件下载直连本机出口与自动回退（[host/agent_orchestrator.py](host/agent_orchestrator.py)、[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[sandbox/code_runner.py](sandbox/code_runner.py)）**：
  - `protocol_http_request` 在传入 `save_to_path` 或无鉴权 `GET/HEAD` 拉取静态/二进制文件时自动走本机出口（零代理槽位分配），遇到 `401`/`403`/`407`/`451`、WAF 或网络异常自动回退代理重试一次；显式传 `use_active_proxy=true/false` 严格生效。
  - 纯协议调用分配代理槽位时跳过多余 GeoIP 探测，仅在拉起 Camoucat 浏览器时按需补测一次；`sandbox_run_python` 为主代理新增 `use_direct_egress=true` 并向 `use_active_proxy=true` 脚本注入 `JINGHONG_DIRECT_PROXY` 环境变量（子代理保持严格气隙拦截）。
  - Camoucat 浏览器内拦截无鉴权二进制归档/安装包下载（64 MiB 上限）分流至本机出口并在异常时回退代理；禁用 Firefox 预加载、后台遥测、Captive Portal、Remote Settings 同步、Push、SafeBrowsing 下载校验与视频自动播放，内存 HTTP 缓存提至 128 MB，并默认拦截第三方统计/广告追踪脚本（严格豁免验证码与风控域）。
- **可视化流量优化面板与备份支持（[frontend/src/settings/NetworkPanel.tsx](frontend/src/settings/NetworkPanel.tsx)、[frontend/src/settings/ProxiesTab.tsx](frontend/src/settings/ProxiesTab.tsx)、[host/state_providers.py](host/state_providers.py)、[host/backup_manager.py](host/backup_manager.py)）**：
  - 「系统设置 → 代理配置 → 网络环境」新增「代理流量优化」配置卡片，实时展示本机出口分流已省流量与单槽位省流数据，支持一键切换 4 项省流开关与维护自定义直连域名列表，并完整纳入加密备份导出/恢复与静态 Demo。

### 测试

- 全量自动化验证合计 **1,287 项通过**：后端 CI `pytest` 1,172 passed（1 skipped，含网关与编排层代理省流专项回归测试）、前端 Vitest 82 passed（15 files）+ TypeScript / Vite 生产构建、桌面快捷键 33 passed、Ruff（`F,E9`）0 错误、静态 Demo 62 文件构建，以及三容器直连端口实测与桌面/移动端实时浏览器 UI 验收全部通过。

## v1.8.13 · 2026-12-27

**新增 REA 扩展分析工具按需激活与子代理团队模式（Subagent Team Mode），并完成双主线全量安全审计与并发可靠性加固。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已有部署可直接在应用内「版本与环境」一键热更新至 `v1.8.13`，无需重建 Docker 镜像。

### 新增

- **REA 扩展分析工具按需安装（[host/rea_tools_provisioner.py](host/rea_tools_provisioner.py)、[sandbox/rea_client.py](sandbox/rea_client.py)、[frontend/src/settings/RuntimesTab.tsx](frontend/src/settings/RuntimesTab.tsx)）**：
  - 在「系统设置 → 版本与环境」新增「REA 扩展分析工具」卡片（与 `REA` / `Camoucat` 统一的安装、修复、移除与日志按钮交互），按架构自动匹配当前 `rea-agents` 版本所需的外部逆向工具链（`arm64`：Temurin JDK、jadx-headless-mcp、Apktool；`x64` 额外含 Ghidra 与 Rizin），按需下载到持久化数据卷 `data/rea_env/tools`，不增加镜像体积，移除即自动重载沙盒 REA 会话。
  - 新增 `GET /api/system/rea/tools/status` 与 `POST /api/system/rea/tools/{enable,disable,repair}` 管理接口及沙盒 `POST /rea/restart` 持锁重载入口，并同步兼容静态 Demo。
- **子代理团队模式（[host/orchestrator_subagents.py](host/orchestrator_subagents.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/orchestrator_tool_schema.py](host/orchestrator_tool_schema.py)、[frontend/src/chat/toolMeta.ts](frontend/src/chat/toolMeta.ts)）**：
  - 新增 `subagent_spawn`、`subagent_wait`、`subagent_list`、`subagent_send`、`subagent_stop` 5 个团队编排工具：主代理（Lead）可并行派生多名离线分析队友协作处理逆向、抓包、代码与脚本计算任务，支持运行中追加纠偏、完成后续跑、批量收集结果及主任务取消级联停止；子代理以内存态运行，不污染左侧会话栏，执行过程与摘要在工作台工具时间线清晰展示。

### 修复与安全加固

- **REA 工具链解压、架构与沙盒安全加固（[host/rea_tools_provisioner.py](host/rea_tools_provisioner.py)、[sandbox/rea_client.py](sandbox/rea_client.py)、[host/watchdog/policy.py](host/watchdog/policy.py)、[host/routes/auth_system.py](host/routes/auth_system.py)）**：
  - 修复 ZIP 解压剥离 Unix `+x` 权限位导致 Ghidra `analyzeHeadless` / `decompile` 在只读挂载下无法执行的问题，并补齐 Zip Slip 防护、解压炸弹上限、`a+rX` 权限规范、HTTPS-only + 域名白名单 + 重定向 SSRF 防护与凭据日志脱敏；按架构门控 ARM64 下无原生反编译器的 Ghidra，且缺失可用 JDK 时不注入 Java 工具环境变量。
  - 双层封堵 Rizin `!cmd` 任意命令执行风险：`tools/bin/rizin` 封装脚本强制启用 `-e cfg.sandbox=true` 并拒绝降级，看门狗拦截 `execute_rizin_command` 的 shell 逃逸并对 Rizin 调试会话强制人工审批；`ReaMcpClient._sanitize_arguments()` 递归收口 `mapping_path`、`snapshot_path` 及所有 `*_path`/`*_dir` 参数并拒绝外部 `inferior_tty`。
  - 修复并发启停/取消下载竞态、全失败丢失 `phase="error"` 状态、`PUT /api/system/settings` 与磁盘状态脱节、服务启停残留 `.tools_*` 临时目录及 `POST /rea/restart` 未持 `_io_lock` 的问题。
- **子代理隔离、看门狗、预算与编排加固（[host/orchestrator_subagents.py](host/orchestrator_subagents.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/tool_dag.py](host/tool_dag.py)、[host/failure_guard.py](host/failure_guard.py)）**：
  - 修复子代理触发看门狗 `require_approval` 静默死锁 900s 的问题（改为立即返回 `watchdog_approval_required` 回报 Lead），修复 `script_path` 门禁未读取 `sandbox_scope_id` 脚本内容的绕过漏洞，合并父会话运行期动态敏感值与 CVV 脱敏规则防止证据读取与结束事件泄漏。
  - 封堵子代理通过 `identity_generate` + `sandbox_run_python(use_active_proxy=True)` 分配代理出网的逃逸路径；服务端强制约束子代理写盘仅限 `sub_<name>/` 且禁止 `persist=True`；继承父任务策略与剩余 Token/费用预算并实时无重复回写用量，`subagent_send` 恢复与 `subagent_spawn` 共用并发上限校验并新增单任务累计派生上限。
  - 修复 `tool_dag` 在无参 `subagent_wait`/`subagent_list` 与同轮写文件后派生子代理的排序竞态、修复 `RepeatFailureGuard` 将正常 `subagent_wait` 轮询超时误判为熔断失败、统一证据归属 `sandbox_scope_id` 使 Lead 可直接读取子代理 `evidence_id` 且零孤儿残留、屏蔽子代理压缩的 `usage` WS 广播泄漏、统一名称小写归一化与前端截断结果误判失败问题，并修复 3 位 CVV 脱敏回归测试偶发与浮点时间戳撞号。

### 测试

- 全量自动化验证合计 **1,267 项通过**：后端 CI `pytest` 1,152 passed（1 skipped，含 REA 工具链与子代理团队模式 64 项新增回归测试）、前端 Vitest 82 passed（15 files）+ TypeScript / Vite 生产构建与 `web/` 零差异、桌面快捷键 33 passed、Ruff（`F,E9`）0 错误、静态 Demo 62 文件构建、17 项隔离边界复现回归及三容器重建实测与桌面/手机实时浏览器 E2E 全部通过。

## v1.8.12 · 2026-12-26

**修复无边框内置浏览器多标签页切换始终显示首页的问题，并全链路优化多标签切换速度与实时画面流畅度。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已有部署可直接在应用内「版本与环境」一键热更新至 `v1.8.12`，无需重建 Docker 镜像。

### 修复

- **无边框多标签页 X11 窗口切换与人工新开页同步（[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[frontend/src/stage/StageDrawer.tsx](frontend/src/stage/StageDrawer.tsx)）**：
  - 修复 `--kiosk` 全屏模式下 Fluxbox 将首个浏览器窗口锁定在 `_NET_WM_STATE_ABOVE` 置顶层、拦截 Playwright 跨窗口 `bring_to_front()` 导致画面一直停留在第一个标签页的问题：基于 `libX11.so.6` 按 `_NET_WM_PID` 追踪每个标签所属顶层 X11 窗口，并在新建、切换、关闭及自关闭回退时通过 EWMH pager 源 `_NET_ACTIVE_WINDOW` + `XRaiseWindow` 正确移交置顶层与焦点，同时兼容同窗 `target="_blank"` 标签与跨窗口标签混用。
  - 修复人工在 noVNC 画布内直接点击 `target="_blank"` 链接后前端激活态与实际画面不同步的问题：无锁状态下自动同步 `active_tab_id` 与 X11 焦点（保留 Agent `click()` / `act_batch()` 原有 `new_tabs_opened` 契约），并在前端监听 `active_tab_id` / `tab_count` / `tabs` 变化及支持多标签点击重新置顶。

### 性能与流畅度优化

- **多标签切换 30×+ 提速（[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[sandbox/server.py](sandbox/server.py)、[host/routes/agent_sandbox.py](host/routes/agent_sandbox.py)、[host/orchestrator_watchdog.py](host/orchestrator_watchdog.py)）**：
  - 命中缓存窗口 ID 时调整为先发 EWMH 置顶再调 `page.bring_to_front()`，彻底消除 Fluxbox 下的 1000ms 焦点超时空等；同时为人工 UI 的标签新建/切换/关闭与前进/后退/刷新/地址栏跳转新增 `lightweight` 轻量模式，跳过重型 ARIA 树与 DOM 回流扫描并复用后台标签缓存标题（保持 Watchdog 与 `_element_refs` 失效语义完整）。实测 150 卡片页面稳态切换由 ~1,138ms 降至 **~27–32ms**，新建空白标签由 1,242ms 降至 **311ms**，Agent 完整快照切换同步降至 ~80ms。
  - 对人工导航后的 `refresh_browser_preview()` 增加按会话 450ms 尾部防抖合并，避免快速切标签或翻页时并发触发 `page.screenshot()` 抢占 Firefox 渲染线程。
- **noVNC 帧率与编码调优（[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[host/routes/realtime.py](host/routes/realtime.py)）**：
  - 托管会话（`:100+`）的 `x11vnc` 调优为 `-wait 6 -defer 6 -sb 0 -threads`（保留闲时休眠省电，闲时 CPU ~3.3%），实测帧更新由 ~28.5 FPS（p95 63.8ms）提升至 **~47.1 FPS（p95 27.7ms）**。
  - `/novnc/viewer.html` 将 `smooth`（Q5 / C0）、`balanced`（Q6 / C0）、`hd`（Q8 / C1）降低本地冗余 zlib 压缩开销，并添加画布 `will-change: transform` / `translateZ(0)` GPU 合成提示与 `touch-action: none`。
- **前端 0ms 乐观切换与焦点自动交还（[frontend/src/stage/StageDrawer.tsx](frontend/src/stage/StageDrawer.tsx)、[frontend/src/stage/LiveDesktop.tsx](frontend/src/stage/LiveDesktop.tsx)）**：
  - 点击标签立即乐观更新激活态与地址栏（失败自动回滚），消除冗余 `/api/system/status` 与 180ms 回声 `/api/browser/tabs` 重复请求；切标签/导航后自动通过 `postMessage({ type: "focus" })` 将键盘焦点交还画布。

### 测试

- 全量自动化验证合计 **1,180 项通过**：后端 CI `pytest` 1,068 passed（1 skipped，含多标签 X11 窗口切换、EWMH 先置顶顺序、轻量模式、Watchdog 轻量失效回归测试）、前端 Vitest 79 passed + TypeScript / Vite 生产构建与 `web/` 零差异、桌面快捷键 33 passed、Ruff（`F,E9`）0 错误、静态 Demo 62 文件构建，以及沙盒容器 15 项真实 X11 像素校验与实机多标签 E2E 全部通过。

## v1.8.11 · 2026-12-26

**全面重构 Antigravity 风格内置浏览器体验：无边框 Kiosk Camoucat、一体化原生多标签栏与可编辑地址栏、Agent 控制光晕 HUD 与一键接管/交回闭环、操作高亮浮层与复合工具 `browser_act_batch`，并完成三路代码审查全量加固。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已有部署可直接在应用内「版本与环境」一键热更新至 `v1.8.11`，无需重建 Docker 镜像。

### 新增与优化

- **无边框 Kiosk Camoucat 与嵌入式 noVNC 集成（[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[sandbox/server.py](sandbox/server.py)、[host/routes/realtime.py](host/routes/realtime.py)、[host/desktop-tools.js](host/desktop-tools.js)、[host/desktop-clipboard.mjs](host/desktop-clipboard.mjs)）**：
  - 默认以 `chromeless=True`（`--kiosk`）启动 Camoucat，彻底消除 Firefox 白色地址栏/菜单栏造成的双重工具栏割裂感，并设置 `browser.link.open_newwindow.restriction=0` 确保 OAuth/3DS 弹窗在单窗口多标签内受控打开；复用已有 `chromeless=False` 会话时保持兼容不重建；指纹自检新增 `window_inner_exceeds_outer` 几何一致性告警。
  - `/novnc/viewer.html` 新增 `embedded=1` 与 `view_only=1` 嵌入模式：移除底部悬浮 `::: 剪贴板` 条并整合至顶栏按钮（带右上角弹窗与左下角拖拽缩放），所有桌面工具模块启用 `Cache-Control: no-cache` + 版本参数避免热更新后缓存混用；支持 `postMessage` 实时切换 `viewOnly`（并在只读观察态严格阻断 `Ctrl/⌘+C/V` 快捷键与 XTest 写入）。
- **Antigravity 风格内置浏览器面板与对话卡片瘦身（[frontend/src/stage/StageDrawer.tsx](frontend/src/stage/StageDrawer.tsx)、[frontend/src/stage/LiveDesktop.tsx](frontend/src/stage/LiveDesktop.tsx)、[frontend/src/chat/MiniBrowserCard.tsx](frontend/src/chat/MiniBrowserCard.tsx)、[host/routes/agent_sandbox.py](host/routes/agent_sandbox.py)）**：
  - 顶栏升级为双行原生浏览器结构：第一行为真实多标签页（切换 / `+` 新建并自动聚焦空地址栏 / `×` 关闭）、多实例切换与控制态徽章；第二行为后退/前进/刷新、可编辑网址地址栏（后端校验协议/端口/内网控制面主机）、内嵌剪贴板按钮及收纳清晰度/缩放/档案/重连/回收资源的 `⋯` 菜单；新增受鉴权代理路由 `GET /api/browser/tabs` 与 `POST /api/browser/navigate|back|forward|reload|tabs/new|tabs/switch|tabs/close`。
  - Agent 执行期间视口亮起靛蓝光晕边框、自动锁定 `viewOnly`、底部展示磨砂实时动作 HUD 与一键「接管」按钮；接管后切为琥珀色手动控制边框与「交回给 Agent」续跑按钮；`fill` 缩放模式下打开剪贴板弹窗时自动暂停非等比变换保持排版清晰；对话内 `MiniBrowserCard` 在右侧浏览器已展开时自动折叠为单行同步状态条，桌面宽屏支持任务首次拉起浏览器自动展开（尊重手动关闭记忆）。
- **一键手动接管闭环与瞬态动作事件（[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/orchestrator_models.py](host/orchestrator_models.py)、[host/orchestrator_browser.py](host/orchestrator_browser.py)、[host/event_hub.py](host/event_hub.py)、[host/remote_approval.py](host/remote_approval.py)）**：
  - 新增 `POST /api/agent/runs/{run_id}/takeover`，在安全边界（LLM 调用前、多工具波次首步、波次结束后与规则验收前）平稳暂停并跳过未启动的排队工具（保持四家模型协议 `tool_calls ↔ tool` 配对合法），交回控制权时注入最新快照指引且清理过期停滞状态；本地接管默认 `notify=False` 静默处理，不外发外部通知或公开远程审批链接。
  - 新增瞬态 `browser_action` 广播事件（经 CVV 脱敏、不占用 SQLite 300 条持久化事件环、纳入 `EventHub` 背压可丢弃策略），实时驱动 HUD 与卡片状态；历史分页与重放统一识别 `[人工接管完成]` 内部消息。
- **操作可视化高亮与复合批量动作工具 `browser_act_batch`（[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[host/orchestrator_tool_schema.py](host/orchestrator_tool_schema.py)、[host/watchdog/policy.py](host/watchdog/policy.py)、[host/tool_dag.py](host/tool_dag.py)、[host/workflow_governor.py](host/workflow_governor.py)）**：
  - Agent 点击、输入、拖拽、滚动时在目标位置短暂绘制 650ms 靛蓝高亮框与白名单通用标签（绝不暴露明文或选择器，采用 `!important` 穿透与 `Symbol.for` 计时器避免 `window` 属性残留）；密码/CVV/OTP 等敏感字段（含 camelCase 字段名）自动跳过高亮并清理前序浮层，所有快照、截图与验证码网格图捕获前及异常/取消时均自动清除浮层。
  - 新增 `browser_act_batch`（1–10 步表单输入/点击/按键/滚动/等待合并单次快照，自动在导航、SPA `#/` 跳转、新标签弹出、弹窗关闭或报错处停步），完整接入 `ToolDagScheduler` 同浏览器串行保护、`WorkflowGovernor` 导航后盲点 ref 校验与停滞检测，以及 Watchdog 逐步骤门禁、多高风险步骤联合审批与保险库/CVV 污点防护。

### 修复与安全加固

- 修复 `StageDrawer` 在 `waiting_for_human` 门禁态下 Zustand v5 `Object.is` 引发无限重渲染崩溃，并复用 `inferHitlKind` 防止将 `confirm`/结构化提问误判为浏览器接管。
- 加固 Watchdog 动作门禁：拦截通过 `browser_type` 点击非可编辑支付/安全按钮、`text` 内含 `\n`/`\r` 隐式提交表单以及 `Shift+Enter` 等组合键绕过；聚合展示 `browser_act_batch` 内全部高风险步骤消除审批卡片遮蔽；沙盒端在 `_type_text_unlocked` 点击前拒绝非可编辑按钮并在异常信息中彻底脱敏输入明文。
- 修复空闲调用 `/browser/back|forward|reload|act-batch` 及 `/api/browser/navigate` 可能静默拉起无代理直连浏览器的问题；操作员导航接口在任务运行中返回 `409` 互斥保护，并在 `navigated=False` 或 `browser_type` 并发窗口严格保护 fail-closed 敏感页污点。
- 修复 `StageDrawer` 切会话/导航异步竞态、时钟偏差导致新标签页地址栏被旧页覆盖、`Escape` 键与 `onFocus` 选区竞态，以及静态 Demo `demo_mock.js` 的接管定时回放与浏览器路由契约。

### 测试

- 全量自动化验证合计 **1,177 项通过**：后端 CI `pytest` 1,065 passed（1 skipped）、前端 Vitest 79 passed + TypeScript / Vite 生产构建与 `web/` 零差异、桌面快捷键 33 passed、静态 Demo 62 文件构建、Ruff（`F,E9`）0 错误，以及容器内安全冒烟测试与桌面 1440×900 / 手机 390×844 / 深浅色 / 中英文真实浏览器 E2E 全部通过。

## v1.8.10 · 2026-12-26

**全链路性能、看门狗增量扫描、沙盒浏览器与前端体验深度优化：看门狗出站预编译加速、Prompt 固定开销再降 ~5.7k tokens、静态资源 GZip + immutable 长缓存、人机验证探测提速、iCloud IMAP 头部过滤、批跑进度卡片与待审核批量审批。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已有部署可直接在应用内「版本与环境」一键热更新至 `v1.8.10`，无需重建 Docker 镜像。

### 新增与优化

- **看门狗预编译与增量出站扫描（[host/watchdog/detectors.py](host/watchdog/detectors.py)、[host/watchdog/outbound.py](host/watchdog/outbound.py)、[host/llm_gateway.py](host/llm_gateway.py)）**：
  - 密钥多编码变体与 OTP 正则按 `WatchdogScope` 预编译缓存；历史消息按 `(scope_fp, wd_cfg)` 缓存并在运行中新增密钥时仅做差量扫描（兼容 JSON `\/` 转义、OTP→非 OTP 边界放宽与 Anthropic `thinking_blocks` 完整性校验）；大载荷（>32 KB）出站预处理放入线程池执行，实测热路径提速最高百倍以上。
- **Prompt / Schema 瘦身与辅助调用安全降级（[host/orchestrator_prompt.py](host/orchestrator_prompt.py)、[host/orchestrator_tool_schema.py](host/orchestrator_tool_schema.py)、[host/context_compactor.py](host/context_compactor.py)）**：
  - `SYSTEM_PROMPT` 去重精简 **-57.6%**（30.7 KB → 13.0 KB），核心 22 工具 Schema 精简 **-16.7%**，每轮固定输入再省约 **5.7k tokens**。
  - 上下文压缩、AI 标题、视觉打码新增 `prepare_auxiliary_provider` / `_auxiliary_provider` 安全降级：仅在原供应商开启思考强度且声明支持时降级并限制 `max_tokens`，不向非思考模型（如 `gpt-4o`）注入非法参数；上传图片异步带 LRU 缓存水合，保留最近一轮追问图而不再跨全历史重复回放。
- **SQLite、证据存储与 Token 估算加速（[host/state_db.py](host/state_db.py)、[host/state_schema.py](host/state_schema.py)、[host/evidence_store.py](host/evidence_store.py)、[host/evidence_index.py](host/evidence_index.py)）**：
  - 缓存解析后的 `secrets.json` 与零解密 `get_watchdog_settings()`（结合文件 stat 失效）；统一 `PRAGMA synchronous=NORMAL`、`mail_vault.db` 与 `EvidenceIndex` 线程连接池；新增 5 个索引及 `watchdog_events` / 已释放 `mail_leases` 定期维护清理；`EvidenceCenter.register()` 复用已脱敏摘要避免二次读盘与重复脱敏；`estimate_text_tokens` 提速 **40×**。
- **人机验证、沙盒浏览器、邮箱与代理网关提速（[sandbox/captcha_frame_driver.py](sandbox/captcha_frame_driver.py)、[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[sandbox/rea_client.py](sandbox/rea_client.py)、[host/maildesk_bridge.py](host/maildesk_bridge.py)、[gateway/app.py](gateway/app.py)、[gateway/proxy_pool_server.py](gateway/proxy_pool_server.py)）**：
  - 验证码 `probe()` 消除 3.6–4.8s 缺失选择器串行空等（无挑战页面实测 **31ms**）、复用 `apply()` 状态与按需 `include_shot`、九宫格改为单次 `evaluate_all()` RPC、加 `mgr._op_lock` 隔离预览竞争、YesCaptcha 改为阶梯轮询（1.5s 起）并使用 `_NoOpCookieJar`。
  - 指纹诊断按会话仅首跳自检并去重 `warnings`；HAR 正文增设 64 MB 内存上限、补 `requestfailed` 清理与异步落盘/清理；`x11vnc` 改为 `/websockify` 首次连接懒启动；`ReaMcpClient` 后台排空 `stderr` 环形缓冲防 64 KB 管道死锁。
  - iCloud IMAP 改为先批量仅拉头部过滤（合并 RFC 3501 尾部 `UID` 与 `UIDVALIDITY`）再按需拉正文；Microsoft Graph 并发查询 `inbox`/`junkemail`；`wait_for_verification` 遇到终态鉴权错误快速失败。
  - 代理网关新增 24h GeoIP LRU 缓存、429 冷却、单次 `POST /slots/{id}/test` 接口（忙碌槽位返回 409 与代次守卫）、`TCP_NODELAY`、singleflight 网络健康检查及 `ProtocolHttpSessionPool` 域隔离连接池。
- **HTTP 压缩缓存、批跑可观测性与前端流畅度/UX（[host/app.py](host/app.py)、[host/routes/assets.py](host/routes/assets.py)、[frontend/src/chat/BatchResultCard.tsx](frontend/src/chat/BatchResultCard.tsx)、[frontend/src/review/ReviewView.tsx](frontend/src/review/ReviewView.tsx)、[frontend/src/stage/StageDrawer.tsx](frontend/src/stage/StageDrawer.tsx)）**：
  - `/static/assets/*` 启用 1 年 `immutable` 长缓存并接入符合 RFC 9110 的 `_SafeGZipMiddleware`（弱 ETag、全量 `Vary: Accept-Encoding`、`pathsend` 兼容、严格跳过 SSE / 二进制 / `206`），冷启动静态传输降约 **71%**；拆开 `ui-vendor`、解耦 `settingsApi`、纯文本跳过 Shiki 引擎与轻量化登录页。
  - 消除流式输出期间 `ProcessTimeline` 30fps 重算；前端 `byRun`/`toolJournal`/`uploads` 增加删除清理与 LRU 上限；修复 `Thread.tsx` 历史分页；草稿持久化至 `sessionStorage` 并在登出时清理。
  - `workflow_run_batch` 推送实时 `batch_progress` 事件并渲染 `BatchResultCard` 进度条、逐样本表、直达 `detail_evidence_id` 与「仅重试失败样本」；`StageDrawer` 新增人工接管悬浮续跑条（自动区分引用门禁与表单提问）；`ChatInspector` 新增执行状态筛选/搜索/证据直达；`ReviewView` 新增筛选内批量批准（带二次确认）/批量驳回接口。

### 修复

- 修复异步预览任务竞态可能抹除 `browser_type` 敏感输入污点并截屏密码/CVV 的安全隐患（调度快照 `taint_gen`/`open_gen`、`browser_type` 主动取消挂起预览且后台 worker 禁用 `allow_taint_clear`）。
- 拆分 `run.proxy_slots` 与存活浏览器 `run.browser_slots`，修复纯协议任务与 `identity_generate` 误解锁浏览器工具、不释放代理槽位及 `evict_idle_runs` 内存不回收问题。
- 修复 `_auto_resolve_page_challenge` 调用 `POST browser/snapshot` 永远报 405、`workflow_run_batch` 并发争抢 1 号槽位与提前清除 `batch_pw_*` 密钥、以及 `ToolDagScheduler` 中 `result_read` 与 `mail_wait_verification` 退化串行问题。
- 修复 `ChatInspector` 计划页空引用崩溃、独立窗口深链（`?standalone=1&run=...`）与刷新上下文丢失、`MailView` 非 HTTPS 局域网剪贴板复制失效、`ExecutionPanel` 空记录永久加载、`ChatView` 漏监听细粒度提案事件，以及 `capture_executions` 漏记 14 类事件与 `jinghong_runtime._bridge_call` 非幂等超时重试。

### 测试

- 全量自动化验证合计 **1,140 项通过**：后端 CI `pytest` 1,037 passed（1 skipped）、前端 Vitest 71 passed + TypeScript / Vite 生产构建与 `web/` 零差异、桌面快捷键 32 passed、静态 Demo 62 文件构建、Ruff（`F,E9`）0 错误，以及容器实时联调与桌面/移动端真实浏览器 E2E 全部通过。

## v1.8.9 · 2026-12-25

**工作流执行效率与 Token 成本深度优化：按阶段动态挂载工具、Prompt KV Cache 前缀保护、复合动作与 `Explore-1 -> Run-N` 宿主批跑器、护栏精准度修复及验收自愈闭环。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已有部署可直接在应用内「版本与环境」一键热更新至 `v1.8.9`，无需重建 Docker 镜像。

### 新增与优化

- **按阶段动态挂载工具与 KV Cache 前缀保护（[host/orchestrator_tool_schema.py](host/orchestrator_tool_schema.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)）**：
  - 默认常驻 22 个核心工具（Schema 体积下降 43.6%，纯协议/脚本步骤每步节省约 6,137 固定输入 tokens），在命中浏览器/验证码、逆向分析（REA）或明确写入文档/源码意图时单调解锁对应工具组。
  - `_inject_site_memory_wire` 将 `policy_context` / `evidence_context` 固定锚定到最新真实操作员消息，跳过中途 `[提示]` / `[熔断]` 等合成消息，避免中段改写历史前缀导致供应商 Prompt KV Cache 失效。
- **高频套路复合化（[host/agent_orchestrator.py](host/agent_orchestrator.py)、[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[host/orchestrator_captcha.py](host/orchestrator_captcha.py)）**：
  - `browser_open_session` 支持 `initial_url` 与 `auto_solve_captcha`（`browser_goto` 同步支持 `auto_solve_captcha`），单次调用完成启动/复用、导航、有界自动人机验证消解与首屏快照。
  - `browser_export_artifacts` 导出 HAR / `web_bundle` 时同步生成不含明文密钥的 `api_summary`（域名分布、鉴权 Header/Cookie 名、按优先级排序的 `top_endpoints` 与 `last_entry_index`）。
  - 移除 `orchestrator_captcha` 在 `tiles=[]` 分支对视觉模型的无效调用，并在单轮复选框勾选成功待提交表单时直接返回 `widget_checked_awaiting_submit`，避免误触发外部 YesCaptcha 扣费。
- **宿主侧参数化批跑器 `workflow_run_batch`（[host/workflow_batch.py](host/workflow_batch.py)、[frontend/src/chat/toolMeta.ts](frontend/src/chat/toolMeta.ts)）**：
  - 支持 `Explore-1 -> Run-N` 模式：单样本验证通过并固化脚本后，在 `O(1)` 主上下文内自动隔离执行 1..20 个样本（独立代理槽位、防重邮箱租用与状态上报、出口对齐身份生成、独立强密码生成与看门狗脚本门禁）。
- **验收自愈闭环、阶段折叠与差量持久化（[host/executions.py](host/executions.py)、[host/state_runs.py](host/state_runs.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)）**：
  - 配置 `validation_rules` 时在纯文本结束前自动执行一次预检，未达标自动规则将结构化打回当场补齐；`tool_end` 预览超 1,200 字符被截断时自动回查 `EvidenceStore` 完整脱敏 JSON 校验 `http_status` / `json_equals`。
  - `task_checkpoint`（默认 `fold_exploration=true`）落盘后自动将前置已完成阶段的大块 REA / `result_read` 切片折叠为 `evidence_id` 引用。
  - `_persist_run` 在 `messages` 未变化时启用 `skip_messages_update=True` 跳过整列多 MB `messages_json` 重写，并按单条不可变片段缓存增量编码。

### 修复

- **护栏与缓存精准度（[host/failure_guard.py](host/failure_guard.py)、[host/workflow_governor.py](host/workflow_governor.py)）**：
  - `sandbox_fs` 改写脚本、`proxy_allocate_slot` 轮换出口、人工接管恢复及新一轮对话续跑时自动清理对应瞬态熔断，不再误拦正常调试与换 IP 重试。
  - 页面签名扩展至前 80 个元素并纳入 `value`、`checked/selected/disabled/expanded`、全量文本/ARIA 摘要及滚动坐标；`PageDown`/`Arrow*`/`Tab` 等导航键豁免 `workflow_no_progress`；页面产生真实 DOM 进展时自动解除旧邮箱轮询锁定。
  - 修复 `compute_sandbox_artifact_fingerprint` 在生产 `run_<hex>` ID 下双写 `run_run_` 前缀及 `browsers/<bid>` 目录错位，并禁止磁盘不可核验时发生 `"" == ""` 假缓存命中。
- **并发与安全加固（[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/tool_dag.py](host/tool_dag.py)、[host/watchdog/policy.py](host/watchdog/policy.py)）**：
  - `_estimate_message_tokens_cached` 签名纳入 UTF-8 字节长与 `tool_calls` 序列化长度，替换/弹出消息时主动驱逐旧键，防止字典地址复用碰撞；`_retain_result_async` 在事件循环预先快照脱敏密钥对，消除并发修改竞态。
  - 修复 `ToolDagScheduler._kick()` 孤儿节点清理可达性及 `browser_drag` / `workflow_run_batch` 看门狗审批目标摘要。

### 测试

- 自动化验证合计 **1,061 项通过**：后端 CI `pytest` 968 passed、前端 Vitest 61 passed + TypeScript / Vite 生产构建 54 文件一致、桌面快捷键 32 passed、静态 Demo 57 文件构建、Ruff（`F,E9`）0 错误，以及容器真实 Camoucat 联调与本地桌面/移动端 E2E 回归全部通过。

## v1.8.8 · 2026-12-25

**人机验证自动通过率与稳定性增强、浏览器指纹一致性诊断加固，以及运行引擎与工作流执行链路优化。**

> 注：本版本已重写 `v1.8.8` 标签，修复了 CI `ruff` 未使用变量报错并补全版本说明，原有安装可直接通过「版本与环境」热更新至重写后的版本。

### 新增与增强

- **人机验证能力增强（[sandbox/captcha_frame_driver.py](sandbox/captcha_frame_driver.py)、[host/orchestrator_captcha.py](host/orchestrator_captcha.py)）**：
  - 支持识别挂载在闭合 Shadow Root 下的新版 Cloudflare Turnstile iframe（通过 `page.frames` 兜底定位与点击），未探测到控件时不再误报已通过。
  - 宫格挑战读取图块 `selected` 选中态与加载中状态，已勾选图块不再重复点击取消；动态换图与提交拆分为独立批次并等待图块刷新，支持 `TILES: none` 表示无剩余目标后自动提交。
  - 新增 `auto_external` 开关与本地宫格时间预算：本地失败或遇到 hCaptcha 交互弹层时自动降级 YesCaptcha 外部打码，纯本地模式下返回干净的结构化原因而非 500 异常。
  - 视觉字符验证码新增 `code` 字段与兜底解析 `extract_captcha_answer`，模型未按标准格式输出时也能提取验证码字符串。
  - 新增白名单拖拽工具 `browser_drag`（缓动轨迹、单轴偏移兼容、视口真实尺寸读取）与回调触发的 token 注入白名单校验。
- **工作流执行治理与看门狗策略优化（[host/workflow_governor.py](host/workflow_governor.py)、[host/tool_dag.py](host/tool_dag.py)、[host/watchdog/policy.py](host/watchdog/policy.py)）**：补充重复失败熔断与工作流执行预算控制；看门狗默认改为自动出站脱敏、非阻断审批门禁，减少常规 LLM 流量误拦截。
- **前端交互与流式渲染优化（`frontend/src/`）**：优化流式分片批处理、代码块渲染与工具调用展示，补充对应回归测试。

### 修复

- 修复 CI `ruff` 未使用局部变量 `fp`（`F841`）导致静态检查失败的问题。
- 代理缺少实时 GeoIP 时不再错误显示为区域已对齐。
- WebRTC 诊断不再把预期代理出口公网地址误报为泄漏，仅对私有/链路本地地址报警。
- 浏览器状态中的代理地址统一脱敏，避免回显代理凭据。
- 首次进入真实目标页面及新标签页导航后自动复核指纹一致性。
- 浏览器环境档案新增严格 fingerprint 字段校验并持久化固定启动配置。

### 测试

- 本地浏览器实测：纯本地滑块 10/10、Turnstile 10/10、reCAPTCHA 视觉宫格 6/6 通过站点校验；YesCaptcha 外部通道 reCAPTCHA / Turnstile / hCaptcha 均 5/5 通过。
- 后端 `pytest`（CI 范围）959 项通过，CI `ruff`（`F,E9`）0 错误。

## v1.8.7 · 2026-12-24

**工作台受控 Camoucat 浏览器全面支持指纹与 `firefox_user_prefs` / `camou_config` 受控覆盖，以及修复 macOS Docker Desktop 下沙盒 Python 进程 Landlock 写入受阻与 `/dev/null` 权限问题。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已有部署可直接在应用内「版本与环境」一键热更新至 `v1.8.7`，无需重建 Docker 镜像。

### 新增

- **工作台浏览器指纹与 prefs 受控配置（[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[sandbox/server.py](sandbox/server.py)、[host/orchestrator_tool_schema.py](host/orchestrator_tool_schema.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/api_models.py](host/api_models.py)、[host/routes/agent_sandbox.py](host/routes/agent_sandbox.py)）**：
  - `browser_open_session` 与 `POST /api/browser/start` 新增可选参数 `fingerprint`（`os`、`window`、`locale`、`timezone`、`webgl_config`、`cpu`、`fonts`、`block_webrtc`、`block_webgl`、`block_images`、`disable_coop`、`canvas_noise`、`enable_cache`、`humanize`、`fingerprint_preset`、`proxy_dns`）、`firefox_user_prefs` 与 `camou_config`（工具层同时兼容 `config` 别名）。
  - 内置严格安全黑名单，禁止通过 `firefox_user_prefs` 修改 `network.proxy.*`、`network.trr.*`、`security.sandbox.*`、`marionette.*`、`remote.*`、`xpinstall.*`、`general.config.*` 等关键项；违规请求返回 `400` 且不关闭已运行的浏览器。
  - Xvfb 虚拟屏分辨率自动对齐自定义 `window` 尺寸；无参数或相同覆盖重复调用继续复用实例，传入不同指纹/prefs 时无需手动 `reset=true` 即自动重启生效。

### 优化与修复

- **修复沙盒 Python 在 macOS Docker Desktop 下的 Landlock 写入失效与 `/dev/null` 拦截（[sandbox/scratch_exec.py](sandbox/scratch_exec.py)、[sandbox/code_runner.py](sandbox/code_runner.py)、[sandbox/path_guard.py](sandbox/path_guard.py)）**：
  - Landlock 规则在保持对工作目录外路径严格只读的前提下，为 `/dev/null` 单独放行 `WRITE_FILE | TRUNCATE`，修复 `open(os.devnull, "w")` 与 `subprocess(..., stdout=DEVNULL)` 失败问题。
  - `run_python_script()` 按挂载设备自动探测 `/sandbox/tmp` 是否兼容 Landlock 写入；在 macOS Docker Desktop（`fakeowner` 叠层挂载）下自动切换至容器本地 `/tmp/jh_py_exec/py_exec_*` 执行并维持完整内核 Landlock 隔离，结束后安全同步变更回 `/sandbox/tmp/run_<id>/`（跳过软链接、限制单文件/总容量、按摘要防并发误删）并清理暂存目录。

### 测试

- Ruff（`F,E9`）0 错误；后端 CI 范围 **909 项 `pytest`**（Linux 内核含 Landlock 实机用例共 **910 项**）、前端 **56 项 Vitest**、桌面剪贴板快捷键 **32 项 Node 测试**、TypeScript/Vite 生产构建一致性、静态 Demo 构建，以及本地容器内真实 Landlock + Camoucat 多配置实机验收全部通过。

## v1.8.6 · 2026-12-24

**工作台聊天消息与代码块一键复制，以及看门狗对保险库提案占位符的受控本机还原与校验加固。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已有部署可直接在应用内「版本与环境」一键热更新至 `v1.8.6`，无需重建 Docker 镜像。

### 新增

- **工作台聊天消息与 Markdown 代码块一键复制（[frontend/src/chat/TurnCard.tsx](frontend/src/chat/TurnCard.tsx)、[frontend/src/chat/CodeBlock.tsx](frontend/src/chat/CodeBlock.tsx)、[frontend/src/i18n/en.ts](frontend/src/i18n/en.ts)）**：
  - 助手回复正文下方新增「复制」按钮，点击后切换为「已复制」状态反馈，并置于 `[data-message]` 外部避免干扰会话内全文搜索；用户消息气泡下方同步支持一键复制（桌面端悬停/聚焦显隐，移动端常驻可点）。
  - 所有 Markdown 代码块新增顶部语言栏与一键复制按钮（覆盖语法高亮与纯文本回退态），复用兼容非 HTTPS 环境的剪贴板回退逻辑。

### 优化与修复

- **修复保险库提交提案落库为看门狗占位符的问题（[host/watchdog/outbound.py](host/watchdog/outbound.py)、[host/watchdog/policy.py](host/watchdog/policy.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/orchestrator_models.py](host/orchestrator_models.py)）**：
  - 为本机内部动作 `vault_propose_credential` 开放受控的敏感值还原通道（仅限 `account` / `secret` / `card_number` / `card_cvv`），避免模型回传 `[SECRET_*]` / `[EMAIL_*]` / `{{vault:...}}` 占位符直接落库；同时继续拦截宿主机基础设施密钥（`provider:*`、`proxy:*`、`notification:*`、`yescaptcha:*`、`icloud_prime:*`）并保留 `WD-PROPOSAL-FIELD` 防护。
  - 修复 `_scrub_proposal_arguments` 对已有脱敏占位符二次改写的问题，并在 `_validate_proposed_secret()` / `_validate_proposed_account()` 硬拒绝残留占位符入库，同时保留原始密文在加密存储内的安全流转。

### 测试

- Ruff（`F,E9`）0 错误；后端 CI 范围 **904 项 `pytest`**（含看门狗保险库提案受控还原、基础设施密钥拦截与残留占位符拒绝测试）、前端 **56 项 Vitest**、桌面剪贴板快捷键 **32 项 Node 测试**（合计 **992 项**）、TypeScript/Vite 生产构建、静态 Demo 构建与本地实机浏览器交互验证全部通过。

## v1.8.5 · 2026-12-24

**工作台聊天框按次切换思考强度、Fake-IP 网络环境诊断与自动两跳链式代理、代理测活故障分类与槽位隔离加固，以及中英文 README 定位完善。**

> 本版本在 `compose.yaml` 中新增了可选环境变量 `HOST_PROXY_PORT`（默认 `7897`），建议更新后执行 `docker compose up -d --build` 重建并同步最新配置。

### 新增

- **工作台聊天框思考强度按次选择（[frontend/src/chat/Composer.tsx](frontend/src/chat/Composer.tsx)、[frontend/src/stores/chatProviders.ts](frontend/src/stores/chatProviders.ts)、[frontend/src/stores/messageQueue.ts](frontend/src/stores/messageQueue.ts)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/llm_catalog.py](host/llm_catalog.py)）**：
  - 将「思考强度」从模型配置的固定项迁移至工作台聊天输入框工具栏（模型选择器旁），支持按单次对话动态切换「默认（不携带参数）」或供应商模型清单返回的档位（如 `low / medium / high / xhigh`）；对于未返回档位列表的供应商支持按需手填 token，选中偏好按供应商记忆且支持排队消息透传。
  - 后端 `/api/agent/start` 支持显式 `reasoning_effort` 按轮覆盖，仅作用于主推理轮次，不拖慢上下文压缩与自动标题生成；模型配置页精简为拉取并展示供应商声明的思考强度档位元数据（并识别 `supported_parameters` / `capabilities` 等声明字段）。
- **Fake-IP 网络诊断与自动两跳链式代理（[gateway/network_health.py](gateway/network_health.py)、[gateway/proxy_pool_server.py](gateway/proxy_pool_server.py)、[gateway/app.py](gateway/app.py)、[host/docker_manager.py](host/docker_manager.py)、[frontend/src/settings/NetworkPanel.tsx](frontend/src/settings/NetworkPanel.tsx)）**：
  - 「系统设置 → 代理配置」新增「网络环境」诊断面板，实时检测网关 DNS 状态（公网 / Fake-IP）、宿主机代理端口连通性与测活预算，并支持一键导入宿主机代理。
  - 新增两跳链式转发（`浏览器/沙盒 → 本地前置出口 → 代理池节点 → 目标站点`），最终出口 IP 仍保持为代理池节点；支持 `自动（Fake-IP）`（默认）、`始终链式` 与 `关闭` 三档模式及自定义前置代理地址（`http` / `https` / `socks5` / `socks5h` / `socks4` / `socks4a`），并纳入加密备份恢复。
  - 内置防自环保护（宿主机/回环代理节点自动跳过链式）、链式 SOCKS5 远端 DNS 强制解析（防止容器 Fake-IP 泄露给海外代理）以及独立的前置跳故障码（`via_unreachable` / `via_timeout` / `via_auth_required` / `via_handshake_failed`）。

### 优化与修复

- **代理测活与槽位安全隔离（[gateway/proxy_pool_server.py](gateway/proxy_pool_server.py)、[host/docker_manager.py](host/docker_manager.py)、[frontend/src/settings/ProxiesTab.tsx](frontend/src/settings/ProxiesTab.tsx)）**：
  - 单条测活严格仅申请空闲槽位，不再抢占活跃会话槽位；拆分网络可达与定位元数据不可用（`geo_unavailable`）状态，并为整个测活流程设置 16 秒总预算与脱敏后的细粒度错误码展示。
- **SQLite 启动完整性校验与回归表初始化（[host/state_db.py](host/state_db.py)、[host/executions.py](host/executions.py)、[host/regression.py](host/regression.py)）**：
  - 提升 SQLite `synchronous=FULL`，启动前执行 `PRAGMA quick_check(1)` 并在 `sqlite3.DatabaseError` 时触发连接池失效重置；将 `regression_monitors` 建表统一纳入核心初始化流程，确保未挂载回归路由时删除任务仍保持外键完整。
- **中英文 README 定位完善与演示同步（[README.md](README.md)、[README.en.md](README.en.md)、[tools/demo/demo_mock.js](tools/demo/demo_mock.js)）**：
  - 清晰突出「逆向分析（REA）× Camoucat 反检测指纹浏览器 × 端到端任务自动化」三大核心定位，并同步静态演示的链式代理诊断与思考强度选项。

### 测试

- Ruff（`F,E9`）0 错误；后端 CI 范围 **903 项 `pytest`**（含真实本地两跳 TCP 隧道、防自环、备份恢复及聊天按次思考强度覆盖测试）、前端 **56 项 Vitest**（含 `i18n` 完整度与队列透传测试）、桌面剪贴板快捷键 **32 项 Node 测试**（合计 **991 项**）、TypeScript/Vite 生产构建、静态 Demo 构建及本地 `jinghong-gateway` + `jinghong-web` 实机全链路验证全部通过。

## v1.8.4 · 2026-12-23

**站点资产档案、任务模板与权限/预算/验收规则、交付与复盘工作流、Markdown 技能库导入与工作台引用、文档生命周期管理及老库平滑升级。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已有部署可直接在应用内「版本与环境」一键热更新至 `v1.8.4`，无需重建 Docker 镜像。

### 新增

- **首页站点资产档案与待办提醒（[host/site_archive.py](host/site_archive.py)、[host/regression.py](host/regression.py)、[frontend/src/home/SiteArchive.tsx](frontend/src/home/SiteArchive.tsx)、[frontend/src/home/Attention.tsx](frontend/src/home/Attention.tsx)、[frontend/src/home/HomeView.tsx](frontend/src/home/HomeView.tsx)）**：
  - 首页新增「站点资产」聚合视图，按站点汇总关联文档、保险库凭据、源码脚本与近期任务，支持站内搜索、弹窗钻取及带站点筛选的一键跳转。
  - 新增控制中心聚合提醒（`/api/control-center`），集中展示待授权、异常任务、回归退化与到期文档复核提醒，并将系统状态卡片收纳为可折叠状态条。
- **工作台任务模板、权限策略、执行预算与 8 种独立验收规则（[host/project_service.py](host/project_service.py)、[host/task_policy.py](host/task_policy.py)、[frontend/src/projects/](frontend/src/projects/)、[frontend/src/chat/TaskControls.tsx](frontend/src/chat/TaskControls.tsx)）**：
  - 支持创建参数化任务模板（`{{参数名}}`）、查看版本历史、复制模板与从已有任务快速沉淀为模板。
  - 支持为任务配置只读分析、标准执行或自定义工具权限，叠加步数/Token/费用执行预算，以及 8 种独立验收规则（包含文本、JSON 字段相等、HTTP 状态码、文件存在、人工确认、回复最少字数、工具执行成功、工具调用上限）。
- **交付与复盘全链路工作流（[host/executions.py](host/executions.py)、[host/regression.py](host/regression.py)、[frontend/src/executions/](frontend/src/executions/)、[frontend/src/chat/RegressionSettings.tsx](frontend/src/chat/RegressionSettings.tsx)）**：
  - 任务详情新增交付摘要、失败原因、验收结果与不可变人工签收；支持执行时间轴回放、工具定位与手动确认关键帧管理。
  - 支持对指定执行节点发起只读局部验收、跨任务基线对比（指标差异与关键帧对比），以及周期性离线定时复核与退化告警；交付压缩包新增 Markdown 报告与结构化执行清单。
- **Markdown 技能库与工作台 `$` 快速引用（[host/skill_library.py](host/skill_library.py)、[frontend/src/knowledge/](frontend/src/knowledge/)、[frontend/src/chat/SkillPicker.tsx](frontend/src/chat/SkillPicker.tsx)）**：
  - 系统设置新增「技能库」页签，支持通过本地 ZIP（浏览器端解析，上限 20 MiB）或 GitHub 仓库导入 `SKILL.md`，支持启停切换、版本更新与脱敏/注入安全校验。
  - 工作台输入框支持输入 `$` 快速选择并引用已启用技能，作为任务参考资料注入而不越权授予工具权限。
- **文档知识生命周期管理（[host/knowledge.py](host/knowledge.py)、[frontend/src/docs/DocsView.tsx](frontend/src/docs/DocsView.tsx)）**：
  - 支持为研究文档配置草稿、待审核、已验证、待复核、已过期与已归档状态，设置适用版本/环境、复核日期与过期日期；已过期或编辑后未复核的文档自动退出站点记忆推荐。

### 优化与修复

- **老库升级兼容修复（[host/knowledge.py](host/knowledge.py)、[host/state_db.py](host/state_db.py)、[host/regression.py](host/regression.py)、[host/state_runs.py](host/state_runs.py)）**：
  - 将文档生命周期表命名为独立的 `knowledge_document_lifecycle` 并提供启动自动迁移逻辑，避免与早期版本持久化数据库遗留的 `knowledge_documents` 表冲突，彻底消除老库升级后 `/api/control-center` 与 `/api/knowledge/documents` 返回 500 的问题。
- **执行与权限边界加固（[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/executions.py](host/executions.py)、[host/task_policy.py](host/task_policy.py)）**：
  - 修复快速执行结束时的终态写入竞态、历史上下文压缩丢失权限策略、受限工具早于权限拦截触发审批、工具输出截断导致误判验收及未验收记录误报回归正常等边界问题。
- **文档与演示同步（[README.md](README.md)、[README.en.md](README.en.md)、[tools/demo/demo_mock.js](tools/demo/demo_mock.js)、[tools/ui_screenshot.py](tools/ui_screenshot.py)）**：
  - 同步更新中英文 README、静态演示数据及移动端主导航截图校验配置。

### 测试

- Ruff（`F,E9`）0 错误；后端 CI 范围 **894 项 `pytest`**（含执行/验收、技能库、站点档案、项目模板集成与老库升级回归测试）、前端 **55 项 Vitest**、桌面剪贴板快捷键 **32 项 Node 测试**（合计 **981 项**）、TypeScript/Vite 生产构建一致性、Playwright **36 视图 UI 回归**、沙盒容器剪贴板及本地容器实机全视图 E2E 全部通过。

## v1.8.3 · 2026-12-23

**全栈性能优化、路由模块化、沙盒远程剪贴板同步、连接池与热更新一致性加固，以及全视图交互与工作空间打包体验升级。**

> 本版本未变更 `docker/` 与 `compose.yaml`，已有部署可直接在应用内「版本与环境」一键热更新至 `v1.8.3`，无需重建 Docker 镜像。

### 新增

- **沙盒桌面远程剪贴板同步与快捷键工具栏（[sandbox/clipboard.py](sandbox/clipboard.py)、[host/desktop-clipboard.mjs](host/desktop-clipboard.mjs)、[host/desktop-tools.js](host/desktop-tools.js)）**：
  - 基于纯 Python 标准库 `ctypes` 直连 `libX11` / `libXfixes` / `libXtst`，在沙盒 Xvfb `:99` 内实现 UTF-8 与大文本 `INCR` 剪贴板读写，无需额外安装系统包或重建镜像。
  - 在 noVNC 嵌入式远程桌面新增剪贴板同步工具栏与跨平台粘贴/复制快捷键协调逻辑，配套 32 项 Node 快捷键自动化测试。
- **工作空间与任务产物 `.zip` 打包下载及完整性告警（[host/app.py](host/app.py)、[host/routes/agent_sandbox.py](host/routes/agent_sandbox.py)、[frontend/src/space/SpaceView.tsx](frontend/src/space/SpaceView.tsx)、[frontend/src/chat/ChatInspector.tsx](frontend/src/chat/ChatInspector.tsx)）**：
  - 新增 `/api/sandbox/fs/archive` 与 `/api/agent/runs/{run_id}/bundle` 接口，支持沙盒目录与任务产物（含分页拉取的诊断记录与证据索引）一键打包下载。
  - 遇到数量/体积限制或元数据读取异常时，自动写入 `ARCHIVE_MANIFEST_WARNINGS.txt` 并通过 `X-Archive-Truncated` / `X-Archive-Skipped-Count` 响应头向前端弹出告警。
- **首页近 7 天模型成本与健康概览、全局筛选与批量管理（[frontend/src/home/HomeView.tsx](frontend/src/home/HomeView.tsx)、[frontend/src/vault/VaultView.tsx](frontend/src/vault/VaultView.tsx)、[frontend/src/mail/MailView.tsx](frontend/src/mail/MailView.tsx)、[frontend/src/sources/SourcesView.tsx](frontend/src/sources/SourcesView.tsx)、[frontend/src/settings/ProxiesTab.tsx](frontend/src/settings/ProxiesTab.tsx)）**：
  - 首页新增近 7 天调用量、估算费用、缓存命中率、平均首字延迟/错误率及近期任务概览；支持同站凭据/文档跨页直达与一键引用到新对话。
  - 保险库与邮箱管理新增状态筛选、多选批量更新状态与批量删除；源码管理新增定时脚本筛选、长日志虚拟列表/关键词过滤与语法高亮；代理页新增地区/状态筛选与槽位状态观测；弹窗统一焦点陷阱与键盘快捷键支持。
- **LLM Prompt Caching（[host/llm_gateway.py](host/llm_gateway.py)）**：
  - 为 OpenAI（`prompt_cache_key`）与 Anthropic（`cache_control`）接入自动提示词缓存，并在上游接口不支持缓存参数时自动降级缓存端点记录、无感重试。

### 优化与修复

- **后端路由拆分与前端按需懒加载（[host/routes/](host/routes/)、[frontend/src/App.tsx](frontend/src/App.tsx)）**：
  - 将 `host/app.py` 拆分为 6 个领域路由模块（`auth_system` / `providers_proxies` / `mail` / `assets` / `agent_sandbox` / `realtime`），并清理全部静态检查冗余导入。
  - 前端各页面、设置子页、检查器与代码高亮按需懒加载，主入口产物压缩至约 305 KB（gzip ~92 KB）。
- **SQLite 线程连接池与备份恢复切换门禁（[host/state_db.py](host/state_db.py)、[host/backup_manager.py](host/backup_manager.py)）**：
  - 引入线程级 SQLite 连接复用与定期维护（`run_maintenance`），并通过 `suspend_connections_for_swap()` 条件变量门禁与 inode 校验保护备份恢复原子切换；在途事务排空超时时中止切换而非强制替换，防止未提交写事务损坏。
- **WebSocket 实时事件可靠性与跨线程顺序保障（[host/event_hub.py](host/event_hub.py)、[frontend/src/lib/ws.ts](frontend/src/lib/ws.ts)）**：
  - 为每个客户端建立背压隔离队列：高并发下优先淘汰可丢弃增量帧，绝不静默丢弃人工授权等关键事件；重连待回放事件超出队列容量时直接下发 `resync_required` 并推进游标，消除断线重连死循环。
  - 通过统一有序待分发队列确保后台线程与主事件循环并发派发时的严格单调顺序。
- **模型/网关连接池并发安全与密钥脱敏完整性（[host/llm_gateway.py](host/llm_gateway.py)、[host/docker_manager.py](host/docker_manager.py)、[host/watchdog/service.py](host/watchdog/service.py)、[host/state_vault.py](host/state_vault.py)、[host/analysis_api.py](host/analysis_api.py)、[host/evidence_index.py](host/evidence_index.py)）**：
  - 连接池引入按事件循环隔离的协程锁、`in_use` 引用计数、单次请求超时绑定与 `_NoOpCookieJar` 跨供应商 Cookie 隔离。
  - 区分「无密钥」与「密钥解密/读取不完整」，异常时不污染脱敏缓存、不推进历史清理水位 `.vault_scrub_watermark`，恢复后自动重试脱敏。
- **在线热更新三容器版本核验与自动回滚闭环（[host/app_updater.py](host/app_updater.py)、[gateway/app.py](gateway/app.py)、[sandbox/server.py](sandbox/server.py)）**：
  - 沙盒与代理网关 `/health` 统一上报 `release_id`，热更新健康检查强制校验目标 `version` 与 `release_id`；工作台启动回退镜像时自动将覆盖层链接对齐至镜像基线并同步重载沙盒与网关，对端失败时保留恢复标记并由维护循环执行有限次自动重试。
- **保险库列表滚动修复（[frontend/src/vault/VaultView.tsx](frontend/src/vault/VaultView.tsx)）**：
  - 修复保险库右侧面板 `flex-col overflow-auto` 与表格卡片 `overflow-hidden` 组合导致列表被裁剪、无法纵向滚动的问题，并支持左侧站点栏独立滚动。

### 测试

- Ruff（`F,E9`）0 错误；后端 CI 范围 **873 项 `pytest`**（含并发备份切换、WebSocket 顺序与重连、热更新回滚、密钥缓存恢复、连接池并发与任务归档完整性回归）、前端 **48 项 Vitest**、桌面剪贴板快捷键 **32 项 Node 测试**、TypeScript/Vite 生产构建、Playwright **36 视图 UI 回归** 及本地容器实机全视图 E2E 全部通过。

## v1.8.2 · 2026-12-22

**后端核心模块化拆分、SQLite 连接观测指标、系统看门狗动作门禁默认按需开启、保险库移动端防溢出与 Playwright 全视图界面回归 CI。**

### 新增

- **SQLite 运行时连接与锁冲突观测（[host/state_db.py](host/state_db.py)、[host/app.py](host/app.py)）**：
  - 在数据库建连层采集连接次数、平均/峰值耗时、慢连接数与含建连阶段锁异常在内的 `busy_errors`，并通过 `/api/system/status` 暴露运行时观测指标。
- **Playwright 全视图无头界面回归与 CI 门禁（[tools/ui_screenshot.py](tools/ui_screenshot.py)、[.github/workflows/ci.yml](.github/workflows/ci.yml)、[README.md](README.md)）**：
  - 自动构建静态演示站并遍历全部 9 个视图（桌面 `1440×900` / 移动 `390×844` × 深/浅主题，共 36 视图），自动拦截控制台报错、404、空白页与横向溢出，支持 `--baseline` 像素级对比并在 GitHub Actions 中归档截图产物。

### 优化与修复

- **后端四大核心模块结构化拆分与门面兼容（[host/state_db.py](host/state_db.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/llm_gateway.py](host/llm_gateway.py)、[host/app.py](host/app.py)）**：
  - 按职责拆分为 18 个内聚子模块（`state_common` / `state_schema` / `state_providers` / `state_mail` / `state_runs` / `state_sources` / `state_vault`、`orchestrator_browser` / `orchestrator_captcha` / `orchestrator_models` / `orchestrator_prompt` / `orchestrator_tool_schema` / `orchestrator_watchdog`、`llm_catalog` / `llm_key_pool`、`api_models` / `event_hub` / `run_history`），保留原有门面类、函数与完整 `__all__` 导出以确保全量向后兼容。
- **系统看门狗高风险动作门禁改为默认关闭、按需开启（[host/watchdog/service.py](host/watchdog/service.py)、[host/state_providers.py](host/state_providers.py)、[frontend/src/settings/WatchdogTab.tsx](frontend/src/settings/WatchdogTab.tsx)、[frontend/src/i18n/en.ts](frontend/src/i18n/en.ts)、[tools/demo/demo_mock.js](tools/demo/demo_mock.js)）**：
  - 默认保持出站敏感信息占位脱敏与入站来源隔离开启，`watchdog_action_gate` 调整为默认关闭并同步更新中英文说明与静态 Demo 配置。
  - 修复历史版本升级用户在首次修改其他看门狗开关时意外重开 `watchdog_action_gate` 的迁移边界问题。
- **保险库移动端横向溢出修复（[frontend/src/vault/VaultView.tsx](frontend/src/vault/VaultView.tsx)）**：
  - 为表格横向滚动容器添加 `[contain:paint]` 样式隔离，消除窄屏下宽表格撑破外层页面布局的问题。

### 测试

- 新增 `tests/test_runtime_optimizations.py` 回归套件；后端 CI 范围 **842 项 `pytest`**、前端 **44 项 Vitest**、TypeScript/Vite 生产构建、Playwright **36 视图 UI 回归** 及本地容器实机 E2E 全部通过。

## v1.8.1 · 2026-12-15

**工作台新增证据与诊断面板，支持从文档回查任务证据。**

### 新增

- **工作台 → 执行记录 → 证据**：按任务检索、筛选、分页读取、保留和对比工具结果。点击「引用」只插入证据编号，不会自动发送正文。
- **分析模式**：可选择自动、两阶段、深度或手动，设置从下一轮生效。手动模式仅允许读取勾选的证据，最多选择 6 条。
- **工作台 → 执行记录 → 诊断**：查看模型调用耗时、首字延迟、重试、错误类别、Token 用量和估算费用。按供应商、模型与协议分别校准用量估算。
- **文档管理 → 关联证据**：在证据面板关联已有文档，再从文档详情返回原任务核对证据。

### 优化与修复

- 加强 HAR 请求头和查询参数脱敏，重新检查旧索引对应的证据；修复保留证据与删除任务并发时可能遗留文件的问题。
- 限制索引摘要体积，压缩回退时校验必要证据编号；分析配置读取失败时，本轮禁止读取或关联证据。
- 诊断写入遇到数据库锁时自动重试，翻页不再改变阶段概览，系统重启恢复不再误报为人工停止。

> 关联文档不等于保留证据。未保留的证据默认保存 7 天，每个任务最多 200 条。删除任务会清理该任务的证据，包括已保留的证据，但不会删除文档。

## v1.8.0 · 2026-12-19

**系统看门狗安全边界、飞书/Lark 交互式卡片远程审批、邮箱标签与站点注册防重复、全量切换 Camoucat 浏览器内核、动态思考强度选择、小屏预览实时同步与全局桌面/移动端 UI 升级**

> **升级提示**：本版本包含沙盒基础镜像与浏览器运行时升级（`camoucat>=0.5.12`），需在宿主机执行 `git pull && docker compose up -d --build` 重建镜像；启动后会自动将 `data/` 下已有的旧浏览器缓存零拷贝迁移至 `data/camoucat_cache`，无需重复下载。

### 新增

- **系统看门狗安全边界（[host/watchdog/](host/watchdog/)、[frontend/src/settings/WatchdogTab.tsx](frontend/src/settings/WatchdogTab.tsx)）**：
  - 全链路覆盖出站敏感值占位与精确目标还原绑定、图像 data-URI 载荷边界分离扫描、所有外部工具输出统一入站来源隔离标记、基于页面上下文/表单字段/动作类型的支付与安全配置门禁，以及带降级状态显式感知的专用审计账本。
  - 与 Anthropic 签名思考块（`thinking_blocks`）全链路协同：编排层与网关层采用一致检测口径，在写入消息历史与执行工具前完成策略校验，避免策略冲突时破坏签名校验或残留异常会话历史。
- **飞书 / Lark 自建应用交互式卡片与长连接远程审批（[host/feishu_app.py](host/feishu_app.py)、[host/remote_approval.py](host/remote_approval.py)、[host/notifications.py](host/notifications.py)、[frontend/src/settings/NotificationsTab.tsx](frontend/src/settings/NotificationsTab.tsx)）**：
  - 支持飞书 / Lark 自建应用 WebSocket 长连接与交互式审批卡片，可在聊天窗口直接审批单次高风险授权、选择多选/单选人工介入项或提交验证码；支持成员白名单校验、群聊禁用匿名网页审批入口、参数错误原卡片保留重试以及旧版 `websockets` 参数兼容。
  - 统一桌面端、移动端网页与飞书卡片的风险说明、目标与授权范围展示，并将运行时临时敏感值一并纳入外部通知脱敏源；切换飞书 App ID 或区域时自动清理旧回调凭据并同步前端状态。
- **邮箱自定义标签与站点注册防重复状态机（[host/mail_site_usage.py](host/mail_site_usage.py)、[host/maildesk_bridge.py](host/maildesk_bridge.py)、[host/state_db.py](host/state_db.py)、[frontend/src/mail/MailTagsAndUsage.tsx](frontend/src/mail/MailTagsAndUsage.tsx)）**：
  - 新增多标签管理（创建、重命名、删除、批量打标/移除、按标签筛选），独立于原有备注字段。
  - 新增跨会话/跨进程事务化站点使用记录（`reserved` / `registered` / `unknown` / `failed`），接入 `lease_address`、`/api/mail/lease` 与沙盒脚本 `mail/report-usage` 桥接：本地池优先分配、自动创建与指定邮箱均强制唯一性、两阶段所有权核验防并发误删、`registered` 终态仅允许操作员显式更正并记入审计、同步接入加密备份与合并冲突明细。
- **动态模型思考强度选择（[host/llm_gateway.py](host/llm_gateway.py)、[host/backup_manager.py](host/backup_manager.py)、[frontend/src/settings/ProvidersTab.tsx](frontend/src/settings/ProvidersTab.tsx)）**：
  - 从供应商模型元数据动态识别支持的思考强度列表（`reasoning_efforts`），在模型配置中按需选择并透传至对应协议，同步纳入加密备份导出、恢复与内容哈希校验。

### 优化与修复

- **全仓库彻底切换至 Camoucat 浏览器内核（[host/camoucat_provisioner.py](host/camoucat_provisioner.py)、[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[compose.yaml](compose.yaml)、[docker/Dockerfile.sandbox](docker/Dockerfile.sandbox)）**：
  - 全面适配 `camoucat>=0.5.12` 与 `camoucore` 指纹模型预热，统一路由 `/api/system/camoucat/*`、数据卷 `./data/camoucat_cache`、模块名、测试、静态 Demo 与中英文文档；内置一次性旧浏览器缓存零拷贝自动迁移与跨版本自动锁定。
- **浏览器小屏预览与 noVNC 实时画面同步升级（[frontend/src/chat/MiniBrowserCard.tsx](frontend/src/chat/MiniBrowserCard.tsx)、[frontend/src/stage/StageDrawer.tsx](frontend/src/stage/StageDrawer.tsx)、[frontend/src/stage/LiveDesktop.tsx](frontend/src/stage/LiveDesktop.tsx)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/app.py](host/app.py)）**：
  - 后端预览缩略帧提质至 `quality=62` 并引入 SHA-1 帧内容去重（画面与 URL 未变时不重复推帧下载），真实会话开机后即时抓取首帧。
  - 小屏预览卡片升级为双缓冲无闪烁换帧（跨会话隔离）、`16:10` 清晰视窗与自适应实时自动同步（滚出视口、隐藏标签页或打开 noVNC 抽屉时自动暂停，关闭 noVNC 后瞬时回刷）。
  - 实时画面抽屉接入事件流生命周期实时同步、工具栏实时 VNC 连接状态灯、动态最新 URL 展示与一键重连；`/novnc/viewer.html` 支持有界渐进快速重连（`500ms → 5s`）与前台自动恢复。
- **全局桌面与移动端 UI 统一与细节优化（[frontend/src/styles/tokens.css](frontend/src/styles/tokens.css)、[frontend/src/components/ui/primitives.tsx](frontend/src/components/ui/primitives.tsx)、[frontend/src/components/ui/Dialog.tsx](frontend/src/components/ui/Dialog.tsx)）**：
  - 统一深浅主题、下拉框、输入框、按钮、弹窗及表格样式，完善 `390×844` 移动端窄屏兼容（零横向溢出），优化模型配置中的辅助能力标签交互与审计日志中文映射。

### 测试

- 新增 `tests/test_watchdog.py`、`tests/test_feishu_app.py`、`tests/test_mail_tags_and_site_usage.py`、`tests/test_hitl_notification_privacy.py`、`tests/test_review_regressions.py` 及前端 Vitest 用例；全量后端 **778 项 `pytest`**、前端 **30 项 Vitest**、TypeScript/Vite/Demo 构建、多轮独立安全复审（0 issues）及真机桌面/移动端 E2E 回归全部通过。

## v1.7.6 · 2026-12-19

**九大工作台核心能力升级、模型真实上下文窗口识别、事务化端到端加密备份恢复与前端按需加载分包优化**

### 新增

- **源码管理全生命周期工程化闭环（[host/source_runner.py](host/source_runner.py)、[host/source_params.py](host/source_params.py)、[host/state_db.py](host/state_db.py)、[frontend/src/sources/SourcesView.tsx](frontend/src/sources/SourcesView.tsx)）**：
  - 沙盒运行时桥接新增会话级最小权限保险库读取（`jh.get_credential`，仅限显式授权条目且实时日志自动脱敏）、凭据沉淀（`jh.save_credential`，支持审批提案或授权直存）与结构化产出上报（`jh.emit_output`，一键导出 JSON / CSV）。
  - 支持定时 Cron 周期调度（`schedule_params` 静态密文存储，列表接口严格剥离防泄露）、自动保存 `source_revisions` 历史快照（支持行级代码 Diff 与一键回滚）、AI 提案 `source_id` 原地版本升级以及报错日志一键「交给 AI 诊断修复」。
- **持久化加密浏览器环境档案与网络协议检索（[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[sandbox/server.py](sandbox/server.py)、[frontend/src/stage/StageDrawer.tsx](frontend/src/stage/StageDrawer.tsx)）**：
  - 新增 `browser_profiles` 加密存储 Cookie 与 `localStorage`，支持跨任务一键挂载免重复登录及实时画面顶栏一键归档当前登录态。
  - 新增 `browser_search_network` 网络抓包检索工具，支持按 URL / 状态码 / Header / 响应体关键字定位请求、追踪动态 Token 首次签发响应并直接导出 `curl` 与 `requests` 协议代码模板。
- **站点历史经验自动挂载与出口风控画像（[host/state_db.py](host/state_db.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[frontend/src/chat/Thread.tsx](frontend/src/chat/Thread.tsx)、[frontend/src/settings/ProxiesTab.tsx](frontend/src/settings/ProxiesTab.tsx)）**：
  - 新任务识别出目标域名时非侵入式自动挂载历史研究文档摘要与凭据统计（`Site Memory`），对话顶部胶囊支持一键查看或单轮退订。
  - 新增 `site_resource_stats` 记录代理节点与邮箱在各站点的成功/拦截频次，对连续触发 `403` / 验证码的出口自动执行站点级指数退避冷却与选路降权。
- **移动端远程快捷审批与端到端加密备份恢复（[host/remote_approval.py](host/remote_approval.py)、[host/backup_manager.py](host/backup_manager.py)、[frontend/src/settings/NotificationsTab.tsx](frontend/src/settings/NotificationsTab.tsx)、[frontend/src/settings/AccountTab.tsx](frontend/src/settings/AccountTab.tsx)）**：
  - 通知渠道支持附带 HMAC 绑定、一次性消费、严格 CSP 无会话泄漏的移动端远程审批链接（`/remote-action/{token}`），手机端可直接填写验证码、选择交互项或审批单次引用授权。
  - 新增零第三方依赖 `jhbak1:`（PBKDF2-HMAC-SHA256 + Encrypt-then-MAC）整站跨 `vault.key` 加密备份导出与恢复：导出端与导入端统一执行 `32 MiB / 64 MiB` 容量上限与往返可恢复性自检；恢复端采用独立临时 SQLite 数据库校验切换、恢复前快照保留与异常自动原子回滚；覆盖模式 100% 保留原始记录 ID，合并模式按原始 ID + 规范内容哈希幂等去重、保留同标题差异双版本并同步重映射悬空聊天引用、提案与执行记录。
- **轻量辅助模型路由与会话实时预算调控（[host/budget.py](host/budget.py)、[frontend/src/chat/TokenUsagePill.tsx](frontend/src/chat/TokenUsagePill.tsx)、[frontend/src/settings/ProvidersTab.tsx](frontend/src/settings/ProvidersTab.tsx)）**：
  - 供应商支持标记 `is_utility` 轻量辅助模型，自动接管上下文摘要压缩与标题归纳以节省旗舰模型成本；`TokenUsagePill` 浮层支持运行中实时调整单会话步数、Token 与美元费用护栏上限。

### 优化与修复

- **修复模型上下文窗口默认回退 128K 问题（[host/llm_gateway.py](host/llm_gateway.py)、[host/budget.py](host/budget.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)）**：
  - 扩展 OpenAI GPT-5.x / o3 / o4、Claude 4.x、Gemini 2.5/3.x、DeepSeek、Qwen3、Kimi、GLM、Grok 等主流模型及 `:1m` / `-256k` 后缀的真实上下文窗口映射，从上游 `/models` 动态解析上下文长度并在配置页支持自定义覆盖与实测下界校准。
- **前端按需加载分包与构建清洁优化（[frontend/src/App.tsx](frontend/src/App.tsx)、[frontend/src/main.tsx](frontend/src/main.tsx)、[frontend/vite.config.ts](frontend/vite.config.ts)）**：
  - 将低频二级视图、实时画面抽屉与命令面板升级为 `lazyRetry` 按需加载，配合 `LazyErrorBoundary` 与 `vite:preloadError` 热更新重载保护，前端主包由 `1,118 KB` 降至 `465 KB`，消除构建体积与空白字符告警。

### 测试

- 新增 `tests/test_capabilities_upgrade.py` 全链路回归套件（覆盖备份写入失败回滚、同名异文合并保留、历史引用同步、远程一次性审批防混淆代理及上下文窗口校准），后端全量 693 项 `pytest`、前端 25 项 Vitest、双通道独立代码审查（0 issues）及实时浏览器 E2E 全部通过。

## v1.7.5 · 2026-12-18

**对话上下文自动/手动压缩与超限自愈、系统通知统一顶部展示、前端事件 Store 统一架构与全局搜索/审批 Diff 升级，以及社区 PR #1–#8 全面安全加固合入**

### 新增

- **非破坏性对话上下文自动压缩、超限自愈与一键手动压缩（[host/context_compactor.py](host/context_compactor.py)、[host/state_db.py](host/state_db.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/app.py](host/app.py)）**：
  - 新增 CJK 感知 Token 估算引擎（计入工具入参、推理、图像附件及 System Prompt + 工具声明固定开销）、原子工具调用组切分（保护并行 `tool_calls`/`tool` 对不割裂、防御性过滤孤儿 `tool` 消息）、安全协议交接摘要拼装（含当前工作流计划与检查点、防提示注入边界及零模型确定性兜底摘要）以及跨 OpenAI / Anthropic（含 HTTP 413）/ Gemini 的上下文超限错误识别。
  - `agent_runs` 新增 `compaction_json` 列与自动迁移，完整历史消息零损保留；提供原子 `commit_run_compaction` 防并发覆盖与删除态复活，并纳入保险库密文清理流程。
  - 支持单轮上下文占用达阈值（实测 ≥80% / 估算 ≥78%，含 55% 迟滞回落与小窗口防抖）自动压缩、捕获上下文超限时一次强力压缩自愈重试，以及 `POST /api/agent/runs/{run_id}/compact` 手动一键压缩接口。
  - 前端在会话流顶部展示可折叠「上下文压缩摘要横幅」，并在 **Token 用量浮层**、右侧检查器 **「用量」页签** 与 **`⌘K` 命令面板**（「压缩当前会话上下文」）提供一键压缩入口。
- **系统通知统一顶部居中展示（[frontend/src/components/Toast.tsx](frontend/src/components/Toast.tsx)、[frontend/src/styles/tokens.css](frontend/src/styles/tokens.css)）**：
  - 所有系统 Toast 通知与 WebSocket 重连横幅通过 Portal 统一展示于视口顶部居中安全区，保持无障碍实时播报、支持减弱动效，全程 `pointer-events-none` 不遮挡顶栏操作。
- **工作台体验与前端架构升级（[frontend/src/stores/events/](frontend/src/stores/events/)、[frontend/src/shell/CommandPalette.tsx](frontend/src/shell/CommandPalette.tsx)）**：
  - 前端事件 Store 拆分为 `types` / `parsers` / `reducer` / `replay` 模块并统一实时流与历史回放归约口径；接入 Vitest 单元测试至 GitHub Actions CI。
  - 升级计划真实完成度口径与交付物卡片、全局 `⌘K` 会话跨轮检索、以及审批弹窗实时 Diff 预览。
- **社区贡献 PR #1–#8 审查加固合入（感谢 @waw666waw666）**：
  - **PR #1**：Camoucat 浏览器镜像下载支持 HTTP Range 断点续传与断流重试（加固 Range 校验、防截断与原子落盘）。
  - **PR #2**：兼容 `api.wdmail.top` 等 HTML 形态 iCloud 转发取件链接（加固线性 HTML 解析与取件安全边界）。
  - **PR #3**：全站自定义 Select / Checkbox、主题细滚动条与浅色主题主按钮对比度统一（加固 IME / ARIA / Tab / 禁用态与焦点对比度）。
  - **PR #4**：实时画面分屏支持拖拽调宽与 `@container` 窄列防挤压布局（加固叠层层级、外部点击、Lightbox Portal 与无障碍清理）。
  - **PR #5**：单模型供应商支持多 Key 轮询故障切换、429 欠费归一化长冷却与健康度展示（加固多 Key 密文存储、防外泄与轮询策略）。
  - **PR #6**：代理池支持按实测 `exit_ip` 一键去重保留最优节点（加固租约保护与 SQLite 原子事务）。
  - **PR #7**：对话输入栏新增实时 Token 与上下文占用胶囊（加固外部点击、非负校验、容器查询与多语言切换）。
  - **PR #8**：对话输入栏支持运行中排队（Queue）/ 插话（Steer）直出双按钮及待注入插话一键撤回与编辑（加固引用延迟授权、防僵尸插话、队列附件恢复与自动派发边界）。

### 测试

- 新增 `tests/test_context_compaction.py` 与前端 Vitest 回归套件（[events.parity.test.ts](frontend/src/__tests__/events.parity.test.ts) 等），后端全量 680 项 `pytest`、前端 24 项 Vitest、Ruff 静态检查、双路独立代码审查（0 issues）及实时浏览器 E2E 全部通过。

## v1.7.4 · 2026-12-18

**工作台结构化多步骤工作流规划引擎、工具 DAG 跨工具依赖与波次调度、策略停滞检测及前端交互式计划卡片全面升级**

### 新增

- **结构化多步骤工作流计划引擎与持久化（[host/workflow_plan.py](host/workflow_plan.py)、[host/state_db.py](host/state_db.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)、[host/app.py](host/app.py)）**：
  - 新增 `task_plan` 工具与标准化计划引擎：支持全量声明与增量推进步骤状态（`pending` / `in_progress` / `completed` / `blocked` / `skipped`）、步骤依赖自动去环、大小写不敏感 ID 去重与 16KB 体积保护，并从 `task_checkpoint` 自动归纳计划（不覆盖显式计划）。
  - 为 `agent_runs` 增加 `plan_json` 持久化列与自动迁移，纳入保险库密钥自动脱敏与清理（`scrub_vault_secrets_from_runs`）；中断/重启恢复时自动带入未完成工作流计划，长程上下文压缩（`_fit_context`）时保护最新有效的 `task_plan` / `task_checkpoint` / `task_validate` 工具输出。
  - 新增操作员交互接口 `POST /api/agent/runs/{run_id}/plan/action`：支持对任意计划步骤一键**聚焦 / 继续此步 / 重试 / 跳过**；运行中与等待人工态自动向任务排队注入纠偏指令并即时返回 `steer_id`/`steer_content`，空闲态可直接从此步续跑。
- **前端对话计划卡片与检查器「计划 / 执行」视图升级（[frontend/src/chat/WorkflowPlanCard.tsx](frontend/src/chat/WorkflowPlanCard.tsx)、[frontend/src/chat/TurnCard.tsx](frontend/src/chat/TurnCard.tsx)、[frontend/src/chat/ChatInspector.tsx](frontend/src/chat/ChatInspector.tsx)、[frontend/src/stores/events.ts](frontend/src/stores/events.ts)、[frontend/src/i18n/en.ts](frontend/src/i18n/en.ts)）**：
  - 对话流内嵌安静折叠式 `WorkflowPlanCard`：折叠态展示当前步骤、进度条与「建议换路」提示，展开后可查看目标、版本号、依赖标签、策略停滞建议，并一键执行步骤干预操作。
  - 检查器「计划」页签聚合展示策略停滞提示、交互式工作流计划、证据核验报告（点击「查看调用」可自动补载更早历史轮次并定位高亮目标工具调用）与最近工具 DAG 调度波次；「执行」页签展示波次、并行与依赖/互斥排队标记；完整补齐中英文词条与实时切换。

### 优化与修复

- **工具 DAG 跨工具依赖与波次调度升级（[host/tool_dag.py](host/tool_dag.py)、[host/app.py](host/app.py)）**：
  - 自动推导 `sandbox_fs` / `source_propose_code` / `protocol_http_request(save_to_path)` 与 `sandbox_run_python` 之间的规范化路径读写依赖，以及 `browser_export_artifacts` / 文件产物到 `rea_*`（含目录前缀与嵌套参数）的依赖边；`sandbox_run_python(use_active_proxy=True)` 与同 `browser_id` 代理槽位串行。
  - 为密钥/文档引用审批工具增加互斥排队键（避免同批次并发弹框且单条拒绝不误取消后续授权），并在 `preview_edges` 中计算并行执行波次 `wave`；历史分片加载全链路保留 `tool_plan` 事件。
- **策略停滞守卫升级（[host/failure_guard.py](host/failure_guard.py)）**：
  - 新增同工具变参连续失败（阈值 4）与全局跨工具连续失败（阈值 5）的策略停滞检测（带 `window_sec` 过期与节流冷却），按工具类别给出结构化换路建议并推送 `workflow_stall` 事件；记账工具成功不误清真实执行停滞状态，前后端清除规则保持一致。

### 测试

- 新增 `tests/test_workflow_planning.py`（14 组计划引擎、跨工具 DAG、策略停滞、压缩保护、脱敏持久化与步骤干预 API 回归测试），完成 3 轮前后端代码审查（0 issues）、全量 `pytest`（640 passed）及真实浏览器端到端 UI 验收。

## v1.7.3 · 2026-12-17

**单浏览器实例默认复用与原生多标签页管理、VNC / WebSocket 全链路低延迟传输与画质切换，以及前端流式渲染与重绘性能全面优化**

### 新增

- **单浏览器实例默认复用与原生多标签页管理（[sandbox/camoucat_driver.py](sandbox/camoucat_driver.py)、[sandbox/server.py](sandbox/server.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)）**：
  - `browser_open_session` 与 `/api/browser/start` 默认 `reset=False`：当当前会话的 Camoucat 浏览器已在运行且代理/地理配置兼容时直接复用现有实例，保留所有已打开标签页、Cookie 与登录态，不再因跨站取数重建浏览器；仅在显式传 `reset=True` 或代理/地理环境变更时重建。
  - 新增原生多标签页工具与端点：`browser_new_tab`（支持前/后台打开）、`browser_list_tabs`、`browser_switch_tab`、`browser_close_tab`，并为 `browser_goto` 增加 `new_tab` 与 `tab_id` 参数；自动监听弹窗新标签页，保护最后一个标签页不被误关，同步接入 `host/tool_dag.py` 资源串行锁与前端工具胶囊展示。
- **noVNC 实时画面三档画质即时切换（[host/app.py](host/app.py)、[frontend/src/stage/LiveDesktop.tsx](frontend/src/stage/LiveDesktop.tsx)、[frontend/src/stage/StageDrawer.tsx](frontend/src/stage/StageDrawer.tsx)）**：
  - 将原先写死的近无损档位（`qualityLevel=9 / compressionLevel=2`）升级为 **流畅（4/1）**、**均衡（6/1，默认）**、**高清（8/2）** 三档预设，实时画面工具栏一键切换并通过 `postMessage` 动态下发 RFB `SetEncodings` 即时生效，无需断开重连，偏好持久化至本地存储。

### 优化与修复

- **实时画面传输链路低延迟优化（[docker/run-service.sh](docker/run-service.sh)、[docker/sandbox-pid1.py](docker/sandbox-pid1.py)、[docker/entrypoint-sandbox.sh](docker/entrypoint-sandbox.sh)、[sandbox/server.py](sandbox/server.py)、[gateway/app.py](gateway/app.py)、[host/app.py](host/app.py)）**：
  - 全链路三个容器统一禁用 `uvicorn` 的 `--ws-per-message-deflate` 并在 `gateway`/`host` WebSocket 代理显式设置 `compression=None, max_queue=64`，消除 Tight/JPEG 画面帧在多跳之间被重复 zlib 压缩/解压的 CPU 与延迟损耗。
  - 在 `sandbox` 本地 VNC TCP 桥接启用 `TCP_NODELAY` 并将读缓冲提至 256 KiB；调优 `x11vnc` 为低延迟参数（`-wait 5 -defer 5 -nonap -nobell -nodpms -noscr -nowf -nowcr`）；在 Camoucat 内关闭 Firefox 内部软件平滑滚动与壳层动画（不触碰对外反爬指纹）。
  - `host` 与 `gateway` 复用长连接 `httpx.AsyncClient`（显式 `trust_env=False` 与完整生命周期重入管理），为非 HTML 的 `/novnc/*` 静态模块返回 `Cache-Control: private, max-age=3600`，二次打开实时画面秒开；标签页隐藏时暂停 `StageDrawer` 状态轮询。
- **前端流式对话批量渲染与重绘隔离（[frontend/src/stores/events.ts](frontend/src/stores/events.ts)、[frontend/src/main.tsx](frontend/src/main.tsx)、[frontend/src/chat/TurnCard.tsx](frontend/src/chat/TurnCard.tsx)、[frontend/src/chat/Composer.tsx](frontend/src/chat/Composer.tsx)、[frontend/src/chat/ProcessTimeline.tsx](frontend/src/chat/ProcessTimeline.tsx)、[frontend/src/chat/markdown.tsx](frontend/src/chat/markdown.tsx)、[frontend/src/shell/Topbar.tsx](frontend/src/shell/Topbar.tsx)、[frontend/src/chat/RunElapsed.tsx](frontend/src/chat/RunElapsed.tsx)）**：
  - 将高频 `assistant_delta` / `reasoning_delta` 合并至 `requestAnimationFrame`（后台 50ms 兜底）按帧提交，并与 `replay`/`reset`/非增量事件生命周期严格同步，跳过临时 delta 写入全局去重表消除长会话内存增长。
  - Store 改为按需写时复制，收窄 `Composer`、`Topbar`、`RunElapsed` 与 `TurnCard` 订阅范围，记忆化 `TurnCard` / `StepItem`（内置 `useLocale()` 保证中英文实时切换同步刷新）并静态提升 `Markdown` 配置。
- **多标签页安全与并发加固**：
  - 将浏览器敏感输入污点与 CVV 脱敏升级为按标签页（`tab_id`）粒度隔离，并在 `screenshot()`/`snapshot()` `await` 前锁定 `page_tid`，防止跨标签页操作或刷新误清敏感页保护；加固 `viewer.html` 的原型查找与 `postMessage` 源校验；修复 `_require_page` 启动竞态、手动开机槽位提前释放、直连/代理模式切换及 `close_tab` 超时异常处理。

### 测试

- 新增 `tests/test_browser_reuse_and_tabs.py`（单实例复用、多标签页、按标签页污点与 CVV 隔离、直连/代理切换与并发启动竞态回归测试）与 `tests/test_smoothness_optimizations.py`（低延迟传输参数、反爬指纹保护、画质预设加固与多生命周期静态资源缓存测试），全量 626 项测试通过。

## v1.7.2 · 2026-12-17

**iCloud 隐藏邮箱魔法链接提取与发件人匹配修复、原生 IMAP `X-iCloud-HME` 加固及上游模型网关 Cloudflare HTTP 52x 自动重试与诊断优化**

### 修复

- **iCloud 魔法链接提取全链路兼容（[host/maildesk_bridge.py](host/maildesk_bridge.py)）**：
  - `_fetch_icloud_pickup_or_prime` 新增消费 `icloud-prime` 返回的 `html` / `body_html` / `html_body` 及 `links` / `verification_links` 字段（严格校验仅放行 `http://` / `https://` 且无控制字符），同步向 `/api/inbox` 补传 `folder=all` 覆盖收件箱与垃圾箱，兼容 ISO-8601 与 RFC-2822 时间格式，并将超时阈值提至 30s 且记录明确中文错误与账号 `last_error`。
  - 重构 `extract_verification_artifacts`：优先提取真实 `<a ... href="...">` 属性（避开 `data-href`），扩展 `signin`/`login`/`ticket`/`emaillink`/`action`/`callback` 等魔法链接特征词并实行四级排序，确保登录魔法链接稳定排在追踪像素与页脚链接之前；MIME 多段邮件同时扫描 `text/html` 与 `text/plain` 而不重复 `sanitized_body`。
  - 修复 Apple 隐藏邮箱（Hide My Email）改写发件人导致 `sender_keyword` 误杀：自动将 `noreply_at_chat_sakana_ai_xxx@icloud.com` 还原为 `noreply@chat.sakana.ai` 参与匹配。
  - 加固原生 `icloud_imap` 别名检索与收件人校验：优先发起服务端 `UID SEARCH SINCE ... OR (TO ...) (HEADER X-iCloud-HME ...)`（未命中再回退扫描），并补齐 `X-iCloud-HME`、`X-Apple-HME`、`Envelope-To`、`X-Forwarded-To`、`Original-Recipient` 及 `Received` 严格地址边界匹配。
- **上游 LLM 网关 Cloudflare HTTP 52x / 408 自动重试与诊断优化（[host/llm_gateway.py](host/llm_gateway.py)、[host/agent_orchestrator.py](host/agent_orchestrator.py)）**：
  - `_RETRYABLE_STATUS` 新增 `408` 及 Cloudflare 源站/超时错误 `520`–`524`，流式与非流式请求在首字节返回前遇到 524 自动退避重试，降低偶发超时对长任务的中断。
  - 新增 `_summarize_http_error_body` 清洗 Cloudflare/Nginx HTML 错误页，提取 `<title>` 与 `CF Ray ID` 摘要替代大段 `<!DOCTYPE html>` 源码；JSON/纯文本报错原样保留。
  - 新增 `HTTP 524` / `HTTP 52x` 专属中文故障提示，准确区分 Cloudflare 100 秒源站首字节超时与本地网络异常。

### 测试

- 新增 `tests/test_icloud_mail_magic_links.py`（9 组 iCloud 魔法链接、HME 发件人匹配、pickup/inbox 消费及 IMAP HME 检索测试）与 `tests/test_llm_gateway_retry.py`（3 组 Cloudflare 524 重试、HTML 摘要与提示测试）。

## v1.7.1 · 2026-12-17

**源码管理与一键沙盒执行（动态参数识别 + 实时流式日志 + 默认系统代理/邮箱）、单文件整稿交付、严格按需写入门禁及微软邮箱多 Scope 自适应修复**

### 新增

- **源码管理全栈模块（`source_scripts` / `source_executions` / `source_code` 审批）**：
  - 新增「源码管理」独立页面（`SourcesView`）与完整 CRUD / 审批入库闭环：AI 交付源代码通过 `source_propose_code` 提交待审核提案，批准后自动入库「源码管理」；首页升级为「知识与源码」总览卡片，审计日志新增 `source` 与 `source_exec` 分类。
  - 新增纯标准库零执行静态参数解析引擎 `host/source_params.py`：自动解析 Python `argparse`、`click`、环境变量（`os.getenv`/`os.environ`）与通用 `# @param` 注释，动态生成类型化表单（整数、浮点、布尔开关、枚举下拉、多值数组、敏感密码脱敏框与位置参数），保存与编辑时实时反馈识别结果。
  - 新增一键沙盒执行与实时流式日志引擎 `host/source_runner.py`：在容器本地 `/tmp/jh_source_exec` 隔离目录 + Linux Landlock 写限制 + `PR_SET_DUMPABLE=0` 下执行 Python / Bash 脚本，经 `proxy-gateway` NDJSON 流实时推送至 WebSocket 暗色终端，支持在线停止、跨 chunk 敏感参数脱敏与执行历史留存。
- **默认接入系统代理池与系统邮箱池（最小权限运行时桥接）**：
  - 源码执行默认开启 `use_proxy=true` 与 `use_mail=true`，自动预占并回收系统代理网关槽位（与 Agent 会话及批量测活并发防冲突），自动注入 `HTTP(S)_PROXY` 及零依赖辅助模块 `jinghong_runtime`（`get_proxy` / `rotate_proxy` / `lease_email` / `wait_verification` / `generate_identity`）。
  - 桥接网关 `/internal/exec-bridge/{action}` 实施严格白名单、单次执行 30 邮箱租用并发上限、通道/域名锁定与仅允许查询本次租用邮箱新验证码的时间窗防越权。

### 修复与安全加固

- **微软邮箱 OAuth2 精确 Scope 匹配修复（兼容 `Mail.ReadWrite` / 自定义 Scope）**：
  - 修复原 `Mail.Read` 硬编码导致仅授权 `Mail.ReadWrite` 的微软账号换取令牌被拒并误标 `invalid` 的问题；
  - 新增按账号自适应探测与持久化（优先已记住/导入 `oauth_scope` → `Mail.Read` → `Mail.ReadWrite` → 省略 `scope` 沿用原始授权 → `Mail.ReadBasic`），校验返回 `scope` 为 Graph 读信权限、区分 scope 不匹配与真正令牌失效（`AADSTS70008*` 等），并增加按邮箱串行刷新锁防并发撞坏轮换令牌。
- **单文件整稿交付（彻底消除同一脚本被拆成两份提案）**：
  - 扩展 `sandbox_fs(append=True)` 与 `source_propose_code(sandbox_path=...)` 宿主机直读能力，支持 AI 在沙盒写完整脚本并实测后一次性整文件交付，不再因 `max_tokens` 被迫拆分成多篇文档；
  - `source_propose_code(append_code=True)` 与 `document_propose_archive(append_body=True)` 支持原地追加合并与合并后敏感扫描，并自动拦截同会话内重复拆分的 `part2 / 下篇 / 第二部分` 提案。
- **严格「非人为要求不得主动写入」门禁**：
  - 在系统提示词、截断重试提示、工具定义及运行时意图守卫 `_operator_requested_write()` 四层强制约束：非操作员明确要求写入/保存/交付/归档文档或源码时，禁止主动提交写入提案，并防御只读查询误触发、否定/撤回语句及上传附件文本注入。
- **沙盒进程与令牌边界加固**：
  - 新增非转储 PID-1 守护进程 `docker/sandbox-pid1.py`，通过一次性匿名管道 FD 投递 `SANDBOX_RPC_TOKEN` 与 `JINGHONG_EXEC_TOKEN`（不在环境变量及 `/proc/*/environ` 中暴露），将 `work_dir` 移出 `PYTHONPATH` 防止标准库同名劫持，`sandbox` RPC 在 Docker 内仅放行 `proxy-gateway` 来源 IP（拒绝一切回环与本机访问）。

> 提示：本版本更新了 `compose.yaml` 与 `docker/Dockerfile.sandbox`（新增非转储 PID-1 守护进程与内部桥接路由），请执行 `git pull && docker compose up -d --build` 重建容器镜像以完整启用源码管理与一键执行能力。

## v1.7.0 · 2026-12-16

**会话多模态上传、银行卡保险库与 CVV 独立审批、浏览器全链路资源回收、自适应人机卡片与 IP 随机身份地址生成**

### 新增

- **会话图片与文件上传（支持 4 协议多模态透传）**：
  - 新增纯标准库上传存储引擎 `host/chat_uploads.py` 及 `/api/agent/uploads` 流式上传/下载/草稿删除接口（零新增依赖），输入框上传按钮采用简洁 `+` 图标，支持点击上传、拖拽上传、剪贴板截图/文件粘贴、上传预览芯片、消息气泡缩略图、点击大图灯箱（支持 `Esc` 关闭与下载）及文件下载胶囊；
  - 严格魔数校验 `PNG/JPEG/GIF/WebP` 栅格图（SVG/HTML 强制降级为附件下载并附 `nosniff` + `CSP sandbox` 防 XSS），读取端二次校验魔数、文件名净化与 symlink 逃逸拦截，保护沙盒到 Host 信任边界；支持会话删除连带清理与 24h 过期未绑定草稿自动回收；
  - 扩展 OpenAI Chat / OpenAI Responses / Anthropic / Gemini 全 4 种协议多模态图片输入（仅请求前瞬态注入最近 3 轮，不膨胀 SQLite），主模型不支持视觉时自动降级调用辅助视觉模型解析或回退沙盒路径提示。
- **保险库新增银行卡类别（`bank_card`）与工作流独立 CVV 高敏感审批（`vault_card_cvv`）**：
  - 新增纯标准库银行卡模块 `host/bank_card.py` 及 `vault_entries.meta_json` 非敏元数据列：卡号（12–19 位，支持 Visa/Mastercard/Amex/UnionPay/JCB/Discover 识别）与 CVV（3–4 位）全程加密落盘，列表与审核页默认展示 **脱敏卡号（如 `4242 •••• •••• 4242`）**、**明文有效日期（`MM/YY`）** 与 **隐藏 CVV（`•••`）**；
  - 支持仅修改有效日期或单字段的部分编辑、按后四位/卡组织/有效期检索、分字段最小暴露盲复制（复制卡号不下发 CVV，复制 CVV 不下发卡号，损坏密文 fail-closed）、二次确认 8 秒临时明文查看与「立即锁定」即时隐藏；
  - 工作流层面：`vault_reference` 对银行卡仅签发脱敏卡号句柄与明文有效日期，绝不暴露 CVV；新增专用工具 `vault_card_cvv`，每次获取 CVV 均强制暂停工作流弹出高敏感独立审批卡片（忽略预选引用且禁止本会话免审，强制单次生效），批准后签发一次性占位句柄并写入 `vault/card_cvv` 审计；同步加固受控提交字段白名单、页面/协议响应 CVV 与 PAN 回显清洗（含 JSON 整数/键名）及沙盒快照敏感输入框掩码。
- **自适应人机交互卡片（HITL）**：
  - 扩展 `browser_wait_for_human` 结构化协议与智能语义推断，根据问题自动渲染 6 类交互卡片：单选（`choice`）+「其他（自定义输入）」、多选（`multi_choice`）+「其他（自定义输入）」、确认/取消（`confirm`）、自由文本与密文口令（`input` + `secret` 明文切换及事件/工具预览 `***` 脱敏）、4–8 位验证码（`otp`，支持粘贴与系统自动填充）、以及实时浏览器接管（`browser` + noVNC 入口）。
- **基于出口 IP 的随机身份与地址生成工具（`identity_generate`）**：
  - 新增 `host/identity_gen.py`，自动读取当前代理出口 IP 的国家与城市（未分配槽位时按需探测并复用，与 `proxy_allocate_slot` 在工具 DAG 中自动串行），生成当地真实的 ASCII 拉丁姓名与本地原生姓名、规则可控的随机用户名、严格 18–30 岁（默认，含闰日与跨时区 1 天边界缓冲）多格式出生日期，以及覆盖 47 个国家/地区的真实城市、省/州、街道与邮编格式地址。

### 优化

- **浏览器关闭后的网络 / 内存 / 磁盘 / 进程全链路资源回收**：
  - **代理网关（`gateway`）**：槽位引入 `generation` 代际与活跃连接追踪，释放或切换槽位时主动关闭残留 TCP 隧道并返回 `closed_connections`，中继增加 300s 读超时与建连期代际二次校验；
  - **沙盒运行时（`sandbox`）**：优化 Firefox 低膨胀 prefs（禁磁盘缓存/telemetry/safebrowsing、限内存缓存 64MB），关闭浏览器时逐阶段超时清理、按专属 `DISPLAY` 清扫孤儿 Camoucat/Firefox 子进程与僵尸进程、释放 HAR 内存收集器并清理空抓包目录、验证码临时目录（保护同会话兄弟标签页）及 `/tmp` 孤儿配置目录，新增后台空闲浏览器定时回收（默认 `1800s`，`SANDBOX_BROWSER_IDLE_TTL_SEC` 可配）；
  - **Host 编排与界面**：新增 `release_browser_resources()` 统一释放未被引用的网关代理槽位并同步清理 `active_slot` 与预览帧，实时画面抽屉新增「关闭浏览器并回收资源」按钮。
- **任务中途停止原因清晰展示**：
  - 后端为全部 8 类中途停止/中断路径（手动停止、预算上限、步数上限、输出 `max_tokens` 截断、模型空回复、服务重启中断、验收未通过及运行期异常）统一写入结构化 `stop_code`、`reason` 与可操作修复建议 `hint`（自动识别 401/403 密钥、429 限流、上下文超窗、网络超时断流等常见错误）；
  - 前端在会话底部渲染清晰的停止原因卡片（含原因分类图标、异常类型标签、具体错误说明与后续建议），并在历史重载与 Demo 停止时一致展示。

> 提示：本版本同步更新了 `sandbox/` 与 `gateway/` 的进程/隧道资源回收及敏感输入框快照掩码能力；运行旧版本的实例在热更新 Web 层后仍可兼容运行，建议执行 `docker compose up -d --build` 重建三容器镜像以启用完整能力。

## v1.6.1 · 2026-12-15

**Cloudflare 域名邮箱三引擎接入、iCloud Prime 内嵌管理台集成与安全加固**

### 新增

- **Cloudflare 域名邮箱引擎（兼容 `dreamhunter2333/cloudflare_temp_email`）**：
  - 新增 `host/cf_temp_email.py` 异步客户端与全套后端管理接口（`/api/mail/domain/providers`、`test`、`create`、`sync` 及账号删除可选 `delete_remote=true`），零新增依赖，邮箱管理正式升级为 Microsoft Graph、iCloud 与 Cloudflare 域名邮箱三引擎；
  - 支持自建 Worker API 连接探测与域名自动发现（含 `randomSubdomainDomains` 能力识别与自动保护）、管理模式自动建号、批量同步既有地址（跨页去重与分页上限兜底）、Catch-All 域名直读与单地址 JWT 3/4 段批量导入；
  - Agent 编排工具 `mail_lease_address` 与 `mail_wait_verification` 新增 `provider="domain"` 及可选 `domain` 后缀过滤，支持 `domain` 按需动态建号与 `any` 池耗尽自动回退建号；
  - 内置严格安全边界：仅允许公网 `https://` 标准端口与无重定向请求、DNS 解析公网 IP 固定绑定（兼容 macOS/Linux TUN 透明代理 Fake-IP 模式）、流式响应字节上限、请求头 ASCII/控制字符校验、错误消息脱敏以及密码 `v1:` 加密落盘与 URL 绑定（改地址禁止复用旧密文）。
- **iCloud Prime 配套管理台内嵌（兼容 `JamesZhaoY/icloud-prime`）**：
  - 在「邮箱管理 → iCloud 隐私邮箱」内集成 `iCloud Prime` 开源配套卡片、服务配置弹窗（`icloud_prime_url` / `icloud_prime_token`）与可折叠内嵌 `<iframe>` 管理台，并支持一键刷新、重新检测与新窗口打开。

### 优化与安全加固

- **iCloud Prime 配置与代理链路加固**：
  - 新增 `normalize_icloud_prime_url()` 与 `validate_icloud_prime_token()`，阻断非法协议、凭据/查询串/锚点、容器侧车主机名及云元数据 IP（含 `169.254.0.0/16`、`100.100.100.200` 等）与数字/十六进制 IP 混淆；
  - `icloud_prime_token` 升级为 `v1:` 加密存储并绑定服务地址（启动时自动迁移既有明文），修改地址时拦截旧令牌外发；代理调用统一采用安全 JSON 对象解析，Docker 回环地址改写改用 `urlsplit` 兼容无端口及 IPv6 `[::1]`，固定取件链接补充同级别 SSRF 防护。
- **前端交互与弹窗焦点修复**：
  - 修复全局 `Dialog` 组件因回调引用变化导致每次按键将焦点跳回首个输入框的问题；
  - 完善域名邮箱与 iCloud Prime 面板的并发请求序保护、连通状态徽章一致性、密文损坏/绑定失配清除入口及 201 项中英文双语与静态 Demo 对齐。

> 提示：本版本无 Docker 镜像层与依赖变更，运行 `v1.5.0`–`v1.6.0` 的实例可直接在「系统设置 → 版本与环境」中一键热更新。

## v1.6.0 · 2026-12-15

**全新沉浸式对话体验、行内审批自动消除、快速任务切换与历史分页，以及预算控制、通知推送、TOTP 2FA 与安全审计**

### 新增

- **沉浸式对话体验、实时迷你浏览器预览与行内审批自动消除**：
  - 全新 780px 宽屏对话画布，右侧执行面板默认收起并支持随时切换；执行步骤时间线精简为「收起 / 展开」，用户消息气泡右对齐，待发送追问改为紧凑贴底停靠条；
  - 新增结合当前会话状态动态更新的「建议下一步」快捷追问芯片（`FollowUpChips`）；
  - 对话流内嵌实时迷你浏览器预览卡片（`MiniBrowserCard`），后端提供有界 JPEG 预览帧缓存及 WebSocket 实时推送（自动隔离密码/敏感输入态，避免敏感画面缓存泄漏）；
  - 聊天框内行内审批卡片（`ProposalCard`）在批准、驳回、已被处理或通过 WebSocket 收到 `proposal_resolved` 后自动消除，保持对话流简洁。
- **快速任务切换与历史会话上拉分页加载**：
  - `GET /api/agent/runs/{run_id}` 新增 `tail_rounds` / `before_msg_index` / `limit_rounds` 轮次分页参数与 `history_window` 元数据（含总工具调用计数与摘要），切换任务优先返回最新 1 轮对话并采用前端缓存秒开；
  - 支持向上滚动、触控/滚轮上拉或点击顶部胶囊按需加载更早历史（像素级滚动位置锚定防止跳动），同时支持 `⌘F` 页内搜索与执行面板一键加载全部历史。
- **成本预算控制（单任务与日累计限额）**：
  - 新增 `host/budget.py` 预算管控模块，支持在「系统设置 → 模型配置」设置单任务费用/Token 上限与每日累计预算，超限时支持告警提醒或自动阻断模型调用；聊天输入区与执行面板实时展示用量与预算进度。
- **Webhook 与 Telegram 任务通知推送**：
  - 新增 `host/notifications.py` 与「系统设置 → 通知推送」面板，支持通用 Webhook（内置公网 URL SSRF 校验与密钥加密落盘）与 Telegram Bot 推送，覆盖任务完成、失败、待人工接管（HITL）、待审批提案与预算告警等事件，并支持一键测试发送。
- **凭据保险库内置 TOTP 二次验证（2FA）**：
  - 新增 `host/totp.py` 与 `vault_totp_code` 编排工具，支持加密保存 Base32 密钥或 `otpauth://` URI；保险库列表实时展示 6 位动态验证码、剩余倒计时与一键复制，Agent 可按需获取一次性验证码而无需接触底层 TOTP 密钥。
- **安全审计日志**：
  - 新增 `GET /api/system/audit-logs` 接口与「系统设置 → 安全审计」页面，支持按事件类型与关键词检索凭据访问、审批流转与系统配置变更记录，全程自动脱敏展示。

### 优化与安全加固

- **历史会话读取与审计日志异步脱敏**：大批量会话历史与审计日志脱敏均下沉至后台线程池批量执行，避免阻塞异步事件循环；前端历史分页合并采用绝对消息索引生成稳定回合 ID，修复分页加载与实时流式事件交错时的状态错位问题。
- **中英文双语与静态 Demo 同步**：新增功能模块与对话交互均完整覆盖中英文双语词条及静态 Demo 路由。

> 提示：本版本无 Docker 镜像层与依赖变更，运行 `v1.5.0`–`v1.5.5` 的实例可直接在「系统设置 → 版本与环境」中一键热更新。

## v1.5.5 · 2026-12-14

**会话引用可视化与直达、审批提案防重与原地修订、凭据提案前置脱敏与同站点提案串行隔离**

### 新增

- **会话内展示引用的文档与密钥并支持点击直达**：
  - 操作员在输入框通过 `@` 或「引用」选中的文档与保险库密钥，会以非敏元数据（标题/标签、站点、脱敏账号标识，不含明文密钥）随 `user_message` 事件及会话历史一并持久化，并直接以蓝/琥珀色胶囊渲染在用户消息气泡顶部（兼容解析旧会话的 `[操作员手动引用]` 块）；
  - Agent 调用 `document_reference` / `vault_reference` 成功后新增 `reference_used` 非敏事件，助手回合自动展示「已引用」标签，且在已完成/停止/异常等任意终态刷新重载时按轮次完整恢复（即使长文档工具结果已被压缩为证据摘要也不丢失）；
  - 新增非敏单条查询接口 `GET /api/vault/entries/{entry_id}`（`reveal=False`），点击会话中的引用胶囊可直接跳转并定位/高亮对应归档文档或保险库条目（条目改站点后仍能按 ID 准确追踪，已删除时弹出明确提示），并同步适配中英文双语与静态 Demo。

### 安全与稳定性修复

- **凭据提案前置强制脱敏**：
  - 在 `assistant_msg` 进入 `run.messages` 前即无条件对 `vault_propose_credential` 调用参数（含 `secret` 与截断 `_raw`）执行脱敏，并同步脱敏截断错误回显 `raw_prefix` 与 DAG 取消回退消息；即使提案因缺少账号等原因失败，明文凭据也绝不会写入 SQLite 会话历史；
  - `GET /api/agent/runs/{run_id}` 读取历史会话时无条件执行脱敏规则，空保险库下同样自动清洗历史遗留提案参数中的明文；
  - `vault_propose_credential` 拒绝空值、占位符（如 `TODO`、`<密码>`）、脱敏掩码及 `{{vault:...}}` 句柄，避免无效草稿进入待审核列表。
- **审批提案精确防重与显式原地修订（`replace_proposal_id`）**：
  - 为 `vault_propose_credential` 与 `document_propose_archive` 新增 `replace_proposal_id` 参数，修订当前会话的待审核提案时原地更新（前端实时同步刷新提案胶囊，跨会话替换将被拒绝）；
  - 收紧自动去重边界：文档与凭据提案均仅在提交内容（含解密后凭据值）完全一致时自动合并且保留既有密文与 `content_hash`，避免同账号多把独立密钥、不同版本说明或引用旧提案 ID 的独立文档相互覆盖。
- **同站点提案串行与失败隔离**：
  - `host/tool_dag.py` 新增 `serialization_keys` 与 `ToolNode.ordered_after`，区分「等待前项结束（互斥串行）」与「依赖前项成功（因果取消）」；同站点多条独立提案按顺序串行执行，首条失败不再取消后续无关提案，显式 `_depends_on` 仍保留失败取消语义。

> 提示：本版本无 Docker 镜像层与依赖变更，运行 `v1.5.0`–`v1.5.4` 的实例可直接在「系统设置 → 版本与环境」中一键热更新。

## v1.5.4 · 2026-12-14

**YesCaptcha 外部验证码服务接入、密钥加密绑定与安全加固**

### 新增

- **YesCaptcha 外部验证码兜底服务配置与测试**：
  - 「系统设置 → 模型配置」新增 YesCaptcha 面板，支持配置 `API Base` 与 `clientKey`、实时连通性测试（返回账户余额，保留余额为 `0` 时的正常提示）以及一键清除密钥；
  - 后端新增 `host/yescaptcha.py` 客户端、`POST /api/system/yescaptcha/test` 测活接口、`captcha_solve_external` 编排工具（接入 `tool_dag` 并发资源锁）、沙盒驱动 `sitekey` 探测与令牌注入扩展，以及前端执行面板 / 顶栏中英文双语工具注册与静态 Demo 路由适配。

### 安全与稳定性加固

- **密钥加密落盘、自动迁移与服务地址强绑定**：
  - `yescaptcha_client_key` 使用本机 `vault.key` 加密为 `v1:...` 密文落盘，并自动对已有明文配置执行一次性加密迁移；
  - 已保存密钥严格绑定原 `API Base`：修改地址、测试其他端点或密钥不可解密期间修改地址均禁止复用旧密钥，防止密钥外发至其他域名；
  - 状态判定同时区分「未配置」「已配置」「已保存但无法解密」「密钥与当前地址不匹配」四种状态，确保主密钥轮换或地址漂移时可一键清除、替换或恢复原地址。
- **SSRF 防护与严格错误响应脱敏**：
  - `normalize_api_base()` 强制校验公网 `https://` 域名，拦截内网/容器服务名、回环/私有/保留 IP、用户信息、查询串/锚点及畸形 URL（保存与测试入口统一返回 `400`）；
  - 严格校验 `2xx` HTTP 状态、纯整数 `errorId`（拒绝 `0.5` 等小数和空 JSON）与有限数值 `balance`，且永不透传供应商原始响应正文或未校验错误字段，避免密钥回传前端。
- **前端初始加载防覆盖与下游失败状态传播**：设置面板初始加载完成前锁定表单并防止过期响应覆盖用户输入；`captcha_solve_external` 在下游写入失败或异常时准确返回 `ok: false` 便于上层调度识别。

> 提示：本版本无 Docker 镜像层与依赖变更，运行 `v1.5.0`–`v1.5.3` 的实例可直接在「系统设置 → 版本与环境」中一键热更新。

## v1.5.3 · 2026-12-14

**保险库盲复制、审批 Markdown 预览与三路合并、文档规范强化、多浏览器强隔离**

### 新增

- **保险库无明文直接复制密钥**：凭据保险库每条记录新增「复制密钥」按钮，支持在不展示明文的前提下安全拉取并直接写入剪贴板（保留原有的二次确认 8 秒临时明文查看）。
- **审批中心文档 Markdown 实时预览与三路合并冲突处理**：
  - 审核文档提案时默认提供与文档库一致的渲染预览视图（共用 `DocMarkdown` 组件），支持在「预览 / 编辑」间切换，并自动追踪未保存草稿状态（存在未保存修改时禁止直接批准，避免预览与实际入库内容不一致）；
  - 编辑、批准、驳回全流程统一接入 `expected_hash` 版本校验；多窗口并发编辑同一提案触发 `409` 冲突时保留本地草稿并启用字段级三路合并（无重叠字段自动合并，同字段冲突支持逐项选择保留本地版或服务端最新版）。
- **归档文档规范强化与自动清理中间产物**：
  - 归档文档模板与内置提示词明确要求包含核心代码实现与关键结论、禁止留存本地证据路径；
  - 沙盒禁止在本地落地 `.md`/`.markdown`/`.pdf`/`.docx`/`report.txt` 等文档性文件，强制通过文档库归档；
  - 新增独立接口 `POST /fs/cleanup_intermediate`，任务完成后先清理本次产生的 `tmp` 与 `artifacts` 中间态文件再广播完成状态，永不触碰持久化 `workspace` 目录，且与旧版沙盒容器保持安全兼容（404 时跳过清理，绝不误删）。

### 优化与修复

- **多浏览器与历史任务的无歧义强隔离**：
  - 任务与浏览器会话键统一升级为无碰撞结构化格式 `<run_id>::<browser_id>`，全链路移除 `__` 前缀猜测匹配，浏览器池、Cookie 池、代理槽位、`abort`、`browser/close` 与 noVNC 舞台抽屉均按精确 `run_id` / `browser_id` 归属隔离，兼容并保护含 `__` 的历史任务 ID；
  - 收紧 `sandbox/path_guard.py` 读写隔离规则：具名子浏览器访问 `tmp` 与 `artifacts` 时仅限自身 `browsers/<browser_id>` 目录，不再回退读取默认浏览器或扁平根目录文件，显式跨浏览器 / 跨任务路径直接拒绝（403）。
- **审批事务一致性与摘要同源**：审批入库改为 SQLite `BEGIN IMMEDIATE` 单事务原子执行（校验状态与哈希、写入目标记录、更新提案状态同提交/同回滚），统一 `proposal.summary` 与 `payload.summary` 数据来源并支持主动清空摘要、修复编辑保存标签时字符串被拆成单字符的问题。
- **文档导出与导入无损往返及统一字段限长**：Markdown 导出仅移除明确带 `format: jinghong-doc/v1` 的元数据头，保留普通 `---` 分隔线、首行缩进与特殊 YAML 字符串（`null`、`~`）；创建、编辑、审批、导入统一校验字段长度限制，超限时明确报错而非静默截断。
- **任务停止状态持久化可靠性**：`stop_run` 返回前同步刷新 SQLite 终态（避免刷新页面仍显示运行中），写库异常时返回明确持久化告警并安排有限次后台重试。

> 提示：本版本无 Docker 镜像层与依赖变更，运行 `v1.5.0` / `v1.5.1` / `v1.5.2` 的实例可直接在「系统设置 → 版本与环境」中一键热更新。

## v1.5.2 · 2026-12-13

**文档导出与导入无损闭环（`jinghong-doc/v1`）**

### 优化与修复

- **导出 Markdown 自动附带内置元数据头**：文档管理点击「下载 Markdown」时自动写入 `format: jinghong-doc/v1` YAML frontmatter（完整保留 `site`、`title`、`summary`、`confidence`、`tags`），正文原样保留，解决此前 AI 归档文档导出后因缺少站点/摘要元数据而无法重新导入的问题。
- **上传解析同时严格支持导出格式与内置模板**：`POST /api/documents/upload` 与 `host/document_parser.py` 新增对 `format: jinghong-doc/v1` 导出文档的严格解析（入库时自动剥离元数据头避免正文重复显示，校验站点域名、标题、正文与明文敏感扫描），同时保留对内置 Markdown 模板格式的校验；无 `format: jinghong-doc/v1` 的第三方 frontmatter 或非标准文档仍严格拒绝入库。

> 提示：本版本无 Docker 镜像层与依赖变更，运行 `v1.5.0` / `v1.5.1` 的实例可直接在「系统设置 → 版本与环境」中一键热更新。

## v1.5.1 · 2026-12-13

**内置格式文档上传、验收状态修正与敏感扫描优化**

### 新增

- **用户自行上传内置格式文档与自动建站归类**：
  - 文档管理页新增「上传文档」弹窗（支持点击选择与拖拽 `.md` / `.markdown`、展示内置格式清单与一键「下载内置模板」）；
  - 后端新增 `POST /api/documents/upload` 与严格解析器 `host/document_parser.py`，校验一级标题、`## 站点` 域名、`## 摘要`、至少一个非空内置正文章节（中英文模板均支持）、可选 `## 标签` / `## 置信度` 及明文敏感扫描，不符合格式或含明文凭据时返回 400 明确原因并拒绝入库；
  - 解析通过后按域名大小写不敏感归入已有站点，站点不存在时自动新建。

### 优化与修复

- **修复长工具输出导致 `task_validate` 误判失败**：`tool_end` 事件在截断 `result_preview[:1200]` 前显式写入 `ok` 布尔值，`_successful_tool_call_ids()` 优先读取该字段，彻底解决超过 1200 字符的成功工具调用被误排除导致任务校验失败的问题；校验未通过时附带修正提示 `hint`。
- **区分「待核验」与「执行中断」状态**：当 `task_validate` 未通过但模型已正常输出答复时，会话状态改为独立的 `validation_failed`，前端在顶栏、侧栏、状态脉冲与右侧检查器统一显示为琥珀色「待核验 / Needs review」（兼容历史会话回放），不再误报红色「执行中断」。
- **长会话截断重试开关按轮重置**：用户发送新一轮消息时同步重置 `truncation_retried`，避免多轮长会话中后续触顶 `max_tokens` 直接停止而不自动分块重试。
- **收紧文档敏感扫描正则**：新增 `find_archive_secret_hit`，放行 `<密码>` / `<YOUR_API_KEY>`、`[redacted]`、`$ENV_VAR` / `${VAR}`、`{{vault:...}}`、`vault_xxx` / `cred_xxx`、`******` 等非明文占位符与引用，同时继续严格拦截真实明文凭据。

> 提示：本版本无 Docker 镜像层与依赖变更，运行 `v1.5.0` 的实例可直接在「系统设置 → 版本与环境」中一键热更新。

## v1.5.0 · 2026-12-13

**实时思维链、安全引用授权、中英文双语与多轮计划**

### 新增

- **实时分步思维链与行内工具流**：对话区按步骤实时流式展示模型思考过程（含耗时计时，完成后自动收拢）、关键阶段简短说明及可点击行内工具条；任务完成后统一折叠为「思考与执行过程」卡片（超长任务自动折叠中间步骤，刷新后完整回放），点击行内工具可直接打开右侧检查器并定位到对应调用。
- **文档与保险库 `@` 引用及零明文授权**：
  - 工作台输入框支持点击「引用」或键入 `@` 主动选择归档文档或保险库条目（按草稿与分窗严格隔离），选中即本轮预授权；
  - AI 自主调用 `document_reference` / `vault_reference` 时暂停并弹出带唯一 `request_id` 的审批卡片（支持「拒绝 / 仅本次 / 本会话允许」，保险库会话授权严格限定单条凭据；审批超时主动发送超时事件关闭卡片并恢复输入）；
  - 保险库凭据仅通过 `{{vault:<id>}}` 句柄用于受控提交接口（`browser_type`、`protocol_http_request`，严禁传给 `sandbox_run_python`），「仅本次」句柄单次使用或跨轮即失效，全链路输出与历史查询接口统一脱敏，并自动清理旧版本历史会话与留存证据中的遗留明文。
- **全站中英文双语界面**：新增简体中文 / English 实时切换（支持登录页、桌面底栏与移动端「更多」），覆盖全部 8 个一级视图、双语调研文档模板、右侧检查器与行内工具作用名称（如「打开浏览器 / Open browser」、「运行 Python / Run Python」），并补充英文版 `README.en.md`。
- **多轮次任务计划视图**：右侧检查器「计划」页签按 `第 1 轮..第 N 轮` 完整展示每轮任务目标、工具调用次数与阶段检查点。

### 优化与修复

- **版本与环境页重构与运行时检测修复**：
  - 页面调整为「上组件卡片、下统一日志」布局，底部合并展示结构化「版本更新日志」与按 `jinghong` / `Camoucat` / `REA` 分源的「执行日志」（修复此前更新日志读取空白的问题）；
  - 无可用新版本时自动隐藏主程序「应用更新」以及 Camoucat / REA 的「更新」按钮，并将「REA 还原环境」简化命名为「REA」；
  - 修复 `is_newer_version` 对预发布后缀（如 `beta.9` / `beta.10`、`beta.44` / `beta.100`）按字符串比较的缺陷，修正 Camoucat 上游检测（过滤不兼容架构/前缀的安装包、多 Release 按最高版本选取、支持 GitHub Token 与限流提示），联合检测主程序 / Camoucat / REA 上游版本并在点击更新时精准安装目标版本。
- **实时画面全屏适配**：沙盒内置 `sandbox/desktop.py` 规则，使 Camoucat 在 noVNC 内自动无边框最大化显示。
- **侧栏分组与实时状态同步**：左侧会话列表实时订阅运行状态，任务完成、等待人工或中断时立即刷新；无未分组会话时自动隐藏「未分组」分组（拖拽移出目录时自动显示为落区），统一对齐各目录会话数并支持悬停原地切换「新建任务」按钮。
- **模型配置与工作空间细节**：支持从供应商目录自动识别模型 `max_output_tokens` 上限与一键设默认供应商；工作空间目录递归统计真实大小；清理顶栏冗余胶囊；修复历史回放内部 `[提示]` 泄漏、引用选择器定位及移动端布局细节。
- **文档与社区**：完善 `README.md` / `README.en.md` 免责声明、REA 说明与 QQ 交流群（`1109587710`）入口。

> 提示：本版本新增了 `sandbox/desktop.py` 镜像层改动；若此前通过旧镜像部署，建议重新执行 `docker compose up -d --build` 以启用无边框实时画面。

## v1.4.0 · 2026-12-13

**前端全面组件化重构**

### 新增

- **保险库**：站点侧栏、四类型筛选、密钥二次确认与 8 秒自动隐藏、「立即锁定」；Agent 只能提交凭据提案，读取明文需单独授权并写审计日志。
- **文档管理**：站点研究结果统一为 Markdown，可从模板新建、引用保险库凭据（仅引用，不含明文）、导出与删除。
- **待审核**：集中处理 Agent 提交的凭据与文档提案，展示内容哈希一致性，驳回需填原因，冲突单独提示。
- **首页总览**：任务、待审核、知识库与运行环境一屏可见，四盏健康灯与待处理列表自动刷新。
- **全局命令面板**：`⌘K` / `Ctrl+K` 搜索命令与会话。

### 重构

- **前端迁移到 React 19 + TypeScript + Vite**（源码在 `frontend/`，构建产物提交到 `web/`），运行镜像仍是纯 Python，不装 Node。
- **统一 WS/API 适配层**：按 `run_id` 分片订阅，多分窗共享一条 `/ws/events`，单窗口流式输出不再触发其他窗口重渲染。
- **工具调用分层**：主对话只保留摘要胶囊，参数、结果、DAG 计划与用量集中到右侧执行记录面板，点击可双向定位。
- **深浅双主题与减弱动效**：`⌘J` 切换主题；检测 `prefers-reduced-motion` 时关闭扩散环、流光与位移。

### 修复

- **健康状态误报**：后端 `gateway` 返回 `"ok"` 字符串，前端按 `{online:true}` 判断会误报「沙盒离线 / 网关离线」，现统一兼容多种形态。
- **保险库写入 500**：旧表 `vault_entries.title` 为 `NOT NULL`，迁移只加列不重建，导致批准写入失败；现自动重建表并回填历史数据。
- **文案统一**：全站「秘密」改为「密钥」，「遮罩」改为「隐藏」。

### 工程

- 热更新校验从「必须有 `web/app.js`」改为「入口 HTML 及其引用的资源齐全」，同时保留兼容入口，老版本容器可直接升级。
- `tools/build_demo.py` 直接调用 Vite 相对路径构建，Demo 不再依赖字符串改写。
- CI 增加前端类型检查、产物一致性校验与 Demo 构建。

## v1.3.7 · 2026-12-12

**会话面板布局细节优化**

### 优化

- **工具记录面板宽度自适应**：面板宽度随视口调整，并限制最大宽度；窄屏继续使用上下布局。
- **展开轮次保留上下文**：滚动较长的工具记录时，展开轮次的标题固定在面板顶部，方便识别当前记录所属轮次。

## v1.3.6 · 2026-12-12

**会话工具记录 + 长任务恢复与结果验收**

### 新增

- **右侧集中记录工具调用**：工具记录按会话轮次汇总在右侧面板，不再挤占每条消息下方空间；可切换查看工具记录与实时画面。
- **会话内快速查找**：支持查找消息与工具调用记录，使用 `⌘F` / `Ctrl+F` 打开，并可逐项定位。
- **任务检查点与证据验收**：新增持久化 `task_checkpoint` 和 `task_validate` 工具，支持中断后按最近检查点恢复，并要求完成状态附带成功工具调用证据。

### 修复

- **服务中断后的工具调用状态**：恢复历史时为未返回结果的工具调用补齐安全中止记录，不会自动重放可能已产生外部副作用的操作。
- **完整扫描中断任务**：恢复逻辑不再受固定列表条数限制；任务检查点独立持久化，不随事件历史截断而丢失。
- **执行计划屏障**：检查点与最终验收等待当前步骤内的前序工具完成，避免与尚未完成的动作竞争。

## v1.3.5 · 2026-12-12

**沙盒文件按任务隔离 + 删除即清理**

### 新增

- **每个任务独占沙盒目录**：`/sandbox/tmp`、`workspace`、`artifacts` 下都按
  `run_<会话 id>` 再分一层。模型仍然只写 `probe.py`、`workspace/report.json`
  这类朴素路径，归位由沙盒自动完成，不需要它知道会话 id。
- **删除任务自动清理**：删除会话时调用 `POST /fs/purge_task`，只删本任务那一层
  的 `tmp` / `workspace` / `artifacts`，公共根目录与其它任务互不影响。以 `/` 开头
  的 id、`..` 越界、被替换成软链接的桶都会被拒绝。
- **采集文件同样按任务归位**：Camoucat 的 `network.har` 与 `web_bundle/` 落到
  `artifacts/run_<id>/<capture_id>/`，`protocol_http_request` 的 `save_to_path`
  也走同一套路由，不再散落在公共 artifacts 根下。

### 修复

- **长产出触发截断死循环**：模型返回 `finish_reason=length` 时会重复同一段输出，
  现在保留已生成的部分并自动重试一次，同时在系统提示词里要求长文档必须落盘。
- **读取兼容旧目录**：`resolve_task_path` 先找本任务目录，找不到再回落到旧的扁平
  位置，升级前的历史文件仍然读得到。

### 优化

- **`max_tokens` 可配置**：供应商弹窗新增输入框，默认 8192，钳制 1024–65536，
  四条协议统一生效；留空表示新建用默认值、编辑时保留原值。
- **前端按模块拆分**：`web/app.js` 从 5700 行拆成 `web/js/{core,shell,settings,chat,sessions,workspace,init}.js`。
- **工具调用卡片压缩**：单组超过 8 张卡片时折叠为摘要条，保留最近 3 张，长会话
  不再被历史工具调用撑开。
- **异常不再静默**：新增 `host/log_utils.py`，后台任务与请求处理器里原本的
  `except: pass` 统一走 `log_exception`，写日志前对 token、密码、Authorization
  做脱敏。
- **连接与主题**：WebSocket 断线改为 1s→30s 指数退避重连，60s 无心跳自动重建；
  主题默认跟随系统 `prefers-color-scheme`。

## v1.3.4 · 2026-12-12

**代理池全量测活 + 版本号单一来源 + 侧栏收尾**

### 新增

- **批量测活覆盖整个代理池**：以前点「批量测活」只测 20 条，几百个节点永远测不完。
  现在入口不再传固定的 `limit=20`，后端也去掉了 50 条封顶，`limit=0` 即全量。
- **后台任务 + 实时进度**：新增 `GET /api/proxies/check-batch/status`，按钮上直接显示
  `测活中 37/486`，不再是一个转圈等到超时。
- **并发探测**：按空闲槽位并发（默认 6 路），自动避开正在跑会话的槽位，几百条节点
  从按小时计缩短到分钟级。未测/异常节点优先，重跑不会反复测同一批健康节点。
- **侧栏退出登录**：图标栏底部新增退出入口，悬停变红，点击直接注销并回到登录页。

### 修复

- **前端版本号写死**：登录页长期显示 `v1.0.2`，工作台首屏也会闪一下旧版本。现在
  `/` 与 `/login` 由服务端在渲染时注入 `VERSION`，前端只保留一个版本来源，兜底值
  改为空串，接口失败时不再显示错误版本。
- **「活跃」计数不刷新**：侧栏顶部活跃数只在切换 tab 时同步一次，现在与归档计数
  一样随列表实时更新。
- **侧栏状态条冗余**：去掉「沙盒在线/离线」文字，只保留会话 / 运行 / 待处理三项计数。

### 优化

- **任务记录时间可读性**：按分组补上下文——今天 `12:49`、昨天 `昨天 12:49`、
  7 天内 `12-05 12:49`、更早 `2025-11-20`，不再满屏孤立的时分。
- **完成态降噪**：不再每行重复「已完成」，只保留左侧状态条与置灰时间；执行中、
  等待人工、异常才高亮着色，需要处理的会话一眼可见。
- **会话列表独立滚动**：长列表不再把整页撑高，侧栏结构与图标栏更紧凑。

## v1.3.2 · 2026-12-12

**修掉「一执行就中止、还看不到报错」**

### 修复

- **流式请求被提前关闭**：`_stream_with_retry` 里 `client.stream(...)` 的上下文管理器
  没有绑定变量，`__aenter__` 返回后它就成了孤儿，被垃圾回收时顺手关闭了仍在读取的
  连接。表现是每次对话在收到几个分片后抛 `httpx.ReadError('')`，整个会话直接
  进入中止状态，既没有工具调用也没有可读错误。现在把上下文管理器持有到流结束，
  并在退出时按顺序关闭。
- **错误信息为空串时无从排查**：`ReadError` 这类异常本身不带 message，事件流里只剩
  `{"error": ""}`。现在至少写入异常类型（`error_type`），消息为空时附带排查提示
  （检查供应商地址/密钥、中间网关是否截断流、可临时关掉流式），不再出现空白报错。

### 说明

- 该缺陷由 v1.3.0 引入（重试包装首次出现），只影响流式分支，非流式调用一直正常。
- 附带一个回归测试直接锁定连接生命周期：回退实现即失败，避免同类问题再次发生。

## v1.3.1 · 2026-12-12

**品牌归位：版本号贴近图标，界面标题让位于产品名**

### 变更

- **版本徽章移入左侧图标栏**：`v1.3.0` 的入口从侧栏会话列表顶部搬到最左侧图标栏
  logo 正下方，居中显示；图标栏只有 56px 宽，徽章限定 52px、9px 等宽字体，
  右箭头表示有新版本时不再换行。
- **侧栏不再重复产品名**：删除侧栏顶部的 `jinghong` 文字，该行只保留折叠按钮
  （`⌘B`）并右对齐，腾出的高度留给会话列表。
- **浏览器标题**：`<title>` 改为「翩若惊鸿 · 落地无声」，iOS 主屏名称用短版
  「翩若惊鸿」，PWA manifest 的 `name` / `short_name` 同步。

### 修复

- **移动端版本入口**：图标栏在 ≤820px 会隐藏并变成底部标签栏，徽章若只放在
  图标栏就会在手机上消失。现在侧栏品牌行保留一个只在移动端显示的版本徽章，
  两个入口共用 `data-brand-ver`，点击行为与更新提示保持一致，不会出现重复 id。

## v1.3.0 · 2026-12-12

**长任务韧性：网络抖动不再中断会话、验证码走快路径、工作空间可回收**

### 新增

- **LLM 调用自动重试**（`host/llm_gateway.py`）：四大协议（OpenAI Chat / Responses、
  Anthropic Messages、Gemini Native）的 `complete` / `stream_complete` /
  `vision_complete` 统一接入重试。`429`、`500/502/503/504`、连接超时与传输错误
  按指数退避 + 抖动重试，默认 3 次尝试、基础 0.5 秒、上限 8 秒；响应带
  `Retry-After` 时优先遵循。`400/401/403/404/422` 等确定性错误不重试。
  流式请求只在首个数据块到达前重试——一旦开始输出就不再重放，避免重复文本。
- **站点级验证码快路径**（`host/captcha_policy.py`）：按「主机 + sitekey」记住每个站点
  实际出现的挑战类型与成功/失败次数，持久化到 `data/captcha_policy.json`。
  `direct` 类（Turnstile / hCaptcha / reCAPTCHA 复选框）直接点击即可通过，
  **不再调用视觉模型**；只有宫格、文字、滑块等需要读图的挑战才进入视觉判图。
  连续 3 次失败或超过 7 天未命中会自动降级为重新探测。`captcha_driver` 的返回体新增
  `routing` 字段，说明本次走了哪条路、依据是实时探测还是历史。
- **`JINGHONG_MAX_SLOTS` 环境变量**：代理槽位上限由固定 16 改为可配置（默认 16）。

### 变更

- **工具错误结构化**（`host/agent_orchestrator.py`）：工具异常不再折叠成一行字符串，
  改为返回 `error_kind`（`retryable` / `fatal` / `needs_human` / `config`）、
  `retryable` 布尔值与 `hint`，让模型能区分「稍后重试」「改参数」「转人工」
  「去查配置」。原 `error` 字段保留，向后兼容。
- **上下文预算按模型自适应**：内置常见模型的上下文窗口表，预算取窗口的 60%，
  未知模型回落到原来的 60 万字符，不会比旧版更激进。
- **代理槽位回收**：会话进入 `completed` / `stopped` / `error` 且不再持有浏览器时
  释放槽位，避免长跑后分配器漂移到哈希兜底、两个会话抢同一出口 IP。
  等待人工的会话刻意保留槽位，因为 `cf_clearance` 等状态强绑定 IP。
- **验证码链路不再强制要求视觉模型**：未配置视觉模型时，裸复选框类挑战仍可自行通过。

### 修复

- **运行时自检只看文件存在**：REA 与 Camoucat 的「修复」现在会真实启动一次
  （REA 跑 `doctor`，Camoucat 起一个临时会话再关闭），暴露缺动态库、显示号损坏
  这类只在真正运行时才发作的问题，结果通过 `launch_ok` / `launch_detail` 返回。
- **验证码分类漏项**：驱动实际返回的 `recaptcha_grid` / `recaptcha_challenge`
  未纳入策略表，导致宫格站点全部落入「未知」；成功记录也改用真实挑战类型而非空值。
- **归档计数选择器失效**：`web/app.js` 用 `getElementById("btnShowArchivedRuns .n")`
  取元素，带空格的选择器永远返回 `null`，归档数量不更新。

## v1.2.5 · 2026-12-12

**统一密码生成器：注册/改密不再让模型手拼随机串**

### 新增

- **`password_generate` 工具**（`host/password_gen.py`）：宿主侧用 `secrets` 生成，
  支持复杂度预设（`low` 10 位 / `medium` 14 位 / `high` 18 位 / `paranoid` 24 位 /
  `custom`）、显式长度 6–128、位置格式模板（`A` 大写、`a` 小写、`9` 数字、`!` 符号，
  如 `Aa99!!!!`）、逐类最低数量开关、自定义符号集、排除易混字符
  （`O/0/o、I/l/1、|` 等）、首字符必须字母、相邻重复上限，以及一次生成 1–10 个
  互不相同的密码。
- **`check_password_policy()`**：按站方规则（最小长度、必须含某类字符、符号白名单）
  校验密码，便于在提交前发现不合规。

### 变更

- 内置提示词第 5 条新增硬约束：任何注册、改密、建号场景的密码都必须由
  `password_generate` 产生，禁止模型自拟、复用或把明文写死进脚本；批量流程每个
  case 取唯一密码并随结果记录。工具总数 24 → 25。

### 修复

- 排除易混字符时只过滤了总字符池，各字符类别仍从原始常量取字符，导致仍可能生成
  含 `0/1/O` 的密码；现在类别池与模板槽位一并过滤。

## v1.2.4 · 2026-12-12

**受控验证码驱动：iframe 内直接读题，宫格验证不再卡超时**

### 新增

- **`captcha_driver` 工具**：直接在 reCAPTCHA / hCaptcha / Turnstile 的 iframe 上读取
  题目文字与图块坐标，配合 `/sandbox/workspace/captcha/<session>/` 下的命令文件
  （`commands.json` / `result.json`）执行白名单动作。`solve` 模式自带
  「读题 → 视觉判图 → 点击 → 复验」循环，默认 4 轮，可调至 8 轮。
- **沙盒路由** `POST /browser/captcha-driver`（`sandbox/captcha_frame_driver.py`）：
  `probe` 只读、`apply` 执行批次、`read_commands` 读命令文件。白名单仅允许
  点图块 / 点复选框 / 提交 / 重载 / 语音 / 输入 / 按键 / 等待，坐标点击被限制在挑战
  iframe 内，单轮上限 12 条。

### 修复

- **宫格验证超时**：整页截图送视觉模型单次约 60–90 秒，服务端 90 秒读超时被触发时
  异常信息为空串，表现为工具返回 `{"error": ""}`。改为裁切宫格图后单次约 3–4 秒，
  判图超时同时放宽到 180 秒。
- **显示号撞车**：显示槽位分配现在同时检查 `/tmp/.X<n>-lock` 与 `/proc/net/unix`，
  避免与其它进程残留的 Xvfb 抽象 socket 冲突导致 `Xvfb failed to start`。

### 变更

- 内置提示词规则 4 改为四级顺序：可勾选的验证控件自行勾选 → iframe 挑战走
  `captcha_driver` → 非 iframe 视觉题走 `vision_solve_captcha` → 最后才
  `browser_wait_for_human`。工具总数 23 → 24。

## v1.2.3 · 2026-12-11

**验证码视觉辅助模型：遇到人机验证先截图交给多模态模型读题**

### 新增

- **视觉辅助模型**：系统设置 → AI 供应商新增「视觉辅助模型」勾选（`ai_providers.is_vision`，
  旧库自动迁移），对多个供应商勾选时取最早创建的一条。
- **`vision_solve_captcha` 工具**：出现文字/算术图片验证码、图形宫格、图标或滑块题时，
  沙盒截取当前页面（`GET /browser/screenshot`，JPEG）交给视觉模型识别，返回
  `ANSWER` + `STEPS` 纯文本；视觉模型不持有工具，点击/输入/拖拽仍由主引擎执行并重新快照校验。
- **四协议原生图片输入**：`vision_complete` 按 `openai_chat` / `openai_responses` /
  `anthropic_messages` / `gemini_native` 各自的原生图片块发送，不走文本转述。

### 变更

- **内置提示词改为三级顺序**：可勾选的验证控件自行勾选 → 需要读图的先调 `vision_solve_captcha`
  → 仅当未配置视觉模型、答案套不上或属于页面外硬阻塞（外部 2FA / 扫码 / 支付）才
  `browser_wait_for_human`；批量注册/验证流程同步该策略，用于降低验证环节的拒绝率。
- 工具总数 21 → 23（新增 `vision_solve_captcha` 与文档中的 `result_read`），README 提示词清单同步。

## v1.2.2 · 2026-12-11

**会话切换提速与 Windows 热更新修复**

### 修复

- **会话切换更顺畅**：运行中的会话减少高频完整历史写入，加载接口默认省略模型上下文消息，并合并切换期间积累的流式文本片段。
- **Windows 热更新**：普通用户权限下使用目录 Junction 管理运行时版本指针，绕过创建符号链接所需的额外权限。

## v1.2.1 · 2026-12-11

**人机验证先自行解决，确属无法完成才请求人工**

### 新增

- **人机验证先自行解决（自解优先）**：页面出现验证关卡（`human_verification_required`）时，
  模型先自行尝试解决——点击「我不是机器人」/ Turnstile 复选框、填写可读的内联字符/算术
  验证码、或拦截页静默重载后重新快照；确认确属无法自行完成（不可解的 Turnstile / hCaptcha /
  reCAPTCHA 交互网格、外部短信或 2FA、QR/Passkey、支付）才调用 `browser_wait_for_human`
  请求人工在 noVNC 窗口处理。
  - 编排器不再见到验证关卡就强制挂起，而是透传标记并给出「先自解、再移交」的引导。
  - `browser_wait_for_human` 仍是最后手段，用于常规操作不适用、确实需要人工介入的场景。

### 变更

- `camoucat_driver.py` 被动检测注释与 README 说明同步为「先自解、再移交」策略；
  退出镜像无需重建，`版本与环境 → 检查更新` 即可热更新到本版本。

## v1.2.0 · 2026-12-11

**成本可见、大结果可追溯、长任务不再爆窗，以及一个在线演示**

### 新增

- **Token 用量统计**：每个会话累计输入/输出 token，工作台子栏实时显示。
  - 四协议用量字段归一化（`prompt_tokens` / `input_tokens` / `promptTokenCount` 等）。
  - OpenAI 兼容流式请求补上 `stream_options.include_usage`——不带这个参数，
    多数兼容端点在流式模式下根本不返回 usage。个别端点拒绝该字段时，可在供应商配置里
    设 `stream_usage=false` 关掉。
  - 累计值随会话持久化，重新打开历史会话仍能看到当时花了多少。
  - 供应商未上报用量时显示「用量未上报」，不会伪装成 0。
- **大结果证据分页**：超过 18000 字符的工具结果不再被截断。
  - 完整结果落盘保留，返回给模型的是结构摘要加一个 `evidence_id`。
  - 新增 `result_read` 工具，按路径读取具体字段，支持 `offset` / `limit` 分页。
  - 摘要只描述形状（字段名、数组长度、平均条目大小），不复制内容。
- **上下文预算**：长任务不再无限堆叠历史。
  - 按字符预算压缩最早的工具结果，替换为同形态的证据引用。
  - 消息结构保持不变，每个 `tool_call` 仍对应一条 `tool` 响应，四协议均不会拒收。
- **在线演示**：<https://jameszhaoy.github.io/jinghong/>
  - 纯静态页面，由 CI 在发布时从 `web/` 生成，UI 只有一份来源。
  - 覆盖全部接口与一段完整任务回放，不需要 Docker、不连接任何后端。

### 变更

- 系统提示词新增两条约束：不允许以「接下来…」这类进度叙述结束回合；
  大结果一律先读摘要再按需取原文。

### 修复

- **模型输出一段文字后任务静默中断**：此前只要没有工具调用就直接判定为完成，
  且从未读取 `finish_reason`。现在区分三种情况——`length` 截断、空回复、正常完成，
  前两种会显式报错并给出处理建议，而不是假装任务成功。
- 正常完成不再渲染成红色错误卡片，改用中性提示。
- 会话搜索框反复被浏览器自动填充：改为未聚焦时 `readonly`（自动填充会跳过这类输入框），
  并在加载后数秒内轮询清理，同时同步过滤状态，避免残留值静默过滤会话列表。

### 兼容性

- 数据库新增 `agent_runs.usage_json` 列，启动时自动迁移，既有数据无需处理。
- 无新增 Python 依赖，Docker 指纹未变更，可在应用内直接热更新。

## v1.1.0 · 2026-12-11

**登录鉴权、移动端适配与可选 HTTPS**

### 新增

- **控制台登录鉴权**：首次访问引导设置管理员密码，此后需登录才能访问。
  - 密码使用 `hashlib.scrypt` 加盐哈希，仅存于宿主 `data/secrets.json`（0600），
    不进 SQLite、不进沙盒、不进日志。
  - 会话为服务端会话表（`auth_sessions`），Cookie 为 `HttpOnly + SameSite=Lax`，
    经 HTTPS 时追加 `Secure`；注销后服务端立即失效，不依赖浏览器清理。
  - 无法绕过的保护范围：`/api/*`、`/ws/events`、`/novnc/*` 全部纳入鉴权，
    沙盒浏览器画面不再暴露给同网段。
  - 登录节流：同一 IP 15 分钟内 10 次失败锁定 15 分钟。
  - 账户安全面板：改密码、会话列表、单点踢下线、退出其他设备。
- **移动端布局**：≤820px 自动切换。
  - 图标栏改为底部五项导航，会话侧栏改为可滑动关闭的抽屉。
  - 工作台顶栏改为两行网格布局，修复标题、模型选择器与实时画面按钮互相挤压。
  - 实时画面改为上下堆叠；弹窗改为底部抽屉；表格转为卡片式。
  - 输入框统一 16px，避免 iOS 聚焦时页面缩放；适配安全区与 `100dvh`。
  - 支持「添加到主屏幕」以全屏方式使用。
- **可选 HTTPS 反代**：`docker compose --profile https up -d` 启用 Caddy。
  - 无域名时按需为局域网 IP 或 `*.local` 主机名签发本地 CA 证书。
  - 有公网域名时改写 Caddyfile 站点地址即可获得真实 Let's Encrypt 证书。
  - 按需签发有白名单校验（`/api/tls/allow`），只放行私有地址与 `*.local`。

### 变更

- **局域网 HTTP 成为默认路径**：控制台默认监听 `0.0.0.0:10000`，
  同一 Wi-Fi 下的手机直接访问 `http://<本机IP>:10000`，无需证书或额外配置。
  Caddy 改为可选 profile，不启用时不占端口、不启动容器。
- 登录页底部连接状态改为按实际协议显示，不再硬编码「HTTPS 加密连接」。

### 修复

- 登录页确认密码框与加载动画常驻显示：该页不加载 `styles.css`，
  缺少 `.hidden` 规则导致 `class="hidden"` 失效。
- 会话搜索框被浏览器自动填充用户名，进而过滤掉会话列表：
  为非凭据输入框补充 `autocomplete="off"`、语义化 `name` 与加载时清理逻辑。
- `/caddy-root.crt` 被 HTTP→HTTPS 跳转拦截，导致无法下载根证书。

### 兼容性

- 无需新增 Python 依赖，Docker 指纹未变更，可走应用内热更新。
- 既有数据与配置无需迁移；升级后首次访问会要求设置管理员密码。

## v1.0.2 · 2026-12-11

**协议优先逆向分析与免重打镜像一键热更新**

- 协议优先的逆向分析工作流。
- 应用内热更新：无需重打镜像即可更新自身、Camoucat 与 REA。

## v1.0.1 · 2026-12-11

**多会话与单会话多浏览器真并发隔离**

## v1.0 · 2026-12-11

**翩若惊鸿，落地无声**

首个版本。纯 Docker 三容器隔离架构、Camoucat × REA、多协议代理池、
内置双引擎邮箱、多协议流式 AI 核心。
