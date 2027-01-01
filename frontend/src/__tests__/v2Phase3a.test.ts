import { describe, expect, it } from "vitest";
import {
  getNormalizedSkills,
  MAX_SKILLS_PER_TURN,
  serializeTaskOptionsPayload,
  withNormalizedSkills,
} from "@/stores/taskOptions";
import { extractSkillReference } from "@/stores/events/parsers";
import { buildReplaySlice } from "@/stores/events/replay";

describe("v2.0 Phase 3A — Multi-skill composition", () => {
  it("normalizes, deduplicates, caps at 6, and strips name on serialization", () => {
    const seven = Array.from({ length: 7 }, (_, i) => ({
      id: `sk_${i + 1}`,
      name: `skill-${i + 1}`,
      version: i + 1,
    }));
    const opts = withNormalizedSkills({ policy: "standard" }, [
      seven[0],
      seven[1],
      seven[0], // duplicate
      ...seven.slice(2),
    ]);
    const norm = getNormalizedSkills(opts);
    expect(norm).toHaveLength(MAX_SKILLS_PER_TURN);
    expect(norm.map((s) => s.id)).toEqual(["sk_1", "sk_2", "sk_3", "sk_4", "sk_5", "sk_6"]);
    expect(opts?.skill_id).toBe("sk_1");
    expect(opts?.skill_name).toBe("skill-1");
    expect(opts?.skill_version).toBe(1);

    const serialized = serializeTaskOptionsPayload({
      ...opts,
      max_steps: 20,
      inherited: true,
    });
    expect(serialized.max_steps).toBe(20);
    expect(serialized.task_options).not.toHaveProperty("skill_name");
    expect(serialized.task_options).not.toHaveProperty("policy");
    expect(serialized.task_options).not.toHaveProperty("permissions");
    expect(serialized.task_options.skills).toEqual([
      { id: "sk_1", version: 1 },
      { id: "sk_2", version: 2 },
      { id: "sk_3", version: 3 },
      { id: "sk_4", version: 4 },
      { id: "sk_5", version: 5 },
      { id: "sk_6", version: 6 },
    ]);
    // Ensure no extra `name` key ever slips through to Pydantic extra="forbid".
    for (const item of serialized.task_options.skills as Record<string, unknown>[]) {
      expect(Object.keys(item).sort()).toEqual(["id", "version"]);
    }
  });

  it("extracts multi-skill references and preserves legacy single-skill replay compatibility", () => {
    const multi = extractSkillReference({
      skill_id: "sk_a",
      skill_name: "alpha",
      skill_version: 2,
      skills: [
        { id: "sk_a", name: "alpha", version: 2 },
        { id: "sk_b", name: "beta", version: 1 },
      ],
    });
    expect(multi).toEqual([
      { id: "sk_a", kind: "skill", label: "alpha", site: "v2" },
      { id: "sk_b", kind: "skill", label: "beta", site: "v1" },
    ]);

    const legacy = extractSkillReference({
      skill_id: "sk_legacy",
      skill_version: 1,
    });
    expect(legacy).toEqual([
      { id: "sk_legacy", kind: "skill", label: "sk_legacy", site: "v1" },
    ]);

    const replayed = buildReplaySlice({
      runId: "run_multi_skill",
      status: "completed",
      messages: [{ role: "user", content: "组合技能执行", ts: 100 }],
      events: [
        {
          kind: "user_message",
          content: "组合技能执行",
          skill_id: "sk_a",
          skill_name: "alpha",
          skill_version: 2,
          skills: [
            { id: "sk_a", name: "alpha", version: 2 },
            { id: "sk_b", name: "beta", version: 3 },
          ],
          ts: 100,
          event_seq: 1,
        },
      ],
    });
    const userTurn = replayed.turns.find((t) => t.role === "user");
    expect(userTurn?.references).toEqual([
      { id: "sk_a", kind: "skill", label: "alpha", site: "v2" },
      { id: "sk_b", kind: "skill", label: "beta", site: "v3" },
    ]);
  });
});
