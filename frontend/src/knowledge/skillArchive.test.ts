import { describe, expect, it } from "vitest";
import { BlobWriter, TextReader, ZipWriter } from "@zip.js/zip.js/index-native.js";
import { parseArchive } from "./skillArchive";

async function archive(entries: Record<string, string>) {
  const zip = new ZipWriter(new BlobWriter(), { useWebWorkers: false });
  for (const [name, body] of Object.entries(entries)) await zip.add(name, new TextReader(body));
  return zip.close();
}

const valid = "---\nname: review-docs\ndescription: >\n  Summarize\n  a report.\nmetadata:\n  short-description: Review\n---\n# Review\nRead the report.";

describe("skill archives", () => {
  it("reads only root and nested manifests with YAML headers", async () => {
    const blob = await archive({ "SKILL.md": valid, "repo-main/sub/SKILL.md": valid.replace("review-docs", "check").replaceAll("\n", "\r\n"), "setup.py": "ignored", "__MACOSX/SKILL.md": valid });
    const { skills, skipped } = await parseArchive(blob);
    expect(skipped).toEqual([]);
    expect(skills.map(skill => skill.name)).toEqual(["review-docs", "check"]);
    expect(skills[0]).toEqual({ path: "SKILL.md", name: "review-docs", description: "Summarize a report.", body: "# Review\nRead the report." });
  });
  it("skips malformed, ambiguous and oversized manifests without losing valid ones", async () => {
    const blob = await archive({ "ok/SKILL.md": valid, "bad/SKILL.md": "missing header", "alias/SKILL.md": "---\nname: &n ref\ndescription: *n\n---\ntext", "large/SKILL.md": valid + "a".repeat(131072), "key/SKILL.md": valid.replace("name:", "name: one\nname:"), "name/SKILL.md": valid.replace("review-docs", "a--b") });
    const { skills, skipped } = await parseArchive(blob);
    expect(skills).toHaveLength(1);
    expect(skipped).toHaveLength(5);
  });
  it("rejects missing manifests, invalid archives and oversized uploads", async () => {
    await expect(parseArchive(await archive({ "README.md": valid }))).rejects.toThrow("SKILL.md");
    await expect(parseArchive(new Blob(["not a zip"]))).rejects.toThrow("ZIP");
    await expect(parseArchive(new Blob([new Uint8Array(21 * 1024 * 1024)]))).rejects.toThrow("20 MiB");
  });
});
