import { describe, expect, it } from "vitest";
import { buildReplaySlice } from "@/stores/events/replay";
import { applyLiveEvent } from "@/stores/events/reducer";
import {
  normalizeOneChatAttachment,
  normalizeOneChatReference,
  parseOperatorReferences,
  stripOperatorNote,
} from "@/stores/events/parsers";
import { sanitizeQueuedMessage } from "@/stores/messageQueue";

describe("v2.0 Phase 3C — Fork-from-Turn lineage & source-file references", () => {
  it("hydrates forkedFrom from usage and preserves it across follow-up live events", () => {
    const replayed = buildReplaySlice({
      runId: "run_fork_1",
      status: "stopped",
      messages: [
        { role: "user", content: "第一轮问题", ts: 100 },
        { role: "assistant", content: "第一轮回答", ts: 101 },
      ],
      events: [],
      usage: {
        forked_from: {
          run_id: "run_src_1",
          title: "原始任务",
          round_index: 1,
          total_rounds: 3,
          source_exists: true,
        },
      },
    });
    expect(replayed.forkedFrom).toEqual({
      run_id: "run_src_1",
      title: "原始任务",
      round_index: 1,
      total_rounds: 3,
      source_exists: true,
    });

    // Follow-up live turn must keep forkedFrom intact on the slice.
    const afterUser = applyLiveEvent(replayed, {
      kind: "user_message",
      content: "继续追问",
      ts: 200,
      event_seq: 1,
    }).next;
    expect(afterUser.forkedFrom?.run_id).toBe("run_src_1");
    expect(afterUser.forkedFrom?.round_index).toBe(1);
  });

  it("handles run_file references, strips source-file prompt blocks, and marks deleted attachments unavailable", () => {
    const rawPrompt =
      "请对比这份报告\n\n[操作员手动引用] 以下目标已由操作员选定：\n- run_file: /sandbox/workspace/run_src_1/report.md (来源任务文件)\n\n[来源任务文件引用] 内容...";
    expect(stripOperatorNote(rawPrompt)).toBe("请对比这份报告");

    const parsed = parseOperatorReferences(rawPrompt);
    expect(parsed).toEqual([
      {
        id: "/sandbox/workspace/run_src_1/report.md",
        kind: "run_file",
        label: "report.md",
      },
    ]);

    const normRef = normalizeOneChatReference({
      id: "/sandbox/workspace/run_src_1/report.md",
      kind: "run_file",
      label: "report.md",
      site: "workspace · run_src_1",
    });
    expect(normRef).toEqual({
      id: "/sandbox/workspace/run_src_1/report.md",
      kind: "run_file",
      label: "report.md",
      site: "workspace · run_src_1",
    });

    const unavailAtt = normalizeOneChatAttachment({
      id: "up_1234567890ab",
      kind: "image",
      name: "shot.png",
      size: 1024,
      unavailable: true,
    });
    expect(unavailAtt?.unavailable).toBe(true);

    // P2-03: queued messages carrying run_file references must survive persistence sanitization
    const sanitized = sanitizeQueuedMessage({
      id: "q_runfile_1",
      prompt: "基于原文件继续",
      providerId: "p1",
      folderId: "",
      referenceTargets: [{ id: "/sandbox/workspace/run_src_1/report.md", kind: "run_file" }],
      references: [
        {
          id: "/sandbox/workspace/run_src_1/report.md",
          kind: "run_file",
          label: "report.md",
          detail: "workspace/report.md",
        },
      ],
      attachmentIds: [],
      createdAt: 1000,
    });
    expect(sanitized?.referenceTargets).toEqual([
      { id: "/sandbox/workspace/run_src_1/report.md", kind: "run_file" },
    ]);
    expect(sanitized?.references?.[0]?.kind).toBe("run_file");
  });
});
