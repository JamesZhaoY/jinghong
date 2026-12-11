// Drive the demo in headless Chrome via the DevTools protocol, with no extra dependencies.
const http = require("http");
const { spawn } = require("child_process");
const fs = require("fs");

const PORT = 9333;
const URL = process.argv[2] || "http://127.0.0.1:4180/";
const OUT = process.argv[3] || ".shot2.png";
const CHROME = "C:/Program Files/Google/Chrome/Application/chrome.exe";

function get(path) {
  return new Promise((resolve, reject) => {
    http
      .get({ host: "127.0.0.1", port: PORT, path }, (res) => {
        let d = "";
        res.on("data", (c) => (d += c));
        res.on("end", () => resolve(JSON.parse(d)));
      })
      .on("error", reject);
  });
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  const proc = { kill() {} };

  let targets = null;
  for (let i = 0; i < 80; i++) {
    try {
      targets = (await get("/json/list")).filter((t) => t.type === "page");
      if (targets.length) break;
      // No page yet: ask the browser to open one.
      await get("/json/new?about:blank").catch(() => {});
    } catch (_) {}
    await sleep(250);
  }
  if (!targets || !targets.length) {
    console.error("no chrome target");
    proc.kill();
    process.exit(1);
  }

  const ws = new WebSocket(targets[0].webSocketDebuggerUrl);

  let id = 0;
  const pending = new Map();
  const logs = [];

  ws.addEventListener("message", (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.id && pending.has(msg.id)) {
      pending.get(msg.id)(msg.result);
      pending.delete(msg.id);
    }
    if (msg.method === "Runtime.consoleAPICalled") {
      logs.push(msg.params.args.map((a) => a.value ?? a.description ?? "").join(" "));
    }
    if (msg.method === "Runtime.exceptionThrown") {
      logs.push("EXCEPTION: " + (msg.params.exceptionDetails.exception?.description || msg.params.exceptionDetails.text));
    }
  });

  const send = (method, params) =>
    new Promise((resolve) => {
      const mid = ++id;
      pending.set(mid, resolve);
      ws.send(JSON.stringify({ id: mid, method, params: params || {} }));
    });

  await new Promise((r) => ws.addEventListener("open", r, { once: true }));
  await send("Runtime.enable");
  await send("Page.enable");
  await send("Page.navigate", { url: URL });
  await sleep(3000);

  const evalJs = async (expr) => {
    const r = await send("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true });
    return r.result ? r.result.value : undefined;
  };

  // Send a prompt through the real composer, exactly as a user would.
  await evalJs(`
    (() => {
      const inp = document.getElementById("agentPromptInput");
      inp.value = "演示：反查登录签名参数";
      inp.dispatchEvent(new Event("input", { bubbles: true }));
      document.getElementById("btnSendPrompt").click();
      return true;
    })()
  `);

  await sleep(Number(process.env.WAIT || 6500));

  const state = await evalJs(`JSON.stringify({
    tools: document.querySelectorAll('#chatStream .tool').length,
    turns: document.querySelectorAll('#chatStream .turn').length,
    subbar: (document.getElementById('threadMetaCounter')||{}).textContent,
    state: (document.getElementById('runStateLabel')||{}).textContent,
    errs: window.__demoErrors || []
  })`);
  console.log("STATE:", state);

  const shot = await send("Page.captureScreenshot", { format: "png" });
  fs.writeFileSync(OUT, Buffer.from(shot.data, "base64"));
  console.log("LOGS:", logs.slice(0, 25).join("\n"));

  ws.close();
  proc.kill();
  process.exit(0);
})();
