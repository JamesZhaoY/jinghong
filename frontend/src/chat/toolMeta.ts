import { tr } from "@/i18n";
import { bilingual, getLocale } from "@/i18n/locale";
import { fmtDuration } from "@/lib/format";
export interface ToolMeta {
  glyph: string;
  label: string;
}

const META: Record<string, ToolMeta> = {
  proxy_allocate_slot: { glyph: "⇄", get label() { return tr("分配代理槽位"); } },
  protocol_http_request: { glyph: "⚡", get label() { return tr("协议请求"); } },
  browser_open_session: { glyph: "◉", get label() { return tr("打开浏览器"); } },
  browser_close_session: { glyph: "✕", get label() { return tr("关闭浏览器"); } },
  browser_goto: { glyph: "↗", get label() { return tr("打开页面"); } },
  browser_new_tab: { glyph: "⊞", get label() { return tr("新建标签页"); } },
  browser_list_tabs: { glyph: "☰", get label() { return tr("查看标签页"); } },
  browser_switch_tab: { glyph: "⇄", get label() { return tr("切换标签页"); } },
  browser_close_tab: { glyph: "×", get label() { return tr("关闭标签页"); } },
  browser_snapshot: { glyph: "◎", get label() { return tr("页面快照"); } },
  browser_click: { glyph: "⊹", get label() { return tr("点击元素"); } },
  browser_drag: { glyph: "⇢", get label() { return tr("拖拽滑块"); } },
  browser_type: { glyph: "⌨", get label() { return tr("输入文本"); } },
  browser_press_key: { glyph: "↵", get label() { return tr("按键"); } },
  browser_scroll: { glyph: "↕", get label() { return tr("滚动页面"); } },
  browser_act_batch: { glyph: "⚡", get label() { return tr("批量页面操作"); } },
  browser_export_artifacts: { glyph: "⤓", get label() { return tr("导出产物"); } },
  browser_wait_for_human: { glyph: "✋", get label() { return tr("等待人工"); } },
  vision_solve_captcha: { glyph: "◎", get label() { return tr("视觉识别验证码"); } },
  judge_captcha: { glyph: "⚖", get label() { return tr("判断模型决策"); } },
  captcha_driver: { glyph: "⌘", get label() { return tr("验证码驱动"); } },
  captcha_solve_external: { glyph: "❖", get label() { return tr("外部验证码服务"); } },
  mail_list_accounts: { glyph: "✉", get label() { return tr("列出本地邮箱"); } },
  mail_list_site_usages: { glyph: "✉", get label() { return tr("查看站点占用"); } },
  mail_lease_address: { glyph: "✉", get label() { return tr("租用邮箱"); } },
  mail_read_messages: { glyph: "✉", get label() { return tr("读取邮箱邮件"); } },
  mail_wait_verification: { glyph: "🔑", get label() { return tr("等待验证码"); } },
  mail_report_usage: { glyph: "✓", get label() { return tr("上报邮箱状态"); } },
  vault_propose_credential: { glyph: "⛁", get label() { return tr("提交凭据提案"); } },
  document_propose_archive: { glyph: "▤", get label() { return tr("提交文档提案"); } },
  source_propose_code: { glyph: "⟨/⟩", get label() { return tr("提交源码提案"); } },
  vault_search: { glyph: "⌕", get label() { return tr("检索保险库"); } },
  document_search: { glyph: "⌕", get label() { return tr("检索文档库"); } },
  source_search: { glyph: "⌕", get label() { return tr("检索源码库"); } },
  source_reference: { glyph: "⟨/⟩", get label() { return tr("读取源码库"); } },
  document_reference: { glyph: "▤", get label() { return tr("引用归档文档"); } },
  vault_reference: { glyph: "⛁", get label() { return tr("引用保险库密钥"); } },
  vault_totp_code: { glyph: "⛁", get label() { return tr("获取 2FA 动态码"); } },
  vault_card_cvv: { glyph: "⛁", get label() { return tr("审批获取银行卡 CVV"); } },
  rea_analyze_js_bundle: { glyph: "⟨⟩", get label() { return tr("分析 JS 包"); } },
  rea_inspect_har_capture: { glyph: "⟨⟩", get label() { return tr("检查 HAR"); } },
  rea_inspect_evidence_view: { glyph: "⟨⟩", get label() { return tr("查看证据"); } },
  rea_call_any_tool: { glyph: "⟨⟩", get label() { return tr("调用还原工具"); } },
  rea_build_agent_env: { glyph: "⟨⟩", get label() { return tr("构建还原环境"); } },
  sandbox_fs: { glyph: "▤", get label() { return tr("沙盒文件"); } },
  sandbox_run_python: { glyph: "λ", get label() { return tr("运行 Python"); } },
  workflow_run_batch: { glyph: "⇉", get label() { return tr("批量执行样本"); } },
  result_read: { glyph: "▷", get label() { return tr("读取结果"); } },
  task_plan: { glyph: "☰", get label() { return tr("工作流计划"); } },
  task_checkpoint: { glyph: "⚑", get label() { return tr("任务检查点"); } },
  task_validate: { glyph: "✓", get label() { return tr("任务校验"); } },
  subagent_spawn: { glyph: "⑂", get label() { return tr("启动子代理"); } },
  subagent_wait: { glyph: "◷", get label() { return tr("等待子代理"); } },
  subagent_list: { glyph: "☰", get label() { return tr("子代理列表"); } },
  subagent_send: { glyph: "➤", get label() { return tr("指示子代理"); } },
  subagent_stop: { glyph: "■", get label() { return tr("停止子代理"); } },
  password_generate: { glyph: "✳", get label() { return tr("生成密码"); } },
  identity_generate: { glyph: "◈", get label() { return tr("生成随机身份"); } },
};

const SECRET_HINT = /(?:pass|secret|token|card|security[-_\s]?code|(?:^|[^a-z])(?:pwd|cvv|cvc|pan)(?:$|[^a-z])|密码|安全码|卡号)/i;

export function isToolResultFailure(preview: string, explicitError?: unknown): boolean {
  if (explicitError) return true;
  if (!preview) return false;
  try {
    const result = JSON.parse(preview);
    if (result?.aborted) return true;
    if (result?.partial_ok === true && Number(result?.succeeded ?? 0) > 0) return false;
    return result?.ok === false || Boolean(result?.error);
  } catch {
    if (/"partial_ok"\s*:\s*true/.test(preview) && /"succeeded"\s*:\s*[1-9]/.test(preview)) {
      return false;
    }
    // Truncated JSON starting with top-level `"ok": true` (e.g. `subagent_wait` whose
    // nested agent text/objects happen to contain `"error": "..."`) is not a tool failure.
    if (
      /^\s*\{(?:\s*"[^"]*"\s*:\s*(?:true|false|null|-?\d+(?:\.\d+)?|"[^"\\]*(?:\\.[^"\\]*)*")\s*,)*\s*"ok"\s*:\s*true\b/.test(
        preview
      ) &&
      !/^\s*\{(?:\s*"[^"]*"\s*:\s*(?:true|false|null|-?\d+(?:\.\d+)?|"[^"\\]*(?:\\.[^"\\]*)*")\s*,)*\s*"aborted"\s*:\s*true\b/.test(
        preview
      )
    ) {
      return false;
    }
    return /(?:^|[{,])\s*(?:"ok"\s*:\s*false|"aborted"\s*:\s*true|"error"\s*:\s*(?!null\b|false\b|""|0\b)\S)/.test(preview);
  }
}

function str(v: unknown) {
  return typeof v === "string" ? v : v == null ? "" : String(v);
}

export function toolMeta(name: string): ToolMeta {
  return META[name] ?? { glyph: name.startsWith("rea_") ? "⟨⟩" : "⚙", label: name };
}

export function describeTool(name: string, rawArgs: unknown): string {
  const a = (rawArgs && typeof rawArgs === "object" ? rawArgs : {}) as Record<string, unknown>;
  let target = "";

  switch (name) {
    case "proxy_allocate_slot":
      target = a.region && str(a.region) !== "any" ? `region=${str(a.region).toUpperCase()}` : tr("自动选路");
      break;
    case "protocol_http_request":
      target = `${str(a.method || "GET").toUpperCase()} ${str(a.url)}`.trim();
      break;
    case "browser_open_session":
      target = a.initial_url
        ? `${a.reset ? `${tr("重置浏览器")} · ` : ""}${str(a.initial_url)}`
        : (a.reset ? tr("重置浏览器") : str(a.capture_id) || "1440×900");
      break;
    case "browser_close_session":
      target = str(a.browser_id) || tr("默认会话");
      break;
    case "browser_goto":
      target = a.new_tab ? `${tr("新标签页")} · ${str(a.url)}` : str(a.url);
      break;
    case "browser_new_tab":
      target = str(a.url) || tr("空白标签页");
      break;
    case "browser_list_tabs":
      target = str(a.browser_id) || tr("当前实例");
      break;
    case "browser_switch_tab":
      target = str(a.tab_id);
      break;
    case "browser_close_tab":
      target = str(a.tab_id) || tr("当前标签页");
      break;
    case "browser_click":
    case "browser_type": {
      const sel = str(a.target ?? a.selector);
      if (name === "browser_click") target = sel;
      else {
        const text = str(a.text);
        const preview = SECRET_HINT.test(sel) ? "••••••••" : text.slice(0, 28);
        target = sel ? `${sel} · ${preview}` : preview;
      }
      break;
    }
    case "browser_press_key":
      target = str(a.key);
      break;
    case "browser_drag": {
      const src = str(a.target) || `${str(a.start_x)}, ${str(a.start_y)}`;
      const dst = str(a.end_target)
        || (a.delta_x !== undefined || a.delta_y !== undefined
          ? `Δ${str(a.delta_x || 0)}, ${str(a.delta_y || 0)}`
          : `${str(a.end_x)}, ${str(a.end_y)}`);
      target = `${src} → ${dst}`;
      break;
    }
    case "browser_scroll": {
      const dy = Number(a.delta_y ?? 500);
      target = `${dy >= 0 ? tr("向下") : tr("向上")} ${Math.abs(dy)}px`;
      break;
    }
    case "browser_act_batch": {
      const steps = Array.isArray(a.steps) ? a.steps : [];
      target = steps.length > 0 ? tr("{0} 步页面操作", steps.length) : tr("批量页面操作");
      break;
    }
    case "browser_wait_for_human":
      target = str(a.reason).slice(0, 36);
      break;
    case "mail_list_accounts": {
      const inc = Array.isArray(a.include_tags) ? a.include_tags.map((x) => `#${str(x)}`).join(" ") : "";
      const sitePart = str(a.site_key) ? str(a.site_key) : (str(a.unused_for_site) ? tr("未占用 {0}", str(a.unused_for_site)) : "");
      target = [inc, sitePart, str(a.usage_status), str(a.search), str(a.provider) !== "any" ? str(a.provider) : ""].filter(Boolean).join(" · ") || tr("全部邮箱与标签");
      break;
    }
    case "mail_list_site_usages":
      target = [str(a.site_key), str(a.email), str(a.status)].filter(Boolean).join(" · ") || tr("全部站点占用");
      break;
    case "mail_lease_address":
      target = str(a.specific_email || a.site_key || a.target_scope) || tr("受管邮箱");
      break;
    case "mail_read_messages":
      target = [str(a.email), str(a.subject_keyword)].filter(Boolean).join(" · ");
      break;
    case "mail_wait_verification":
      target = str(a.email);
      break;
    case "mail_report_usage":
      target = [str(a.status), str(a.usage_id)].filter(Boolean).join(" · ");
      break;
    case "rea_analyze_js_bundle":
      target = str(a.input_path);
      break;
    case "rea_inspect_har_capture":
      target = str(a.capture_path);
      break;
    case "rea_inspect_evidence_view":
      target = str(a.evidence_id);
      break;
    case "rea_call_any_tool":
      target = str(a.tool_name);
      break;
    case "rea_build_agent_env":
      target = str(a.output_dir);
      break;
    case "sandbox_fs": {
      const rawAct = str(a.action);
      const actLabel = rawAct === "list" ? tr("列出") : rawAct === "read" ? tr("读取") : rawAct === "write" ? tr("写入") : rawAct || "fs";
      target = `${actLabel} · ${str(a.path || "/sandbox")}`;
      break;
    }
    case "sandbox_run_python":
      target = str(a.script_path) || tr("内联脚本");
      break;
    case "workflow_run_batch": {
      const cnt = a.count != null ? `×${str(a.count)}` : "";
      target = [str(a.script_path), cnt, str(a.site_key)].filter(Boolean).join(" · ");
      break;
    }
    case "password_generate": {
      const len = a.length ? tr("{0} 位", str(a.length)) : "";
      target = [len, a.exclude_ambiguous ? tr("排除歧义") : ""].filter(Boolean).join(" · ");
      break;
    }
    case "identity_generate": {
      const cc = str(a.country_code).trim().toUpperCase();
      const rawMin = a.min_age != null ? Number(a.min_age) : NaN;
      const rawMax = a.max_age != null ? Number(a.max_age) : NaN;
      const rawCnt = a.count != null ? Number(a.count) : NaN;
      const minA = Number.isFinite(rawMin) ? rawMin : 18;
      const maxA = Number.isFinite(rawMax) ? rawMax : 30;
      const cnt = Number.isFinite(rawCnt) && rawCnt > 1 ? `×${rawCnt}` : "";
      target = [cc || tr("按出口 IP"), `${minA}–${maxA}${tr("岁")}`, cnt].filter(Boolean).join(" · ");
      break;
    }
    case "vision_solve_captcha":
      target = str(a.kind ?? a.captcha ?? tr("图像验证"));
      break;
    case "judge_captcha":
      target = str(a.question ?? "").slice(0, 40) || tr("结构化判断");
      break;
    case "captcha_solve_external":
      target = [str(a.kind), str(a.website_url)].filter(Boolean).join(" · ") || tr("外部验证");
      break;
    case "vault_propose_credential":
      target = str(a.site);
      break;
    case "document_propose_archive":
      target = str(a.title) || str(a.site);
      break;
    case "source_propose_code":
      target = [str(a.filename), str(a.title) || str(a.site)].filter(Boolean).join(" · ");
      break;
    case "vault_search":
    case "document_search":
    case "source_search":
      target = [str(a.site), str(a.query)].filter(Boolean).join(" · ");
      break;
    case "document_reference":
      target = str(a.doc_id);
      break;
    case "source_reference":
      target = str(a.source_id);
      break;
    case "vault_reference":
    case "vault_totp_code":
    case "vault_card_cvv":
      target = [str(a.entry_id), str(a.site)].filter(Boolean).join(" · ");
      break;
    case "task_plan": {
      if (Array.isArray(a.steps) && a.steps.length > 0) {
        const g = str(a.goal).slice(0, 32);
        target = g ? tr("{0}（{1}）", g, tr("{0} 步", a.steps.length)) : tr("规划 {0} 步", a.steps.length);
      } else if (str(a.step_id)) {
        const st = str(a.status);
        target = st ? `${str(a.step_id)} → ${st}` : str(a.step_id);
      } else if (Array.isArray(a.updates) && a.updates.length > 0) {
        target = tr("更新 {0} 步", a.updates.length);
      } else {
        target = str(a.goal).slice(0, 40);
      }
      break;
    }
    case "task_checkpoint":
      target = str(a.label);
      break;
    case "task_validate":
      target = str(a.goal).slice(0, 40);
      break;
    case "subagent_spawn":
      target = [str(a.name), str(a.role)].filter(Boolean).join(" · ");
      break;
    case "subagent_wait": {
      if (Array.isArray(a.names)) {
        const list = a.names.map((item) => str(item).trim()).filter(Boolean);
        target = list.length ? list.join(", ") : tr("全部子代理");
      } else {
        const single = str(a.names).trim();
        target = single || tr("全部子代理");
      }
      break;
    }
    case "subagent_list":
      target = tr("当前会话");
      break;
    case "subagent_send":
    case "subagent_stop":
      target = str(a.name);
      break;
    case "result_read":
      target = [str(a.evidence_id), str(a.path)].filter(Boolean).join(" · ");
      break;
    default:
      break;
  }

  const bid = str(a.browser_id).trim();
  if (bid && bid !== "default" && name !== "browser_close_session" && name !== "browser_list_tabs") {
    target = target ? `[${bid}] ${target}` : `[${bid}]`;
  }
  return target;
}

export function fmtMs(ms: number | undefined): string {
  if (!ms || ms < 0) return "";
  if (ms >= 60_000) return fmtDuration(ms / 1000);
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;
}

export interface ToolResultSummary {
  ok: boolean;
  partial?: boolean;
  text: string;
}

const MAX_SUMMARY_CACHE = 400;
const summaryCache = new Map<string, { preview: string; out: ToolResultSummary }>();

function computeSummary(toolName: string, preview: string): ToolResultSummary {
  if (!preview) return { ok: true, text: tr("完成") };
  let parsed: unknown = null;
  try {
    parsed = JSON.parse(preview);
  } catch {
    if (toolName === "workflow_run_batch") {
      const num = (key: string) => {
        const m = new RegExp(`"${key}"\\s*:\\s*(\\d+)`).exec(preview);
        return m ? Number(m[1]) : NaN;
      };
      const total = num("total");
      const succeeded = num("succeeded");
      const failed = num("failed");
      if (Number.isFinite(total) && total > 0) {
        const s = Number.isFinite(succeeded) ? succeeded : 0;
        const f = Number.isFinite(failed) ? failed : Math.max(0, total - s);
        const text = f > 0 ? tr("{0}/{1} 成功 · {2} 失败", s, total, f) : tr("{0}/{1} 成功", s, total);
        if (s <= 0) return { ok: false, text };
        if (/"partial_ok"\s*:\s*true/.test(preview) || f > 0) return { ok: true, partial: true, text };
        return { ok: true, text };
      }
    }
    const failure = isToolResultFailure(preview);
    const message = /"error"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"/.exec(preview)?.[1];
    if (failure) return { ok: false, text: (message || tr("工具执行失败")).slice(0, 80) };
    if (toolName === "subagent_spawn") return { ok: true, text: bilingual("后台运行中", "Running") };
    if (toolName === "subagent_stop") return { ok: true, text: bilingual("已停止", "Stopped") };
    if (toolName === "subagent_send") {
      if (/"queued"\s*:\s*true/.test(preview)) return { ok: true, text: bilingual("已加入队列", "Queued") };
      if (/"resumed"\s*:\s*true/.test(preview)) return { ok: true, text: bilingual("已恢复运行", "Resumed") };
      return { ok: true, text: bilingual("已发送", "Sent") };
    }
    if (toolName === "subagent_wait" || toolName === "subagent_list") {
      const statuses = Array.from(preview.matchAll(/"status"\s*:\s*"(completed|running|error|stopped)"/g)).map((m) => m[1]);
      const timedOut = /"timed_out"\s*:\s*true/.test(preview);
      const done = statuses.filter((s) => s === "completed").length;
      const running = statuses.filter((s) => s === "running").length;
      const failed = statuses.filter((s) => s === "error" || s === "stopped").length;
      const total = statuses.length;
      if (toolName === "subagent_wait") {
        if (timedOut || running > 0) {
          const text =
            total > 0
              ? bilingual(`${done}/${total} 完成 · ${running || 1} 运行中`, `${done}/${total} done · ${running || 1} running`)
              : bilingual("仍有子代理运行中", "Teammates running");
          return { ok: true, partial: true, text };
        }
        if (total > 0 && failed > 0) {
          return {
            ok: true,
            partial: true,
            text: bilingual(`${done}/${total} 完成 · ${failed} 异常`, `${done}/${total} done · ${failed} failed`),
          };
        }
        if (total > 0) return { ok: true, text: bilingual(`${done}/${total} 完成`, `${done}/${total} done`) };
        return { ok: true, text: bilingual("已收集结果", "Collected") };
      }
      if (total > 0) {
        return {
          ok: true,
          text:
            running > 0
              ? bilingual(`${total} 个 · ${running} 运行中`, `${total} total · ${running} running`)
              : bilingual(`${total} 个子代理`, `${total} subagents`),
        };
      }
      return { ok: true, text: bilingual("子代理列表", "Subagent list") };
    }
    return { ok: true, text: /^\s*[\[{]/.test(preview) ? tr("完成") : preview.slice(0, 60) };
  }
  const obj = (parsed && typeof parsed === "object" ? parsed : {}) as Record<string, unknown>;
  if (toolName === "workflow_run_batch") {
    const total = Number(obj.total ?? 0);
    const succeeded = Number(obj.succeeded ?? 0);
    const failed = Number(obj.failed ?? (Number.isFinite(total) && Number.isFinite(succeeded) ? Math.max(0, total - succeeded) : 0));
    if (Number.isFinite(total) && total > 0) {
      const text =
        failed > 0
          ? tr("{0}/{1} 成功 · {2} 失败", succeeded, total, failed)
          : tr("{0}/{1} 成功", succeeded, total);
      if (succeeded <= 0) return { ok: false, text };
      if (Boolean(obj.partial_ok) || failed > 0) return { ok: true, partial: true, text };
      return { ok: true, text };
    }
  }
  const bad = Boolean(obj.error) || obj.ok === false || Boolean(obj.aborted);
  if (bad) {
    const msg = str(obj.error) || (obj.aborted ? tr("上游取消") : tr("失败"));
    return { ok: false, text: msg.slice(0, 80) };
  }
  if (toolName === "subagent_spawn") return { ok: true, text: bilingual("后台运行中", "Running") };
  if (toolName === "subagent_stop") return { ok: true, text: bilingual("已停止", "Stopped") };
  if (toolName === "subagent_send") {
    if (obj.queued) return { ok: true, text: bilingual("已加入队列", "Queued") };
    if (obj.resumed) return { ok: true, text: bilingual("已恢复运行", "Resumed") };
    return { ok: true, text: bilingual("已发送", "Sent") };
  }
  if (toolName === "subagent_wait") {
    const list = Array.isArray(obj.agents) ? (obj.agents as Array<Record<string, unknown>>) : [];
    const total = list.length;
    const done = list.filter((item) => item?.status === "completed").length;
    const running = list.filter((item) => item?.status === "running").length;
    const failed = list.filter((item) => item?.status === "error" || item?.status === "stopped").length;
    if (Boolean(obj.timed_out) || running > 0) {
      const text =
        total > 0
          ? bilingual(`${done}/${total} 完成 · ${running} 运行中`, `${done}/${total} done · ${running} running`)
          : bilingual("仍有子代理运行中", "Teammates running");
      return { ok: true, partial: true, text };
    }
    if (total > 0 && failed > 0) {
      return {
        ok: true,
        partial: true,
        text: bilingual(`${done}/${total} 完成 · ${failed} 异常`, `${done}/${total} done · ${failed} failed`),
      };
    }
    if (total > 0) return { ok: true, text: bilingual(`${done}/${total} 完成`, `${done}/${total} done`) };
    return { ok: true, text: bilingual("已收集结果", "Collected") };
  }
  if (toolName === "subagent_list") {
    const list = Array.isArray(obj.agents) ? (obj.agents as Array<Record<string, unknown>>) : [];
    const total = list.length;
    const running = list.filter((item) => item?.status === "running").length;
    if (total === 0) return { ok: true, text: bilingual("无子代理", "No subagents") };
    return {
      ok: true,
      text:
        running > 0
          ? bilingual(`${total} 个 · ${running} 运行中`, `${total} total · ${running} running`)
          : bilingual(`${total} 个子代理`, `${total} subagents`),
    };
  }
  if (toolName === "browser_snapshot" && obj.nodes) return { ok: true, text: tr("{0} 节点", str(obj.nodes)) };
  if (toolName === "browser_act_batch" && obj.executed_steps != null && obj.total_steps != null) {
    const execCount = str(obj.executed_steps);
    const totalCount = Number(obj.total_steps);
    return {
      ok: true,
      text: totalCount === 1
        ? tr("已执行 {0}/1 步", execCount)
        : tr("已执行 {0}/{1} 步", execCount, str(obj.total_steps)),
    };
  }
  if (toolName === "judge_captcha") {
    if (obj.kind === "tiles" && Array.isArray(obj.tiles)) {
      const count = obj.tiles.length;
      return { ok: true, text: count > 0 ? tr("命中 {0} 块图块", count) : tr("未命中图块") };
    }
    const ans = obj.answer && typeof obj.answer === "object" ? (obj.answer as Record<string, unknown>) : null;
    if (ans) {
      if (typeof ans.choice === "string" && ans.choice.trim()) {
        return { ok: true, text: tr("判定：{0}", ans.choice.trim()) };
      }
      if (typeof ans.value === "boolean") {
        const prob = typeof ans.probability === "number" && Number.isFinite(ans.probability)
          ? Math.round(ans.probability * 100)
          : null;
        if (prob !== null) {
          return { ok: true, text: ans.value ? tr("判定：是（{0}%）", prob) : tr("判定：否（{0}%）", prob) };
        }
      }
    }
  }
  if (toolName === "protocol_http_request" && obj.status) return { ok: true, text: `HTTP ${str(obj.status)}` };
  return { ok: true, text: tr("完成") };
}

export function summarizeResult(toolName: string, preview: string, callId?: string): ToolResultSummary {
  if (!preview) return { ok: true, text: tr("完成") };
  const locale = getLocale();
  const key = callId
    ? `${locale}|id:${callId}:${preview.length}`
    : `${locale}|t:${toolName}:${preview.length}:${preview.slice(0, 48)}`;
  const hit = summaryCache.get(key);
  if (hit && hit.preview === preview) {
    summaryCache.delete(key);
    summaryCache.set(key, hit);
    return hit.out;
  }
  const out = computeSummary(toolName, preview);
  if (summaryCache.size >= MAX_SUMMARY_CACHE) {
    const oldest = summaryCache.keys().next().value;
    if (oldest !== undefined) summaryCache.delete(oldest);
  }
  summaryCache.set(key, { preview, out });
  return out;
}
