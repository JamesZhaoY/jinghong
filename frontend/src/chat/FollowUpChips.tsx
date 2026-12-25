import { memo } from "react";
import { tr } from "@/i18n";
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  FileText,
  FolderOpen,
  Gauge,
  KeyRound,
  MonitorPlay,
  RotateCw,
  Terminal,
} from "lucide-react";
import type { RunStatus, ToolCall, Turn } from "@/lib/types";
import type { BrowserPreviewState, RunToolSummary } from "@/stores/events";
import { useUi } from "@/stores/ui";
import { cn } from "@/components/ui/cn";

interface ChipAction {
  id: string;
  label: string;
  prompt?: string;
  tone?: "default" | "warn";
  icon: "continue" | "doc" | "script" | "review" | "usage" | "error" | "browser" | "vault" | "space";
  onClick?: () => void;
}

function collectTurnTools(turn: Turn | undefined): ToolCall[] {
  if (!turn) return [];
  if (turn.steps?.length) return turn.steps.flatMap((step) => step.tools);
  return turn.tools ?? [];
}

export const FollowUpChips = memo(function FollowUpChips({
  runId,
  status,
  hasBudgetPause,
  pendingProposals,
  turns,
  totalToolCalls,
  toolSummary,
  browserPreviews,
  onSendPrompt,
  disabled,
}: {
  runId: string;
  status: RunStatus;
  hasBudgetPause: boolean;
  pendingProposals: number;
  turns: Turn[];
  totalToolCalls?: number;
  toolSummary?: RunToolSummary;
  browserPreviews?: Record<string, BrowserPreviewState>;
  onSendPrompt: (prompt: string) => void;
  disabled?: boolean;
}) {
  const setView = useUi((s) => s.setView);
  const openInspectorTab = useUi((s) => s.openInspectorTab);
  const focusToolCall = useUi((s) => s.focusToolCall);
  const openStage = useUi((s) => s.openStage);

  if (!runId || disabled) return null;
  if (status === "running" || status === "waiting_for_human" || status === "idle") return null;

  const assistantTurns = turns.filter((t) => t.role === "assistant");
  const latestAssistant = assistantTurns[assistantTurns.length - 1];
  const latestUser = [...turns].reverse().find((t) => t.role === "user");
  const allTools = assistantTurns.flatMap((t) => collectTurnTools(t));
  const latestTools = collectTurnTools(latestAssistant);
  const latestFailed = latestTools.filter((t) => t.status === "fail");
  const latestFailCount = latestFailed.length;
  const firstFailedCallId = latestFailed[0]?.callId ?? "";

  const totalRunTools = Math.max(allTools.length, Number(totalToolCalls ?? 0) || 0);
  const hasDocArchived =
    Boolean(toolSummary?.hasDocArchived) ||
    allTools.some((t) => t.name === "document_propose_archive" && t.status === "ok") ||
    assistantTurns.some((t) => Boolean(t.proposals?.some((p) => p.kind === "document")));
  const hasSourceProposed =
    Boolean(toolSummary?.hasSourceProposed) ||
    allTools.some((t) => t.name === "source_propose_code" && t.status === "ok") ||
    assistantTurns.some((t) => Boolean(t.proposals?.some((p) => p.kind === "source_code")));
  const hasCredProposed =
    Boolean(toolSummary?.hasCredProposed) ||
    allTools.some((t) => t.name === "vault_propose_credential" && t.status === "ok") ||
    assistantTurns.some((t) => Boolean(t.proposals?.some((p) => p.kind === "credential")));
  const usedBrowser =
    Boolean(toolSummary?.usedBrowser) ||
    allTools.some((t) => t.name.startsWith("browser_") && t.name !== "browser_close_session");
  const usedRea = Boolean(toolSummary?.usedRea) || allTools.some((t) => t.name.startsWith("rea_"));
  const usedProtocol =
    Boolean(toolSummary?.usedProtocol) ||
    allTools.some((t) => t.name === "protocol_http_request" && t.status === "ok");
  const ranPython =
    Boolean(toolSummary?.ranPython) ||
    allTools.some((t) => t.name === "sandbox_run_python" && t.status === "ok");
  const usedMail =
    Boolean(toolSummary?.usedMail) ||
    allTools.some((t) => t.name === "mail_wait_verification" || t.name === "mail_lease_address");
  const wroteWorkspace =
    Boolean(toolSummary?.wroteWorkspace) ||
    allTools.some(
      (t) =>
        t.status === "ok" &&
        (t.name === "browser_export_artifacts" ||
          (t.name === "sandbox_fs" &&
            String((t.args as Record<string, unknown> | undefined)?.action ?? "").toLowerCase() === "write"))
    );
  const referencedDocInLatest =
    latestTools.some((t) => t.name === "document_reference" || t.name === "document_search") ||
    Boolean(latestAssistant?.references?.some((r) => r.kind === "document")) ||
    Boolean(latestUser?.references?.some((r) => r.kind === "document"));
  const justArchivedDocInLatest = latestTools.some(
    (t) => t.name === "document_propose_archive" && t.status === "ok"
  );

  const activeBrowser = Object.values(browserPreviews ?? {}).find((p) => p.active);
  const latestText = latestAssistant?.text ?? "";

  const mentionsDocSupplement =
    !justArchivedDocInLatest &&
    (hasDocArchived || referencedDocInLatest) &&
    /待补充|尚未补充|仍需.{0,8}(?:补充|更新).{0,8}文档|文档.{0,8}(?:待补|缺失|待修正)|缺陷清单|needs?.{0,12}doc.{0,12}update|supplement.{0,12}doc/i.test(
      latestText
    );
  const mentionsUnverified =
    /未验证|待验证|尚未验证|待复核|未复现|未覆盖|unverified|remaining check/i.test(latestText);

  const openFailedOrExec = () => {
    if (firstFailedCallId) focusToolCall(runId, firstFailedCallId);
    else openInspectorTab("exec", runId);
  };

  const chips: ChipAction[] = [];

  if (status === "stopped" && hasBudgetPause) {
    chips.push({
      id: "extend-budget",
      label: tr("扩展预算继续"),
      prompt: tr("继续"),
      tone: "warn",
      icon: "continue",
    });
    chips.push({
      id: "view-usage",
      label: tr("查看用量与费用"),
      icon: "usage",
      onClick: () => openInspectorTab("usage", runId),
    });
    if (!hasDocArchived && totalRunTools > 0) {
      chips.push({
        id: "summarize-now",
        label: tr("先整理已有结论"),
        prompt: tr("先总结目前已经验证的结论与核心接口，并提交可复现文档提案。"),
        icon: "doc",
      });
    }
  } else if (status === "validation_failed") {
    chips.push({
      id: "fix-validation",
      label: tr("补全证据化验收"),
      prompt: tr("继续，补全剩余的证据化验收断言并确认所有结论可复现。"),
      tone: "warn",
      icon: "continue",
    });
    chips.push({
      id: "summarize-gaps",
      label: tr("列出未通过项"),
      prompt: tr("列出当前尚未验证通过的具体条目以及最小修复步骤。"),
      icon: "doc",
    });
    if (latestFailCount > 0) {
      chips.push({
        id: "inspect-fails",
        label: tr("查看异常步骤 ({0})", latestFailCount),
        icon: "error",
        onClick: openFailedOrExec,
      });
    }
  } else if (status === "stopped" || status === "error") {
    chips.push({
      id: "resume-run",
      label: tr("从当前进度继续"),
      prompt: tr("继续"),
      tone: "warn",
      icon: "continue",
    });
    chips.push({
      id: "view-exec",
      label: latestFailCount > 0 ? tr("查看异常步骤 ({0})", latestFailCount) : tr("排查执行明细"),
      icon: latestFailCount > 0 ? "error" : "usage",
      onClick: openFailedOrExec,
    });
    if (activeBrowser) {
      chips.push({
        id: "open-stage",
        label: tr("打开实时接管 noVNC"),
        icon: "browser",
        onClick: () => openStage(activeBrowser.browserId, runId),
      });
    }
  } else if (status === "completed") {
    if (pendingProposals > 0) {
      chips.push({
        id: "open-review",
        label: tr("查看待审核提案 ({0})", pendingProposals),
        tone: "warn",
        icon: "review",
        onClick: () => setView("review"),
      });
    }
    if (activeBrowser) {
      chips.push({
        id: "open-stage",
        label: tr("打开实时接管 noVNC"),
        icon: "browser",
        onClick: () => openStage(activeBrowser.browserId, runId),
      });
    }
    if (latestFailCount > 0) {
      chips.push({
        id: "inspect-fails",
        label: tr("查看异常步骤 ({0})", latestFailCount),
        tone: "warn",
        icon: "error",
        onClick: openFailedOrExec,
      });
    }
    if (mentionsDocSupplement) {
      chips.push({
        id: "supplement-doc",
        label: tr("将新发现补充到文档"),
        prompt: tr("把本轮实测中新增发现和待补充的条目整理并更新提交到文档库提案中（不包含任何明文凭据与本地证据路径）。"),
        icon: "doc",
      });
    } else if (!hasDocArchived && totalRunTools >= 2) {
      chips.push({
        id: "archive-doc",
        label: tr("整理并提交归档文档"),
        prompt: tr("基于本轮已实测的结论与核心逻辑，整理一份结构化文档并提交文档库归档提案（不包含任何明文凭据与本地证据路径）。"),
        icon: "doc",
      });
    }
    if (mentionsUnverified) {
      chips.push({
        id: "verify-remaining",
        label: tr("核验剩余未验证项"),
        prompt: tr("针对上一轮列出的未验证或待复核条目，逐项进行只读验证并汇报实测结果。"),
        icon: "continue",
      });
    }
    if ((usedBrowser || usedRea) && !usedProtocol && !ranPython && !hasSourceProposed) {
      chips.push({
        id: "crystallize",
        label: tr("固化为纯协议脚本"),
        prompt: tr("把刚才验证通过的核心流程整理成独立、可复现的纯协议 Python 脚本，核验输出后提交到源码管理。"),
        icon: "script",
      });
    }
    if (usedMail && !hasCredProposed) {
      chips.push({
        id: "propose-cred",
        label: tr("提交凭据入保险库"),
        prompt: tr("把本轮新注册或已验证可用的账号凭据整理后提交待审核入保险库。"),
        icon: "vault",
      });
    }
    if (wroteWorkspace && chips.length < 3) {
      chips.push({
        id: "open-space",
        label: tr("查看工作空间产物"),
        icon: "space",
        onClick: () => setView("space"),
      });
    }
    if (totalRunTools > 0 && chips.length < 2) {
      chips.push({
        id: "view-usage",
        label: tr("查看本次用量"),
        icon: "usage",
        onClick: () => openInspectorTab("usage", runId),
      });
    }
  }

  if (!chips.length) return null;

  const renderIcon = (kind: ChipAction["icon"]) => {
    switch (kind) {
      case "continue":
        return <RotateCw size={11} strokeWidth={1.8} />;
      case "script":
        return <Terminal size={11} strokeWidth={1.8} />;
      case "review":
        return <CheckCircle2 size={11} strokeWidth={1.8} />;
      case "usage":
        return <Gauge size={11} strokeWidth={1.8} />;
      case "error":
        return <AlertTriangle size={11} strokeWidth={1.8} />;
      case "browser":
        return <MonitorPlay size={11} strokeWidth={1.8} />;
      case "vault":
        return <KeyRound size={11} strokeWidth={1.8} />;
      case "space":
        return <FolderOpen size={11} strokeWidth={1.8} />;
      default:
        return <FileText size={11} strokeWidth={1.8} />;
    }
  };

  return (
    <div className="mb-1.5 flex flex-wrap items-center gap-1.5" data-followup-chips>
      <span className="mr-0.5 text-[10px] text-tx3">{tr("建议下一步")}</span>
      {chips.slice(0, 3).map((chip) => (
        <button
          key={chip.id}
          type="button"
          onClick={() => {
            if (chip.onClick) chip.onClick();
            else if (chip.prompt) onSendPrompt(chip.prompt);
          }}
          className={cn(
            "inline-flex h-[26px] items-center gap-1.5 rounded-full border px-2.5 text-[11px] transition-[color,background-color,border-color,transform] hover:-translate-y-px",
            chip.tone === "warn"
              ? "border-amber/35 bg-amber/8 text-amber hover:border-amber/55 hover:bg-amber/14"
              : "border-line-strong bg-panel text-tx2 hover:border-accent/45 hover:bg-accent/10 hover:text-tx"
          )}
        >
          {renderIcon(chip.icon)}
          <span>{chip.label}</span>
          <ArrowRight size={10} strokeWidth={1.8} className="opacity-65" />
        </button>
      ))}
    </div>
  );
});
