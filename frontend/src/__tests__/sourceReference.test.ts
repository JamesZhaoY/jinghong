import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import {
  extractToolReference,
  normalizeOneChatReference,
  parseOperatorReferences,
  readReferenceRequest,
} from "@/stores/events/parsers";
import { sanitizeQueuedMessage } from "@/stores/messageQueue";
import { describeTool, toolMeta } from "@/chat/toolMeta";
import { english } from "@/i18n/en";

describe("source_reference frontend integration", () => {
  it("parses operator-picked source references and strips notes", () => {
    const rawPrompt =
      "请帮我分析这份代码逻辑\n\n[操作员手动引用] 以下目标已由操作员选定：\n- source: src_a1b2c3d4e5f6 (源码库脚本: Northstar 注册脚本 · northstar.example；已预授权本轮直接调用 source_reference(source_id='src_a1b2c3d4e5f6') 读取完整代码正文)";
    const parsed = parseOperatorReferences(rawPrompt);
    expect(parsed).toEqual([
      {
        id: "src_a1b2c3d4e5f6",
        kind: "source",
        label: "src_a1b2c3d4e5f6",
      },
    ]);
  });

  it("normalizes source references from events, bare src_ IDs, and source_reference tool results", () => {
    expect(
      normalizeOneChatReference({
        id: "src_a1b2c3d4e5f6",
        ref_kind: "source",
        label: "注册脚本",
        site: "northstar.example",
      }),
    ).toEqual({
      id: "src_a1b2c3d4e5f6",
      kind: "source",
      label: "注册脚本",
      site: "northstar.example",
    });

    expect(
      normalizeOneChatReference({
        id: "src_infer123",
        label: "Infer Test",
      }),
    ).toEqual({
      id: "src_infer123",
      kind: "source",
      label: "Infer Test",
    });

    const extracted = extractToolReference(
      "source_reference",
      JSON.stringify({
        ok: true,
        source_id: "src_a1b2c3d4e5f6",
        title: "Northstar 注册脚本",
        filename: "signup.py",
        site: "northstar.example",
        authorization: "operator-picked",
      }),
    );
    expect(extracted).toEqual({
      id: "src_a1b2c3d4e5f6",
      kind: "source",
      label: "Northstar 注册脚本",
      site: "northstar.example",
      authorization: "operator-picked",
    });
  });

  it("reads source_reference authorization requests with metadata detail", () => {
    const req = readReferenceRequest({
      request_id: "refreq_src001",
      tool: "source_reference",
      target: "src_a1b2c3d4e5f6",
      label: "Northstar 注册脚本 (signup.py)",
      target_kind: "source",
      detail: { site: "northstar.example", filename: "signup.py", language: "python" },
    });
    expect(req.kind).toBe("source");
    expect(req.tool).toBe("source_reference");
    expect(req.detail?.filename).toBe("signup.py");
    expect(req.detail?.language).toBe("python");
  });

  it("preserves source references in queued message persistence", () => {
    const sanitized = sanitizeQueuedMessage({
      id: "q_src_1",
      prompt: "分析这份源码",
      providerId: "p1",
      folderId: "",
      referenceTargets: [{ id: "src_a1b2c3d4e5f6", kind: "source" }],
      references: [
        {
          id: "src_a1b2c3d4e5f6",
          kind: "source",
          label: "Northstar 注册脚本",
          detail: "signup.py · python · northstar.example",
        },
      ],
      attachmentIds: [],
      createdAt: 1000,
    });
    expect(sanitized?.referenceTargets).toEqual([{ id: "src_a1b2c3d4e5f6", kind: "source" }]);
    expect(sanitized?.references?.[0]?.kind).toBe("source");
  });

  it("exposes toolMeta and English translations for source reference UI", () => {
    expect(toolMeta("source_reference").label).toBeTruthy();
    expect(describeTool("source_reference", { source_id: "src_a1b2c3d4e5f6" })).toContain("src_a1b2c3d4e5f6");

    const requiredKeys = [
      "读取源码库",
      "申请读取源码库脚本",
      "搜索源码库脚本…",
      "没有匹配的源码",
      "引用源码",
      "源码",
    ] as const;
    for (const key of requiredKeys) {
      expect(english[key]).toBeTruthy();
    }

    const pickerSrc = fs.readFileSync(
      path.resolve(__dirname, "../chat/ReferencePicker.tsx"),
      "utf-8",
    );
    expect(pickerSrc).toContain("/api/sources?q=");
    expect(pickerSrc).toContain('"source"');
  });
});
