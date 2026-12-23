import { describe, expect, it } from "vitest";
import { parametersFor } from "./projectTypes";

describe("template parameters", () => {
  it("keeps configured types and uses first-appearance order across prompt and rules", () => {
    expect(parametersFor("{{版本}} {{site}} {{版本}}", [
      { name: "HTTP", kind: "http_status", expected: "{{status}}" },
      { name: "URL", kind: "contains", expected: "{{site}}" },
    ], [{ name: "site", kind: "url" }, { name: "obsolete", kind: "boolean" }])).toEqual([
      { name: "版本", kind: "text" }, { name: "site", kind: "url" }, { name: "status", kind: "text" },
    ]);
  });

  it("does not create parameters from credentials, malformed markers or deleted entries", () => {
    expect(parametersFor("{{vault:redacted}} {{123}} {{not done", [], [{ name: "old", kind: "number" }])).toEqual([]);
  });
});
