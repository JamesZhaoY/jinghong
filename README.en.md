<p align="center">
  <a href="README.md">简体中文</a> · <strong>English</strong>
</p>

<p align="center">
  <img src="assets/banner.jpg" width="640" alt="jinghong · 翩若惊鸿，落地无声" />
</p>

<h1 align="center">jinghong · Self-Hosted Reverse-Engineering &amp; Automation Workbench</h1>

<p align="center">
  <strong>An air-gapped AI workbench uniting protocol reverse engineering, end-to-end automation, and anti-detect fingerprint browsers</strong>
</p>

<p align="center">
  <a href="https://github.com/JamesZhaoY/jinghong/releases"><img alt="Release" src="https://img.shields.io/github/v/release/JamesZhaoY/jinghong?style=flat-square&amp;label=release&amp;color=5865c5" /></a>
  <a href="https://github.com/JamesZhaoY/jinghong/actions/workflows/ci.yml"><img alt="Continuous integration" src="https://img.shields.io/github/actions/workflow/status/JamesZhaoY/jinghong/ci.yml?branch=main&amp;style=flat-square&amp;label=CI" /></a>
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-31766b?style=flat-square" /></a>
  <a href="#community"><img alt="QQ Group" src="https://img.shields.io/badge/QQ%20Group-1109587710-4f5bd5?style=flat-square" /></a>
</p>

<p align="center">
  <a href="https://jameszhaoy.github.io/jinghong/"><strong>Try the demo</strong></a> ·
  <a href="#core-capabilities">Core capabilities</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#workbench-guide">Workbench guide</a> ·
  <a href="#deployment-and-maintenance">Deployment and maintenance</a> ·
  <a href="#development">Development</a> ·
  <a href="#community">Community</a> ·
  <a href="#disclaimer-and-license">Disclaimer</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

`jinghong` is a self-hosted, three-container Docker AI workbench engineered for **protocol reverse engineering**, **end-to-end web/API automation**, and **dual-engine isolated fingerprint browser execution**. It brings together **Camoucat (Firefox) + Chrome 159 (Patchright) anti-detect fingerprint browsers**, the **REA reverse-engineering runtime & on-demand extended analyzers**, a **multi-protocol proxy pool with traffic-saving direct egress**, a **three-engine test mailbox suite**, **multi-protocol streaming LLM orchestration (with subagent teams & judge models)**, and a **System Watchdog + zero-plaintext credential vault** behind an air-gapped execution boundary:

> State a goal → Agent plans and decomposes steps (spawning parallel offline subagents for deep analysis when needed) → Run protocol-first traffic/JS reverse engineering or drive dual-engine fingerprint browsers → Escalate CAPTCHAs through judge models, vision assist, one-click borderless desktop takeover, or remote Feishu approval → Archive verified Markdown specs, parameterized runnable scripts, and vault credentials by site.

On desktop, you can run **up to six conversations side by side** in the refreshed **Obsidian Ink & Celadon** UI with built-in light/dark themes and global font scaling. The execution sandbox sits on an internal-only Docker network (`internal: true`) with no direct public route; all outbound proxy traffic, live noVNC frames, and file operations pass through token-authenticated gateway and path-containment boundaries. Ideal for testing systems you own, authorized reverse-engineering research, and auditable long-horizon automation.

> [!TIP]
> [Explore the static demo](https://jameszhaoy.github.io/jinghong/) with sample data and simulated events. It uses the same React source as the deployed console. You can try it without Docker or a model API key.

## Sponsored by ProxyLane

<a href="https://proxylane.dev/go/jinghong" target="_blank" rel="noopener noreferrer">
  <img src="assets/sponsors/proxylane.png" alt="ProxyLane · 98.7% low-risk residential IPs, 30% off with code JINGHONG30" width="100%" />
</a>

**[ProxyLane](https://proxylane.dev/go/jinghong)** · Promo code: **`JINGHONG30`** (30% off residential / mobile / native ISP plans; once per account, trial packs excluded).

ProxyLane · 98.7% low-risk residential IPs (Scamalytics rated) across 195 countries, with country/city/ISP targeting and sticky sessions up to 72 hours, plus native static ISP (unmetered traffic) and 4G/5G mobile proxies. Connects directly to the jinghong proxy pool via HTTP(S) / SOCKS5. Paid traffic never expires, with a Chinese interface and support for USDT, bank cards, and PayPal. Use promo code `JINGHONG30` for 30% off.

## Core capabilities

| Pillar | Capabilities |
| :--- | :--- |
| **Reverse Engineering (REA + Extended Analyzers)** | On-demand REA runtime plus architecture-aware extended toolchains (JDK, jadx-headless-mcp, Apktool; plus Ghidra & sandboxed Rizin on x64) for JS bundle & binary analysis, HAR traffic capture with redacted evidence paging, protocol-level HTTP replay, and sandboxed Python verification—turning findings into lifecycle-managed Markdown docs and runnable parameterized scripts. |
| **Dual-Engine Fingerprint Browsers** | Session-isolated **Camoucat (Firefox)** and **Chrome 159 + Patchright** engines with global default switching and per-task overrides; Chrome defaults to Windows fingerprints (switchable to Linux/macOS) with dual browser-level CDP Worker UA/Client Hints alignment, isolated Win11 fonts, exit-IP-bound device seeds, and 88-country GeoIP normalization; clicks / typing / scrolling / captcha tiles use Bezier pointer paths with randomised key timing by default (`humanize`: `off / balanced / strict`); borderless multi-tab noVNC stage with one-click takeover and bidirectional clipboard sync. |
| **End-to-End Automation & Subagent Teams** | Unified streaming orchestration across OpenAI Chat, OpenAI Responses, Anthropic Messages, and Gemini Native (with per-turn composer reasoning-effort selector); built-in **Subagent Team Mode** for parallel offline analysis, staged tool mounting with Prompt Cache preservation, parameterized templates, permission/budget controls, 8 independent validation rules, delivery/replay/baseline comparison, and Markdown skill libraries. |
| **CAPTCHA Decisioning & HITL** | Dedicated **TypeSafe System One (Jev)** and multimodal judge-model routing for CAPTCHA path selection and grid confidence scoring, paired with controlled iframe drivers, vision assistance, optional external solvers, one-click live takeover, and inline/mobile/Feishu approval cards. |
| **Proxy Pool, Traffic Optimization & Mailboxes** | Multi-protocol proxy pool (`HTTP`/`HTTPS`/`SOCKS4`/`SOCKS4a`/`SOCKS5`/`SOCKS5h`) with Fake-IP chained forwarding and 16 gateway slots; built-in direct local egress for file downloads (with automatic proxy fallback on blocks), public CDN/custom domain split-tunneling, browser telemetry blocking, and live saved-traffic telemetry; Microsoft Graph, iCloud (IMAP / Hide My Email / iCloud Prime fixed pickup), and Cloudflare domain mailboxes with tag deduplication and OTP extraction. |
| **Isolation, Themes & Operations** | Air-gapped sandbox + System Watchdog (outbound secret redaction, inbound source isolation, opt-in action gate) + `0600` zero-plaintext vault (passwords, API keys, TOTP, bank cards) + built-in light/dark themes & global font scaling + encrypted backup/restore and SSRF-hardened in-app hot updates. |

## Quick start

You need Git, Bash, OpenSSL, and Docker with Compose v2. The repository includes the compiled frontend, so you can deploy it without installing Node.js.

### 1. Start the local services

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

The first build downloads base images and dependencies. Once `workbench`, `proxy-gateway`, and `sandbox` are running, open the [local console](http://127.0.0.1:10000/).

### 2. Create the administrator account

On a fresh installation, run the following command once from the repository root. It creates the `admin` account through the local setup endpoint inside the container. The terminal hides your password as you type. Choose a password between 8 and 256 characters (12+ characters mixing uppercase, lowercase, numbers, and symbols is recommended). If an administrator already exists, sign in with that account.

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

> `/api/auth/setup` accepts direct loopback connections only by default (for remote bootstrap, set a one-time `JINGHONG_SETUP_TOKEN` in `.env` and pass it via `setup_token` or `X-Setup-Token`, or pre-seed `JINGHONG_ADMIN_PASSWORD`). Once initialized, the setup route is permanently closed.

In **Settings → Models → Add provider** (系统设置 → 模型配置 → 新增供应商), enter the base URL, API key, and model name. Choose the matching protocol and test the connection. The workbench supports OpenAI Chat, OpenAI Responses, Anthropic Messages, Gemini Native, and the **TypeSafe (System One / Jev)** judge-model protocol for structured CAPTCHA decisioning. Both browser runtimes (**Camoucat (Firefox)** and **Chrome 159 + Patchright**) as well as the **REA runtime & extended reverse-engineering analyzers** can be installed on demand under **Settings → Version & environment** (系统设置 → 版本与环境); all are cached under `data/` so the runtime image stays slim without bundling browsers or heavy analysis toolchains.

### 3. Run your first task

Open **Workbench → New task** (工作台 → 新建任务). Try this prompt to follow a document from the initial draft through review.

> Draft a release checklist for our internal documentation site. Cover homepage links, site search, and mobile layout. For each check, include the steps, the expected result, and where to record the outcome. Format the checklist as Markdown and submit it for review.

Open **Review** (待审核) and check the title and body. Once you approve the proposal, you can read or download the Markdown file in **Documents** (文档管理).

## Workbench guide

**Switch languages** using the language button next to the theme toggle at the bottom of the sidebar. On mobile, open **More** (更多). You can also switch on the sign-in screen. Your browser remembers the selection. Changing languages keeps your conversations and drafts open and leaves messages and documents in their original language.

| View | What you can do |
| --- | --- |
| Home · 首页 | Review action items, recent tasks and saved assets grouped by domain. Expand service and usage details when needed. |
| Workbench · 工作台 | Describe a goal, optionally use a template or references, inspect tool events, and archive results or replay recorded steps. |
| Workspace · 工作空间 | Browse task folders, preview Markdown, code, JSON, and images, copy paths, or download files. |
| Vault · 保险库 | Organize credentials by site and type. Revealing a value requires confirmation and hides it again after eight seconds. |
| Documents · 文档管理 | Create Markdown documents from templates, filter by site, edit, and export. |
| Sources · 源码管理 | Browse archived source files and their run histories. |
| Review · 待审核 | Inspect, edit, approve, or reject document and credential proposals. Approval checks the content hash. |
| Mail · 邮箱管理 | Connect your own Microsoft Graph and iCloud test mailboxes and read verification notifications from inbox and junk folders. |
| Settings · 系统设置 | Configure model routing (including judge models), proxy pools & traffic optimization, appearance themes & font scale, skills, dual browser & REA runtimes, Watchdog, audit logs, and account security. |

### From a goal to a reusable record

1. Start in **Workbench**. Entering a known domain offers **View history → Choose reference**. The browser matches domains locally, without sending the draft as a search query. Save recurring requests as templates with placeholders such as {{version}}.
2. Choose per-turn **reasoning effort** in the composer toolbar, and adjust policy, permissions, and per-task **browser engine / Chrome OS fingerprint** overrides in **Task settings**. Read-only analysis disables browser and network tools, scripts and vault access. The model still receives conversation context and selected content. Budget and validation settings are collapsed by default.
3. After a turn, use **Archive & replay → Save as document**. Review the site, answer and steps and remove sensitive details before saving. Home groups documents, sources and credential counts by site, linking source tasks and titles mentioning the domain. Subdomains and ports remain distinct.
4. **Step replay** plays retained events. **Reuse as draft** copies the original goal, step outline and recorded checks into a read-only draft. It does not copy tool arguments, permissions or browser state, or send anything automatically. **Advanced** contains local rechecks, comparisons and scheduled checks. File checks use current files. Review workspace files, artifacts and archive warnings before sharing a bundle.
5. Managed documents are automatically suggested only while verified, current and not due for review.

### Import and use skills

In **Settings → Skills → Import skills**, drop a ZIP or paste a public repository URL (e.g. `https://github.com/owner/repo`, default branch). The archive limit is 20 MiB. The browser finds UTF-8 `SKILL.md` files at the root and in subdirectories. Review the instructions and select one or more skills. Replacing an existing skill requires explicitly selecting it.

```markdown
---
name: review-report
description: Check report conclusions against their sources
---
List the evidence for each conclusion and flag unsupported claims separately.
```

Use lowercase letters and digits separated by single hyphens (64 characters maximum). Only the selected names, descriptions, instructions and metadata such as source are saved. Scripts and assets are not installed. Type `$` in Workbench or choose a skill in **Task settings**. The selected model receives the instructions for that turn only, without additional permissions.

### Reference documents and zero-plaintext vault secrets

In the Workbench composer, click **Reference** (引用) or type `@` to search and attach archived **Documents** or **Vault entries**:

- **Pre-authorized manual picks**: Targets you pick before sending are authorized for that turn, so the agent can read them without prompting again.
- **Approval gate for autonomous calls**: If the agent calls `document_reference` or `vault_reference` on its own, the run pauses with an approval card offering **Deny**, **Allow once**, or **Allow for session** (for vault secrets, session approval is strictly scoped to that single entry and never unlocks the rest of the vault).
- **Zero-plaintext secret handles & output redaction**: Vault secrets never enter the conversation context, event logs, or files on disk. The model receives only a `{{vault:<id>}}` handle usable exclusively in controlled credential-submission tools (`browser_type` / `protocol_http_request`, never in `sandbox_run_python` scripts). The executor resolves handles right before dispatch, redacts any echoed secret from responses and history endpoints, and expires "Allow once" handles immediately after one use or when the turn ends.

### Inspect a run

While a run is active, the thread streams each step’s **thinking process** (with live duration, auto-collapsing once tools or the final reply start), milestone progress notes, and clickable inline tool rows. Once finished, the steps fold into a single **Thinking & execution** card above the final answer (long runs automatically fold middle steps and replay identically on reload).

Both the inline stream and the **Execution** (执行) tab display localized human-readable tool actions (e.g., *Open browser*, *HTTP request*, *Run Python*) matching the active UI language. Clicking any inline tool row opens the inspector and jumps straight to that call, where expanding reveals the raw tool ID, inputs, and results. **Plan** (计划) tracks multi-turn goals, tool call counts, and stage checkpoints across turns, and **Usage** (用量) summarizes model requests and token counts.

On smaller desktop screens, open the inspector from the top bar using **Execution history** (执行记录面板). On mobile, use the bottom navigation bar and tap **More** (更多) for additional views.

| Action | macOS | Windows / Linux |
| --- | --- | --- |
| Search commands and conversations | `⌘ K` | `Ctrl K` |
| Find text in the current conversation | `⌘ F` | `Ctrl F` |
| Next / previous match | `Enter` / `Shift Enter` | `Enter` / `Shift Enter` |
| Toggle the desktop conversation sidebar | `⌘ B` | `Ctrl B` |
| Toggle light and dark themes | `⌘ J` | `Ctrl J` |
| Close the find bar, command palette, or live view | `Esc` | `Esc` |

### Review evidence and diagnostics

Open **Execution history → Evidence** to filter large results by ID, tool, type or structural summary. Read a field by path, page through results, compare A/B, or insert a citation ID into the composer without sending it. Link a document to jump back to the original task. Linking does not pin the result: unpinned evidence expires after seven days and is capped at 200 items per task. Deleting a task also removes pinned evidence, but leaves documents intact.

Settings apply on the next turn. **Auto** considers result size and remaining context; **Two-stage** switches to summaries earlier and reads details on demand. **Deep** prioritizes selected evidence; **Manual** restricts evidence reads to the selection. Select up to six items. Changing modes does not erase conversation history.

**Diagnostics** displays per-call model, first-token latency, duration, retries, error category and usage without storing prompts or replies in traces. Cost depends on configured pricing and reported usage. Token estimates adapt per provider, model and protocol without changing explicit context windows.

## Deployment and maintenance

```mermaid
flowchart LR
    UI["Browser"] -->|HTTP / WebSocket| Web["workbench<br/>Console and orchestration"]
    Web --> Gateway["proxy-gateway<br/>Internal requests and live view"]
    Gateway --> Sandbox["sandbox<br/>Browser and task execution"]
    Web --> Model["Configured model provider"]
    Web --- State[("Local databases and settings")]
    Sandbox --- Files[("Task files")]
```

`workbench` serves the UI and API through FastAPI. `sandbox` connects only to Docker’s internal `sandbox_net` network (with no direct public route); all outbound traffic is routed through `proxy-gateway`, which bridges `sandbox_net` and `egress_net`. See [compose.yaml](compose.yaml) for service definitions, networks, and volume mounts.

### Configuration and storage

| Setting or path | Purpose |
| --- | --- |
| `.env` | Bind address, console port, and internal service token. See [.env.example](.env.example) for additional settings. |
| `data/` | Databases, encryption keys, persistent runtime caches (including `camoucat_cache`, `chrome_cache`, and `rea_env`, reused across image rebuilds), and task files. Before migrating, stop the services and back up this directory together with `.env`. Restrict access to the backup. |
| `data/sandbox_root/` | The workspace on the host, including `tmp`, `workspace`, and `artifacts`. |
| `data/app_runtime/current` | Points to the active release after an in-app update. |

The quick start binds the console to `127.0.0.1:10000`. Running Compose directly without `WORKBENCH_BIND` binds the port to `0.0.0.0`. Before allowing access from other devices, create the administrator account and review the optional [Caddy HTTPS configuration](docker/caddy/README.md).

### Common operations

| Task | Command or menu |
| --- | --- |
| Check service status | `docker compose ps` |
| Troubleshoot startup | `docker compose logs --tail=100 workbench proxy-gateway sandbox` |
| Stop services and keep local data | `./stop.sh` |
| Start services again | `./start.sh` |
| Check for updates, apply a release, or roll back | **Settings → Version & environment** (系统设置 → 版本与环境) |

**Finish active tasks and resolve pending human interventions before updating.** The updater checks whether the release is compatible with the installed images, then reloads the sandbox, gateway, and console in sequence. If a rebuild is required (for example, when `compose.yaml` or `docker/` dependencies change, such as `v1.9.0` adding Patchright, Windows fonts, and `chrome_cache` mounts), check out the target release locally and run `docker compose up -d --build`. Existing runtimes cached under `data/` (`camoucat_cache`, `chrome_cache`, and `rea_env`) are preserved and reused automatically.

<details>
<summary><strong>Why does the console still show the previous UI after a rebuild?</strong></summary>

Check the current version under **Settings → Version & environment**. Run `docker compose logs --tail=100 workbench` and look for `Starting host.app:app from`. A path of `/app` indicates that the service loaded the code in the image. A path under `app_runtime` indicates that an installed release is active. Once you have confirmed the running version, reload the browser.

</details>

## Development

CI uses Node.js 20 and Python 3.12. Run each example from the repository root.

```bash
cd frontend
npm ci
npm run build
cd ..
```

`npm run build` runs the TypeScript checks before Vite generates `web/`. When changing the [frontend source](frontend/src/), commit the generated `web/` files with your changes. CI rebuilds the frontend and compares the output. The runtime image serves those static files directly.

```bash
python3 tools/build_demo.py --out /tmp/jinghong-demo
python3 -m http.server 8000 --bind 127.0.0.1 --directory /tmp/jinghong-demo
```

Open the [local demo](http://127.0.0.1:8000/). The [demo builder](tools/build_demo.py) clears the specified output directory, rebuilds the frontend with relative asset paths, and injects mock API responses and WebSocket events.

Visual regression walks every view of the demo in headless Chromium across desktop/mobile viewports and light/dark themes, failing on console errors, 404s, blank pages, or horizontal overflow (install `playwright` and Chromium first):

```bash
python3 tools/ui_screenshot.py --out artifacts/ui-screenshots
```

The backend lives in [host/](host/), [gateway/](gateway/), and [sandbox/](sandbox/). In a Python virtual environment, run the same checks as [CI](.github/workflows/ci.yml).

```bash
python -m pip install fastapi "httpx[socks]" pytest pytest-asyncio websockets "python-socks[asyncio]" ruff==0.8.4
python -m pytest tests/ --ignore=tests/test_workbench_core.py -q
ruff check host sandbox gateway tests --select=F,E9
node --test tests/desktop-shortcuts.test.mjs
```

[Issues](https://github.com/JamesZhaoY/jinghong/issues) and pull requests are welcome. For bug reports, include the application version, environment, steps to reproduce, and expected behavior. Remove credentials, account details, and session data from screenshots and logs before sharing them.

## Community

Join the **jinghong QQ Group** (`1109587710`) to share setup tips, feedback, and feature ideas, or open a [GitHub Issue](https://github.com/JamesZhaoY/jinghong/issues).

<p>
  <img src="assets/qq-group.jpg" width="220" alt="jinghong QQ Group QR code (1109587710)" />
</p>

## Disclaimer and license

> [!IMPORTANT]
> This project (`jinghong`) is provided **solely for personal learning, technical research, testing on systems you own, and authorized workflow automation**. By downloading, deploying, or using this software, you acknowledge and agree to the following terms:

1. **Authorized and lawful use**: Use jinghong only on websites, APIs, and systems that you own or have explicit written authorization to test. You must comply with all applicable local and international laws, cybersecurity and privacy regulations, and target service terms (ToS). Unauthorized access, malicious scraping, bulk abuse, circumvention of security or anti-abuse controls, or any infringement of third-party rights is strictly prohibited.
2. **No warranty and user responsibility**: This software is provided "AS IS", without warranty of any kind, express or implied, including but not limited to merchantability, fitness for a particular purpose, or non-infringement. AI-generated outputs and automated actions may make mistakes or cause unintended side effects; always review changes manually before approving external writes, credential actions, or production operations, and safeguard your `.env`, encryption keys, and `data/` directory. You assume sole responsibility for all actions and outcomes—the authors and contributors accept no liability for any direct or indirect damages, account restrictions, data loss, or legal consequences arising from the use or misuse of this project.
3. **Open-source license and third-party components**: jinghong is released under the [MIT License](LICENSE). This project does not supply model API keys, proxy nodes, or email accounts; any integrated or on-demand third-party components (such as Camoucat, Chrome for Testing / Patchright, and REA) remain subject to their respective licenses and terms.
