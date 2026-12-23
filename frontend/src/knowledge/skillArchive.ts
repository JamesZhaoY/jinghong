import { BlobReader, ZipReader, type FileEntry } from "@zip.js/zip.js/index-native.js";
import { parseDocument } from "yaml";
import { bilingual as bi } from "@/i18n/locale";

export interface Candidate {
  path: string;
  name: string;
  description: string;
  body: string;
}

const manifestLimit = 128 * 1024;

function parseManifest(path: string, text: string): Candidate {
  const parts = /^---[ \t]*\n([\s\S]*?)\n---[ \t]*\n([\s\S]*)$/.exec(text.replace(/\r\n?/g, "\n"));
  if (!parts || parts[1].length > 16384) throw new Error("frontmatter");
  const doc = parseDocument(parts[1], { schema: "core", uniqueKeys: true });
  if (doc.errors.length || doc.warnings.length) throw new Error("YAML");
  const fields = doc.toJS({ maxAliasCount: 0 });
  const name = typeof fields?.name === "string" ? fields.name.trim() : "";
  const description = typeof fields?.description === "string" ? fields.description.trim() : "";
  const body = parts[2].trim();
  if (!/^[a-z0-9]+(-[a-z0-9]+)*$/.test(name) || name.length > 64 || !description || [...description].length > 1024 || !body || [...body].length > 32000) throw new Error("fields");
  return { path, name, description, body };
}

async function readManifest(entry: FileEntry) {
  const buffer = new Uint8Array(entry.uncompressedSize);
  let offset = 0;
  await entry.getData(new WritableStream<Uint8Array>({
    write(chunk) {
      buffer.set(chunk, offset);
      offset += chunk.length;
    },
  }));
  if (offset !== buffer.length) throw new Error("length");
  return new TextDecoder("utf-8", { fatal: true }).decode(buffer);
}

class ArchiveError extends Error {}

export async function parseArchive(blob: Blob) {
  if (blob.size > 20 * 1024 * 1024) throw new ArchiveError(bi("ZIP 不能超过 20 MiB", "ZIP exceeds 20 MiB"));
  const reader = new ZipReader(new BlobReader(blob), { useWebWorkers: false, checkSignature: true, checkOverlappingEntry: true });
  const skills: Candidate[] = [];
  const skipped: string[] = [];
  const paths = new Set<string>();
  let count = 0;
  let total = 0;
  try {
    for await (const entry of reader.getEntriesGenerator()) {
      if (++count > 12000) throw new ArchiveError(bi("ZIP 文件数超过 12000", "More than 12,000 archive entries"));
      const path = entry.filename;
      const segments = path.split("/");
      if (entry.directory || segments.at(-1) !== "SKILL.md" || segments.includes("__MACOSX") || segments.includes(".git")) continue;
      if (skills.length + skipped.length >= 256) throw new ArchiveError(bi("每次最多解析 256 个技能", "Limit: 256 manifests per archive"));
      if (path.length > 512 || /[\\:\x00-\x1f\u202a-\u202e\u2066-\u2069]/.test(path) || segments.some(part => !part || part === "." || part === "..")) {
        skipped.push(bi("无效路径", "Invalid path"));
        continue;
      }
      if (paths.has(path)) throw new ArchiveError(bi("存在重复路径：", "Duplicate path: ") + path);
      paths.add(path);
      if (entry.symlink || entry.encrypted || entry.uncompressedSize > manifestLimit) {
        skipped.push(path);
        continue;
      }
      total += entry.uncompressedSize;
      if (total > 4 * 1024 * 1024) throw new ArchiveError(bi("技能文件总大小超过 4 MiB", "Manifests exceed 4 MiB"));
      try {
        skills.push(parseManifest(path, await readManifest(entry)));
      } catch {
        skipped.push(path);
      }
    }
  } catch (error) {
    if (error instanceof ArchiveError) throw error;
    throw new ArchiveError(bi("无法读取 ZIP，请检查文件是否完整。", "Invalid or damaged ZIP archive."));
  } finally {
    await reader.close();
  }
  if (!skills.length && !skipped.length) throw new ArchiveError(bi("未找到 SKILL.md，请检查文件名及大小写。", "No SKILL.md found. Check filename and case."));
  return { skills, skipped };
}
