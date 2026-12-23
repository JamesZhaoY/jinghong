import { describe, expect, it } from "vitest";
import { mentionedSites } from "./siteMatch";

describe("archive hints", () => {
  it("matches complete hosts and keeps subdomains and ports distinct", () => {
    expect(mentionedSites("核对https://QA.Unit.Test:8080/demo?x=other.test，参考unit.test。")).toEqual(["qa.unit.test:8080", "unit.test"]);
    expect(mentionedSites("abc.unit.test and localhost:5000")).toEqual(["abc.unit.test", "localhost:5000"]);
  });
  it("ignores email addresses and paths", () => {
    expect(mentionedSites("me@qa.unit.test /tmp/unit.test")).toEqual([]);
  });
});
