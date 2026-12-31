/*
 * Demo backend.
 *
 * The GitHub Pages build is the real console with this file standing in for the FastAPI
 * server. It answers every endpoint the console calls with fixture data, and replays a
 * scripted agent run as the same WebSocket event stream the live app produces — so the
 * whole UI, including every button, is driven exactly as it is in a real install.
 *
 * Deliberately no network access and no persistence beyond localStorage keys the console
 * already owns: a demo must never be able to reach a real sandbox, proxy, mailbox or model.
 */
(function () {
  "use strict";
  window.__DEMO_MODE__ = true;

  const NOW = Date.now() / 1000;
  const LOCAL_KEY = "jinghong.demo.v1";

  /* ------------------------------------------------------------------ fixtures */

  const providers = [
    {
      id: "prov_demo_anthropic",
      name: "Anthropic",
      protocol: "anthropic_messages",
      base_url: "https://api.anthropic.com",
      model: "claude-sonnet-5-5",
      masked_api_key: "sk-ant-••••••••••••4f2a",
      is_default: true,
      proxy_url: "",
      reasoning_efforts: ["low", "medium", "high"],
    },
    {
      id: "prov_demo_openai",
      name: "OpenAI 兼容",
      protocol: "openai_chat",
      base_url: "https://api.example.com/v1",
      model: "gpt-compatible-large",
      masked_api_key: "sk-••••••••••••9c11",
      is_default: false,
      proxy_url: "socks5h://127.0.0.1:19003",
    },
    {
      id: "prov_demo_gemini",
      name: "Gemini",
      protocol: "gemini_native",
      base_url: "https://generativelanguage.googleapis.com",
      model: "gemini-2.5-pro",
      masked_api_key: "AIza••••••••••••7b30",
      is_default: false,
      proxy_url: "",
    },
  ];

  const proxies = [
    {
      id: "px_01",
      label: "新加坡 · 住宅",
      masked_value: "socks5h://user:demo-pass@sg1.example.net:1080",
      protocol: "socks5h",
      status: "active",
      last_exit_ip: "203.0.113.24",
      last_country: "SG",
      last_latency_ms: 182,
    },
    {
      id: "px_02",
      label: "东京 · 机房",
      masked_value: "http://user:demo-pass@jp2.example.net:8080",
      protocol: "http",
      status: "active",
      last_exit_ip: "198.51.100.7",
      last_country: "JP",
      last_latency_ms: 96,
    },
    {
      id: "px_03",
      label: "法兰克福 · 住宅",
      masked_value: "socks5://user:demo-pass@de4.example.net:1080",
      protocol: "socks5",
      status: "pending",
      last_exit_ip: "",
      last_country: "",
      last_latency_ms: 0,
    },
    {
      id: "px_04",
      label: "洛杉矶 · 机房",
      masked_value: "https://user:demo-pass@us9.example.net:443",
      protocol: "https",
      status: "error",
      last_exit_ip: "",
      last_country: "",
      last_latency_ms: 0,
      last_error: "CONNECT 超时（10s）",
    },
  ];

  const folders = [
    { id: "folder_register", name: "register", created_at: NOW - 86400 * 3 },
    { id: "folder_research", name: "逆向研究", created_at: NOW - 86400 * 9 },
  ];

  const runs = [
    {
      id: "run_demo_regflow",
      title: "CF验证绕过测试",
      status: "completed",
      folder_id: "folder_register",
      is_pinned: false,
      is_archived: false,
      created_at: NOW - 5400,
      updated_at: NOW - 300,
      provider_id: providers[0].id,
      usage: { prompt_tokens: 184320, completion_tokens: 24180, cached_tokens: 96000, calls: 61 },
    },
    {
      id: "run_demo_sign",
      title: "签名参数还原 · sign/auth-token",
      status: "completed",
      folder_id: "folder_research",
      is_pinned: true,
      is_archived: false,
      created_at: NOW - 86400 * 2,
      updated_at: NOW - 86400,
      provider_id: providers[2].id,
      usage: { prompt_tokens: 96210, completion_tokens: 13240, cached_tokens: 0, calls: 34 },
    },
    {
      id: "run_demo_mailbox",
      title: "批量注册 · 邮箱验证码链路",
      status: "stopped",
      folder_id: "",
      is_pinned: false,
      is_archived: false,
      created_at: NOW - 86400 * 4,
      updated_at: NOW - 86400 * 3,
      provider_id: providers[1].id,
      usage: { prompt_tokens: 42880, completion_tokens: 6180, cached_tokens: 0, calls: 15 },
    },
    {
      id: "run_demo_archived",
      title: "WASM 白盒重写 (已归档)",
      status: "completed",
      folder_id: "",
      is_pinned: false,
      is_archived: true,
      created_at: NOW - 86400 * 12,
      updated_at: NOW - 86400 * 11,
      provider_id: providers[0].id,
      usage: { prompt_tokens: 208400, completion_tokens: 39210, cached_tokens: 0, calls: 88 },
    },
  ];

  const mailAccounts = [
    { email: "jh8k2x9m4p@mail.demo-domain.example", source: "domain", kind: "cf_temp_email", master_email: "cf-mail.demo-domain.example", label: "域名邮箱 · mail.demo-domain.example", status: "active", last_error: "", has_token: 1, synced_at: NOW - 90, last_checked_at: NOW - 90, provider_id: "cf_demo01", can_delete_remote: true },
    { email: "scraps-ploys4q@icloud.com", source: "icloud", kind: "icloud_imap", master_email: "demo@icloud.com", label: "注册链路 A", status: "active", last_error: "", has_token: 1, synced_at: NOW - 180, last_checked_at: NOW - 180 },
    { email: "batch.qa.0142@outlook.com", source: "hotmail", kind: "microsoft", master_email: "", label: "MS 池 01", status: "active", last_error: "", has_token: 1, synced_at: NOW - 420, last_checked_at: NOW - 420 },
    { email: "batch.qa.0143@outlook.com", source: "hotmail", kind: "microsoft", master_email: "", label: "MS 池 02", status: "active", last_error: "", has_token: 1, synced_at: NOW - 900, last_checked_at: NOW - 900 },
    { email: "hide-8f2c91@icloud.com", source: "icloud", kind: "icloud_imap", master_email: "demo@icloud.com", label: "隐藏邮箱", status: "active", last_error: "", has_token: 1, synced_at: NOW - 1500, last_checked_at: NOW - 1500 },
    { email: "batch.qa.0099@outlook.com", source: "hotmail", kind: "microsoft", master_email: "", label: "MS 池 00", status: "invalid", last_error: "refresh_token 已失效", has_token: 1, synced_at: NOW - 7200, last_checked_at: NOW - 7200 },
  ];

  const domainProviders = [
    {
      id: "cf_demo01",
      name: "Cloudflare 域名邮箱示例",
      base_url: "https://cf-mail.demo-domain.example",
      host: "cf-mail.demo-domain.example",
      default_domain: "mail.demo-domain.example",
      domains: ["mail.demo-domain.example", "qa.demo-domain.example"],
      random_subdomain_domains: ["qa.demo-domain.example"],
      enable_prefix: true,
      enable_random_subdomain: false,
      name_prefix: "jh",
      name_length: 10,
      auto_create_on_lease: true,
      enabled: true,
      disable_admin_password_check: false,
      server_version: "v1.10.2",
      last_tested_at: NOW - 120,
      last_error: "",
      created_at: NOW - 86400 * 3,
      updated_at: NOW - 120,
      has_admin_password: true,
      admin_password_state: "configured",
      masked_admin_password: "adm***9f",
      has_site_password: false,
      site_password_state: "missing",
      masked_site_password: "",
    },
  ];

  const mailMessages = [
    {
      folder: "inbox",
      from: "Acme Verify <no-reply@acme-example.com>",
      subject: "Your verification code is 481920",
      received_at: "今天 14:02",
      primary_code: "481920",
      primary_link: "",
      sanitized_body:
        "Hi,\n\nUse the code below to finish signing in. It expires in 10 minutes.\n\n    481920\n\nIf you did not request this, ignore this email.\n\n— Acme",
    },
    {
      folder: "inbox",
      from: "Acme Accounts <accounts@acme-example.com>",
      subject: "Confirm your email address",
      received_at: "今天 14:01",
      primary_code: "",
      primary_link: "https://acme-example.com/verify?token=demo-verify-token",
      sanitized_body:
        "Welcome!\n\nConfirm your address to activate the account:\n\nhttps://acme-example.com/verify?token=demo-verify-token\n\nThis link expires in 24 hours.",
    },
    {
      folder: "junkemail",
      from: "Acme Verify <no-reply@acme-example.com>",
      subject: "Sign-in code: 736104",
      received_at: "今天 13:58",
      primary_code: "736104",
      primary_link: "",
      sanitized_body: "Your sign-in code is 736104. Do not share it with anyone.",
    },
  ];

  const sessions = [
    {
      id: "a91f3c7e2b04d5a8",
      ip: "192.168.1.24",
      ua: "Chrome 141 · Windows · desktop",
      last_seen_at: NOW - 12,
      created_at: NOW - 3600,
    },
    {
      id: "5d20b8c4f1e97a36",
      ip: "192.168.1.77",
      ua: "Safari 18 · iOS · mobile",
      last_seen_at: NOW - 640,
      created_at: NOW - 86400,
    },
    {
      id: "c7034ae9b15d82f0",
      ip: "192.168.1.31",
      ua: "Firefox 133 · macOS · desktop",
      last_seen_at: NOW - 7200,
      created_at: NOW - 172800,
    },
  ];

  const changelogEntries = [
    {
      version: "v1.1.0",
      date: "2026-12-11",
      headline: "登录鉴权、移动端适配与可选 HTTPS",
      body:
        "### 新增\n\n" +
        "- **控制台登录鉴权**：首次访问引导设置管理员密码，此后需登录才能访问。\n" +
        "  - 密码使用 `hashlib.scrypt` 加盐哈希，仅存于宿主 `data/secrets.json`（0600）。\n" +
        "  - 会话为服务端会话表，Cookie 为 `HttpOnly + SameSite=Lax`，经 HTTPS 时追加 `Secure`。\n" +
        "  - `/api/*`、`/ws/events`、`/novnc/*` 全部纳入鉴权。\n" +
        "- **移动端布局**：≤820px 自动切换为底部导航与抽屉侧栏。\n" +
        "- **可选 HTTPS 反代**：`docker compose --profile https up -d`。\n\n" +
        "### 变更\n\n" +
        "- **局域网 HTTP 成为默认路径**：默认监听 `0.0.0.0:10000`，手机直连即可。\n" +
        "- Caddy 改为可选 profile，不启用时不占端口。\n\n" +
        "### 修复\n\n" +
        "- 登录页确认密码框与加载动画常驻：该页不加载 `styles.css`，缺少 `.hidden` 规则。\n" +
        "- 会话搜索框被浏览器自动填充用户名，进而过滤掉会话列表。",
    },
    {
      version: "v1.0.2",
      date: "2026-12-11",
      headline: "协议优先逆向分析与免重打镜像一键热更新",
      body: "- 协议优先的逆向分析工作流。\n- 应用内热更新：无需重打镜像即可更新自身、Camoucat 与 REA。",
    },
    {
      version: "v1.0.1",
      date: "2026-12-11",
      headline: "多会话与单会话多浏览器真并发隔离",
      body: "",
    },
    {
      version: "v1.0",
      date: "2026-12-11",
      headline: "翩若惊鸿，落地无声",
      body: "首个版本。纯 Docker 三容器隔离架构、Camoucat × REA、多协议代理池、内置双引擎邮箱、多协议流式 AI 核心。",
    },
  ];

  const workspaceTree = {
    "": [
      { name: "tmp", is_dir: true, size: 0 },
      { name: "workspace", is_dir: true, size: 0 },
      { name: "artifacts", is_dir: true, size: 0 },
    ],
    workspace: [
      { name: "results.json", is_dir: false, size: 4821 },
      { name: "notes.md", is_dir: false, size: 1240 },
    ],
    tmp: [{ name: "demo", is_dir: true, size: 0 }],
    "tmp/demo": [
      { name: "case_flow.py", is_dir: false, size: 6120 },
      { name: "extract_sign.py", is_dir: false, size: 3480 },
    ],
    artifacts: [
      { name: "network.har", is_dir: false, size: 812400 },
      { name: "web_bundle", is_dir: true, size: 0 },
      { name: "case2_sign.json", is_dir: false, size: 980 },
    ],
    "artifacts/web_bundle": [{ name: "app.4f2c.js", is_dir: false, size: 214880 }],
  };

  /* ------------------------------------------------------------- state helpers */

  function loadPersisted() {
    try {
      return JSON.parse(localStorage.getItem(LOCAL_KEY) || "{}");
    } catch (_) {
      return {};
    }
  }

  function savePersisted(patch) {
    try {
      localStorage.setItem(LOCAL_KEY, JSON.stringify({ ...loadPersisted(), ...patch }));
    } catch (_) {
      /* private mode — the demo still works, it just forgets */
    }
  }

  function buildDemoReaToolsComponents(arch) {
    const items = [
      { id: "jdk", name: "Temurin JDK 25", version: "25", installed: false, size_bytes: 0, error: "" },
    ];
    if (arch === "x64") {
      items.push({ id: "ghidra", name: "Ghidra", version: "12.2", installed: false, size_bytes: 0, error: "" });
    }
    items.push(
      { id: "jadx-mcp", name: "jadx-headless-mcp", version: "0.8.0", installed: false, size_bytes: 0, error: "" },
      { id: "apktool", name: "Apktool", version: "3.0.3", installed: false, size_bytes: 0, error: "" }
    );
    if (arch === "x64") {
      items.push({ id: "rizin", name: "Rizin", version: "0.9.1", installed: false, size_bytes: 0, error: "" });
    }
    return items;
  }

  const rtState = {
    app: {
      name: "jinghong",
      current_version: "1.1.0",
      image_version: "1.1.0",
      runtime_mode: "image",
      active_release_id: "",
      active_code_root: "/app",
      repo: "JamesZhaoY/jinghong",
      repo_url: "https://github.com/JamesZhaoY/jinghong",
      releases_url: "https://github.com/JamesZhaoY/jinghong/releases",
      latest_version: "1.1.0",
      latest_tag: "v1.1.0",
      release_name: "jinghong v1.1.0 — 登录鉴权、移动端适配与可选 HTTPS",
      release_url: "https://github.com/JamesZhaoY/jinghong/releases/tag/v1.1.0",
      release_notes: "",
      update_available: false,
      can_hot_update: false,
      can_rollback: false,
      rollback_target_version: "",
      docker_rebuild_required: false,
      changed_docker_files: [],
      reload_supervisor_ready: true,
      runtime_mode_label: "镜像内置",
      last_checked_at: NOW - 120,
      check_error: "",
      running: false,
      phase: "",
      progress: 0,
      message: "",
      log: ["[12:00:00] [jinghong] 演示环境已就绪"],
      docker_rebuild_command: "git pull && docker compose up -d --build",
    },
    camoucat: {
      installed: true,
      version: "144.0",
      latest_version: "144.0",
      update_available: false,
      running: false,
      phase: "ready",
      progress: 100,
      message: "已就绪",
      size_bytes: 1181116006,
      installed_at: NOW - 86400 * 6,
      last_checked_at: NOW - 200,
      mode: "",
    },
    rea: {
      installed: true,
      version: "2.4.1",
      latest_version: "2.4.1",
      update_available: false,
      running: false,
      phase: "ready",
      progress: 100,
      message: "已就绪",
      size_bytes: 268435456,
      installed_at: NOW - 86400 * 6,
      last_checked_at: NOW - 200,
      mode: "",
    },
    reaTools: {
      enabled: false,
      phase: "idle",
      running: false,
      progress: 0,
      message: "",
      installed: false,
      arch: "arm64",
      size_bytes: 0,
      installed_at: 0,
      components: buildDemoReaToolsComponents("arm64"),
      log: [],
    },
  };

  const runtimeLog = [
    "本演示不会真正初始化运行时：Camoucat 与 REA 显示为已就绪仅为界面演示。",
    "Camoucat 144.0 · REA 2.4.1",
  ];

  /* ------------------------------------------------------------------- helpers */

  const clone = (v) => JSON.parse(JSON.stringify(v));

  function jsonResponse(data, status) {
    const body = JSON.stringify(data === undefined ? {} : data);
    return new Response(body, {
      status: status || 200,
      headers: { "Content-Type": "application/json; charset=utf-8" },
    });
  }

  function notFound(path) {
    return jsonResponse({ detail: `demo: endpoint not mocked — ${path}` }, 404);
  }

  function splitPath(raw) {
    const clean = String(raw || "").split("?")[0];
    return clean.split("/").filter(Boolean);
  }

  function randomId(prefix) {
    return prefix + Math.random().toString(16).slice(2, 12);
  }

  /* --------------------------------------------------------- agent run replay */

  // The scripted trajectory. Each entry is one event the live server would emit; the
  // `delay` field is how long to wait before pushing it, so the replay has real pacing.
  function buildTrajectory(runId, prompt) {
    const events = [];
    const push = (delay, kind, payload) => events.push({ delay, kind, payload });
    const T0 = Date.now() / 1000;

    let t = 0;
    const step = (kind, payload, delay) => {
      t += delay === undefined ? 900 : delay;
      push(t, kind, { ts: T0 + t, ...payload });
    };

    const msg = (...chunks) => {
      let base = "";
      chunks.forEach((c) => {
        base += c;
        step("assistant_delta", { step: 1, msg_id: "m1", delta: c }, 26);
      });
      return base;
    };

    step("user_message", { content: prompt || "演示：还原目标接口的签名参数并验证登录链路。" }, 60);

    // Interactive adaptive HITL demo trajectories (enables trying all 6 HITL card styles in Demo mode).
    const pText = String(prompt || "");
    const hitlCases = [
      {
        re: /多选|multi_choice/i,
        payload: {
          title: "选择导出格式",
          reason: "请选择需要导出的结果格式（可多选，或自定义其他格式）",
          hitl_kind: "multi_choice",
          options: [
            { value: "json", label: "JSON 结构化数据", description: "适合程序二次处理", recommended: true },
            { value: "csv", label: "CSV 表格", description: "适合 Excel / 表格分析" },
          ],
          allow_custom: true,
        },
      },
      {
        re: /单选|选择方案|邮箱方案|hitl_choice/i,
        payload: {
          title: "选择邮箱方案",
          reason: "请选择本次注册任务使用的邮箱引擎",
          hitl_kind: "choice",
          options: [
            { value: "domain", label: "Cloudflare 域名邮箱", description: "自动按需创建独立域名地址", recommended: true },
            { value: "icloud", label: "iCloud 隐私邮箱", description: "使用 Hide-My-Email 池" },
          ],
          allow_custom: true,
        },
      },
      {
        re: /确认提交|确认操作|hitl_confirm/i,
        payload: {
          title: "请确认敏感操作",
          reason: "是否确认继续提交该笔配置变更？",
          hitl_kind: "confirm",
        },
      },
      {
        re: /访问口令|密码输入|hitl_secret/i,
        payload: {
          title: "输入访问口令",
          reason: "请输入目标系统的临时访问口令（仅用于本次鉴权，不会明文留存）",
          hitl_kind: "input",
          secret: true,
          placeholder: "请输入临时口令…",
        },
      },
      {
        re: /短信验证码|输入验证码|hitl_otp/i,
        payload: {
          title: "输入 6 位验证码",
          reason: "请输入手机/邮箱收到的 6 位动态验证码",
          hitl_kind: "otp",
          code_length: 6,
          show_browser: false,
        },
      },
      {
        re: /滑块验证|人工接管|hitl_browser/i,
        payload: {
          title: "浏览器人工接管",
          reason: "页面出现 Cloudflare Turnstile 滑块验证，请打开实时浏览器完成后继续",
          hitl_kind: "browser",
          show_browser: true,
          browser_id: "default",
        },
      },
    ];
    if (/\[demo-cvv\]/i.test(pText)) {
      const reqId = randomId("refreq_");
      step("thinking", { step: 1, model: providers[0].model, msg_id: "m1" }, 100);
      step(
        "reference_requested",
        {
          request_id: reqId,
          tool: "vault_card_cvv",
          target: "vault_demo_card",
          label: "Visa 美元主卡",
          target_kind: "vault",
          detail: {
            entry_kind: "bank_card",
            card_masked: "4242 •••• •••• 4242",
            card_expiry: "08/28",
            card_brand: "Visa",
          },
        },
        140
      );
      return events;
    }

    const matchedHitl = hitlCases.find((c) => c.re.test(pText));
    if (matchedHitl) {
      step("thinking", { step: 1, model: providers[0].model, msg_id: "m1" }, 120);
      step("waiting_for_human", matchedHitl.payload, 140);
      return events;
    }

    step("thinking", { step: 1, model: providers[0].model, msg_id: "m1" }, 500);
    step(
      "reasoning",
      {
        step: 1,
        msg_id: "m1",
        text:
          "目标接口带一个 sign 参数。先按协议优先策略：分配代理槽位 → 直接取页面与 JS 资源 → 用 REA 分析签名逻辑。只有在协议层不可行时才降级到 Camoucat。",
      },
      700
    );
    step("reasoning_delta", { step: 1, msg_id: "m1", delta: "先确认出口指纹与页面可达性。" }, 300);
    step("reasoning", { step: 1, msg_id: "m1", text: "先确认出口指纹与页面可达性。" }, 200);
    msg("先分配代理槽位并对齐出口画像，然后直接走协议层探测目标接口。");

    const tools = [
      {
        name: "proxy_allocate_slot",
        args: { slot_id: 1, region: "sg", sticky_session: "demo" },
        result: {
          slot: {
            slot_id: 1,
            mode: "proxy",
            proxy_url: "socks5h://user:demo-pass@sg1.example.net:1080",
            geo_profile: { ip: "203.0.113.24", country_code: "SG", timezone: "Asia/Singapore" },
          },
        },
        dur: 1240,
      },
      {
        name: "protocol_http_request",
        args: { url: "https://acme-example.com/api/login", method: "POST", browser_id: "default" },
        result: {
          status: 200,
          protocol_supported: true,
          json: { ok: true, nonce: "demo-nonce", sign: "a1f39c..." },
        },
        dur: 640,
      },
      {
        name: "rea_analyze_js_bundle",
        args: { path: "/sandbox/artifacts/web_bundle/app.4f2c.js" },
        result: {
          evidence_id: "ev_3f91c0a7b2d84e15",
          summary: { signer: "sign(params)", algorithm: "sha256(md5(sorted_params) + nonce)" },
        },
        dur: 5120,
      },
      {
        name: "sandbox_run_python",
        args: { script_path: "/sandbox/tmp/demo/extract_sign.py" },
        result: { exit_code: 0, stdout: "sign(demo)=7c31a90be4d2\n" },
        dur: 3980,
      },
      {
        name: "result_read",
        args: { evidence_id: "ev_3f91c0a7b2d84e15", path: "summary.algorithm" },
        result: { content: "sha256(md5(sorted_params) + nonce)" },
        dur: 240,
      },
      {
        name: "mail_wait_verification",
        args: { address: "scraps-ploys4q@icloud.com", timeout_sec: 60 },
        result: { primary_code: "481920", folder: "inbox" },
        dur: 6040,
      },
    ];

    tools.forEach((tool) => {
      const callId = randomId("call_");
      step("tool_start", { step: 1, tool_call_id: callId, tool: tool.name, arguments: tool.args }, 620);
      step(
        "tool_end",
        {
          step: 1,
          tool_call_id: callId,
          tool: tool.name,
          duration_ms: tool.dur,
          ok: true,
          result_preview: JSON.stringify(tool.result),
        },
        420
      );
    });

    step(
      "assistant_message",
      {
        step: 1,
        msg_id: "m2",
        content:
          "签名算法已还原并在协议层验证通过：\n\n" +
          "```\nsign(params) = sha256(md5(sorted_params) + nonce)\n```\n\n" +
          "验证码已从收件箱取回并完成校验。完整结果见工作空间 `results.json`。",
      },
      700
    );
    step(
      "usage",
      {
        step: 1,
        reported: true,
        turn: { prompt_tokens: 12480, completion_tokens: 2160, cached_tokens: 8192 },
        totals: { prompt_tokens: 184320 + 12480, completion_tokens: 24180 + 2160, cached_tokens: 96000 + 8192, calls: 61 },
      },
      120
    );
    step("status_change", { status: "completed", note: "演示脚本执行完毕。" }, 500);

    return events;
  }

  /* ------------------------------------------------------------------- routing */

  const demo = {
    analysis: new Map(),
    providers: clone(providers),
    proxies: clone(proxies),
    runs: clone(runs),
    folders: clone(folders),
    mailAccounts: clone(mailAccounts),
    domainProviders: clone(domainProviders),
    uploads: new Map(),
    browserSessions: {},
    pendingHitlSecret: new Map(),
    sessions: clone(sessions),
    settings: {
      icloud_prime_url: "http://127.0.0.1:8081",
      has_icloud_prime_token: false,
      icloud_prime_token_unreadable: false,
      icloud_prime_token_mismatch: false,
      masked_icloud_prime_token: "",
      proxy_rotation_strategy: "round_robin",
      proxy_chain_mode: "auto",
      proxy_chain_url: "",
      allow_direct_egress_fallback: false,
      block_heavy_media_default: false,
      proxy_direct_downloads: true,
      proxy_direct_static_cdns: true,
      proxy_direct_domains: [],
      proxy_block_trackers: true,
      yescaptcha_api_base: "https://api.yescaptcha.com",
      has_yescaptcha_key: false,
      yescaptcha_key_status: "missing",
      yescaptcha_key_unreadable: false,
      yescaptcha_key_bound_base: "",
      masked_yescaptcha_key: "",
    },
    vaultEntries: [
      { id: "vault_demo1", site: "chat.together.ai", kind: "account", label: "Chat 站点账号", account: "aaffdiwc@hotmail.com", note: "Clerk 单会话模式", status: "active", source: "agent", created_at: NOW - 86400, updated_at: NOW - 600, last_used_at: 0 },
      { id: "vault_demo2", site: "api.together.ai", kind: "api_key", label: "API Key · 主账号", account: "key_live_3f9a", note: "与站点账号两套体系", status: "active", source: "manual", created_at: NOW - 172800, updated_at: NOW - 86400, last_used_at: 0 },
      { id: "vault_demo3", site: "icloud.com", kind: "account", label: "iCloud 隐藏邮箱", account: "alias+reg41@icloud.com", note: "别名池剩余 41", status: "review", source: "agent", created_at: NOW - 259200, updated_at: NOW - 259200, last_used_at: 0 },
      { id: "vault_demo_2fa", site: "chat.together.ai", kind: "totp", label: "主账号 2FA 令牌", account: "aaffdiwc@hotmail.com", note: "RFC 6238 动态码（种子不暴露）", status: "active", source: "manual", created_at: NOW - 43200, updated_at: NOW - 1200, last_used_at: NOW - 120 },
      {
        id: "vault_demo_card",
        site: "stripe.com",
        kind: "bank_card",
        label: "Visa 美元主卡",
        account: "ZHANG SAN",
        note: "API 账单与订阅扣款",
        status: "active",
        source: "manual",
        created_at: NOW - 36000,
        updated_at: NOW - 900,
        last_used_at: 0,
        card_info: {
          masked_number: "4242 •••• •••• 4242",
          last4: "4242",
          expiry: "08/28",
          brand: "Visa",
          has_cvv: true,
        },
        _demo_card: {
          card_number: "4242424242424242",
          card_number_formatted: "4242 4242 4242 4242",
          expiry: "08/28",
          cvv: "842",
        },
      },
    ],
    documents: [
      { id: "doc_demo1", site: "chat.together.ai", title: "sign/auth-token 参数还原", summary: "签名由时间戳、路径与固定盐拼接后 SHA-256", body_md: "## 签名参数构成\n\n请求头 `x-sign` 由三部分组成。\n\n## 依赖凭据\n\n- cred_8f21a\n", tags: ["sign"], version: 3, confidence: "high", source_run_id: "run_demo_sign", created_at: NOW - 86400, updated_at: NOW - 3600 },
      { id: "doc_demo2", site: "chat.together.ai", title: "注册链路与验证码策略", summary: "6 位数字码，非点击链接", body_md: "## 注册\n\n邮箱验证码为 6 位数字。\n", tags: ["register"], version: 1, confidence: "medium", source_run_id: "", created_at: NOW - 200000, updated_at: NOW - 200000 },
    ],
    sourceScripts: [
      {
        id: "src_demo1",
        site: "chat.together.ai",
        title: "协议批量注册与 API Key 提取脚本",
        filename: "together_batch_register.py",
        language: "python",
        description: "完整单文件协议注册脚本，默认使用系统代理池与系统邮箱池，支持动态轮换出口 IP 与自动接码。",
        tags: ["protocol", "register", "batch"],
        default_use_proxy: true,
        default_proxy_region: "any",
        default_use_mail: true,
        default_mail_provider: "any",
        default_mail_domain: "",
        version: 1,
        source_run_id: "run_demo_regflow",
        last_run_at: NOW - 1800,
        last_run_status: "succeeded",
        created_at: NOW - 7200,
        updated_at: NOW - 1800,
        code: [
          "#!/usr/bin/env python3",
          '"""协议层批量注册 + 邮箱接码 + 推理验证（单文件完整交付版）"""',
          "",
          "import argparse",
          "import time",
          "import jinghong_runtime as jh",
          "",
          "",
          "def main() -> None:",
          '    parser = argparse.ArgumentParser(description="协议批量注册脚本")',
          '    parser.add_argument("--count", type=int, default=2, help="批量注册账号数量")',
          '    parser.add_argument("--mode", choices=["protocol", "verify"], default="protocol", help="执行模式")',
          '    parser.add_argument("--delay", type=float, default=1.0, help="单轮间隔秒数")',
          '    parser.add_argument("--rotate-per-case", action="store_true", help="每轮强制轮换系统代理出口")',
          "    args = parser.parse_args()",
          "",
          '    print(f"启动模式={args.mode} 计划轮次={args.count}")',
          "    for i in range(1, args.count + 1):",
          "        if args.rotate_per_case:",
          "            jh.rotate_proxy()",
          "        mail = jh.lease_email(target_scope='chat.together.ai')",
          "        ident = jh.generate_identity()",
          '        print(f"[{i}/{args.count}] 邮箱={mail[\'email\']} 用户={ident[\'identities\'][0][\'username\']}")',
          "        time.sleep(args.delay)",
          '    print("全部轮次执行完成")',
          "",
          "",
          'if __name__ == "__main__":',
          "    main()",
          "",
        ].join("\n"),
      },
    ],
    sourceExecutions: [],
    sourceRevisions: {},
    browserProfiles: [
      { id: "bprof_demo1", name: "Together 美区已登录主号", site: "chat.together.ai", cookie_count: 14, origin_count: 1, proxy_region: "us", created_at: NOW - 86400, updated_at: NOW - 1800 },
    ],
    sourceExecTimers: {},
    proposals: [
      { id: "prop_demo1", kind: "credential", title: "chat.together.ai · 账号 + 密码", site: "chat.together.ai", summary: "批量注册产出", agent_label: "Agent", status: "pending", created_at: NOW - 120, payload_json: JSON.stringify({ label: "Chat 站点账号", account: "aaffdiwc@hotmail.com" }), content_hash: "9c1f7a3e5b2d48c0a6f1a2b3c4d5e6f7" },
      { id: "prop_demo2", kind: "document", title: "sign/auth-token 参数还原", site: "chat.together.ai", summary: "研究结果归档", agent_label: "Agent", status: "pending", created_at: NOW - 1080, payload_json: JSON.stringify({ title: "sign/auth-token 参数还原", body_md: "## 结论\n\n固定盐来自 client_config。\n" }), content_hash: "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d" },
    ],
    currentRunId: "",
    eventSubscribers: [],
  };

  function statusPayload() {
    return {
      workbench: "jinghong",
      app: clone(rtState.app),
      docker: {
        online: true,
        sandbox_reachable: true,
        sandbox: { browser_sessions: clone(demo.browserSessions), cpu_percent: 6.2, mem_used_mb: 812 },
        gateway: { online: true, slots_active: Math.max(1, Object.keys(demo.browserSessions).length) },
      },
      mail_counts: {
        total: demo.mailAccounts.length,
        microsoft: demo.mailAccounts.filter((a) => a.source === "hotmail").length,
        icloud: demo.mailAccounts.filter((a) => a.source === "icloud").length,
        domain: demo.mailAccounts.filter((a) => a.source === "domain").length,
      },
      maildesk_cached_accounts: demo.mailAccounts.length,
      providers_count: demo.providers.length,
      proxies_count: demo.proxies.length,
      runtimes: {
        ready_count: 2,
        total_count: 2,
        updates_count: 0,
        camoucat_installed: true,
        camoucat_update_available: false,
        rea_installed: true,
        rea_update_available: false,
      },
      settings: clone(demo.settings),
    };
  }

  function runsPayload(archived) {
    const list = demo.runs.filter((r) => Boolean(r.is_archived) === Boolean(archived));
    return {
      runs: clone(list),
      counts: {
        active: demo.runs.filter((r) => !r.is_archived).length,
        archived: demo.runs.filter((r) => r.is_archived).length,
        pinned: demo.runs.filter((r) => r.is_pinned).length,
      },
      folders: clone(demo.folders),
    };
  }

  function fsListing(relPath) {
    // 前端传的是沙盒绝对路径（/sandbox/workspace），fixtures 用相对键（workspace）。
    const key = String(relPath || "")
      .replace(/^\/sandbox\/?/, "")
      .replace(/^\/+|\/+$/g, "");
    const entries = workspaceTree[key];
    if (!entries) return null;
    const rel = key;
    const parent = rel ? rel.split("/").slice(0, -1).join("/") : null;
    return {
      path: `/sandbox/${rel}`.replace(/\/$/, ""),
      rel_path: rel || ".",
      parent_rel_path: parent,
      is_dir: true,
      entries: entries.map((e) => {
        const childRel = rel ? `${rel}/${e.name}` : e.name;
        return {
          name: e.name,
          path: `/sandbox/${childRel}`,
          rel_path: childRel,
          is_dir: e.is_dir,
          mtime: NOW - 3600,
          size: e.size,
          rel_path: childRel,
          path: `/sandbox/${childRel}`,
        };
      }),
    };
  }

  /* --------------------------------------------------------------- event sink */

  function emit(eventName, data) {
    if (eventName === "agent_event" && data?.run_id) captureDemoStep(data);
    demo.eventSubscribers.slice().forEach((fn) => {
      try {
        fn({ event: eventName, data });
      } catch (_) {
        /* a subscriber that throws must not stop the replay */
      }
    });
  }

  let replayTimer = 0;

  function stopReplay() {
    if (replayTimer) {
      clearTimeout(replayTimer);
      replayTimer = 0;
    }
  }

  function startReplay(runId, prompt, attachments) {
    stopReplay();
    const events = buildTrajectory(runId, prompt);
    if (Array.isArray(attachments) && attachments.length && events.length && events[0].kind === "user_message") {
      events[0] = {
        ...events[0],
        payload: { ...events[0].payload, attachments: clone(attachments) },
      };
    }
    let idx = 0;
    const tick = () => {
      if (idx >= events.length) {
        replayTimer = 0;
        return;
      }
      const item = events[idx];
      idx += 1;
      if (item.kind === "waiting_for_human" || item.kind === "reference_requested") {
        const r = demo.runs.find((x) => x.id === runId);
        if (r) r.status = "waiting_for_human";
        if (item.kind === "waiting_for_human") {
          demo.pendingHitlSecret.set(runId, Boolean(item.payload && item.payload.secret));
        } else {
          if (!demo.pendingRefReqId) demo.pendingRefReqId = new Map();
          demo.pendingRefReqId.set(runId, String(item.payload?.request_id || ""));
        }
      }
      emit("agent_event", { run_id: runId, kind: item.kind, ...item.payload });
      const next = events[idx];
      const wait = next ? Math.max(40, Math.min(1400, next.delay - item.delay)) : 0;
      replayTimer = setTimeout(tick, wait);
    };
    replayTimer = setTimeout(tick, 220);
  }

  /* -------------------------------------------------------------------- fetch */

  function analysisFor(runId) {
    if (!demo.analysis.has(runId)) {
      const items = [1, 2].map((step) => {
        const content = JSON.stringify({ step, result: "ok", records: step * 12 }, null, 2);
        return { run_id: runId, evidence_id: "ev_demo000" + step, tool: "task_checkpoint", kind: "task",
          summary: { records: "number", result: "string" }, content, chars: content.length,
          retained: false, documents: [], created_at: NOW - 90 + step, expires_at: NOW + 604800 };
      });
      demo.analysis.set(runId, { items, mode: "auto", selected_ids: [] });
    }
    return demo.analysis.get(runId);
  }

  const projectFixtures = [{
    id: "project_docs", name: "文档站 · 发布验收", description: "整理文档站的版本说明与发布检查清单。",
    version: 1, environments: [{ name: "预发布", url: "https://docs.example.org" }],
    links: { runs: [], sources: [], documents: [] },
  }];
  const templateFixtures = [{
    id: "template_test", project_id: "project_docs", name: "文档站发布清单", version: 1,
    prompt: "请整理 {{版本}} 的发布验收清单，逐项写明预期结果。", policy: "readonly",
    parameters: [{ name: "版本", kind: "text" }], rules: [{ name: "包含版本号", kind: "contains", expected: "{{版本}}" }],
    max_steps: 0, max_tokens: 0, max_cost_usd: 0, updated_at: NOW,
  }];
  const templateHistory = new Map([["template_test", [clone(templateFixtures[0])]]]);

  function projectResponse(seg, params, method, body) {
    const [, , id, action, kind, target] = seg;
    const inventory = { runs: demo.runs, documents: demo.documents, sources: demo.sourceScripts };
    if (!id && method === "GET") {
      const projects = projectFixtures.map(({ links, ...item }) => ({
        ...item, run_count: links.runs.length, document_count: links.documents.length, source_count: links.sources.length,
        template_count: templateFixtures.filter((row) => row.project_id === item.id).length,
      }));
      return jsonResponse({ projects });
    }
    if (!id && method === "POST") {
      const item = { ...body, id: "project_" + Date.now(), version: 1, links: { runs: [], documents: [], sources: [] } };
      projectFixtures.unshift(item);
      return jsonResponse({ id: item.id });
    }
    const project = projectFixtures.find((row) => row.id === id);
    if (!project) return notFound(id);
    if (!action && method === "DELETE") {
      projectFixtures.splice(projectFixtures.indexOf(project), 1);
      templateFixtures.forEach((row) => { if (row.project_id === id) row.project_id = ""; });
      return jsonResponse({ deleted: true });
    }
    if (!action && method === "PUT") {
      Object.assign(project, body, { version: project.version + 1 });
      return jsonResponse({ id });
    }
    const resource = action === "runs" ? "runs" : kind;
    const ids = project.links[resource];
    if (!Array.isArray(ids)) return notFound(action);
    if (method === "GET") {
      const query = (params.get("q") || "").toLowerCase();
      const offset = Number(params.get("offset")) || 0;
      const rows = inventory[resource].filter((row) => ids.includes(row.id) === (params.get("linked") !== "false")
        && (row.title + " " + row.id).toLowerCase().includes(query));
      return jsonResponse({ items: rows.slice(offset, offset + 50).map(({ id, title, status, site, version, updated_at }) =>
        ({ id, title, status, site, version, updated_at })), more: rows.length > offset + 50 });
    }
    const key = target || body.run_id;
    if (method === "DELETE") project.links[resource] = ids.filter((value) => value !== key);
    else if (!ids.includes(key)) ids.push(key);
    return jsonResponse({ linked: method !== "DELETE" });
  }

  function templateResponse(seg, params, method, body) {
    const [, , id, action, version] = seg;
    if (!id && method === "GET") {
      const project = params.get("project_id");
      return jsonResponse({ templates: templateFixtures.filter((item) => project === null || item.project_id === project) });
    }
    if (id === "from-run") {
      const run = demo.runs.find((row) => row.id === action);
      return jsonResponse({ name: run?.title || "测试报告", prompt: "根据本次记录编写 {{版本}} 测试报告。" });
    }
    if (!id && method === "POST") {
      const item = { ...body, id: "template_" + Date.now(), updated_at: Date.now() / 1000, version: 1 };
      templateFixtures.unshift(item);
      templateHistory.set(item.id, [clone(item)]);
      return jsonResponse({ id: item.id, version: item.version });
    }
    const template = templateFixtures.find((item) => item.id === id);
    if (!template) return notFound(id);
    const history = templateHistory.get(id);
    if (method === "DELETE") {
      templateHistory.delete(id);
      templateFixtures.splice(templateFixtures.indexOf(template), 1);
      return jsonResponse({ deleted: true });
    }
    if (method === "PUT") {
      Object.assign(template, body, { version: template.version + 1, updated_at: Date.now() / 1000 });
      history.unshift(clone(template));
      return jsonResponse({ id, version: template.version });
    }
    if (action === "revisions") {
      const previous = clone(history.find((row) => row.version === Number(version)));
      for (const key of ["id", "project_id", "version", "updated_at"]) delete previous[key];
      return jsonResponse(previous);
    }
    if (action === "preview") {
      const fill = (text) => text.replace(/\{\{([^{}]+)\}\}/g, (_, name) => body.values[name] || "");
      const { project_id, policy, prompt, max_steps, max_tokens, max_cost_usd, rules } = template;
      return jsonResponse({ template_id: id, project_id, policy, prompt: fill(prompt), max_steps, max_tokens, max_cost_usd,
        rules: rules.map((rule) => ({ ...rule, expected: fill(rule.expected || "") })) });
    }
    return jsonResponse({ template, revisions: history.map((row) => ({ version: row.version, created_at: row.updated_at })) });
  }

  const knowledgeLife = new Map();
  const knowledgeSkills = [{
    id: "skill_demo", name: "review-report", version: 1, source: "zip", enabled: true,
    description: "复核报告中的变更清单和证据。", body: "对照发布说明逐项检查，列出未核对的项目。",
  }];
  function knowledgeResponse(seg, params, method, body) {
    const [, , kind, id] = seg;
    const now = Date.now() / 1000;
    if (kind === "documents") {
      const documents = demo.documents.map((doc) => {
        const state = knowledgeLife.get(doc.id);
        const entry = { revision: 0, status: "draft", applicability: "", review_at: 0, expires_at: 0,
          verified_at: 0, ...state, tracked: !!state, id: doc.id, version: doc.version, updated_at: doc.updated_at };
        if (state && state.status !== "archived") {
          if (state.expires_at && state.expires_at <= now) entry.status = "expired";
          else if (["verified", "pending"].includes(state.status) &&
            (doc.updated_at !== state.updated_at || (state.review_at && state.review_at <= now))) entry.status = "review_due";
        }
        return entry;
      });
      if (!id) return jsonResponse({ documents, due_count: documents.filter((doc) => ["expired", "review_due"].includes(doc.status)).length });
      const doc = documents.find((item) => item.id === id);
      if (!doc || doc.revision !== body.revision || doc.updated_at !== body.updated_at) return jsonResponse({ detail: "请刷新文档" }, 409);
      const next = { ...body, id, revision: doc.revision + 1, tracked: true, verified_at: body.status === "verified" ? now : doc.verified_at };
      knowledgeLife.set(id, next);
      return jsonResponse(next);
    }
    if (kind === "skills") {
      if (!id && method === "GET") return jsonResponse({ skills: knowledgeSkills
        .filter(item => params.get("enabled") !== "true" || item.enabled)
        .map(({ body, ...meta }) => meta) });
      if (id === "github") return jsonResponse({detail: "静态演示仅支持 ZIP。Upload a ZIP in this demo."}, 400);
      if (id === "import" && method === "POST") {
        const items = body.skills.map(item => ({ item, existing: knowledgeSkills.find(skill => skill.name === item.name) }));
        if (items.some(({ item, existing }) => item.id !== existing?.id || item.version !== existing?.version)) return jsonResponse({ detail: "请刷新技能" }, 409);
        const imported = items.map(({item, existing}, index) => {
          const skill = { ...item, id: existing?.id || "skill_" + Date.now() + "_" + index, enabled: existing?.enabled ?? true,
            version: (existing?.version || 0) + 1, source: body.source };
          if (existing) Object.assign(existing, skill);
          else knowledgeSkills.push(skill);
          return { id: skill.id, version: skill.version };
        });
        return jsonResponse({ imported });
      }
      const skill = knowledgeSkills.find(item => item.id === id);
      if (method === "GET" && skill) return jsonResponse({ body: skill.body, version: skill.version });
      if (!skill || skill.version !== Number(body.version ?? params.get("version"))) return jsonResponse({ detail: "请刷新技能" }, 409);
      if (method === "DELETE") {
        knowledgeSkills.splice(knowledgeSkills.indexOf(skill), 1);
        return jsonResponse({ deleted: true });
      }
      if (method === "PUT") {
        skill.enabled = body.enabled;
        skill.version++;
        return jsonResponse({ enabled: skill.enabled });
      }
    }
    return jsonResponse({ detail: "Unknown knowledge action" }, 404);
  }

  const demoTurns = new Map();
  let demoTurnNumber = 0;

  function captureDemoStep(event) {
    const run = demo.runs.find(row => row.id === event.run_id);
    if (!run) return;
    const stamp = Date.now() / 1000;
    if (event.kind === "user_message") {
      demoTurns.set(run.id, [{
        execution_id: "demo_turn_" + ++demoTurnNumber, run_id: run.id, parent_execution_id: "",
        started_at: stamp, ended_at: null, status: "running", baseline: 0,
        summary: { tools: 0, failures: 0, checks: 0, passed: 0, duration_ms: 0, proposals: 0, validation: "not_run", cause: "" },
        timeline: [], prompt: event.content, reply: "", rules: [], frames: [], checks: [], history_available: true,
      }, ...(demoTurns.get(run.id) || [])]);
    }
    const turn = demoTurns.get(run.id)?.[0];
    if (!turn || !["user_message", "assistant_message", "tool_end", "status_change", "waiting_for_human", "reference_requested", "human_resumed"].includes(event.kind)) return;
    const step = { seq: turn.timeline.length + 1, ts: stamp, kind: event.kind };
    if (event.kind === "tool_end") {
      step.tool = event.tool;
      step.ok = event.ok;
      turn.summary.tools++;
      if (event.ok === false) turn.summary.failures++;
    }
    if (event.kind === "assistant_message" && !event.has_tool_calls) turn.reply = event.content || "";
    if (event.kind === "status_change") {
      step.status = turn.status = run.status = event.status;
      run.updated_at = stamp;
      if (["completed", "error", "stopped", "validation_failed"].includes(event.status)) turn.ended_at = stamp;
    }
    turn.timeline.push(step);
    turn.summary.duration_ms = Math.round((stamp - turn.started_at) * 1000);
  }

  function demoExecutionResponse(seg, method, body) {
    const turns = demo.runs.flatMap(run => demoTurns.get(run.id) || []);
    if (seg[2] === "baselines") return jsonResponse({ items: turns.filter(item => item.baseline)
      .map(item => ({ ...item, title: demo.runs.find(run => run.id === item.run_id).title })) });
    const item = turns.find(row => row.execution_id === seg[2]);
    if (!item) return jsonResponse({ detail: "执行记录不存在" }, 404);
    if (!seg[3] && method === "GET") return jsonResponse(item);
    if (seg[3] === "baseline" && method === "PUT") {
      if (!item.ended_at) return jsonResponse({ detail: "请先等待执行结束" }, 409);
      item.baseline = Number(body.enabled);
      return jsonResponse({ baseline: !!item.baseline });
    }
    if (seg[3] === "compare") {
      const base = turns.find(row => row.execution_id === seg[4]);
      if (!base) return jsonResponse({ detail: "基线不存在" }, 404);
      const metrics = ["duration_ms", "tools", "failures", "checks", "passed", "proposals"].map(key => ({
        key, current: item.summary[key], baseline: base.summary[key], delta: item.summary[key] - base.summary[key],
      }));
      return jsonResponse({ metrics, regressions: item.summary.failures > base.summary.failures ? ["failures"] : [],
        validation: item.summary.validation, baseline_validation: base.summary.validation });
    }
    if (seg[3] === "recheck" && method === "POST") {
      const steps = item.timeline.filter(step => !body.through_seq || step.seq <= body.through_seq);
      const checks = body.rules.map(rule => {
        const tools = steps.filter(step => step.kind === "tool_end" && (!rule.tool || rule.tool === step.tool));
        let result;
        if (rule.kind === "tool_limit" && rule.expected) result = tools.length <= Number(rule.expected);
        if (rule.kind === "tool_succeeded" && tools.length && rule.tool) result = tools.some(step => step.ok);
        if (item.reply && steps.includes(item.timeline.filter(step => step.kind === "assistant_message").at(-1))) {
          if (rule.kind === "contains" && rule.expected) result = item.reply.includes(rule.expected);
          if (rule.kind === "answer_min_chars" && rule.expected) result = item.reply.length >= Number(rule.expected);
        }
        return { name: rule.name, passed: result === true, status: result == null ? "unverified" : result ? "passed" : "failed",
          evidence: result == null ? "演示记录中没有可验证的证据" : "Demo · 本轮回放记录" };
      });
      return jsonResponse({ checks });
    }
    return jsonResponse({ detail: "演示环境不支持该操作" }, 409);
  }

  window.__demoFetch = async function (path, opts) {
    const method = String((opts && opts.method) || "GET").toUpperCase();
    const seg = splitPath(path);
    const route = `/${seg.join("/")}`;
    let body = {};
    try {
      body = opts && typeof opts.body === "string" ? JSON.parse(opts.body) : {};
    } catch (_) {
      body = {};
    }

    if (seg[1] === "knowledge") {
      return knowledgeResponse(seg, new URLSearchParams(String(path).split("?")[1] || ""), method, body);
    }
    if (route === "/api/site-archive") {
      const selected = new URLSearchParams(String(path).split("?")[1] || "").get("site");
      const sites = new Map();
      const links = new Map();
      for (const [kind, list] of Object.entries({docs: demo.documents, sources: demo.sourceScripts, vault: demo.vaultEntries})) {
        for (const asset of list) {
          const site = asset.site;
          if (!site || (selected && selected !== site)) continue;
          const row = sites.get(site) || {site, docs:0, sources:0, vault:0, vault_exact:true, updated_at:0};
          row[kind]++;
          row.updated_at = Math.max(row.updated_at, asset.updated_at || 0);
          sites.set(site, row);
          if (!links.has(site)) links.set(site, new Set());
          if (asset.source_run_id) links.get(site).add(asset.source_run_id);
        }
      }
      for (const row of sites.values()) row.runs = demo.runs.filter(run => links.get(row.site).has(run.id)).length;
      const runs = selected ? demo.runs.filter(run => links.get(selected)?.has(run.id)).map(({id,title,updated_at}) => ({id,title,updated_at})) : [];
      return jsonResponse({sites: [...sites.values()].sort((left,right) => right.updated_at - left.updated_at), runs});
    }
    if (route === "/api/control-center") {
      const alerts = demo.runs.filter((run) => ["error", "running", "waiting_for_human", "validation_failed"].includes(run.status))
        .map(({id, title, status}) => ({id, title, status}));
      return jsonResponse({alerts, changes: [], due_count: 0});
    }
    if (seg[1] === "agent" && seg[2] === "runs" && seg[4] === "regression") {
      if (method === "PUT") return jsonResponse({detail: "Demo: scheduling is unavailable"}, 409);
      return jsonResponse({minutes: 0, baseline_id: ""});
    }
    if (seg[1] === "projects" || seg[1] === "task-templates") {
      const params = new URLSearchParams(String(path).split("?")[1] || "");
      return (seg[1] === "projects" ? projectResponse : templateResponse)(seg, params, method, body);
    }
    // --- overview / vault / documents / proposals（新模块，字段与 host/app.py 对齐）
    if (route === "/api/overview") {
      return jsonResponse({
        runs_active: demo.runs.filter((r) => r.status === "running" || r.status === "waiting_for_human").length,
        runs_today: demo.runs.length,
        runs_total: demo.runs.length,
        pending_approvals: demo.proposals.filter((p) => p.status === "pending").length,
        documents: demo.documents.length,
        source_scripts: demo.sourceScripts.length,
        vault_entries: demo.vaultEntries.length,
        vault_sites: new Set(demo.vaultEntries.map((v) => v.site)).size,
        app_version: rtState.app.version,
        generated_at: Date.now() / 1000,
      });
    }
    const formatDemoCard = (rawNum, rawExp, rawCvv) => {
      const digits = String(rawNum || "").replace(/[\s\u00a0-]+/g, "");
      if (!/^\d{12,19}$/.test(digits)) return { error: "银行卡号须为 12–19 位数字" };
      const expClean = String(rawExp || "").trim();
      let mm = 0;
      let yy = -1;
      const sepMatch = /^(\d{1,4})\s*[/\-.\s]\s*(\d{1,4})$/.exec(expClean);
      if (sepMatch) {
        const left = sepMatch[1];
        const right = sepMatch[2];
        if (left.length === 4 && (right.length === 1 || right.length === 2)) {
          const yyyy = Number(left);
          if (yyyy < 2000 || yyyy > 2099) return { error: "有效日期年份须在 2000–2099 之间" };
          mm = Number(right);
          yy = yyyy % 100;
        } else if ((left.length === 1 || left.length === 2) && (right.length === 2 || right.length === 4)) {
          mm = Number(left);
          if (right.length === 4) {
            const yyyy = Number(right);
            if (yyyy < 2000 || yyyy > 2099) return { error: "有效日期年份须在 2000–2099 之间" };
            yy = yyyy % 100;
          } else {
            yy = Number(right);
          }
        }
      } else if (/^\d{4}$/.test(expClean)) {
        mm = Number(expClean.slice(0, 2));
        yy = Number(expClean.slice(2));
      } else if (/^\d{6}$/.test(expClean)) {
        const head4 = Number(expClean.slice(0, 4));
        const tail4 = Number(expClean.slice(2));
        if (head4 >= 2000 && head4 <= 2099) {
          yy = head4 % 100;
          mm = Number(expClean.slice(4));
        } else if (tail4 >= 2000 && tail4 <= 2099) {
          mm = Number(expClean.slice(0, 2));
          yy = tail4 % 100;
        }
      }
      if (mm < 1 || mm > 12 || yy < 0 || yy > 99) {
        return { error: "有效日期格式无效，请使用 MM/YY（例如 08/28）" };
      }
      const expiry = `${String(mm).padStart(2, "0")}/${String(yy).padStart(2, "0")}`;
      const cvv = String(rawCvv || "").trim();
      if (!/^\d{3,4}$/.test(cvv)) return { error: "CVV 安全码须为 3–4 位数字" };
      const midLen = digits.length - 8;
      const midChunks = [];
      for (let i = 0; i < midLen; i += 4) midChunks.push("•".repeat(Math.min(4, midLen - i)));
      const masked = `${digits.slice(0, 4)} ${midChunks.join(" ")} ${digits.slice(-4)}`;
      const formatted =
        digits.length === 15 && /^3[47]/.test(digits)
          ? `${digits.slice(0, 4)} ${digits.slice(4, 10)} ${digits.slice(10)}`
          : digits.replace(/(.{4})(?=.)/g, "$1 ");
      const brand = digits.startsWith("4")
        ? "Visa"
        : /^3[47]/.test(digits)
          ? "Amex"
          : digits.startsWith("62")
            ? "UnionPay"
            : /^(5[1-5]|222[1-9]|22[3-9]\d|2[3-6]\d{2}|27[01]\d|2720)/.test(digits)
              ? "Mastercard"
              : /^35(2[89]|[3-8]\d)/.test(digits)
                ? "JCB"
                : /^(6011|65|64[4-9])/.test(digits)
                  ? "Discover"
                  : "";
      return {
        card_info: { masked_number: masked, last4: digits.slice(-4), expiry, brand, has_cvv: true },
        _demo_card: { card_number: digits, card_number_formatted: formatted, expiry, cvv },
      };
    };
    const stripDemoVault = (v) => {
      const out = clone(v);
      delete out._demo_card;
      return out;
    };
    if (route === "/api/vault/entries") {
      if (method === "POST") {
        const kindVal = body.kind || "account";
        let cardExtra = {};
        if (kindVal === "bank_card") {
          const parsed = formatDemoCard(body.card_number, body.card_expiry, body.card_cvv);
          if (parsed.error) return jsonResponse({ detail: parsed.error }, 400);
          cardExtra = parsed;
        }
        const entry = {
          id: randomId("vault_"),
          site: body.site || "",
          kind: kindVal,
          label: body.label || "未命名条目",
          account: body.account || "",
          note: body.note || "",
          status: body.status || "active",
          source: "manual",
          created_at: Date.now() / 1000,
          updated_at: Date.now() / 1000,
          last_used_at: 0,
          ...cardExtra,
        };
        demo.vaultEntries.unshift(entry);
        return jsonResponse({ entry: stripDemoVault(entry) }, 201);
      }
      const params = new URLSearchParams(String(path).split("?")[1] || "");
      const site = (params.get("site") || "").trim();
      const kind = (params.get("kind") || "").trim();
      const status = (params.get("status") || "").trim().toLowerCase();
      const q = (params.get("q") || "").trim().toLowerCase();
      return jsonResponse({
        entries: demo.vaultEntries
          .filter(
            (v) =>
              (!params.get("domain") || v.site === params.get("domain")) &&
              (!site || v.site === site) &&
              (!kind || v.kind === kind) &&
              (!status || String(v.status || "active").toLowerCase() === status) &&
              (!q ||
                `${v.site} ${v.label} ${v.account} ${v.note} ${v.card_info?.last4 || ""} ${v.card_info?.brand || ""} ${v.card_info?.expiry || ""}`
                  .toLowerCase()
                  .includes(q))
          )
          .map(stripDemoVault),
      });
    }
    if (route === "/api/vault/entries/batch-delete" && method === "POST") {
      const ids = Array.isArray(body.ids) ? body.ids.map(String) : [];
      const before = demo.vaultEntries.length;
      demo.vaultEntries = demo.vaultEntries.filter((v) => !ids.includes(v.id));
      return jsonResponse({ deleted: before - demo.vaultEntries.length, requested: ids.length });
    }
    if (route === "/api/vault/entries/batch-status" && method === "POST") {
      const ids = Array.isArray(body.ids) ? body.ids.map(String) : [];
      const nextStatus = String(body.status || "active");
      let updated = 0;
      for (const v of demo.vaultEntries) {
        if (ids.includes(v.id)) {
          v.status = nextStatus;
          v.updated_at = Date.now() / 1000;
          updated += 1;
        }
      }
      return jsonResponse({ updated, requested: ids.length, status: nextStatus });
    }
    if (route === "/api/vault/sites") {
      const map = new Map();
      demo.vaultEntries.forEach((v) => {
        const cur = map.get(v.site) || { site: v.site, count: 0, last_updated: 0 };
        cur.count += 1;
        cur.last_updated = Math.max(cur.last_updated, v.updated_at);
        map.set(v.site, cur);
      });
      return jsonResponse({ sites: [...map.values()] });
    }
    if (seg[1] === "vault" && seg[2] === "entries" && seg[3]) {
      const id = seg[3];
      const entry = demo.vaultEntries.find((v) => v.id === id);
      if (seg[4] === "reveal") {
        if (!body.confirm) return jsonResponse({ detail: "需要二次确认" }, 400);
        if (!entry) return jsonResponse({ detail: "凭据条目不存在" }, 404);
        if (entry.kind === "bank_card" && entry._demo_card) {
          const cs = clone(entry._demo_card);
          const field = body.field || "all";
          const pub = stripDemoVault(entry);
          if (field === "card_number") {
            return jsonResponse({
              entry: { ...pub, card_secret: { card_number: cs.card_number, card_number_formatted: cs.card_number_formatted, expiry: cs.expiry } },
              secret: cs.card_number,
              revealed_at: Date.now() / 1000,
            });
          }
          if (field === "cvv") {
            return jsonResponse({
              entry: { ...pub, card_secret: { cvv: cs.cvv } },
              secret: cs.cvv,
              revealed_at: Date.now() / 1000,
            });
          }
          return jsonResponse({
            entry: { ...pub, card_secret: cs, secret: `${cs.card_number_formatted} · ${cs.expiry} · CVV ${cs.cvv}` },
            card_secret: cs,
            revealed_at: Date.now() / 1000,
          });
        }
        return jsonResponse({ entry: { ...stripDemoVault(entry), secret: "demo-secret-value" }, revealed_at: Date.now() / 1000 });
      }
      if (seg[4] === "totp") {
        if (!body.confirm) return jsonResponse({ detail: "需要确认才能生成动态验证码" }, 400);
        if (!entry) return jsonResponse({ detail: "凭据条目不存在" }, 404);
        const nowSec = Math.floor(Date.now() / 1000);
        const period = 30;
        const remaining = period - (nowSec % period);
        const code = String(((nowSec / period | 0) * 18793 + 482910) % 1000000).padStart(6, "0");
        return jsonResponse({ code, remaining_seconds: remaining, period, digits: 6, algorithm: "SHA1", expires_at: nowSec + remaining });
      }
      if (method === "GET") {
        return entry ? jsonResponse({ entry: stripDemoVault(entry) }) : jsonResponse({ detail: "凭据条目不存在" }, 404);
      }
      if (method === "DELETE") {
        demo.vaultEntries = demo.vaultEntries.filter((v) => v.id !== id);
        return jsonResponse({ ok: true });
      }
      if (method === "PATCH" && entry) {
        const nextKind = body.kind || entry.kind;
        if (nextKind === "bank_card") {
          const prevCard = entry._demo_card || { card_number: "", expiry: "", cvv: "" };
          const numIn = String(body.card_number || "").trim();
          const expIn = String(body.card_expiry || "").trim();
          const cvvIn = String(body.card_cvv || "").trim();
          if (entry.kind !== "bank_card" && (!numIn || !expIn || !cvvIn)) {
            return jsonResponse({ detail: "切换为银行卡类型时请填写卡号、有效日期与 CVV" }, 400);
          }
          const parsed = formatDemoCard(
            numIn || prevCard.card_number,
            expIn || prevCard.expiry,
            cvvIn || prevCard.cvv
          );
          if (parsed.error) return jsonResponse({ detail: parsed.error }, 400);
          entry.card_info = parsed.card_info;
          entry._demo_card = parsed._demo_card;
        } else {
          if (entry.kind === "bank_card" && !String(body.secret || "").trim()) {
            return jsonResponse({ detail: "变更银行卡为其他凭据类型时请填写新的密钥值" }, 400);
          }
          delete entry.card_info;
          delete entry._demo_card;
        }
        const { card_number: _cn, card_expiry: _ce, card_cvv: _cv, secret: _sc, ...rest } = body;
        Object.assign(entry, rest, { kind: nextKind, updated_at: Date.now() / 1000 });
        return jsonResponse({ entry: stripDemoVault(entry) });
      }
    }
    if (route === "/api/vault/lock") return jsonResponse({ ok: true, locked_at: Date.now() / 1000 });
    if (route === "/api/documents") {
      if (method === "POST") {
        const doc = {
          id: randomId("doc_"),
          site: body.site || "",
          title: body.title || "未命名文档",
          summary: body.summary || "",
          body_md: body.body_md || "",
          tags: body.tags || [],
          version: 1,
          confidence: body.confidence || "medium",
          source_run_id: body.source_run_id || "",
          created_at: Date.now() / 1000,
          updated_at: Date.now() / 1000,
        };
        demo.documents.unshift(doc);
        return jsonResponse({ document: doc }, 201);
      }
      const siteFilter = new URLSearchParams(String(path).split("?")[1] || "").get("site");
      const siteCounts = {};
      demo.documents.forEach((d) => {
        const s = d.site || "";
        if (!s) return;
        siteCounts[s] = (siteCounts[s] || 0) + 1;
      });
      return jsonResponse({
        documents: demo.documents.filter(doc => !siteFilter || doc.site === siteFilter),
        sites: Object.keys(siteCounts).map((site) => ({ site, count: siteCounts[site] })),
      });
    }
    if (route === "/api/documents/template") {
      return jsonResponse({
        template:
          "# 调研档案模板\n\n## 站点\n\n> 目标站点域名，例如 northstar.example\n\n" +
          "## 摘要\n\n> 一两句话说明核心结论。\n\n## 关键信息\n\n- 账号体系 / 登录方式：\n\n## 置信度\n\nlow | medium | high（当前：medium）\n",
      });
    }
    if (route === "/api/documents/upload" && method === "POST") {
      const text = String(body.content || "").trim();
      const fm = text.match(/^---\n([\s\S]*?)\n---(?:\n+|$)/);
      let site = "";
      let title = "";
      let summary = "";
      let bodyMd = text;
      if (fm) {
        const block = fm[1];
        if (!/^\s*format\s*:\s*["']?jinghong-doc\/v1["']?\s*$/im.test(block)) {
          return jsonResponse({ detail: "文档头部的 format 字段不是受支持的内置格式（需要 format: jinghong-doc/v1），已拒绝入库" }, 400);
        }
        const pick = (k) => {
          const m = block.match(new RegExp(`^\\s*${k}\\s*:\\s*(.+)$`, "im"));
          if (!m) return "";
          const raw = m[1].trim();
          try { return raw.startsWith('"') ? JSON.parse(raw) : raw; } catch { return raw.replace(/^["']|["']$/g, ""); }
        };
        site = pick("site").replace(/^https?:\/\//i, "").split("/")[0].toLowerCase();
        title = pick("title");
        summary = pick("summary");
        bodyMd = text.slice(fm[0].length).trim();
        if (!site || !title || !bodyMd) {
          return jsonResponse({ detail: "文档不符合 jinghong-doc/v1 内置格式，已拒绝入库" }, 400);
        }
      } else {
        const titleMatch = text.match(/^#\s+(.+)$/m);
        const siteMatch = text.match(/^##\s+(?:站点|Site)\s*\n+>\s*([^\n]+)/im) || text.match(/^##\s+(?:站点|Site)\s*\n+([^\n#]+)/im);
        const sumMatch = text.match(/^##\s+(?:摘要|Summary)\s*\n+>\s*([^\n]+)/im) || text.match(/^##\s+(?:摘要|Summary)\s*\n+([^\n#]+)/im);
        if (!titleMatch || !siteMatch || !sumMatch) {
          return jsonResponse({ detail: "文档不符合内置格式，已拒绝入库（需包含 # 标题、## 站点、## 摘要 与内置正文章节）。" }, 400);
        }
        site = siteMatch[1].trim().replace(/^https?:\/\//i, "").split("/")[0].toLowerCase();
        title = titleMatch[1].trim();
        summary = sumMatch[1].trim();
      }
      const existed = demo.documents.some((d) => (d.site || "").toLowerCase() === site);
      const doc = {
        id: randomId("doc_"),
        site,
        title,
        summary,
        body_md: bodyMd,
        tags: [],
        version: 1,
        confidence: "medium",
        source_run_id: "",
        created_at: Date.now() / 1000,
        updated_at: Date.now() / 1000,
      };
      demo.documents.unshift(doc);
      return jsonResponse({ document: doc, site, site_created: !existed });
    }
    if (seg[1] === "documents" && seg[2]) {
      const id = seg[2];
      const doc = demo.documents.find((d) => d.id === id);
      if (seg[3] === "evidence" && doc) {
        return jsonResponse({items: [...demo.analysis.values()].flatMap((state) =>
          state.items.filter((item) => item.documents.some((entry) => entry.id === id)))});
      }
      if (method === "PATCH" && doc) {
        Object.assign(doc, body, { version: (doc.version || 1) + 1, updated_at: Date.now() / 1000 });
        return jsonResponse({ document: doc });
      }
      if (method === "DELETE") {
        demo.documents = demo.documents.filter((d) => d.id !== id);
        return jsonResponse({ ok: true });
      }
      return doc ? jsonResponse({ document: doc }) : jsonResponse({ detail: "文档不存在" }, 404);
    }

    // --- Source Code Management demo mock ---
    const inspectDemoParams = (code, language) => {
      const lang = String(language || "python").toLowerCase();
      const src = String(code || "");
      const params = [];
      const seen = new Set();
      const argRe = /\.add_argument\(\s*(['"])([^'"]+)\1([\s\S]*?)\)/g;
      let m;
      while ((m = argRe.exec(src)) !== null) {
        const flag = m[2].trim();
        const rest = m[3] || "";
        const isFlag = flag.startsWith("-");
        const name = flag.replace(/^-+/, "").replace(/-/g, "_");
        if (!name || seen.has(name)) continue;
        seen.add(name);
        const choicesMatch = /choices\s*=\s*\[([^\]]+)\]/.exec(rest);
        const choices = choicesMatch
          ? choicesMatch[1].split(",").map((s) => s.trim().replace(/^['"]|['"]$/g, "")).filter(Boolean)
          : [];
        const isBool = /action\s*=\s*['"]store_(?:true|false)['"]/.test(rest);
        const typeMatch = /type\s*=\s*(int|float|str|bool)/.exec(rest);
        const defMatch = /default\s*=\s*(['"][^'"]*['"]|-?\d+(?:\.\d+)?|True|False)/.exec(rest);
        const helpMatch = /help\s*=\s*(['"])([^'"]*)\1/.exec(rest);
        const reqMatch = /required\s*=\s*True/.test(rest);
        let defVal = null;
        if (defMatch) {
          const raw = defMatch[1];
          if (raw === "True") defVal = true;
          else if (raw === "False") defVal = false;
          else if (/^['"]/.test(raw)) defVal = raw.slice(1, -1);
          else defVal = Number(raw);
        } else if (isBool) {
          defVal = /store_false/.test(rest);
        }
        const ptype = choices.length ? "choice" : isBool ? "bool" : typeMatch ? (typeMatch[1] === "str" ? "string" : typeMatch[1]) : "string";
        params.push({
          name,
          label: name,
          source: "argparse",
          kind: isFlag ? "flag" : "positional",
          cli_flag: isFlag ? flag : "",
          env_var: "",
          type: ptype,
          required: reqMatch || (!isFlag && defVal === null),
          default: defVal,
          choices,
          help: helpMatch ? helpMatch[2] : "",
          multiple: false,
          system_hint: /proxy/i.test(name) ? "proxy" : /mail/i.test(name) ? "mail" : "",
        });
      }
      return {
        language: lang,
        executable: lang === "python" || lang === "bash",
        params,
        runtime_hints: {
          uses_jinghong_runtime: src.includes("jinghong_runtime"),
          uses_proxy: /proxy|HTTP_PROXY|get_proxy|rotate_proxy/i.test(src),
          uses_mail: /lease_email|wait_verification|mail/i.test(src),
          uses_vault_read: /get_vault_secret|vault\/get/i.test(src),
          uses_vault_save: /save_credential|vault\/save/i.test(src),
          uses_output_emit: /emit_output|output\/emit/i.test(src),
        },
        syntax_error: "",
      };
    };
    const serializeSource = (s, includeCode) => {
      const schema = inspectDemoParams(s.code, s.language);
      const out = {
        ...clone(s),
        code_lines: String(s.code || "").split("\n").length,
        code_bytes: String(s.code || "").length,
        params_count: schema.params.length,
        executable: schema.executable,
        runtime_hints: schema.runtime_hints,
      };
      if (includeCode) {
        out.params_schema = schema;
      } else {
        delete out.code;
      }
      return out;
    };
    const computeSourceSites = () => {
      const counts = new Map();
      demo.sourceScripts.forEach((s) => {
        const k = (s.site || "").trim() || "通用";
        counts.set(k, (counts.get(k) || 0) + 1);
      });
      return Array.from(counts.entries()).map(([site, count]) => ({ site, count }));
    };

    if (route === "/api/sources/inspect-params" && method === "POST") {
      return jsonResponse(inspectDemoParams(body.code || "", body.language || "python"));
    }
    if (route === "/api/sources" && method === "GET") {
      const params = new URLSearchParams(String(path).split("?")[1] || "");
      const sf = (params.get("site") || "").trim().toLowerCase();
      const q = (params.get("q") || "").trim().toLowerCase();
      const filtered = demo.sourceScripts.filter((s) => {
        const siteVal = (s.site || "").trim() || "通用";
        if (sf && siteVal.toLowerCase() !== sf) return false;
        if (q && !`${s.title} ${s.filename} ${s.site} ${s.description} ${(s.tags || []).join(" ")}`.toLowerCase().includes(q)) return false;
        return true;
      });
      return jsonResponse({
        sources: filtered.map((s) => serializeSource(s, false)),
        sites: computeSourceSites(),
        active_executions: demo.sourceExecutions.filter((e) => e.status === "running"),
      });
    }
    if (route === "/api/sources" && method === "POST") {
      const id = `src_demo_${Date.now().toString(36)}`;
      const nowTs = Date.now() / 1000;
      const item = {
        id,
        site: String(body.site || "").trim(),
        title: String(body.title || "").trim() || "未命名脚本",
        filename: String(body.filename || "").trim() || "script.py",
        language: String(body.language || "python"),
        description: String(body.description || "").trim(),
        code: String(body.code || ""),
        tags: Array.isArray(body.tags) ? body.tags : [],
        default_use_proxy: body.default_use_proxy !== false,
        default_proxy_region: String(body.default_proxy_region || "any"),
        default_use_mail: body.default_use_mail !== false,
        default_mail_provider: String(body.default_mail_provider || "any"),
        default_mail_domain: String(body.default_mail_domain || ""),
        version: 1,
        source_run_id: "",
        last_run_at: 0,
        last_run_status: "",
        created_at: nowTs,
        updated_at: nowTs,
      };
      demo.sourceScripts.unshift(item);
      return jsonResponse({ source: serializeSource(item, true) });
    }
    if (seg[1] === "sources" && seg[2] === "executions" && seg[3]) {
      const execId = seg[3];
      const exec = demo.sourceExecutions.find((e) => e.id === execId);
      if (!exec) return jsonResponse({ detail: "执行记录不存在" }, 404);
      if (seg[4] === "stop" && method === "POST") {
        (demo.sourceExecTimers[execId] || []).forEach((tid) => clearTimeout(tid));
        delete demo.sourceExecTimers[execId];
        if (exec.status === "running") {
          const nowStop = Date.now() / 1000;
          exec.status = "stopped";
          exec.exit_code = -15;
          exec.ended_at = nowStop;
          exec.duration_ms = Math.round((nowStop - (exec.started_at || nowStop)) * 1000);
          exec.log_seq = (exec.log_seq || 0) + 1;
          exec.log_text += "\n[jinghong] 已手动停止执行。\n";
          const ownerSrc = demo.sourceScripts.find((s) => s.id === exec.source_id);
          if (ownerSrc) ownerSrc.last_run_status = "stopped";
          emit("source_exec_log", {
            exec_id: exec.id,
            source_id: exec.source_id,
            seq: exec.log_seq,
            stream: "system",
            text: "\n[jinghong] 已手动停止执行。\n",
            ts: nowStop,
          });
          emit("source_exec_status", {
            exec_id: exec.id,
            source_id: exec.source_id,
            status: "stopped",
            exit_code: -15,
            duration_ms: exec.duration_ms,
            ended_at: exec.ended_at,
          });
        }
        return jsonResponse({ execution: clone(exec) });
      }
      return jsonResponse({ execution: clone(exec) });
    }
    if (seg[1] === "sources" && seg[2]) {
      const sid = seg[2];
      const src = demo.sourceScripts.find((s) => s.id === sid);
      if (!src) return jsonResponse({ detail: "源码不存在" }, 404);
      if (seg[3] === "revisions" && method === "GET" && !seg[4]) {
        return jsonResponse({ revisions: clone(demo.sourceRevisions[sid] || []) });
      }
      if (seg[3] === "revisions" && seg[4] && method === "GET") {
        const rev = (demo.sourceRevisions[sid] || []).find((r) => r.id === seg[4]);
        if (!rev) return jsonResponse({ detail: "历史版本不存在" }, 404);
        return jsonResponse({ revision: clone(rev) });
      }
      if (seg[3] === "revisions" && seg[4] && seg[5] === "restore" && method === "POST") {
        const list = demo.sourceRevisions[sid] || [];
        const rev = list.find((r) => r.id === seg[4]);
        if (!rev) return jsonResponse({ detail: "历史版本不存在" }, 404);
        list.unshift({
          id: randomId("srev_"),
          source_id: sid,
          version: src.version || 1,
          title: src.title,
          filename: src.filename,
          language: src.language,
          description: src.description || "",
          tags: clone(src.tags || []),
          code: src.code || "",
          code_chars: (src.code || "").length,
          reason: `restore_from_v${rev.version}`,
          created_at: Date.now() / 1000,
        });
        demo.sourceRevisions[sid] = list;
        src.title = rev.title || src.title;
        src.filename = rev.filename || src.filename;
        src.language = rev.language || src.language;
        src.description = rev.description !== undefined ? rev.description : src.description;
        if (Array.isArray(rev.tags)) src.tags = clone(rev.tags);
        src.code = rev.code !== undefined ? rev.code : src.code;
        src.version = (src.version || 1) + 1;
        src.updated_at = Date.now() / 1000;
        return jsonResponse({ source: serializeSource(src, true) });
      }
      if (seg[3] === "executions" && method === "GET") {
        return jsonResponse({
          executions: clone(demo.sourceExecutions.filter((e) => e.source_id === sid)),
          active_executions: clone(demo.sourceExecutions.filter((e) => e.source_id === sid && e.status === "running")),
        });
      }
      if (seg[3] === "run" && method === "POST") {
        const execId = `exec_demo_${Date.now().toString(36)}`;
        const startedAt = Date.now() / 1000;
        const useProxyFlag = body.use_proxy !== undefined ? Boolean(body.use_proxy) : src.default_use_proxy !== false;
        const useMailFlag = body.use_mail !== undefined ? Boolean(body.use_mail) : src.default_use_mail !== false;
        const exec = {
          id: execId,
          source_id: src.id,
          source_title: src.title,
          filename: src.filename,
          status: "running",
          params: body.params || {},
          extra_args: [],
          use_proxy: useProxyFlag,
          proxy_region: String(body.proxy_region || src.default_proxy_region || "any"),
          proxy_exit_ip: useProxyFlag ? "203.0.113.24" : "",
          proxy_country: useProxyFlag ? "SG" : "",
          use_mail: useMailFlag,
          mail_provider: String(body.mail_provider || src.default_mail_provider || "any"),
          mail_domain: String(body.mail_domain || ""),
          exit_code: null,
          log_text: "",
          log_seq: 0,
          error_message: "",
          started_at: startedAt,
          ended_at: 0,
          duration_ms: 0,
        };
        src.last_run_at = startedAt;
        src.last_run_status = "running";
        demo.sourceExecutions.unshift(exec);
        const steps = [
          [120, "system", useProxyFlag ? "[jinghong] 系统代理已就绪：出口 SG (203.0.113.24) · 槽位 #15\n" : "[jinghong] 系统代理已关闭。\n"],
          [260, "system", useMailFlag ? `[jinghong] 系统邮箱池已接入：通道 ${exec.mail_provider}\n` : "[jinghong] 系统邮箱池未启用。\n"],
          [420, "system", `[jinghong] 开始执行 ${src.filename}\n`],
          [750, "stdout", `启动参数: ${JSON.stringify(exec.params)}\n`],
          ...(useMailFlag ? [[1150, "system", "[jinghong] 已从系统邮箱池分配：demo_user01@mail.example.com (domain)\n"]] : []),
          [1550, "stdout", "[1/1] 协议注册成功，已通过验证并完成健康检查。\n"],
          [1900, "system", "\n[jinghong] 执行完成（exit=0，耗时 1.90s）\n"],
        ];
        demo.sourceExecTimers[execId] = steps.map(([ms, stream, text], idx) =>
          setTimeout(() => {
            if (exec.status !== "running") return;
            exec.log_seq = (exec.log_seq || 0) + 1;
            exec.log_text += text;
            emit("source_exec_log", { exec_id: execId, source_id: src.id, seq: exec.log_seq, stream, text, ts: Date.now() / 1000 });
            if (idx === steps.length - 1) {
              exec.status = "succeeded";
              exec.exit_code = 0;
              exec.ended_at = Date.now() / 1000;
              exec.duration_ms = 1900;
              src.last_run_status = "succeeded";
              delete demo.sourceExecTimers[execId];
              emit("source_exec_status", {
                exec_id: execId,
                source_id: src.id,
                status: "succeeded",
                exit_code: 0,
                proxy_exit_ip: exec.proxy_exit_ip,
                proxy_country: exec.proxy_country,
                duration_ms: 1900,
                ended_at: exec.ended_at,
              });
            }
          }, ms)
        );
        return jsonResponse({ execution: clone(exec) });
      }
      if (method === "PATCH") {
        const prevCode = src.code;
        const cleanPatch = {};
        Object.keys(body || {}).forEach((k) => {
          if (body[k] !== undefined && body[k] !== null) cleanPatch[k] = body[k];
        });
        if (typeof cleanPatch.filename === "string" && !cleanPatch.filename.trim()) {
          delete cleanPatch.filename;
        }
        if (cleanPatch.code !== undefined && cleanPatch.code !== prevCode) {
          const list = demo.sourceRevisions[sid] || [];
          list.unshift({
            id: randomId("srev_"),
            source_id: sid,
            version: src.version || 1,
            title: src.title,
            filename: src.filename,
            language: src.language,
            description: src.description || "",
            tags: clone(src.tags || []),
            code: prevCode || "",
            code_chars: (prevCode || "").length,
            reason: "manual_edit",
            created_at: Date.now() / 1000,
          });
          demo.sourceRevisions[sid] = list;
        }
        Object.assign(src, cleanPatch, {
          updated_at: Date.now() / 1000,
          version: (src.version || 1) + (cleanPatch.code !== undefined && cleanPatch.code !== prevCode ? 1 : 0),
        });
        if (cleanPatch.schedule_enabled !== undefined || cleanPatch.schedule_interval_min !== undefined) {
          src.next_run_at = src.schedule_enabled
            ? Date.now() / 1000 + Math.max(5, Number(src.schedule_interval_min) || 60) * 60
            : 0;
        }
        return jsonResponse({ source: serializeSource(src, true) });
      }
      if (method === "DELETE") {
        demo.sourceExecutions
          .filter((e) => e.source_id === sid)
          .forEach((e) => {
            (demo.sourceExecTimers[e.id] || []).forEach((tid) => clearTimeout(tid));
            delete demo.sourceExecTimers[e.id];
          });
        demo.sourceExecutions = demo.sourceExecutions.filter((e) => e.source_id !== sid);
        demo.sourceScripts = demo.sourceScripts.filter((s) => s.id !== sid);
        return jsonResponse({ deleted: true, id: sid });
      }
      return jsonResponse({
        source: serializeSource(src, true),
        executions: clone(demo.sourceExecutions.filter((e) => e.source_id === sid)),
        active_executions: clone(demo.sourceExecutions.filter((e) => e.source_id === sid && e.status === "running")),
      });
    }
    const serializeProposal = (item) => {
      if (!item) return null;
      let payload = item.payload;
      if (!payload && typeof item.payload_json === "string") {
        try {
          payload = JSON.parse(item.payload_json);
        } catch (_) {
          payload = {};
        }
      }
      return {
        ...clone(item),
        payload: payload ? clone(payload) : {},
        has_secret: item.kind === "credential",
        secret_masked: item.kind === "credential" ? "••••••••demo" : "",
      };
    };
    if (route === "/api/search" && method === "GET") {
      const params = new URLSearchParams(String(path).split("?")[1] || "");
      const q = (params.get("q") || "").trim().toLowerCase();
      const limit = Math.max(1, Math.min(Number(params.get("limit") || 6) || 6, 20));
      if (!q) {
        return jsonResponse({ query: "", runs: [], documents: [], sources: [], vault: [], mail: [] });
      }
      const match = (...vals) => vals.some((v) => String(v || "").toLowerCase().includes(q));
      return jsonResponse({
        query: params.get("q") || "",
        runs: demo.runs
          .filter((r) => !r.is_archived && match(r.title, r.id))
          .slice(0, limit)
          .map((r) => ({ id: r.id, title: r.title, status: r.status, updated_at: r.updated_at })),
        documents: demo.documents
          .filter((d) => match(d.title, d.site, d.summary, (d.tags || []).join(" ")))
          .slice(0, limit)
          .map((d) => ({ id: d.id, site: d.site, title: d.title, summary: d.summary || "", version: d.version || 1, updated_at: d.updated_at })),
        sources: demo.sourceScripts
          .filter((s) => match(s.title, s.site, s.filename, s.description, (s.tags || []).join(" ")))
          .slice(0, limit)
          .map((s) => ({ id: s.id, site: s.site, title: s.title, filename: s.filename, language: s.language, version: s.version || 1, updated_at: s.updated_at })),
        vault: demo.vaultEntries
          .filter((v) => match(v.label, v.site, v.account, v.note, v.card_info?.brand, v.card_info?.last4))
          .slice(0, limit)
          .map((v) => ({
            id: v.id,
            site: v.site,
            kind: v.kind,
            label: v.label,
            account: v.account,
            ...(v.card_info ? { card_info: clone(v.card_info) } : {}),
            status: v.status,
            updated_at: v.updated_at,
          })),
        mail: demo.mailAccounts
          .filter((m) => match(m.email, m.label, m.source, m.kind, m.master_email))
          .slice(0, limit)
          .map((m) => ({
            email: m.email,
            source: m.source,
            kind: m.kind,
            label: m.label || "",
            status: m.status || "ready",
            synced_at: m.synced_at || 0,
          })),
      });
    }
    if (route === "/api/proposals") {
      const params = new URLSearchParams(String(path).split("?")[1] || "");
      const statusFilter = (params.get("status") || "pending").trim();
      const filtered = statusFilter === "all"
        ? demo.proposals
        : demo.proposals.filter((p) => p.status === statusFilter);
      return jsonResponse({ proposals: filtered.map(serializeProposal), count: filtered.length });
    }
    if (route === "/api/proposals/count") {
      const pending = demo.proposals.filter((p) => p.status === "pending").length;
      return jsonResponse({ pending, count: pending });
    }
    if (route === "/api/proposals/batch-approve" && method === "POST") {
      const rawItems = Array.isArray(body.items) ? body.items : [];
      const seen = new Set();
      const deduped = [];
      for (const entry of rawItems) {
        const pid = String(entry?.proposal_id || "").trim();
        if (!pid || seen.has(pid)) continue;
        seen.add(pid);
        deduped.push({ pid, entry });
      }
      if (!deduped.length) return jsonResponse({ detail: "至少选择一条待审核提案" }, 400);
      if (deduped.length > 100) return jsonResponse({ detail: "单次最多批量处理 100 条提案，请分批操作" }, 400);
      const results = [];
      let approved = 0;
      let failed = 0;
      for (const { pid, entry } of deduped) {
        const item = demo.proposals.find((p) => p.id === pid);
        const expectedHash = typeof entry?.expected_hash === "string" ? entry.expected_hash.trim() : "";
        if (!expectedHash) {
          failed += 1;
          results.push({ proposal_id: pid, ok: false, status: 400, detail: "缺少内容校验哈希" });
          continue;
        }
        if (!item) {
          failed += 1;
          results.push({ proposal_id: pid, ok: false, status: 404, detail: "提案不存在" });
          continue;
        }
        if (item.status !== "pending") {
          failed += 1;
          results.push({ proposal_id: pid, ok: false, status: 400, detail: "该提案已处理，无法重复批准" });
          continue;
        }
        if (expectedHash !== item.content_hash) {
          failed += 1;
          results.push({ proposal_id: pid, ok: false, status: 409, detail: "提案内容已变更，请刷新后重新核对" });
          continue;
        }
        item.status = "approved";
        item.review_note = String(entry?.note || body.note || "").trim();
        if (item.kind === "source_code") {
          const p = serializeProposal(item).payload || {};
          const newId = `src_demo_${Date.now().toString(36)}_${approved}`;
          const nowTs = Date.now() / 1000;
          demo.sourceScripts.unshift({
            id: newId,
            site: String(p.site || item.site || "").trim(),
            title: String(p.title || item.title || "未命名脚本").trim(),
            filename: String(p.filename || "script.py").trim() || "script.py",
            language: String(p.language || "python"),
            description: String(p.description || item.summary || "").trim(),
            code: String(p.code || ""),
            tags: Array.isArray(p.tags) ? p.tags : [],
            default_use_proxy: p.default_use_proxy !== false,
            default_proxy_region: String(p.default_proxy_region || "any"),
            default_use_mail: p.default_use_mail !== false,
            default_mail_provider: String(p.default_mail_provider || "any"),
            version: 1,
            created_at: nowTs,
            updated_at: nowTs,
          });
          item.target_id = newId;
        } else {
          item.target_id = item.target_id || (item.kind === "document" ? "doc_demo_approved" : "vault_demo_approved");
        }
        approved += 1;
        results.push({ proposal_id: pid, ok: true, status: 200, proposal: serializeProposal(item) });
      }
      const pending = demo.proposals.filter((p) => p.status === "pending").length;
      return jsonResponse({ ok: failed === 0, approved, failed, total: results.length, pending_proposals: pending, results });
    }
    if (route === "/api/proposals/batch-reject" && method === "POST") {
      const rawItems = Array.isArray(body.items) ? body.items : [];
      const seen = new Set();
      const deduped = [];
      for (const entry of rawItems) {
        const pid = String(entry?.proposal_id || "").trim();
        if (!pid || seen.has(pid)) continue;
        seen.add(pid);
        deduped.push({ pid, entry });
      }
      if (!deduped.length) return jsonResponse({ detail: "至少选择一条待审核提案" }, 400);
      if (deduped.length > 100) return jsonResponse({ detail: "单次最多批量处理 100 条提案，请分批操作" }, 400);
      const results = [];
      let rejected = 0;
      let failed = 0;
      for (const { pid, entry } of deduped) {
        const item = demo.proposals.find((p) => p.id === pid);
        const note = String(entry?.note || body.note || "").trim();
        const expectedHash = typeof entry?.expected_hash === "string" ? entry.expected_hash.trim() : null;
        if (!item) {
          failed += 1;
          results.push({ proposal_id: pid, ok: false, status: 404, detail: "提案不存在" });
          continue;
        }
        if (item.status !== "pending") {
          failed += 1;
          results.push({ proposal_id: pid, ok: false, status: 400, detail: "该提案已处理，无法重复驳回" });
          continue;
        }
        if (expectedHash !== null && expectedHash !== item.content_hash) {
          failed += 1;
          results.push({ proposal_id: pid, ok: false, status: 409, detail: "提案内容已变更，请刷新后重新核对" });
          continue;
        }
        item.status = "rejected";
        item.review_note = note;
        rejected += 1;
        results.push({ proposal_id: pid, ok: true, status: 200, proposal: serializeProposal(item) });
      }
      const pending = demo.proposals.filter((p) => p.status === "pending").length;
      return jsonResponse({ ok: failed === 0, rejected, failed, total: results.length, pending_proposals: pending, results });
    }
    if (seg[1] === "proposals" && seg[2]) {
      const id = seg[2];
      const item = demo.proposals.find((p) => p.id === id);
      if (!seg[3] && method === "GET") {
        return item ? jsonResponse({ proposal: serializeProposal(item) }) : jsonResponse({ detail: "提案不存在" }, 404);
      }
      if (seg[3] === "baseline" && method === "GET") {
        if (!item) return jsonResponse({ detail: "提案不存在" }, 404);
        if (item.kind !== "document" && item.kind !== "source_code") {
          return jsonResponse({ baseline: null });
        }
        const p = serializeProposal(item).payload || {};
        const site = String(p.site || item.site || "").trim().toLowerCase();
        const title = String(p.title || item.title || "").trim().toLowerCase();
        if (item.kind === "document") {
          const exact = title
            ? demo.documents.find(
                (d) =>
                  (site ? String(d.site || "").toLowerCase() === site : !String(d.site || "").trim()) &&
                  String(d.title || "").toLowerCase() === title
              )
            : null;
          const sameSite = !exact && site
            ? demo.documents.find((d) => String(d.site || "").toLowerCase() === site)
            : null;
          const hit = exact || sameSite;
          return jsonResponse({
            baseline: hit
              ? {
                  kind: "document",
                  match_kind: exact ? "exact" : "same_site",
                  id: hit.id,
                  site: hit.site || "",
                  title: hit.title || "",
                  summary: hit.summary || "",
                  body_md: hit.body_md || "",
                  version: hit.version || 1,
                  updated_at: hit.updated_at || 0,
                }
              : null,
          });
        }
        const filename = String(p.filename || "").trim().toLowerCase();
        const genericNames = new Set(["script.py", "main.py", "index.js", "script.sh", "script.js", "script.ts", "script.txt"]);
        const isGeneric = genericNames.has(filename);
        const siteMatches = (s) => (site ? String(s.site || "").toLowerCase() === site : !String(s.site || "").trim());
        const exact =
          (filename && !isGeneric && demo.sourceScripts.find((s) => siteMatches(s) && String(s.filename || "").toLowerCase() === filename)) ||
          (title && demo.sourceScripts.find((s) => siteMatches(s) && String(s.title || "").toLowerCase() === title)) ||
          null;
        const sameSite = !exact && site
          ? demo.sourceScripts.find((s) => String(s.site || "").toLowerCase() === site)
          : null;
        const hit = exact || sameSite;
        return jsonResponse({
          baseline: hit
            ? {
                kind: "source_code",
                match_kind: exact ? "exact" : "same_site",
                id: hit.id,
                site: hit.site || "",
                title: hit.title || "",
                filename: hit.filename || "",
                language: hit.language || "python",
                description: hit.description || "",
                code: hit.code || "",
                version: hit.version || 1,
                updated_at: hit.updated_at || 0,
              }
            : null,
        });
      }
      if (seg[3] === "reveal") {
        if (!body.confirm) return jsonResponse({ detail: "需要二次确认" }, 400);
        return jsonResponse({ secret: "demo-secret-value" });
      }
      if (seg[3] === "approve") {
        if (!item) return jsonResponse({ detail: "提案不存在" }, 404);
        if (item.status !== "pending") {
          return jsonResponse({ detail: "该提案已处理，无法重复批准" }, 400);
        }
        const expectedHash = typeof body.expected_hash === "string" ? body.expected_hash.trim() : "";
        if (!expectedHash) {
          return jsonResponse({ detail: "缺少内容校验哈希" }, 400);
        }
        if (expectedHash !== item.content_hash) {
          return jsonResponse({ detail: "提案内容已变更，请刷新后重新核对" }, 409);
        }
        item.status = "approved";
        item.review_note = body.note || "";
        if (item.kind === "source_code") {
          const p = serializeProposal(item).payload || {};
          const newId = `src_demo_${Date.now().toString(36)}`;
          const nowTs = Date.now() / 1000;
          demo.sourceScripts.unshift({
            id: newId,
            site: String(p.site || item.site || "").trim(),
            title: String(p.title || item.title || "未命名脚本").trim(),
            filename: String(p.filename || "script.py").trim() || "script.py",
            language: String(p.language || "python"),
            description: String(p.description || item.summary || "").trim(),
            code: String(p.code || ""),
            tags: Array.isArray(p.tags) ? p.tags : [],
            default_use_proxy: p.default_use_proxy !== false,
            default_proxy_region: String(p.default_proxy_region || "any"),
            default_use_mail: p.default_use_mail !== false,
            default_mail_provider: String(p.default_mail_provider || "any"),
            default_mail_domain: String(p.default_mail_domain || ""),
            version: 1,
            source_run_id: String(item.run_id || ""),
            last_run_at: 0,
            last_run_status: "",
            created_at: nowTs,
            updated_at: nowTs,
          });
          item.target_id = newId;
        } else {
          item.target_id = item.target_id || (item.kind === "document" ? "doc_demo_approved" : "vault_demo_approved");
        }
        return jsonResponse({ proposal: serializeProposal(item) });
      }
      if (seg[3] === "reject") {
        if (!item) return jsonResponse({ detail: "提案不存在" }, 404);
        if (item.status !== "pending") {
          return jsonResponse({ detail: "该提案已处理，无法重复驳回" }, 400);
        }
        if (!body.note) return jsonResponse({ detail: "驳回需填写原因" }, 400);
        if (body.expected_hash && body.expected_hash !== item.content_hash) {
          return jsonResponse({ detail: "提案内容已变更，请刷新后重新核对" }, 409);
        }
        item.status = "rejected";
        item.review_note = String(body.note);
        return jsonResponse({ proposal: serializeProposal(item) });
      }
      if (method === "PATCH" && item) {
        Object.assign(item, body);
        if (body.payload && typeof body.payload === "object") {
          const nextPayload = { ...body.payload };
          if (item.kind === "source_code" && typeof nextPayload.code === "string") {
            nextPayload.params_schema = inspectDemoParams(nextPayload.code, nextPayload.language || "python");
          }
          item.payload = nextPayload;
          item.payload_json = JSON.stringify(nextPayload);
        }
        return jsonResponse({ proposal: serializeProposal(item) });
      }
    }

    // --- system
    if (route === "/api/system/status") return jsonResponse(statusPayload());
    if (route === "/api/system/diagnostics/summary") {
      const qs = new URLSearchParams(String(path).split("?")[1] || "");
      const days = Math.max(1, Math.min(Number(qs.get("days") || 7) || 7, 90));
      const today = new Date().toISOString().slice(0, 10);
      return jsonResponse({
        days,
        total_calls: 28,
        ok_calls: 27,
        error_calls: 1,
        cancelled_calls: 0,
        error_rate: 0.0357,
        prompt_tokens: 184200,
        completion_tokens: 24600,
        cached_tokens: 112400,
        cache_hit_rate: 0.6102,
        total_cost_usd: 0.4285,
        avg_duration_ms: 2340,
        avg_first_token_ms: 680,
        daily: [{ date: today, calls: 28, ok_calls: 27, error_calls: 1, prompt_tokens: 184200, completion_tokens: 24600, cached_tokens: 112400, cost_usd: 0.4285 }],
        by_model: [
          {
            provider: demo.providers[0]?.name || "Demo Provider",
            model: demo.providers[0]?.model || "claude-sonnet-4-5",
            protocol: demo.providers[0]?.protocol || "anthropic_messages",
            calls: 28,
            ok_calls: 27,
            error_calls: 1,
            error_rate: 0.0357,
            prompt_tokens: 184200,
            completion_tokens: 24600,
            cached_tokens: 112400,
            cache_hit_rate: 0.6102,
            cost_usd: 0.4285,
            avg_duration_ms: 2340,
            avg_first_token_ms: 680,
          },
        ],
      });
    }
    if (route === "/api/system/app/version") return jsonResponse(clone(rtState.app));
    if (route === "/api/system/app/check-update") {
      // 演示环境固定比当前版本高一位，用来展示导航红点与「新版本」标识。
      rtState.app.last_checked_at = Date.now() / 1000;
      rtState.app.latest_version = "v1.5.0";
      rtState.app.update_available = true;
      return jsonResponse(clone(rtState.app));
    }
    if (route === "/api/system/app/update" || route === "/api/system/app/rollback") {
      return jsonResponse({ ...clone(rtState.app), running: false, phase: "error", message: "演示环境不支持真实更新。" }, 200);
    }
    if (route === "/api/system/changelog") {
      return jsonResponse({ entries: clone(changelogEntries), available: true, path: "CHANGELOG.md", current: rtState.app.current_version });
    }
    if (route === "/api/system/camoucat/status") return jsonResponse(clone(rtState.camoucat));
    if (route === "/api/system/rea/status") return jsonResponse(clone(rtState.rea));
    if (route === "/api/system/camoucat/install" || route === "/api/system/camoucat/repair") {
      return jsonResponse({ ...clone(rtState.camoucat), running: false, message: "演示环境不会真正安装运行时。" });
    }
    if (route === "/api/system/rea/install" || route === "/api/system/rea/repair") {
      return jsonResponse({ ...clone(rtState.rea), running: false, message: "演示环境不会真正安装运行时。" });
    }
    if (route === "/api/system/rea/tools/status") return jsonResponse(clone(rtState.reaTools));
    if (route === "/api/system/rea/tools/enable" || route === "/api/system/rea/tools/repair") {
      return jsonResponse({
        ...clone(rtState.reaTools),
        running: false,
        message: "演示环境不会真正下载扩展分析工具。",
      });
    }
    if (route === "/api/system/rea/tools/disable") {
      return jsonResponse({
        ...clone(rtState.reaTools),
        enabled: false,
        running: false,
        message: "演示环境已保持关闭（未修改本地文件）。",
      });
    }
    if (route === "/api/system/runtimes/check-updates") {
      return jsonResponse({ app: clone(rtState.app), camoucat: clone(rtState.camoucat), rea: clone(rtState.rea) });
    }
    if (route === "/api/system/resources/leaks") {
      const now = Date.now() / 1000;
      const emptyCat = () => ({ status: "ok", available: true, leaked_count: 0, total_count: 0, items: [] });
      return jsonResponse({
        status: "healthy",
        checked_at: now,
        trigger: "demo",
        total_leaks: 0,
        unavailable_probes: [],
        thresholds: {
          subprocess_max_age_sec: 900,
          orphan_browser_grace_sec: 30,
          slot_idle_sec: 1800,
          http_idle_sec: 600,
          stalled_run_sec: 900,
        },
        last_reclaim_at: 0,
        categories: {
          subprocesses: emptyCat(),
          browser_sessions: emptyCat(),
          proxy_slots: emptyCat(),
          http_pools: { ...emptyCat(), total_count: 2 },
          remote_approvals: emptyCat(),
          stalled_runs: emptyCat(),
        },
      });
    }
    if (route === "/api/system/resources/reclaim") {
      const now = Date.now() / 1000;
      const emptyCat = () => ({ status: "ok", available: true, leaked_count: 0, total_count: 0, items: [] });
      const targets = Array.isArray(body.targets) && body.targets.length ? body.targets : ["all"];
      return jsonResponse({
        ok: true,
        dry_run: Boolean(body.dry_run),
        preview_id: body.dry_run ? "prev_demo_snapshot" : String(body.preview_id || ""),
        expires_at: body.dry_run ? now + 120 : undefined,
        targets,
        reclaimed: {},
        skipped_state_changed: {},
        errors: [],
        report: {
          status: "healthy",
          checked_at: now,
          trigger: "demo",
          total_leaks: 0,
          unavailable_probes: [],
          thresholds: {},
          last_reclaim_at: body.dry_run ? 0 : now,
          categories: {
            subprocesses: emptyCat(),
            browser_sessions: emptyCat(),
            proxy_slots: emptyCat(),
            http_pools: { ...emptyCat(), total_count: 2 },
            remote_approvals: emptyCat(),
            stalled_runs: emptyCat(),
          },
        },
      });
    }
    if (route === "/api/system/settings") {
      const DEFAULT_YC_BASE = "https://api.yescaptcha.com";
      const normalizeYcBase = (raw) => {
        const s = String(raw || "").trim().replace(/\/+$/, "");
        return s ? s.replace(/\/(createTask|getTaskResult|getBalance)$/, "") : DEFAULT_YC_BASE;
      };
      const prevBase = normalizeYcBase(demo.settings.yescaptcha_api_base);
      const prevPrimeUrl = String(demo.settings.icloud_prime_url || "http://127.0.0.1:8081").trim().replace(/\/+$/, "");
      const next = { ...demo.settings, ...body };
      if ("icloud_prime_url" in body) {
        const rawPrime = String(body.icloud_prime_url || "").trim();
        let parsedPrime = null;
        try {
          parsedPrime = new URL(rawPrime);
        } catch {
          return jsonResponse({ detail: "iCloud Prime 服务地址格式无效" }, 400);
        }
        if (
          (parsedPrime.protocol !== "http:" && parsedPrime.protocol !== "https:") ||
          parsedPrime.username ||
          parsedPrime.password ||
          parsedPrime.search ||
          parsedPrime.hash
        ) {
          return jsonResponse({ detail: "iCloud Prime 服务地址仅支持纯 http:// 或 https:// 根地址" }, 400);
        }
        const normPrime = parsedPrime.toString().replace(/\/+$/, "");
        const incomingPrimeTok = typeof body.icloud_prime_token === "string" ? body.icloud_prime_token.trim() : "";
        if (
          demo.settings.has_icloud_prime_token &&
          !body.clear_icloud_prime_token &&
          !incomingPrimeTok &&
          normPrime !== prevPrimeUrl
        ) {
          return jsonResponse({ detail: "修改 iCloud Prime 服务地址时请重新输入访问令牌或先清除原令牌，已保存令牌仅绑定原服务地址" }, 400);
        }
        next.icloud_prime_url = normPrime;
      }
      if (body.clear_icloud_prime_token) {
        next.has_icloud_prime_token = false;
        next.icloud_prime_token_unreadable = false;
        next.icloud_prime_token_mismatch = false;
        next.masked_icloud_prime_token = "";
      } else if (typeof body.icloud_prime_token === "string" && body.icloud_prime_token.trim()) {
        const tok = body.icloud_prime_token.trim();
        next.has_icloud_prime_token = true;
        next.icloud_prime_token_unreadable = false;
        next.icloud_prime_token_mismatch = false;
        next.masked_icloud_prime_token = tok.length <= 8 ? `${tok.slice(0, 2)}***` : `${tok.slice(0, 6)}...${tok.slice(-4)}`;
      }
      delete next.icloud_prime_token;
      delete next.clear_icloud_prime_token;
      const nextBase = "yescaptcha_api_base" in body ? normalizeYcBase(body.yescaptcha_api_base) : prevBase;
      const incomingKey = typeof body.yescaptcha_client_key === "string" ? body.yescaptcha_client_key.trim() : "";
      if (
        "yescaptcha_api_base" in body &&
        demo.settings.has_yescaptcha_key &&
        !body.clear_yescaptcha_client_key &&
        !incomingKey &&
        nextBase !== prevBase
      ) {
        return jsonResponse({ detail: "修改 YesCaptcha API Base 时请重新输入 clientKey 或先清除原密钥，已保存密钥仅绑定原服务地址" }, 400);
      }
      next.yescaptcha_api_base = nextBase;
      if (body.clear_yescaptcha_client_key) {
        next.has_yescaptcha_key = false;
        next.yescaptcha_key_status = "missing";
        next.yescaptcha_key_unreadable = false;
        next.yescaptcha_key_bound_base = "";
        next.masked_yescaptcha_key = "";
      } else if (incomingKey) {
        next.has_yescaptcha_key = true;
        next.yescaptcha_key_status = "configured";
        next.yescaptcha_key_unreadable = false;
        next.yescaptcha_key_bound_base = "";
        next.masked_yescaptcha_key = incomingKey.length <= 8 ? `${incomingKey.slice(0, 2)}***` : `${incomingKey.slice(0, 6)}...${incomingKey.slice(-4)}`;
      }
      delete next.yescaptcha_client_key;
      delete next.clear_yescaptcha_client_key;
      if ("proxy_direct_domains" in body) {
        const rawDomains = body.proxy_direct_domains;
        const parts = Array.isArray(rawDomains)
          ? rawDomains.map((d) => String(d || ""))
          : String(rawDomains || "").split(/[\r\n,;\s]+/);
        const seenDomains = new Set();
        const cleanedDomains = [];
        for (const item of parts) {
          let host = item.trim();
          if (!host) continue;
          if (host.includes("://")) {
            try {
              host = new URL(host).hostname || "";
            } catch {
              return jsonResponse({ detail: `无效的直连域名：${item}` }, 400);
            }
          } else {
            host = host.replace(/^\*\./, "").replace(/^\.+/, "").split(/[/?#]/)[0].split(":")[0];
          }
          host = host.trim().toLowerCase().replace(/\.+$/, "");
          if (
            !host ||
            ["localhost", "sandbox", "proxy-gateway", "host.docker.internal"].includes(host) ||
            /\.(local|internal|localhost)$/.test(host) ||
            !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/.test(host)
          ) {
            return jsonResponse({ detail: `无效或受限的直连域名：${item}` }, 400);
          }
          if (!seenDomains.has(host)) {
            seenDomains.add(host);
            cleanedDomains.push(host);
          }
        }
        next.proxy_direct_domains = cleanedDomains.slice(0, 64);
      }
      demo.settings = next;
      return jsonResponse({ settings: clone(demo.settings) });
    }
    if (route === "/api/system/yescaptcha/test" && method === "POST") {
      const DEFAULT_YC_BASE = "https://api.yescaptcha.com";
      const normalizeYcBase = (raw) => {
        const s = String(raw || "").trim().replace(/\/+$/, "");
        return s ? s.replace(/\/(createTask|getTaskResult|getBalance)$/, "") : DEFAULT_YC_BASE;
      };
      const savedBase = normalizeYcBase(demo.settings.yescaptcha_api_base);
      const targetBase = body && body.api_base !== undefined && body.api_base !== null ? normalizeYcBase(body.api_base) : savedBase;
      const suppliedKey = typeof body?.client_key === "string" ? body.client_key.trim() : "";
      if (!suppliedKey) {
        if (!demo.settings.has_yescaptcha_key) {
          return jsonResponse({ detail: "尚未配置 YesCaptcha clientKey" }, 400);
        }
        if (targetBase !== savedBase) {
          return jsonResponse({ detail: "已保存的 clientKey 仅绑定原服务地址；测试其他 API Base 时请单独输入 clientKey" }, 400);
        }
      }
      return jsonResponse({ ok: true, balance: 2580 });
    }
    if (route === "/api/system/notifications") {
      if (!demo.notifications) {
        demo.notifications = {
          enabled: false,
          channel: "feishu",
          has_webhook_url: false,
          masked_webhook_url: "",
          webhook_url_unreadable: false,
          has_signing_secret: false,
          masked_signing_secret: "",
          signing_secret_unreadable: false,
          has_bot_token: false,
          masked_bot_token: "",
          bot_token_unreadable: false,
          telegram_chat_id: "",
          feishu_mode: "webhook",
          feishu_domain: "lark",
          feishu_callback_mode: "long_connection",
          feishu_app_id: "",
          has_feishu_app_secret: false,
          masked_feishu_app_secret: "",
          feishu_app_secret_unreadable: false,
          feishu_receive_id_type: "open_id",
          feishu_receive_id: "",
          has_feishu_verification_token: false,
          masked_feishu_verification_token: "",
          feishu_verification_token_unreadable: false,
          has_feishu_encrypt_key: false,
          masked_feishu_encrypt_key: "",
          feishu_encrypt_key_unreadable: false,
          feishu_allowed_open_ids: [],
          public_base_url: "",
          remote_action_enabled: true,
          events: {
            waiting_for_human: true,
            reference_requested: true,
            proposal_created: true,
            run_finished: true,
            source_exec_failed: true,
          },
        };
      }
      const makeWsStatus = (n) => {
        const active =
          Boolean(n.enabled) &&
          n.channel === "feishu" &&
          n.feishu_mode === "app" &&
          n.feishu_callback_mode === "long_connection" &&
          Boolean(n.feishu_app_id) &&
          Boolean(n.has_feishu_app_secret);
        return {
          state: active ? "connected" : "stopped",
          connected: active,
          last_error: "",
          last_connected_at: active ? Math.floor(Date.now() / 1000) : null,
          last_event_at: null,
          reconnect_attempts: 0,
        };
      };
      if (method === "PUT") {
        const cur = demo.notifications;
        const nextChannel = body.channel || cur.channel;
        const changed = nextChannel !== cur.channel;
        const nextFeishuMode =
          nextChannel === "feishu" ? (body.feishu_mode === "app" ? "app" : body.feishu_mode === "webhook" ? "webhook" : cur.feishu_mode || "webhook") : "webhook";
        const nextFeishuDomain =
          body.feishu_domain === "feishu" || body.feishu_domain === "lark" ? body.feishu_domain : (changed ? "lark" : cur.feishu_domain || "lark");
        const nextFeishuAppId =
          body.feishu_app_id !== undefined ? String(body.feishu_app_id || "").trim() : (changed ? "" : cur.feishu_app_id || "");
        const nextFeishuCbMode =
          body.feishu_callback_mode === "webhook" || body.feishu_callback_mode === "long_connection"
            ? body.feishu_callback_mode
            : (changed ? "long_connection" : cur.feishu_callback_mode || "long_connection");
        const nextFeishuRecvType =
          ["open_id", "chat_id", "user_id", "email"].includes(body.feishu_receive_id_type)
            ? body.feishu_receive_id_type
            : (changed ? "open_id" : cur.feishu_receive_id_type || "open_id");
        const nextFeishuRecvId =
          body.feishu_receive_id !== undefined ? String(body.feishu_receive_id || "").trim() : (changed ? "" : cur.feishu_receive_id || "");
        const nextAllowedRaw = body.feishu_allowed_open_ids;
        const nextFeishuAllowed =
          nextAllowedRaw === undefined
            ? (changed ? [] : cur.feishu_allowed_open_ids || [])
            : Array.isArray(nextAllowedRaw)
              ? nextAllowedRaw.map((x) => String(x || "").trim()).filter(Boolean)
              : String(nextAllowedRaw || "").split(/[\s,;]+/).map((x) => x.trim()).filter(Boolean);
        const appCredRotated = nextFeishuAppId !== (cur.feishu_app_id || "") || nextFeishuDomain !== (cur.feishu_domain || "lark");
        const next = {
          ...cur,
          enabled: body.enabled !== undefined ? Boolean(body.enabled) : cur.enabled,
          channel: nextChannel,
          events: body.events ? { ...cur.events, ...body.events } : cur.events,
          telegram_chat_id: body.telegram_chat_id !== undefined ? String(body.telegram_chat_id) : cur.telegram_chat_id,
          feishu_mode: nextFeishuMode,
          feishu_domain: nextFeishuDomain,
          feishu_callback_mode: nextFeishuCbMode,
          feishu_app_id: nextFeishuAppId,
          feishu_receive_id_type: nextFeishuRecvType,
          feishu_receive_id: nextFeishuRecvId,
          feishu_allowed_open_ids: nextFeishuAllowed,
          public_base_url: body.public_base_url !== undefined ? String(body.public_base_url).trim() : cur.public_base_url,
          remote_action_enabled: body.remote_action_enabled !== undefined ? Boolean(body.remote_action_enabled) : cur.remote_action_enabled,
        };
        if (changed) {
          next.has_webhook_url = false;
          next.masked_webhook_url = "";
          next.has_signing_secret = false;
          next.masked_signing_secret = "";
          next.has_bot_token = false;
          next.masked_bot_token = "";
          next.has_feishu_app_secret = false;
          next.masked_feishu_app_secret = "";
          next.has_feishu_verification_token = false;
          next.masked_feishu_verification_token = "";
          next.has_feishu_encrypt_key = false;
          next.masked_feishu_encrypt_key = "";
        } else if (appCredRotated) {
          next.has_feishu_app_secret = false;
          next.masked_feishu_app_secret = "";
          next.has_feishu_verification_token = false;
          next.masked_feishu_verification_token = "";
          next.has_feishu_encrypt_key = false;
          next.masked_feishu_encrypt_key = "";
        }
        if (body.clear_webhook_url) { next.has_webhook_url = false; next.masked_webhook_url = ""; }
        else if (body.webhook_url) { next.has_webhook_url = true; next.masked_webhook_url = "https://open.feishu.cn/...***"; }
        if (body.clear_signing_secret) { next.has_signing_secret = false; next.masked_signing_secret = ""; }
        else if (body.signing_secret) { next.has_signing_secret = true; next.masked_signing_secret = "se***"; }
        if (body.clear_bot_token) { next.has_bot_token = false; next.masked_bot_token = ""; }
        else if (body.bot_token) { next.has_bot_token = true; next.masked_bot_token = "12***"; }
        if (body.clear_feishu_app_secret) { next.has_feishu_app_secret = false; next.masked_feishu_app_secret = ""; }
        else if (body.feishu_app_secret) { next.has_feishu_app_secret = true; next.masked_feishu_app_secret = "fs***"; }
        if (body.clear_feishu_verification_token) { next.has_feishu_verification_token = false; next.masked_feishu_verification_token = ""; }
        else if (body.feishu_verification_token) { next.has_feishu_verification_token = true; next.masked_feishu_verification_token = "vt***"; }
        if (body.clear_feishu_encrypt_key) { next.has_feishu_encrypt_key = false; next.masked_feishu_encrypt_key = ""; }
        else if (body.feishu_encrypt_key) { next.has_feishu_encrypt_key = true; next.masked_feishu_encrypt_key = "ek***"; }
        demo.notifications = next;
      }
      return jsonResponse({ notifications: clone(demo.notifications), feishu_ws_status: makeWsStatus(demo.notifications) });
    }
    if (route === "/api/system/notifications/feishu/reconnect" && method === "POST") {
      const n = demo.notifications || {};
      const active =
        Boolean(n.enabled) &&
        n.channel === "feishu" &&
        n.feishu_mode === "app" &&
        n.feishu_callback_mode === "long_connection" &&
        Boolean(n.feishu_app_id) &&
        Boolean(n.has_feishu_app_secret);
      return jsonResponse({
        ok: true,
        feishu_ws_status: {
          state: active ? "connected" : "stopped",
          connected: active,
          last_error: "",
          last_connected_at: active ? Math.floor(Date.now() / 1000) : null,
          last_event_at: null,
          reconnect_attempts: 0,
        },
      });
    }
    if (route === "/api/system/notifications/test" && method === "POST") {
      return jsonResponse({ ok: true, channel: body.channel || "generic", status_code: 200, latency_ms: 42 });
    }
    if (route === "/api/system/watchdog/status" && method === "GET") {
      const wd = rtState.watchdog || (rtState.watchdog = {
        watchdog_mode: "protect",
        watchdog_inbound_isolation: true,
        watchdog_action_gate: false,
        watchdog_redact_pii: true,
        watchdog_log_allowed: false,
      });
      return jsonResponse({
        enabled: wd.watchdog_mode !== "audit",
        mode: wd.watchdog_mode,
        config: clone(wd),
        model_can_disable: false,
        policy_notes: [
          "看门狗策略在宿主控制面强制执行，提示词不是安全边界，模型无法关闭或降级保护。",
          "支持纵深防护（出口敏感值占位脱敏、入站隔离与注入检测、动作门禁与人工审批），不承诺绝对零泄露。",
        ],
        summary: {
          total_all: 2,
          total_24h: 2,
          last_event_ts: Date.now() / 1000 - 180,
          by_direction_24h: { outbound: 1, inbound: 1, gate: 0, config: 0 },
          by_action_24h: { redacted: 1, isolated: 1 },
          redacted_24h: 1,
          blocked_24h: 0,
          approval_required_24h: 0,
          flagged_24h: 0,
        },
      });
    }
    if (route === "/api/system/watchdog/config" && method === "PUT") {
      const wd = rtState.watchdog || (rtState.watchdog = {
        watchdog_mode: "protect",
        watchdog_inbound_isolation: true,
        watchdog_action_gate: false,
        watchdog_redact_pii: true,
        watchdog_log_allowed: false,
      });
      if (!rtState.watchdogLedger) {
        const nowSeed = Date.now() / 1000;
        rtState.watchdogLedger = [
          { id: 2, ts: nowSeed - 180, run_id: "demo_run_1", direction: "outbound", data_type: "email", rule_id: "WD-PII-EMAIL", action: "redacted", target: "stream_complete:openai_chat", digest_sha256: "9b1a2f4c8e7d", mode: "protect", outcome: "sanitized", detail: { count: 1 } },
          { id: 1, ts: nowSeed - 420, run_id: "demo_run_1", direction: "inbound", data_type: "prompt_injection", rule_id: "WD-INJ-OVERRIDE", action: "isolated", target: "browser_snapshot", digest_sha256: "4e8d2c1b0a9f", mode: "protect", outcome: "high", detail: { count: 1 } },
        ];
      }
      const prevMode = wd.watchdog_mode;
      for (const k of ["watchdog_mode", "watchdog_inbound_isolation", "watchdog_action_gate", "watchdog_redact_pii", "watchdog_log_allowed"]) {
        if (k in body) wd[k] = body[k];
      }
      const nextId = (rtState.watchdogLedger[0]?.id || 0) + 1;
      rtState.watchdogLedger.unshift({
        id: nextId,
        ts: Date.now() / 1000,
        run_id: "",
        direction: "config",
        data_type: "policy",
        rule_id: "WD-CFG-UPDATE",
        action: "config_update",
        target: "watchdog_config",
        digest_sha256: "cfg_demo",
        mode: wd.watchdog_mode,
        outcome: "applied",
        detail: { prev_mode: prevMode, new_mode: wd.watchdog_mode },
      });
      return jsonResponse({
        enabled: wd.watchdog_mode !== "audit",
        mode: wd.watchdog_mode,
        config: clone(wd),
        model_can_disable: false,
        policy_notes: [],
        summary: { total_all: rtState.watchdogLedger.length, total_24h: rtState.watchdogLedger.length, last_event_ts: Date.now() / 1000, by_direction_24h: {}, by_action_24h: {}, redacted_24h: 1, blocked_24h: 0, approval_required_24h: 0, flagged_24h: 0 },
      });
    }
    if (route === "/api/system/watchdog/ledger" && method === "GET") {
      if (!rtState.watchdogLedger) {
        const nowSec = Date.now() / 1000;
        rtState.watchdogLedger = [
          { id: 2, ts: nowSec - 180, run_id: "demo_run_1", direction: "outbound", data_type: "email", rule_id: "WD-PII-EMAIL", action: "redacted", target: "stream_complete:openai_chat", digest_sha256: "9b1a2f4c8e7d", mode: "protect", outcome: "sanitized", detail: { count: 1 } },
          { id: 1, ts: nowSec - 420, run_id: "demo_run_1", direction: "inbound", data_type: "prompt_injection", rule_id: "WD-INJ-OVERRIDE", action: "isolated", target: "browser_snapshot", digest_sha256: "4e8d2c1b0a9f", mode: "protect", outcome: "high", detail: { count: 1 } },
        ];
      }
      const qs = new URLSearchParams(String(path).split("?")[1] || "");
      const dir = (qs.get("direction") || "").trim().toLowerCase();
      const act = (qs.get("action") || "").trim().toLowerCase();
      const q = (qs.get("q") || "").trim().toLowerCase();
      const limit = Math.max(1, Math.min(Number(qs.get("limit")) || 30, 200));
      const offset = Math.max(0, Number(qs.get("offset")) || 0);
      const filtered = rtState.watchdogLedger.filter((ev) => {
        if (dir && String(ev.direction || "").toLowerCase() !== dir) return false;
        if (act && String(ev.action || "").toLowerCase() !== act) return false;
        if (q && !`${ev.rule_id} ${ev.target} ${ev.data_type} ${ev.outcome} ${JSON.stringify(ev.detail || {})}`.toLowerCase().includes(q)) return false;
        return true;
      });
      return jsonResponse({ events: clone(filtered.slice(offset, offset + limit)), total: filtered.length, limit, offset });
    }
    if (route === "/api/system/audit-logs" && method === "GET") {
      const params = new URLSearchParams(String(path).split("?")[1] || "");
      const cat = (params.get("category") || "").trim();
      const act = (params.get("action") || "").trim();
      const q = (params.get("q") || "").trim().toLowerCase();
      const limit = Math.max(1, Math.min(Number(params.get("limit")) || 60, 200));
      const offset = Math.max(0, Number(params.get("offset")) || 0);
      const baseLogs = [
        { id: 4, ts: Date.now() / 1000 - 120, category: "vault", action: "totp_code", detail: { entry_id: "vault_demo_2fa", site: "chat.together.ai", purpose: "copy" } },
        { id: 3, ts: Date.now() / 1000 - 360, category: "approval", action: "approve", detail: { proposal_id: "prop_demo1", kind: "document", site: "chat.together.ai" } },
        { id: 2, ts: Date.now() / 1000 - 900, category: "notification", action: "sent", detail: { event: "proposal_created", detail: "feishu" } },
        { id: 1, ts: Date.now() / 1000 - 1800, category: "auth", action: "login_ok", detail: { username: "admin", ip: "127.0.0.1" } },
      ];
      const filtered = baseLogs.filter((row) =>
        (!cat || row.category === cat) &&
        (!act || row.action === act) &&
        (!q || row.category.toLowerCase().includes(q) || row.action.toLowerCase().includes(q) || JSON.stringify(row.detail).toLowerCase().includes(q))
      );
      return jsonResponse({
        logs: filtered.slice(offset, offset + limit),
        total: filtered.length,
        categories: ["approval", "auth", "notification", "vault"],
      });
    }
    if (seg[1] === "executions") return demoExecutionResponse(seg, method, body);
    if (seg[1] === "agent" && seg[2] === "runs" && seg[4] === "executions") {
      return jsonResponse({ items: demoTurns.get(seg[3]) || [] });
    }
    if (seg[1] === "agent" && seg[2] === "runs" && ["diagnostics", "evidence"].includes(seg[4])) {
      const run = demo.runs.find((entry) => entry.id === seg[3]);
      if (!run) return notFound(route);
      const params = new URLSearchParams(String(path).split("?")[1] || "");
      const offset = Number(params.get("offset")) || 0;
      const limit = Number(params.get("limit")) || 50;
      if (seg[4] === "diagnostics") {
        const trace = { id: "demo_call", run_id: run.id, phase: "model", step: 1, started_at: NOW - 90,
          provider: "Demo", model: "Demo", protocol: "openai_chat", status: "ok", duration_ms: 1450,
          first_token_ms: 320, retries: 0, http_status: 200, prompt_tokens: 1200, completion_tokens: 320,
          estimated_tokens: 1150, cached_tokens: 100, cost_usd: null, error_kind: "" };
        return jsonResponse({ items: offset ? [] : [trace], total: 1, latest_by_phase: [trace], persist_pending: false,
          outcome: { status: run.status, persisted: true } });
      }
      const state = analysisFor(run.id);
      const find = (key) => state.items.find((item) => item.evidence_id === key);
      const field = (key, name) => {
        const content = find(key)?.content;
        if (!content || !name) return content;
        const record = JSON.parse(content);
        return Object.hasOwn(record, name) ? String(record[name]) : undefined;
      };
      if (!seg[5]) {
        const query = (params.get("query") || "").toLowerCase();
        const kind = params.get("kind");
        const items = state.items.filter((item) => (!kind || item.kind === kind) &&
          [item.evidence_id, item.tool, item.kind, JSON.stringify(item.summary)].join(" ").toLowerCase().includes(query));
        return jsonResponse({ ...state, total: items.length, items: items.slice(offset, offset + limit)
          .map(({content, ...item}) => item), memory: {read_ids: [], recent_refs: []} });
      }
      if (seg[5] === "mode") {
        state.mode = body.mode;
        state.selected_ids = body.evidence_ids;
        return jsonResponse({mode: state.mode, selected_ids: state.selected_ids});
      }
      if (seg[5] === "compare") {
        const left = field(body.left_id, body.path), right = field(body.right_id, body.path);
        return left == null || right == null ? notFound(route) : jsonResponse({left, right, truncated: false});
      }
      const item = find(seg[5]);
      if (!item) return notFound(route);
      if (seg[6] === "retain") {
        item.retained = body.retained;
        return jsonResponse({retained: item.retained, expires_at: item.expires_at});
      }
      if (seg[6] === "documents") {
        const doc = demo.documents.find((entry) => entry.id === body.doc_id);
        if (!doc) return notFound(route);
        item.documents = item.documents.filter((entry) => entry.id !== doc.id);
        if (body.linked) item.documents.push({id: doc.id, title: doc.title});
        return jsonResponse({linked: body.linked});
      }
      const content = field(seg[5], params.get("path"));
      if (content == null) return notFound(route);
      return jsonResponse({content: content.slice(offset, offset + limit), total_chars: content.length, offset,
        next_offset: offset + limit < content.length ? offset + limit : undefined});
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "runs" && seg[3] && seg[4] === "compact" && seg.length === 5 && method === "POST") {
      const rid = seg[3];
      const run = demo.runs.find((r) => r.id === rid);
      if (!run) return jsonResponse({ detail: "Run not found" }, 404);
      if (run.status === "running" || run.status === "waiting_for_human") {
        return jsonResponse({ detail: "会话正在执行或等待人工确认中，请等待本轮结束后再手动压缩。" }, 409);
      }
      if (run.compaction && run.compaction.compaction_count >= 1) {
        return jsonResponse({
          ok: true,
          compacted: false,
          reason: "当前上下文较短或已完成压缩，暂无需再次压缩。",
          compaction: clone(run.compaction),
          usage: clone(run.usage || {}),
        });
      }
      const ts = Date.now() / 1000;
      const baseUsage = run.usage || {
        prompt_tokens: 18400,
        completion_tokens: 2600,
        cached_tokens: 4200,
        calls: 4,
        last_turn_prompt_tokens: 16200,
        context_window: 128000,
        context_window_estimated: false,
        estimated_cost_usd: 0.0425,
      };
      const preTokens = Math.max(3200, Number(baseUsage.last_turn_prompt_tokens || baseUsage.prompt_tokens || 18400));
      const postTokens = Math.min(preTokens, Math.max(1800, Math.round(preTokens * 0.22)));
      const compaction = {
        summary: "【目标与约束】保持当前逆向与自动化分析进度。\n【已完成与关键结论】已完成关键页面抓取与接口结构确认。\n【待办与下一步】继续执行后续验证步骤。",
        covered_message_count: 6,
        compacted_turns: 2,
        pre_tokens: preTokens,
        post_tokens: postTokens,
        trigger: "manual",
        compaction_count: 1,
        used_llm: true,
        compacted_at: ts,
      };
      const nextUsage = {
        ...baseUsage,
        calls: Number(baseUsage.calls || 0) + 1,
        last_turn_prompt_tokens: postTokens,
        context_window: Number(baseUsage.context_window || 128000),
      };
      run.compaction = compaction;
      run.usage = nextUsage;
      emit("agent_event", { run_id: rid, kind: "context_compacted", ...compaction, ts });
      emit("agent_event", {
        run_id: rid,
        kind: "usage",
        reported: true,
        last_turn_prompt_tokens: postTokens,
        context_window: nextUsage.context_window,
        context_window_estimated: Boolean(nextUsage.context_window_estimated),
        totals: clone(nextUsage),
        ts,
      });
      return jsonResponse({ ok: true, compacted: true, compaction: clone(compaction), usage: clone(nextUsage) });
    }
    if (seg[1] === "agent" && seg[2] === "runs" && seg[3] && seg[4] === "steer" && seg[5] && method === "DELETE") {
      const rid = seg[3];
      const sid = seg[5];
      if (!demo.pendingSteers) demo.pendingSteers = new Map();
      const entry = demo.pendingSteers.get(sid);
      if (!entry || entry.runId !== rid) {
        return jsonResponse({ detail: "该插话已生效或已取消，无法撤回。" }, 409);
      }
      clearTimeout(entry.timer);
      demo.pendingSteers.delete(sid);
      emit("agent_event", { run_id: rid, kind: "steer_dropped", steer_ids: [sid], reason: "user_cancelled", ts: Date.now() / 1000 });
      return jsonResponse({
        ok: true,
        run_id: rid,
        steer_id: sid,
        content: entry.content,
        references: entry.references || [],
        attachments: entry.attachments || [],
        remaining: Array.from(demo.pendingSteers.values()).filter((x) => x.runId === rid).length,
      });
    }
    if (seg[1] === "agent" && seg[2] === "runs" && seg[3] && seg[4] === "steer" && method === "POST") {
      const rid = seg[3];
      const steerId = randomId("steer_");
      const rawContent = String(body.content || "").trim();
      const attached = (Array.isArray(body.attachment_ids) ? body.attachment_ids : [])
        .map((id) => demo.uploads.get(String(id)))
        .filter(Boolean);
      const content = rawContent || (attached.length ? "请查看我补充上传的附件。" : "");
      if (!content) return jsonResponse({ detail: "插话内容不能为空" }, 400);
      const ts = Date.now() / 1000;
      const attField = attached.length ? { attachments: clone(attached) } : {};
      if (!demo.pendingSteers) demo.pendingSteers = new Map();
      emit("agent_event", { run_id: rid, kind: "user_steer", steer_id: steerId, content, queued: true, ts, ...attField });
      const timer = setTimeout(() => {
        if (!demo.pendingSteers || !demo.pendingSteers.has(steerId)) return;
        demo.pendingSteers.delete(steerId);
        emit("agent_event", { run_id: rid, kind: "steer_applied", steer_ids: [steerId], count: 1, content, ts: Date.now() / 1000, ...attField });
      }, 900);
      demo.pendingSteers.set(steerId, { runId: rid, content, attachments: clone(attached), references: [], timer });
      return jsonResponse({ ok: true, run_id: rid, steer_id: steerId, queued: 1, attachments: clone(attached), references: [] });
    }
    if (route === "/api/system/docker/up") return jsonResponse({ ok: true, note: "演示环境不会执行 docker compose。" });
    if (route === "/api/system/rea/log") {
      return jsonResponse({ phase: "ready", running: false, message: "已就绪", installed: true, version: rtState.rea.version, log: clone(runtimeLog) });
    }

    // --- auth
    if (route === "/api/auth/session") {
      return jsonResponse({ authenticated: true, auth_disabled: false, needs_setup: false, username: "admin" });
    }
    if (route === "/api/auth/sessions") {
      return jsonResponse({ sessions: clone(demo.sessions), current_id: demo.sessions[0].id });
    }
    if (route === "/api/auth/sessions/revoke") {
      demo.sessions = demo.sessions.filter((s) => s.id !== body.session_id);
      return jsonResponse({ revoked: 1 });
    }
    if (route === "/api/auth/sessions/revoke-others") {
      const keep = demo.sessions[0];
      const n = demo.sessions.length - 1;
      demo.sessions = [keep];
      return jsonResponse({ revoked: n });
    }
    if (route === "/api/auth/password") return jsonResponse({ ok: true });
    if (route === "/api/auth/logout") return jsonResponse({ ok: true });

    // --- providers
    if (route === "/api/providers" && method === "GET") return jsonResponse({ providers: clone(demo.providers) });
    if (route === "/api/providers" && method === "POST") {
      // 与 /api/providers 的真实语义一致：带 id 视为 upsert，否则新建。
      // 视觉辅助开关走的就是这条路径，漏掉 upsert 会让开关点了也不生效。
      const existing = body.id ? demo.providers.find((x) => x.id === body.id) : null;
      const nextProto = String(body.protocol ?? existing?.protocol ?? "openai_chat").trim();
      const judgeOnly = nextProto.toLowerCase() === "typesafe_systemone";
      const nextUtility = judgeOnly
        ? false
        : body.is_utility !== undefined
          ? Boolean(body.is_utility)
          : Boolean(existing?.is_utility);
      const nextJudge = body.is_judge !== undefined ? Boolean(body.is_judge) : Boolean(existing?.is_judge);
      if (nextUtility) {
        demo.providers.forEach((item) => {
          item.is_utility = false;
        });
      }
      if (nextJudge) {
        demo.providers.forEach((item) => {
          item.is_judge = false;
        });
      }
      if (existing) {
        Object.assign(existing, {
          name: body.name ?? existing.name,
          protocol: nextProto,
          base_url: body.base_url ?? existing.base_url,
          model: body.model ?? existing.model,
          is_default: judgeOnly ? false : Boolean(existing.is_default),
          is_vision: judgeOnly ? false : Boolean(body.is_vision),
          is_utility: nextUtility,
          is_judge: nextJudge,
          max_tokens: body.max_tokens ?? existing.max_tokens ?? 0,
          context_window: judgeOnly ? 0 : (body.context_window ?? existing.context_window ?? 0),
          input_price_per_1m: body.input_price_per_1m ?? existing.input_price_per_1m ?? 0,
          output_price_per_1m: body.output_price_per_1m ?? existing.output_price_per_1m ?? 0,
          proxy_url: body.proxy_url ?? existing.proxy_url ?? "",
          reasoning_effort: body.reasoning_effort !== undefined ? String(body.reasoning_effort || "") : (existing.reasoning_effort ?? ""),
          reasoning_efforts: Array.isArray(body.reasoning_efforts) ? body.reasoning_efforts : (existing.reasoning_efforts ?? []),
        });
        return jsonResponse({ provider: clone(existing) });
      }
      const p = {
        id: randomId("prov_demo_"),
        name: body.name || "演示供应商",
        protocol: nextProto,
        base_url: body.base_url || "",
        model: body.model || "demo-model",
        masked_api_key: body.api_key ? "••••••••" + String(body.api_key).slice(-4) : "",
        has_api_key: Boolean(body.api_key || (Array.isArray(body.api_keys) && body.api_keys.length)),
        is_default: false,
        is_vision: judgeOnly ? false : Boolean(body.is_vision),
        is_utility: nextUtility,
        is_judge: nextJudge,
        max_tokens: body.max_tokens || 0,
        context_window: judgeOnly ? 0 : (body.context_window || 0),
        input_price_per_1m: body.input_price_per_1m || 0,
        output_price_per_1m: body.output_price_per_1m || 0,
        proxy_url: body.proxy_url || "",
        reasoning_effort: String(body.reasoning_effort || ""),
        reasoning_efforts: Array.isArray(body.reasoning_efforts) ? body.reasoning_efforts : [],
      };
      demo.providers.push(p);
      return jsonResponse({ provider: clone(p) });
    }
    if (seg[0] === "api" && seg[1] === "providers" && seg[2] && method === "PUT") {
      const p = demo.providers.find((x) => x.id === seg[2]);
      if (!p) return notFound(route);
      Object.assign(p, { name: body.name ?? p.name, base_url: body.base_url ?? p.base_url, model: body.model ?? p.model });
      return jsonResponse({ provider: clone(p) });
    }
    if (seg[0] === "api" && seg[1] === "providers" && seg[2] && method === "DELETE") {
      demo.providers = demo.providers.filter((x) => x.id !== seg[2]);
      return jsonResponse({ ok: true });
    }
    if (seg[0] === "api" && seg[1] === "providers" && seg[3] === "default" && method === "POST") {
      const provider = demo.providers.find((item) => item.id === seg[2]);
      if (!provider) return notFound(route);
      if (String(provider.protocol || "").toLowerCase() === "typesafe_systemone") {
        return jsonResponse({ detail: "TypeSafe System One 仅支持作为判断模型，不能设为默认主模型。" }, 400);
      }
      demo.providers.forEach((item) => { item.is_default = item === provider; });
      return jsonResponse({ ok: true });
    }
    if (seg[0] === "api" && seg[1] === "providers" && seg[3] === "test") {
      return jsonResponse({ ok: true, latency_ms: 420 + Math.round(Math.random() * 260), reply: "pong" });
    }
    if (route === "/api/providers/fetch-models") {
      return jsonResponse({
        count: 3,
        models: [
          { id: "demo-large", label: "demo-large", max_output_tokens: 16384, reasoning_efforts: ["low", "medium", "high"], reasoning_effort_supported: true },
          { id: "demo-reasoner", label: "demo-reasoner", max_output_tokens: 16384, reasoning_effort_supported: true },
          { id: "demo-small", label: "demo-small" },
        ],
      });
    }

    // --- proxies
    if (route === "/api/proxies") {
      return jsonResponse({
        proxies: clone(demo.proxies),
        slots: [
          {
            slot_id: 1,
            mode: "proxy",
            exit_ip: "203.0.113.24",
            geo_profile: { ip: "203.0.113.24", country_code: "SG", timezone: "Asia/Singapore" },
            bytes_up: 184320,
            bytes_down: 2148352,
            bytes_saved_direct: 18944000,
          },
        ],
        direct_egress: {
          enabled: true,
          port: 19000,
          proxy_url: "http://proxy-gateway:19000",
          direct_static_cdns: Boolean(demo.settings.proxy_direct_static_cdns ?? true),
          direct_domains: clone(demo.settings.proxy_direct_domains || []),
          total_requests: 64,
          direct_requests: 64,
          direct_bytes: 25725337,
          bypass_requests: 54,
          bypass_bytes_saved: 18944000,
          saved_proxy_bytes: 44669337,
          bytes_up: 312400,
          bytes_down: 25412937,
          bytes_total: 25725337,
          active_connections: 0,
        },
        settings: clone(demo.settings),
      });
    }
    if (route === "/api/proxies/network") {
      const mode = String(demo.settings.proxy_chain_mode || "auto");
      const url = String(demo.settings.proxy_chain_url || "");
      const chainActive = mode === "always" || mode === "auto";
      return jsonResponse({
        dns: "fake_ip",
        host_port: 7897,
        host_target: "host.docker.internal:7897",
        host_tcp: "reachable",
        tcp_ms: 2,
        budget_s: 16,
        default_chain_url: "http://host.docker.internal:7897",
        chain_recommended: true,
        proxy_chain_mode: mode,
        proxy_chain_url: url,
        chain_active: chainActive,
      });
    }
    if (route === "/api/proxies/import") {
      const lines = String(body.raw_text || "").split(/\r?\n/).filter((l) => l.trim());
      lines.forEach((line) => {
        demo.proxies.push({
          id: randomId("px_"),
          label: line.split("@").pop() || line,
          masked_value: "••••@" + (line.split("@").pop() || ""),
          protocol: line.split("://")[0] || "socks5h",
          status: "pending",
          last_exit_ip: "",
          last_country: "",
          last_latency_ms: 0,
        });
      });
      return jsonResponse({ imported: lines.length, proxies: clone(demo.proxies) });
    }
    if (route === "/api/proxies/check-batch") return jsonResponse({ checked: demo.proxies.length, ok: demo.proxies.length - 1 });
    if (route === "/api/proxies/dedupe-exit-ip" && method === "POST") {
      const qs = new URLSearchParams(String(path).split("?")[1] || "");
      const dryRun = qs.get("dry_run") === "true" || qs.get("dry_run") === "1" || Boolean(body && body.dry_run);
      const statusRank = (s) => (s === "active" ? 0 : s === "ready" || s === "ok" ? 1 : s === "pending" ? 2 : 3);
      const byIp = new Map();
      for (const p of demo.proxies) {
        const ip = String(p.last_exit_ip || "").trim().toLowerCase();
        if (!ip) continue;
        if (!byIp.has(ip)) byIp.set(ip, []);
        byIp.get(ip).push(p);
      }
      const removeIds = new Set();
      let groups = 0;
      for (const list of byIp.values()) {
        if (list.length <= 1) continue;
        groups += 1;
        list.sort(
          (a, b) =>
            statusRank(a.status) - statusRank(b.status) ||
            ((a.last_latency_ms > 0 ? a.last_latency_ms : 999999) - (b.last_latency_ms > 0 ? b.last_latency_ms : 999999))
        );
        for (let i = 1; i < list.length; i += 1) removeIds.add(list[i].id);
      }
      if (!dryRun && removeIds.size > 0) {
        demo.proxies = demo.proxies.filter((p) => !removeIds.has(p.id));
      }
      return jsonResponse({
        ok: true,
        dry_run: dryRun,
        removed: removeIds.size,
        kept: byIp.size,
        unique_ips: byIp.size,
        groups,
        removed_ids: Array.from(removeIds),
      });
    }
    if (route === "/api/proxies/allocate") {
      return jsonResponse({ slot: { slot_id: 1, mode: "proxy", geo_profile: { ip: "203.0.113.24", country_code: "SG", timezone: "Asia/Singapore" } } });
    }
    if (route === "/api/proxies/clear") {
      demo.proxies = [];
      return jsonResponse({ ok: true });
    }
    if (seg[0] === "api" && seg[1] === "proxies" && seg[3] === "check") {
      return jsonResponse({ ok: true, latency_ms: 120 + Math.round(Math.random() * 200) });
    }
    if (seg[0] === "api" && seg[1] === "proxies" && seg[3] === "activate") {
      return jsonResponse({ ok: true });
    }
    if (seg[0] === "api" && seg[1] === "proxies" && seg[2] && method === "DELETE") {
      demo.proxies = demo.proxies.filter((x) => x.id !== seg[2]);
      return jsonResponse({ ok: true });
    }

    // --- agent runs
    if (route === "/api/agent/runs" && method === "GET") {
      const qs = new URLSearchParams(String(path).split("?")[1] || "");
      const archivedRaw = (qs.get("archived") || "").toLowerCase();
      const archived = archivedRaw === "true" || archivedRaw === "1";
      const payload = runsPayload(archived);
      const search = (qs.get("search") || "").trim().toLowerCase();
      if (search) {
        payload.runs = payload.runs.filter((r) => r.title.toLowerCase().includes(search));
      }
      return jsonResponse(payload);
    }
    if (route === "/api/agent/uploads" && method === "POST") {
      const hdrs = (opts && opts.headers) || {};
      const rawHeaderName = String(hdrs["X-Upload-Filename"] || hdrs["x-upload-filename"] || "upload.bin");
      let rawName = rawHeaderName;
      try {
        rawName = decodeURIComponent(rawHeaderName);
      } catch (_) {
        rawName = rawHeaderName;
      }
      const blob = opts && opts.body instanceof Blob ? opts.body : new Blob([String((opts && opts.body) || "")]);
      const ctype = String(blob.type || hdrs["Content-Type"] || "application/octet-stream").toLowerCase();
      const isImg = /^image\/(png|jpeg|gif|webp)$/.test(ctype) || /\.(png|jpe?g|gif|webp)$/i.test(rawName);
      const id = `up_${Math.random().toString(16).slice(2, 14).padEnd(12, "0")}`;
      let previewUrl = `/api/agent/uploads/${id}`;
      if (isImg) {
        previewUrl = await new Promise((resolve) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || ""));
          reader.onerror = () => resolve(`/api/agent/uploads/${id}`);
          reader.readAsDataURL(blob);
        });
      }
      const meta = {
        id,
        kind: isImg ? "image" : "file",
        name: rawName,
        mime_type: isImg ? (ctype.startsWith("image/") ? ctype : "image/png") : ctype,
        size: blob.size || 0,
        sandbox_path: `/sandbox/workspace/uploads/${id}/${rawName}`,
        url: previewUrl,
        is_text: !isImg,
      };
      demo.uploads.set(id, meta);
      return jsonResponse({ attachment: clone(meta) });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "uploads" && seg[3]) {
      const uid = seg[3];
      if (method === "DELETE") {
        return jsonResponse({ deleted: demo.uploads.delete(uid), id: uid });
      }
      const meta = demo.uploads.get(uid);
      if (!meta) return jsonResponse({ detail: "上传附件不存在" }, 404);
      return jsonResponse({ attachment: clone(meta) });
    }
    if (route === "/api/browser/close" && method === "POST") {
      const targetSid = String(body.session_id || "").trim();
      const targetRun = String(body.run_id || "").trim();
      const closedList = [];
      for (const key of Object.keys(demo.browserSessions)) {
        if (
          (targetSid && key === targetSid) ||
          (body.include_children && targetRun && (key === targetRun || key.startsWith(`${targetRun}::`)))
        ) {
          const closedInfo = demo.browserSessions[key];
          delete demo.browserSessions[key];
          closedList.push(key);
          if (closedInfo?.run_id) {
            emit("agent_event", {
              run_id: closedInfo.run_id,
              kind: "browser_closed",
              browser_id: closedInfo.browser_id || "default",
              ts: Date.now() / 1000,
            });
          }
        }
      }
      return jsonResponse({
        closed: true,
        closed_sessions: closedList.length ? closedList : [targetSid || "default::default"],
        reclaimed: {
          released_proxy_slots: [1],
          closed_proxy_connections: 1,
          cleared_har_entries: 0,
          killed_orphan_pids: 0,
          removed_temp_dirs: 1,
        },
      });
    }
    if (route === "/api/agent/start") {
      const runId = body.run_id && String(body.run_id).startsWith("run_") ? body.run_id : randomId("run_");
      demo.currentRunId = runId;
      const effPrompt = String(body.prompt || "").trim() || "请查看并分析我上传的附件。";
      const attached = (Array.isArray(body.attachment_ids) ? body.attachment_ids : [])
        .map((id) => demo.uploads.get(String(id)))
        .filter(Boolean);
      let run = demo.runs.find((r) => r.id === runId);
      if (!run) {
        run = {
          id: runId,
          title: effPrompt.slice(0, 24),
          status: "running",
          folder_id: body.folder_id || "",
          is_pinned: false,
          is_archived: false,
          created_at: Date.now() / 1000,
          updated_at: Date.now() / 1000,
          provider_id: body.provider_id || providers[0].id,
          usage: { prompt_tokens: 0, completion_tokens: 0, cached_tokens: 0, calls: 0 },
        };
        demo.runs.unshift(run);
      } else {
        run.status = "running";
      }
      startReplay(runId, effPrompt, attached);
      return jsonResponse({ run_id: runId, status: "running", title: run.title, folder_id: run.folder_id });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "runs" && seg[3] && seg.length === 4) {
      const run = demo.runs.find((r) => r.id === seg[3]);
      if (!run) return notFound(route);
      if (method === "DELETE") {
        demo.runs = demo.runs.filter((r) => r.id !== seg[3]);
        demo.analysis.delete(seg[3]);
        demoTurns.delete(seg[3]);
        return jsonResponse({ ok: true });
      }
      if (method === "PATCH") {
        Object.assign(run, {
          title: body.title ?? run.title,
          is_pinned: body.is_pinned ?? run.is_pinned,
          is_archived: body.is_archived ?? run.is_archived,
          folder_id: body.folder_id ?? run.folder_id,
        });
        return jsonResponse(clone(run));
      }
      return jsonResponse({
        ...clone(run),
        messages: [],
        events: [],
        history_window: {
          mode: "full",
          msg_start: 0,
          msg_end: 0,
          total_messages: 0,
          round_start: 0,
          round_end: 0,
          total_rounds: 0,
          has_more: false,
          remaining_rounds: 0,
          total_tool_calls: 0,
          tool_summary: {
            has_doc_archived: false,
            has_source_proposed: false,
            has_cred_proposed: false,
            used_browser: false,
            used_rea: false,
            used_protocol: false,
            ran_python: false,
            used_mail: false,
            wrote_workspace: false,
          },
        },
      });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "runs" && seg[3] && seg[4] === "bundle" && method === "GET") {
      const emptyZip = new Uint8Array([0x50, 0x4b, 0x05, 0x06, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]);
      return new Response(emptyZip, {
        status: 200,
        headers: {
          "Content-Type": "application/zip",
          "Content-Disposition": `attachment; filename="run-${seg[3]}-bundle.zip"`,
          "X-Archive-Truncated": "0",
          "X-Archive-Skipped-Count": "0",
        },
      });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "runs" && seg[4] === "stop") {
      stopReplay();
      const rid = seg[3];
      const run = demo.runs.find((r) => r.id === rid);
      if (run) run.status = "stopped";
      const stopReason = "已由操作员手动停止任务。";
      emit("agent_event", {
        run_id: rid,
        kind: "status_change",
        status: "stopped",
        stop_code: "user_stopped",
        reason: stopReason,
        note: stopReason,
        hint: "可输入「继续」从当前进度恢复执行。",
        ts: Date.now() / 1000,
      });
      return jsonResponse({ run_id: rid, status: "stopped", stop_code: "user_stopped", reason: stopReason });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "runs" && seg[4] === "reference-approval") {
      const rid = seg[3];
      const run = demo.runs.find((r) => r.id === rid);
      if (!run) return jsonResponse({ detail: "会话不存在或已结束" }, 404);
      const expectedReqId = demo.pendingRefReqId ? demo.pendingRefReqId.get(rid) || "" : "";
      const reqId = String(body.request_id || "").trim();
      if (!expectedReqId || (reqId && reqId !== expectedReqId)) {
        return jsonResponse({ detail: "引用授权请求编号不匹配或已过期，请以最新卡片为准" }, 409);
      }
      demo.pendingRefReqId.delete(rid);
      const decision = body.decision === "approve" ? "approve" : "deny";
      run.status = "running";
      setTimeout(() => {
        emit("agent_event", {
          run_id: rid,
          kind: "reference_decision",
          request_id: expectedReqId,
          tool: "vault_card_cvv",
          target: "vault_demo_card",
          decision,
          scope: "once",
          ts: Date.now() / 1000,
        });
        if (decision === "approve") {
          emit("agent_event", {
            run_id: rid,
            kind: "reference_used",
            id: "vault_demo_card",
            ref_kind: "vault",
            label: "Visa 美元主卡",
            site: "stripe.com",
            entry_kind: "bank_card",
            account_masked: "4242 •••• •••• 4242",
            authorization: "once",
            tool: "vault_card_cvv",
            ts: Date.now() / 1000,
          });
        }
        emit("agent_event", {
          run_id: rid,
          kind: "assistant_delta",
          step: 2,
          msg_id: `m_cvv_${Date.now()}`,
          delta:
            decision === "approve"
              ? "已获批一次性银行卡 CVV 句柄并在受控表单中完成安全填入（全程未暴露明文）。"
              : "操作员已拒绝获取银行卡 CVV 安全码，未读取敏感字段。",
          ts: Date.now() / 1000,
        });
        emit("agent_event", {
          run_id: rid,
          kind: "task_completion",
          status: "completed",
          validation: "passed",
          ts: Date.now() / 1000,
        });
        run.status = "completed";
      }, 60);
      return jsonResponse({ run_id: rid, request_id: expectedReqId, decision, scope: "once" });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "runs" && seg[4] === "takeover" && method === "POST") {
      const rid = seg[3];
      const run = demo.runs.find((r) => r.id === rid);
      if (!run) return jsonResponse({ detail: "任务不存在" }, 404);
      const hasPendingRef = Boolean(demo.pendingRefReqId && demo.pendingRefReqId.get(rid));
      if (run.status === "waiting_for_human") {
        if (hasPendingRef) {
          return jsonResponse({ ok: true, run_id: rid, status: "waiting_for_human", taken_over: false, already_waiting: false, gate_kind: "reference" });
        }
        return jsonResponse({ ok: true, run_id: rid, status: "waiting_for_human", taken_over: true, already_waiting: true });
      }
      if (run.status !== "running") {
        return jsonResponse({ ok: true, run_id: rid, status: run.status, taken_over: false, pending: false });
      }
      stopReplay();
      run.status = "waiting_for_human";
      const reason = String(body.reason || "").trim() || "操作员已接管内置浏览器，完成后点击「交回给 Agent」继续执行。";
      setTimeout(() => {
        emit("agent_event", {
          run_id: rid,
          kind: "waiting_for_human",
          hitl_kind: "browser",
          manual_takeover: true,
          show_browser: true,
          title: "人工接管浏览器",
          allow_skip: false,
          submit_label: "交回给 Agent",
          browser_id: String(body.browser_id || "default"),
          reason,
          ts: Date.now() / 1000,
        });
      }, 40);
      return jsonResponse({ ok: true, run_id: rid, status: "waiting_for_human", taken_over: true, pending: false });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "runs" && seg[4] === "resume") {
      const rid = seg[3];
      const run = demo.runs.find((r) => r.id === rid);
      const isSecret = Boolean(demo.pendingHitlSecret.get(rid));
      demo.pendingHitlSecret.delete(rid);
      const action = String(body.action || "submit");
      const selected = Array.isArray(body.selected) ? body.selected : [];
      const customText = String(body.custom_text || "");
      const note = String(body.note || "");
      if (run) run.status = "running";
      const safeNote = isSecret ? "***" : note;
      const safeCustom = isSecret ? "***" : customText;
      const summaryParts = [`action=${action}`];
      if (selected.length && !isSecret) summaryParts.push(`selected=[${selected.join(",")}]`);
      if (safeCustom) summaryParts.push(`custom=${safeCustom}`);
      if (safeNote) summaryParts.push(`note=${safeNote}`);
      setTimeout(() => {
        emit("agent_event", {
          run_id: rid,
          kind: "human_resumed",
          action,
          ...(selected.length && !isSecret ? { selected } : {}),
          ...(safeCustom ? { custom_text: safeCustom } : {}),
          note: safeNote,
          ts: Date.now() / 1000,
        });
        emit("agent_event", {
          run_id: rid,
          kind: "assistant_delta",
          step: 2,
          msg_id: `m_res_${Date.now()}`,
          delta: `已收到人工确认（${summaryParts.join(" · ")}），任务已完成。`,
          ts: Date.now() / 1000,
        });
        emit("agent_event", {
          run_id: rid,
          kind: "task_completion",
          status: "completed",
          validation: "passed",
          ts: Date.now() / 1000,
        });
        if (run) run.status = "completed";
      }, 60);
      return jsonResponse({ run_id: rid, status: "running" });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "runs" && seg[3] && seg[4] === "browser-preview" && method === "GET") {
      return jsonResponse({ preview: null });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "runs" && seg[3] && seg[4] === "browser-frame" && method === "GET") {
      return jsonResponse({ detail: "暂无浏览器缩略帧" }, 404);
    }
    if (route === "/api/site-health" && method === "GET") {
      return jsonResponse({
        stats: [
          { kind: "proxy", resource_key: "US · 198.51.100.12", site: "chat.together.ai", ok_count: 18, fail_count: 0, consecutive_fails: 0, cooling: false, cooldown_until: 0, last_status: "200", last_reason: "ok", updated_at: Date.now() / 1000 - 120 },
        ],
      });
    }
    if (route === "/api/browser-profiles" && method === "GET") {
      return jsonResponse({ profiles: clone(demo.browserProfiles) });
    }
    if (route === "/api/browser-profiles" && method === "POST") {
      const prof = {
        id: randomId("bprof_"),
        name: String(body.name || "演示环境档案"),
        site: String(body.site || "acme-example.com"),
        cookie_count: 8,
        origin_count: 1,
        proxy_region: "us",
        created_at: Date.now() / 1000,
        updated_at: Date.now() / 1000,
      };
      demo.browserProfiles.unshift(prof);
      return jsonResponse({ profile: clone(prof) });
    }
    if (route.startsWith("/api/browser-profiles/") && method === "DELETE") {
      const pid = decodeURIComponent(route.slice("/api/browser-profiles/".length));
      demo.browserProfiles = demo.browserProfiles.filter((p) => p.id !== pid);
      return jsonResponse({ deleted: true, id: pid });
    }
    if (route === "/api/system/backup/export" && method === "POST") {
      return jsonResponse({
        bundle: "jhbak1:demo_encrypted_payload",
        exported_at: Date.now() / 1000,
        counts: {
          providers: demo.providers.length,
          vault_entries: demo.vaultEntries.length,
          documents: demo.documents.length,
          sources: demo.sourceScripts.length,
          browser_profiles: demo.browserProfiles.length,
          proxies: demo.proxies.length,
        },
      });
    }
    if (route === "/api/system/backup/import" && method === "POST") {
      return jsonResponse({
        ok: true,
        mode: body.mode || "merge",
        exported_at: Date.now() / 1000,
        snapshot_id: "pre_restore_demo",
        restored: {
          providers: demo.providers.length,
          vault_entries: demo.vaultEntries.length,
          documents: demo.documents.length,
          sources: demo.sourceScripts.length,
          browser_profiles: demo.browserProfiles.length,
          proxies: demo.proxies.length,
        },
        skipped: {
          providers: 0,
          vault_entries: 0,
          documents: 0,
          sources: 0,
          browser_profiles: 0,
          proxies: 0,
        },
        conflicts: [],
        id_map: {
          providers: {},
          vault_entries: {},
          documents: {},
          sources: {},
          browser_profiles: {},
          proxies: {},
        },
        updated_references: 0,
      });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "runs" && seg[3] && seg[4] === "budget" && method === "PATCH") {
      const rid = seg[3];
      const limits = {
        max_steps: Math.max(0, Math.min(10000, Math.round(Number(body.max_steps) || 0))),
        max_tokens: Math.max(0, Math.round(Number(body.max_tokens) || 0)),
        max_cost_usd: Math.max(0, Number(body.max_cost_usd) || 0),
      };
      const run = demo.runs.find((r) => r.id === rid);
      const nextUsage = { ...(run?.usage || { calls: 0 }), budget_limits: limits };
      if (run) {
        run.usage = nextUsage;
      }
      emit("agent_event", {
        ts: Date.now() / 1000,
        run_id: rid,
        kind: "usage",
        step: 0,
        reported: false,
        totals: clone(nextUsage),
      });
      return jsonResponse({ run_id: rid, budget_limits: limits, usage: nextUsage });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "runs" && seg[4] === "auto-title") {
      return jsonResponse({ title: "演示会话 · 自动命名" });
    }
    if (route === "/api/agent/folders") {
      if (method === "POST") {
        const f = { id: randomId("folder_"), name: body.name || "新目录", created_at: Date.now() / 1000 };
        demo.folders.push(f);
        return jsonResponse({ folder: f });
      }
      return jsonResponse({ folders: clone(demo.folders) });
    }
    if (seg[0] === "api" && seg[1] === "agent" && seg[2] === "folders" && seg[3]) {
      if (method === "DELETE") {
        demo.folders = demo.folders.filter((f) => f.id !== seg[3]);
      } else {
        const f = demo.folders.find((x) => x.id === seg[3]);
        if (f) f.name = body.name || f.name;
      }
      return jsonResponse({ ok: true });
    }

    // --- mail
    const ensureDemoMailMeta = () => {
      if (!demo.mailTags) {
        const nowSec = Date.now() / 1000;
        demo.mailTags = [
          { id: "tag_sys_prefer", name: "优先使用", name_norm: "优先使用", color: "emerald", sort_order: -20, is_system: true, created_at: nowSec, updated_at: nowSec },
          { id: "tag_sys_pause", name: "暂停使用", name_norm: "暂停使用", color: "rose", sort_order: -10, is_system: true, created_at: nowSec, updated_at: nowSec },
          { id: "mtag_demo_vip", name: "主力注册", name_norm: "主力注册", color: "blue", sort_order: 0, is_system: false, created_at: nowSec, updated_at: nowSec },
        ];
      }
      if (!demo.mailTagLinks) demo.mailTagLinks = {};
      if (!demo.mailSiteUsages) {
        const nowSec = Date.now() / 1000;
        const firstEmail = demo.mailAccounts[0] ? demo.mailAccounts[0].email.toLowerCase() : "demo@example.com";
        demo.mailSiteUsages = [
          { id: "musg_demo_1", email: firstEmail, site_key: "example.com", purpose: "register", status: "registered", run_id: "", browser_id: "", lease_id: "", note: "演示已注册记录", evidence: "", registered_at: nowSec - 3600, created_at: nowSec - 3800, updated_at: nowSec - 3600 },
        ];
      }
    };
    if (route === "/api/mail/accounts/batch-delete" && method === "POST") {
      const emails = Array.isArray(body.emails) ? body.emails.map((e) => String(e).toLowerCase()) : [];
      const before = demo.mailAccounts.length;
      demo.mailAccounts = demo.mailAccounts.filter((a) => !emails.includes(a.email.toLowerCase()));
      return jsonResponse({ deleted: before - demo.mailAccounts.length, requested: emails.length });
    }
    if (route === "/api/mail/accounts") {
      ensureDemoMailMeta();
      const qs = new URLSearchParams(String(path).split("?")[1] || "");
      const src = (qs.get("source") || "").toLowerCase();
      const stFilter = (qs.get("status") || "").toLowerCase();
      const q = (qs.get("search") || "").toLowerCase();
      const singleTag = (qs.get("tag_id") || "").trim();
      const reqTags = [
        ...(qs.get("tag_ids") || "").split(",").map((x) => x.trim()).filter(Boolean),
        ...(singleTag ? [singleTag] : []),
      ];
      const excTags = (qs.get("exclude_tag_ids") || "").split(",").map((x) => x.trim()).filter(Boolean);
      const limit = Math.max(1, Math.min(Number(qs.get("limit")) || 200, 500));
      const offset = Math.max(0, Number(qs.get("offset")) || 0);
      const filtered = demo.mailAccounts.filter((a) => {
        if (src === "microsoft" && a.source !== "hotmail") return false;
        if (src === "icloud" && a.source !== "icloud") return false;
        if (src === "domain" && a.source !== "domain") return false;
        const rowSt = String(a.status || "ready").toLowerCase();
        if (stFilter === "ready" && (rowSt !== "ready" || a.has_token === 0 || a.has_token === false)) return false;
        if (stFilter === "missing_token" && a.has_token !== 0 && a.has_token !== false) return false;
        if (stFilter === "invalid" && rowSt === "ready" && !a.last_error) return false;
        if (q && !`${a.email} ${a.label || ""} ${a.master_email || ""}`.toLowerCase().includes(q)) return false;
        const linked = demo.mailTagLinks[a.email.toLowerCase()] || [];
        if (reqTags.length && !reqTags.every((tid) => linked.includes(tid))) return false;
        if (excTags.length && excTags.some((tid) => linked.includes(tid))) return false;
        return true;
      }).map((a) => {
        const em = a.email.toLowerCase();
        const linked = demo.mailTagLinks[em] || [];
        const tags = demo.mailTags.filter((t) => linked.includes(t.id));
        const us = demo.mailSiteUsages.filter((u) => u.email === em);
        return {
          ...a,
          tags,
          usage_summary: {
            total: us.length,
            reserved: us.filter((u) => u.status === "reserved").length,
            registered: us.filter((u) => u.status === "registered").length,
            unknown: us.filter((u) => u.status === "unknown").length,
            failed: us.filter((u) => u.status === "failed").length,
            active: us.filter((u) => u.status !== "failed").length,
            recent_sites: us.slice(0, 3).map((u) => ({ site_key: u.site_key, purpose: u.purpose, status: u.status })),
          },
        };
      });
      const counts = {
        total: demo.mailAccounts.length,
        microsoft: demo.mailAccounts.filter((a) => a.source === "hotmail").length,
        icloud: demo.mailAccounts.filter((a) => a.source === "icloud").length,
        domain: demo.mailAccounts.filter((a) => a.source === "domain").length,
      };
      const mailTagsWithCount = demo.mailTags.map((t) => ({
        ...t,
        account_count: Object.values(demo.mailTagLinks).filter((arr) => arr.includes(t.id)).length,
      }));
      return jsonResponse({
        total: filtered.length,
        accounts: clone(filtered.slice(offset, offset + limit)),
        counts,
        icloud_masters: [],
        domain_providers: clone(demo.domainProviders),
        mail_tags: clone(mailTagsWithCount),
      });
    }
    if (route === "/api/mail/tags" && method === "GET") {
      ensureDemoMailMeta();
      return jsonResponse({
        tags: clone(demo.mailTags.map((t) => ({
          ...t,
          account_count: Object.values(demo.mailTagLinks).filter((arr) => arr.includes(t.id)).length,
        }))),
      });
    }
    if (route === "/api/mail/tags" && method === "POST") {
      ensureDemoMailMeta();
      const name = String(body.name || "").trim();
      if (!name) return jsonResponse({ detail: "标签名称不能为空" }, 400);
      const norm = name.toLowerCase();
      if (demo.mailTags.some((t) => t.name_norm === norm)) return jsonResponse({ detail: "标签已存在" }, 409);
      const tag = { id: `mtag_${Math.random().toString(16).slice(2, 10)}`, name, name_norm: norm, color: body.color || "slate", sort_order: 0, is_system: false, account_count: 0, created_at: Date.now() / 1000, updated_at: Date.now() / 1000 };
      demo.mailTags.push(tag);
      return jsonResponse({ tag: clone(tag) });
    }
    if (route.startsWith("/api/mail/tags/") && method === "PUT") {
      ensureDemoMailMeta();
      const tid = decodeURIComponent(route.slice("/api/mail/tags/".length));
      const tag = demo.mailTags.find((t) => t.id === tid);
      if (!tag) return jsonResponse({ detail: "标签不存在" }, 404);
      if (body.name && !tag.is_system) {
        tag.name = String(body.name).trim();
        tag.name_norm = tag.name.toLowerCase();
      }
      if (body.color) tag.color = body.color;
      return jsonResponse({ tag: clone(tag) });
    }
    if (route.startsWith("/api/mail/tags/") && method === "DELETE") {
      ensureDemoMailMeta();
      const tid = decodeURIComponent(route.slice("/api/mail/tags/".length));
      demo.mailTags = demo.mailTags.filter((t) => t.id !== tid);
      for (const em of Object.keys(demo.mailTagLinks)) {
        demo.mailTagLinks[em] = demo.mailTagLinks[em].filter((x) => x !== tid);
      }
      return jsonResponse({ deleted: true, tag_id: tid, detached_count: 0 });
    }
    if (route === "/api/mail/accounts/tags/batch" && method === "POST") {
      ensureDemoMailMeta();
      const emails = Array.isArray(body.emails) ? body.emails.map((e) => String(e).toLowerCase()) : [];
      const addIds = Array.isArray(body.add_tag_ids) ? body.add_tag_ids : [];
      const rmIds = Array.isArray(body.remove_tag_ids) ? body.remove_tag_ids : [];
      let added = 0;
      let removed = 0;
      for (const em of emails) {
        const cur = new Set(demo.mailTagLinks[em] || []);
        for (const id of addIds) { if (!cur.has(id)) { cur.add(id); added += 1; } }
        for (const id of rmIds) { if (cur.delete(id)) removed += 1; }
        demo.mailTagLinks[em] = Array.from(cur);
      }
      return jsonResponse({ updated_emails: emails.length, added_links: added, removed_links: removed, add_tag_ids: addIds, remove_tag_ids: rmIds });
    }
    if (route.startsWith("/api/mail/accounts/") && route.endsWith("/tags") && method === "PUT") {
      ensureDemoMailMeta();
      const em = decodeURIComponent(route.slice("/api/mail/accounts/".length, -"/tags".length)).toLowerCase();
      demo.mailTagLinks[em] = Array.isArray(body.tag_ids) ? body.tag_ids : [];
      return jsonResponse({ email: em, tags: clone(demo.mailTags.filter((t) => demo.mailTagLinks[em].includes(t.id))) });
    }
    if (route.startsWith("/api/mail/accounts/") && route.endsWith("/site-usages") && method === "GET") {
      ensureDemoMailMeta();
      const em = decodeURIComponent(route.slice("/api/mail/accounts/".length, -"/site-usages".length)).toLowerCase();
      const us = demo.mailSiteUsages.filter((u) => u.email === em);
      return jsonResponse({ email: em, total: us.length, usages: clone(us), counts: { total: us.length, reserved: us.filter((u) => u.status === "reserved").length, registered: us.filter((u) => u.status === "registered").length, unknown: us.filter((u) => u.status === "unknown").length, failed: us.filter((u) => u.status === "failed").length, active: us.filter((u) => u.status !== "failed").length } });
    }
    if (route === "/api/mail/site-usages" && method === "GET") {
      ensureDemoMailMeta();
      const qs = new URLSearchParams(String(path).split("?")[1] || "");
      const em = (qs.get("email") || "").trim().toLowerCase();
      const sk = (qs.get("site_key") || "").trim().toLowerCase();
      const st = (qs.get("status") || "").trim().toLowerCase();
      const list = demo.mailSiteUsages.filter((u) => {
        if (em && u.email !== em) return false;
        if (sk && u.site_key !== sk) return false;
        if (st && u.status !== st) return false;
        return true;
      });
      return jsonResponse({ total: list.length, usages: clone(list) });
    }
    if (route === "/api/mail/lease" && method === "POST") {
      ensureDemoMailMeta();
      const sk = String(body.site_key || body.target_scope || "example.com").trim().toLowerCase();
      const purp = String(body.purpose || "register").trim().toLowerCase();
      const avail = demo.mailAccounts.find((a) => !demo.mailSiteUsages.some((u) => u.email === a.email.toLowerCase() && u.site_key === sk && u.purpose === purp && u.status !== "failed"));
      if (!avail) return jsonResponse({ detail: "邮箱库中暂无可用的未占用邮箱" }, 409);
      const nowSec = Date.now() / 1000;
      const leaseId = `mail_${Math.random().toString(16).slice(2, 10)}`;
      const usageId = `musg_${Math.random().toString(16).slice(2, 12)}`;
      demo.mailSiteUsages.unshift({ id: usageId, email: avail.email.toLowerCase(), site_key: sk, purpose: purp, status: "reserved", run_id: String(body.run_id || ""), browser_id: "", lease_id: leaseId, note: "", evidence: "", registered_at: null, created_at: nowSec, updated_at: nowSec });
      return jsonResponse({ lease_id: leaseId, usage_id: usageId, email: avail.email.toLowerCase(), site_key: sk, purpose: purp, usage_status: "reserved", site_dedup_enabled: true });
    }
    if (route.startsWith("/api/mail/leases/") && route.endsWith("/release") && method === "POST") {
      ensureDemoMailMeta();
      const lid = decodeURIComponent(route.slice("/api/mail/leases/".length, -"/release".length));
      const kept = demo.mailSiteUsages.filter((u) => u.lease_id === lid && u.status !== "failed").length;
      return jsonResponse({ released: true, lease_id: lid, active_site_usages_kept: kept });
    }
    if (route.startsWith("/api/mail/site-usages/") && route.endsWith("/report") && method === "POST") {
      ensureDemoMailMeta();
      const uid = decodeURIComponent(route.slice("/api/mail/site-usages/".length, -"/report".length));
      const u = demo.mailSiteUsages.find((x) => x.id === uid);
      if (!u) return jsonResponse({ detail: "记录不存在" }, 404);
      const nextSt = String(body.status || u.status).trim().toLowerCase();
      const note = String(body.note || "").trim();
      const ev = String(body.evidence || "").trim();
      if (u.status === "registered" && nextSt !== "registered" && !note && !ev) {
        return jsonResponse({ detail: "更正已注册记录时必须填写备注或证据说明" }, 400);
      }
      u.status = nextSt;
      if (note) u.note = note;
      if (ev) u.evidence = ev;
      if (nextSt === "registered" && !u.registered_at) u.registered_at = Date.now() / 1000;
      u.updated_at = Date.now() / 1000;
      return jsonResponse({ updated: true, usage: clone(u) });
    }
    if (route.startsWith("/api/mail/accounts/") && method === "DELETE") {
      ensureDemoMailMeta();
      const targetEmail = decodeURIComponent(route.slice("/api/mail/accounts/".length)).toLowerCase();
      const before = demo.mailAccounts.length;
      demo.mailAccounts = demo.mailAccounts.filter((a) => a.email.toLowerCase() !== targetEmail);
      delete demo.mailTagLinks[targetEmail];
      const emailUsages = demo.mailSiteUsages.filter((u) => u.email === targetEmail);
      const preserved = emailUsages.length;
      const activeCount = emailUsages.filter((u) => u.status !== "failed").length;
      const delRemote = String(path).includes("delete_remote=true");
      return jsonResponse({ deleted: demo.mailAccounts.length < before, remote_deleted: delRemote, preserved_usage_count: preserved, active_usage_count: activeCount });
    }
    if (route === "/api/mail/domain/providers" && method === "GET") {
      return jsonResponse({ providers: clone(demo.domainProviders) });
    }
    if (route === "/api/mail/domain/providers" && method === "POST") {
      const pid = body.id || `cf_${Math.random().toString(16).slice(2, 10)}`;
      const base = String(body.base_url || "https://cf-mail.demo-domain.example").replace(/\/+$/, "");
      const host = base.replace(/^https?:\/\//, "").split("/")[0];
      const existingIdx = demo.domainProviders.findIndex((p) => p.id === pid);
      const prev = existingIdx >= 0 ? demo.domainProviders[existingIdx] : null;
      const hasAdmin = body.clear_admin_password ? false : Boolean(body.admin_password || prev?.has_admin_password);
      const hasSite = body.clear_site_password ? false : Boolean(body.site_password || prev?.has_site_password);
      const rec = {
        id: pid,
        name: body.name || host,
        base_url: base,
        host,
        default_domain: body.default_domain || (body.domains && body.domains[0]) || "mail.demo-domain.example",
        domains: Array.isArray(body.domains) && body.domains.length ? body.domains : prev?.domains || ["mail.demo-domain.example"],
        random_subdomain_domains: Array.isArray(body.random_subdomain_domains) ? body.random_subdomain_domains : prev?.random_subdomain_domains || [],
        enable_prefix: body.enable_prefix !== false,
        enable_random_subdomain: Boolean(body.enable_random_subdomain),
        name_prefix: String(body.name_prefix || ""),
        name_length: Number(body.name_length) || 10,
        auto_create_on_lease: body.auto_create_on_lease !== false,
        enabled: body.enabled !== false,
        disable_admin_password_check: Boolean(body.disable_admin_password_check),
        server_version: body.server_version || prev?.server_version || "v1.10.2",
        last_tested_at: Date.now() / 1000,
        last_error: "",
        created_at: prev?.created_at || Date.now() / 1000,
        updated_at: Date.now() / 1000,
        has_admin_password: hasAdmin,
        admin_password_state: hasAdmin ? "configured" : "missing",
        masked_admin_password: hasAdmin ? "adm***9f" : "",
        has_site_password: hasSite,
        site_password_state: hasSite ? "configured" : "missing",
        masked_site_password: hasSite ? "sit***2a" : "",
      };
      if (existingIdx >= 0) demo.domainProviders[existingIdx] = rec;
      else demo.domainProviders.push(rec);
      return jsonResponse({ provider: clone(rec) });
    }
    if (route.startsWith("/api/mail/domain/providers/") && method === "DELETE") {
      const pid = decodeURIComponent(route.slice("/api/mail/domain/providers/".length));
      const before = demo.domainProviders.length;
      demo.domainProviders = demo.domainProviders.filter((p) => p.id !== pid);
      return jsonResponse({ deleted: demo.domainProviders.length < before });
    }
    if (route === "/api/mail/domain/providers/test" && method === "POST") {
      const base = String(body.base_url || "https://cf-mail.demo-domain.example").replace(/\/+$/, "");
      return jsonResponse({
        ok: true,
        base_url: base,
        version: "v1.10.2",
        title: "Demo Temp Mail",
        domains: ["mail.demo-domain.example", "qa.demo-domain.example"],
        default_domains: ["mail.demo-domain.example"],
        random_subdomain_domains: ["qa.demo-domain.example"],
        prefix: "",
        min_address_len: 1,
        max_address_len: 30,
        enable_address_expiry: false,
        disable_admin_password_check: false,
        admin_verified: true,
        address_count: 12,
      });
    }
    if (route === "/api/mail/domain/create" && method === "POST") {
      const p = demo.domainProviders.find((x) => x.id === body.provider_id) || demo.domainProviders[0];
      const dom = body.domain || p?.default_domain || "mail.demo-domain.example";
      const local = (body.name || `jh${Math.random().toString(36).slice(2, 10)}`).toLowerCase();
      const email = `${local}@${dom}`;
      const acc = {
        email,
        source: "domain",
        kind: "cf_temp_email",
        master_email: p?.host || "cf-mail.demo-domain.example",
        label: body.label || `域名邮箱 · ${dom}`,
        status: "ready",
        last_error: "",
        has_token: 1,
        synced_at: Date.now() / 1000,
        last_checked_at: Date.now() / 1000,
        provider_id: p?.id || "cf_demo01",
        can_delete_remote: true,
      };
      demo.mailAccounts.unshift(acc);
      return jsonResponse({ email, address_id: Math.floor(Math.random() * 900 + 100), provider_id: acc.provider_id, domain: dom, label: acc.label });
    }
    if (route === "/api/mail/domain/sync" && method === "POST") {
      return jsonResponse({ provider_id: body.provider_id || "cf_demo01", synced: 1, remote_total: 1 });
    }
    if (route === "/api/mail/messages") return jsonResponse({ messages: clone(mailMessages) });
    if (route === "/api/mail/import") {
      const raw = String(body.raw_text || "").trim();
      const firstLine = raw.split(/\r?\n/).find((l) => l.trim() && !l.trim().startsWith("#")) || "";
      const parts = firstLine.split("----").map((s) => s.trim());
      const emailVal = parts[0] && parts[0].includes("@") ? parts[0] : "imported.demo@outlook.com";
      const isDomainJwt = parts.length >= 3 && String(parts[1] || "").startsWith("https://");
      const acc = {
        email: emailVal,
        source: isDomainJwt ? "domain" : emailVal.includes("icloud") ? "icloud" : "hotmail",
        kind: isDomainJwt ? "cf_temp_email_jwt" : emailVal.includes("icloud") ? "icloud_imap" : "microsoft",
        master_email: isDomainJwt ? parts[1].replace(/^https?:\/\//, "").split("/")[0] : "",
        label: isDomainJwt ? "域名邮箱 JWT" : "演示导入",
        status: "active",
        last_error: "",
        has_token: 1,
        synced_at: Date.now() / 1000,
        last_checked_at: Date.now() / 1000,
      };
      demo.mailAccounts.unshift(acc);
      return jsonResponse({ imported: 1, invalid_lines: [], account: clone(acc) });
    }
    if (route === "/api/mail/icloud/masters") return jsonResponse({ masters: [] });
    if (route === "/api/mail/icloud/prime/accounts") return jsonResponse({ accounts: [] });
    if (route === "/api/mail/icloud/prime/create" || route === "/api/mail/icloud/prime/sync") {
      return jsonResponse({ accounts: [], note: "演示环境不会创建真实隐藏邮箱。" });
    }

    // --- sandbox fs
    if (route === "/api/sandbox/fs/list") {
      const qs = new URLSearchParams(String(path).split("?")[1] || "");
      // 注意：path 是完整 URL，splitPath 已剥离查询串，这里必须从原始 path 取参数。
      const listing = fsListing(qs.get("path") || "");
      if (!listing) return jsonResponse({ detail: "演示目录不存在" }, 404);
      return jsonResponse(listing);
    }
    if (route === "/api/sandbox/fs/read") {
      const qs = new URLSearchParams(String(path).split("?")[1] || "");
      const target = qs.get("path") || "";
      const name = target.split("/").filter(Boolean).pop() || "";
      const ext = name.includes(".") ? name.split(".").pop().toLowerCase() : "";
      const kind = ["png", "jpg", "jpeg", "webp", "gif"].includes(ext) ? "image" : ["har", "json", "py", "js", "md", "txt", "log", "yaml", "yml"].includes(ext) || !ext ? "text" : "binary";
      return jsonResponse({
        kind,
        path: target,
        rel_path: target.replace(/^\/sandbox\/?/, ""),
        name,
        ext,
        size: 0,
        truncated: false,
        content: `// 演示文件：${target || "(未选择)"}\n// 真实沙盒中这里会是脚本或 JSON 原文。\n`,
        mime_type: "text/plain",
      });
    }
    if (route === "/api/sandbox/fs/cleanup") {
      if (!body.confirm || !["tmp", "workspace", "both"].includes(body.scope)) return jsonResponse({ detail: "清理范围无效" }, 400);
      let removed = 0;
      for (const name of body.scope === "both" ? ["tmp", "workspace"] : [body.scope]) {
        removed += workspaceTree[name].length;
        workspaceTree[name] = [];
        for (const key of Object.keys(workspaceTree)) {
          if (key.startsWith(`${name}/`)) delete workspaceTree[key];
        }
      }
      return jsonResponse({ removed });
    }
    if (route === "/api/sandbox/fs/archive") {
      const emptyZip = new Uint8Array([0x50, 0x4b, 0x05, 0x06, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]);
      return new Response(emptyZip, {
        status: 200,
        headers: {
          "Content-Type": "application/zip",
          "Content-Disposition": 'attachment; filename="sandbox-demo.zip"',
          "X-Archive-Truncated": "0",
          "X-Archive-Skipped-Count": "0",
        },
      });
    }
    if (route === "/api/sandbox/fs/delete") return jsonResponse({ ok: true });
    const normalizeDemoBrowserUrl = (rawUrl, allowEmpty) => {
      const raw = String(rawUrl || "").trim();
      if (!raw) {
        if (allowEmpty) return "";
        throw new Error("网址不能为空");
      }
      if (/[\r\n\t\x00-\x1f]/.test(raw)) throw new Error("网址包含非法控制字符");
      if (raw.toLowerCase() === "about:blank") return "about:blank";
      const schemeMatch = /^([a-z][a-z0-9+.-]*):/i.exec(raw);
      let normalized = raw;
      if (schemeMatch) {
        const scheme = schemeMatch[1].toLowerCase();
        if (scheme !== "http" && scheme !== "https") {
          throw new Error(`不支持的网址协议：${scheme}`);
        }
        if (!/^https?:\/\//i.test(raw)) throw new Error("网址格式无效");
      } else {
        const isLocal = /^(?:localhost|127(?:\.\d{1,3}){3}|\[::1\])(?::\d+)?(?:\/|$)/i.test(raw);
        normalized = `${isLocal ? "http" : "https"}://${raw}`;
      }
      let parsed;
      try {
        parsed = new URL(normalized);
      } catch (_) {
        throw new Error("网址格式无效");
      }
      if (!parsed.hostname) throw new Error("网址缺少主机名");
      return parsed.toString();
    };
    const titleForDemoUrl = (url) => {
      if (!url || url === "about:blank") return "";
      try {
        return new URL(url).hostname;
      } catch (_) {
        return url;
      }
    };
    const requireRunningDemoBrowser = (sid) => {
      const key = String(sid || "default::default").trim() || "default::default";
      const info = demo.browserSessions[key];
      if (!info || !info.running) return null;
      if (!Array.isArray(info.tabs) || !info.tabs.length) {
        info.tabs = [
          {
            tab_id: "tab_0",
            index: 0,
            url: info.current_url || "https://acme-example.com",
            title: info.current_title || "Acme Demo",
            active: true,
            _history: [info.current_url || "https://acme-example.com"],
            _historyIdx: 0,
          },
        ];
      }
      return info;
    };
    const demoTabsPayload = (info) => {
      const active = info.tabs.find((t) => t.active) || info.tabs[0];
      info.current_url = active ? active.url : info.current_url || "";
      info.current_title = active ? active.title : info.current_title || "";
      const cleanTabs = info.tabs.map((t, idx) => ({
        tab_id: t.tab_id,
        index: idx,
        url: t.url,
        title: t.title,
        active: Boolean(t.active),
      }));
      return {
        ok: true,
        session_id: info.session_id,
        running: Boolean(info.running),
        active_tab_id: active ? active.tab_id : "",
        tab_count: cleanTabs.length,
        tabs: cleanTabs,
        url: info.current_url,
        title: info.current_title,
        current_url: info.current_url,
        current_title: info.current_title,
      };
    };
    if (route === "/api/browser/start") {
      const rid = String(body.run_id || "default").trim() || "default";
      const bid = String(body.browser_id || "default").trim() || "default";
      const sid = String(body.session_id || `${rid}::${bid}`).trim();
      const info = {
        ok: true,
        session_id: sid,
        run_id: rid,
        browser_id: bid,
        running: true,
        display: ":99",
        current_url: "https://acme-example.com",
        current_title: "Acme Demo",
        tabs: [
          {
            tab_id: "tab_0",
            index: 0,
            url: "https://acme-example.com",
            title: "Acme Demo",
            active: true,
            _history: ["https://acme-example.com"],
            _historyIdx: 0,
          },
        ],
      };
      demo.browserSessions[sid] = info;
      return jsonResponse(info);
    }
    if (route === "/api/browser/tabs" && method === "GET") {
      const params = new URLSearchParams(String(path).split("?")[1] || "");
      const sid = params.get("session_id") || "default::default";
      const info = demo.browserSessions[sid];
      if (!info || !info.running) return jsonResponse({ session_id: sid, running: false, active_tab_id: "", tab_count: 0, tabs: [] });
      return jsonResponse(demoTabsPayload(info));
    }
    if (route === "/api/browser/navigate" && method === "POST") {
      let url;
      try {
        url = normalizeDemoBrowserUrl(body.url, false);
      } catch (err) {
        return jsonResponse({ detail: err.message || "网址格式无效" }, 400);
      }
      const info = requireRunningDemoBrowser(body.session_id);
      if (!info) return jsonResponse({ detail: "浏览器会话未启动，请先启动浏览器" }, 400);
      const active = info.tabs.find((t) => t.active) || info.tabs[0];
      if (active) {
        active.url = url;
        active.title = titleForDemoUrl(url);
        const hist = Array.isArray(active._history) ? active._history.slice(0, (active._historyIdx ?? 0) + 1) : [];
        hist.push(url);
        active._history = hist;
        active._historyIdx = hist.length - 1;
      }
      return jsonResponse(demoTabsPayload(info));
    }
    if ((route === "/api/browser/back" || route === "/api/browser/forward" || route === "/api/browser/reload") && method === "POST") {
      const info = requireRunningDemoBrowser(body.session_id);
      if (!info) return jsonResponse({ detail: "浏览器会话未启动，请先启动浏览器" }, 400);
      const active = info.tabs.find((t) => t.active) || info.tabs[0];
      const hist = Array.isArray(active?._history) && active._history.length ? active._history : [active?.url || "about:blank"];
      let idx = Number.isInteger(active?._historyIdx) ? active._historyIdx : hist.length - 1;
      let navigated = route.endsWith("/reload");
      if (route.endsWith("/back") && idx > 0) {
        idx -= 1;
        navigated = true;
      } else if (route.endsWith("/forward") && idx < hist.length - 1) {
        idx += 1;
        navigated = true;
      }
      if (active) {
        active._history = hist;
        active._historyIdx = idx;
        if (hist[idx]) {
          active.url = hist[idx];
          active.title = titleForDemoUrl(hist[idx]);
        }
      }
      return jsonResponse({ ...demoTabsPayload(info), navigated });
    }
    if (route === "/api/browser/tabs/new" && method === "POST") {
      let url = "";
      try {
        url = normalizeDemoBrowserUrl(body.url, true);
      } catch (err) {
        return jsonResponse({ detail: err.message || "网址格式无效" }, 400);
      }
      const info = requireRunningDemoBrowser(body.session_id);
      if (!info) return jsonResponse({ detail: "浏览器会话未启动，请先启动浏览器" }, 400);
      const shouldSwitch = body.switch !== false;
      if (shouldSwitch) info.tabs.forEach((t) => { t.active = false; });
      const nextId = `tab_${Date.now().toString(36)}`;
      const tabUrl = url || "about:blank";
      info.tabs.push({
        tab_id: nextId,
        index: info.tabs.length,
        url: tabUrl,
        title: titleForDemoUrl(tabUrl),
        active: shouldSwitch,
        _history: [tabUrl],
        _historyIdx: 0,
      });
      return jsonResponse(demoTabsPayload(info));
    }
    if (route === "/api/browser/tabs/switch" && method === "POST") {
      const info = requireRunningDemoBrowser(body.session_id);
      if (!info) return jsonResponse({ detail: "浏览器会话未启动，请先启动浏览器" }, 400);
      const target = String(body.tab_id || "").trim();
      if (info.tabs.some((t) => t.tab_id === target)) {
        info.tabs.forEach((t) => { t.active = t.tab_id === target; });
      }
      return jsonResponse(demoTabsPayload(info));
    }
    if (route === "/api/browser/tabs/close" && method === "POST") {
      const info = requireRunningDemoBrowser(body.session_id);
      if (!info) return jsonResponse({ detail: "浏览器会话未启动，请先启动浏览器" }, 400);
      const target = String(body.tab_id || "").trim();
      if (info.tabs.length > 1) {
        info.tabs = info.tabs.filter((t) => t.tab_id !== target);
        info.tabs.forEach((t, i) => { t.index = i; });
        if (!info.tabs.some((t) => t.active) && info.tabs.length) {
          info.tabs[info.tabs.length - 1].active = true;
        }
      }
      return jsonResponse(demoTabsPayload(info));
    }

    return notFound(route);
  };

  /* ------------------------------------------------------------- event bridge */

  // Returned to `connectEventSocket()`, which then assigns `onmessage` / `onclose` on it
  // exactly as it would on a real WebSocket. Deliver pending events only after the handler
  // is attached, otherwise the first frames are lost.
  window.__demoSocket = function () {
    const sink = {
      onmessage: null,
      onclose: null,
      onopen: null,
      readyState: 1,
      send(raw) {
        try {
          const parsed = typeof raw === "string" ? JSON.parse(raw) : raw;
          if (parsed && parsed.type === "ping") {
            queueMicrotask(() => {
              if (typeof sink.onmessage === "function") {
                sink.onmessage({ data: JSON.stringify({ event: "pong", ts: Date.now() / 1000 }) });
              }
            });
          }
        } catch (_) {}
      },
      close() {
        demo.eventSubscribers = demo.eventSubscribers.filter((fn) => fn !== deliver);
      },
    };
    const deliver = (msg) => {
      if (typeof sink.onmessage === "function") sink.onmessage({ data: JSON.stringify(msg) });
    };
    demo.eventSubscribers.push(deliver);
    queueMicrotask(() => {
      if (typeof sink.onopen === "function") sink.onopen({});
    });
    return sink;
  };

  window.addEventListener("DOMContentLoaded", () => {
    const closeBtn = document.getElementById("demoBannerClose");
    if (closeBtn) {
      closeBtn.addEventListener("click", () => {
        const el = document.getElementById("demoBanner");
        if (el) el.remove();
      });
    }
  });
})();
