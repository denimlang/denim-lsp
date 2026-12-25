const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { pathToFileURL } = require("url");
const { LspClient, resolveLspBin, resolveDenimBin } = require("../lsp_client");

async function main() {
  const extDir = path.resolve(__dirname, "..");
  const lspBin = resolveLspBin("", extDir);
  assert(
    lspBin.endsWith(path.join("lsp", "out", "release", "denim_lsp")) ||
      lspBin.endsWith(path.join("lsp", "out", "denim_lsp")),
    `expected sibling denim_lsp binary, got: ${lspBin}`
  );

  // Verify JSON manifests parse cleanly and snippets stay valid Denim.
  for (const rel of [
    "package.json",
    "language-configuration.json",
    path.join("snippets", "denim.json"),
    path.join("syntaxes", "denim.tmLanguage.json"),
  ]) {
    JSON.parse(fs.readFileSync(path.join(extDir, rel), "utf8"));
  }
  const snippets = JSON.parse(
    fs.readFileSync(path.join(extDir, "snippets", "denim.json"), "utf8")
  );
  assert(!snippets["Custom format method"], "format snippet must not hijack `fn format`");
  assert(
    !snippets.Concept.body.join("\n").includes("-> ${4:void}"),
    "concept snippet must not emit invalid `-> void`"
  );

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "denim_vscode_test_"));
  const filePath = path.join(tmpDir, "demo.den");
  const uri = pathToFileURL(filePath).toString();

  const diagWaiters = [];
  const nextDiagnostics = () =>
    new Promise((resolve, reject) => {
      const timer = setTimeout(
        () => reject(new Error("timed out waiting for publishDiagnostics")),
        5000
      );
      diagWaiters.push((params) => {
        clearTimeout(timer);
        resolve(params);
      });
    });

  const client = new LspClient({
    bin: lspBin,
    denimPath: resolveDenimBin(process.env.DENIM_BIN || "denim"),
    onNotification(method, params) {
      if (method === "textDocument/publishDiagnostics" && diagWaiters.length > 0) {
        const fn = diagWaiters.shift();
        fn(params);
      }
    },
    onError(err) {
      throw err;
    },
  });

  try {
    const caps = await client.start();
    assert.strictEqual(caps.hoverProvider, true);
    assert.strictEqual(caps.documentFormattingProvider, true);
    assert.strictEqual(caps.documentSymbolProvider, true);
    assert.deepStrictEqual(caps.completionProvider, { triggerCharacters: ["."], resolveProvider: true });

    // 1. Open document with an unproved bounds check and a quick-fixable mutability error.
    const srcWithErr = [
      "struct Counter {",
      "    val: int",
      "",
      "    fn bump(mut self) {",
      "        self.val += 1",
      "    }",
      "}",
      "fn get_at(a: []int, i: int, take: bool) -> int {",
      "    if take { return a[i] }",
      "    return 0",
      "}",
      "fn main() {",
      "    x := 1",
      "    x = 2",
      "    _ := x",
      "}",
      "",
    ].join("\n");

    const diagP1 = nextDiagnostics();
    client.notify("textDocument/didOpen", {
      textDocument: { uri, languageId: "denim", version: 1, text: srcWithErr },
    });
    const d1 = await diagP1;
    assert.strictEqual(d1.uri, uri);
    assert.strictEqual(d1.diagnostics.length, 1);

    // Quick fix on line 13 (`x = 2`).
    const actions = await client.request("textDocument/codeAction", {
      textDocument: { uri },
      range: { start: { line: 13, character: 4 }, end: { line: 13, character: 5 } },
      context: { diagnostics: [], only: ["quickfix"] },
    });
    assert.strictEqual(actions.length, 1);
    assert.strictEqual(actions[0].title, "Fix: mut x := 1");

    // 2. Fix error and test documentSymbol, hover (check + outline), completion, and formatting.
    const cleanSrc = srcWithErr.replace("    x := 1\n", "    mut x := 1\n").replace(
      "    _ := x\n",
      "    mut c := Counter{ val: x }\n    c.bump()\n    xs := [1, 2, 3]\n    _ := get_at(xs, c.val, true)\n    for k in 0..c.val { _ := get_at(xs, k + 2, false) }\n"
    );
    const diagP2 = nextDiagnostics();
    client.notify("textDocument/didChange", {
      textDocument: { uri, version: 2 },
      contentChanges: [{ text: cleanSrc }],
    });
    const d2 = await diagP2;
    assert.deepStrictEqual(d2.diagnostics, []);

    const syms = await client.request("textDocument/documentSymbol", {
      textDocument: { uri },
    });
    assert.deepStrictEqual(
      syms.map((s) => s.name),
      ["Counter", "Counter.bump", "get_at", "main"]
    );
    assert.strictEqual(syms[0].kind, 23);
    assert.strictEqual(syms[1].kind, 6);

    const checkHover = await client.request("textDocument/hover", {
      textDocument: { uri },
      position: { line: 8, character: 23 },
    });
    assert(checkHover && checkHover.contents.value.includes("Bounds check at runtime"));

    const fnHover = await client.request("textDocument/hover", {
      textDocument: { uri },
      position: { line: 17, character: 11 },
    });
    assert(fnHover && fnHover.contents.value.includes("fn get_at(a: []int, i: int, take: bool) -> int"));

    const comp = await client.request("textDocument/completion", {
      textDocument: { uri },
      position: { line: 17, character: 12 },
    });
    assert.deepStrictEqual(
      comp.map((c) => c.label),
      ["get_at"]
    );

    const dotComp = await client.request("textDocument/completion", {
      textDocument: { uri },
      position: { line: 15, character: 6 },
    });
    const dotLabels = dotComp.map((c) => c.label);
    assert(dotLabels.includes("val") && dotLabels.includes("bump"), `expected val and bump: ${dotLabels}`);

    // 3. `use std.` completion works even while incomplete.
    const useSrc = "use std.\n\nfn main() {\n}\n";
    const diagP3 = nextDiagnostics();
    client.notify("textDocument/didChange", {
      textDocument: { uri, version: 3 },
      contentChanges: [{ text: useSrc }],
    });
    await diagP3;
    const stdComp = await client.request("textDocument/completion", {
      textDocument: { uri },
      position: { line: 0, character: 8 },
    });
    const stdLabels = stdComp.map((c) => c.label);
    for (const mod of ["fmt", "fs", "io", "math", "mem", "os", "path", "proc", "rand", "sim", "strings", "utf8"]) {
      assert(stdLabels.includes(mod), `expected std.${mod} in ${stdLabels}`);
    }

    const fmtEdits = await client.request("textDocument/formatting", {
      textDocument: { uri },
      options: { tabSize: 4, insertSpaces: true },
    });
    assert(Array.isArray(fmtEdits));

    // 4. Option snippet completions come back with LSP snippet fields.
    const snipSrc = "fn f(x: Option[int]) {\n    x.\n}\n";
    const diagP4 = nextDiagnostics();
    client.notify("textDocument/didChange", {
      textDocument: { uri, version: 4 },
      contentChanges: [{ text: snipSrc }],
    });
    await diagP4;
    const snipComp = await client.request("textDocument/completion", {
      textDocument: { uri },
      position: { line: 1, character: 6 },
    });
    const orItem = snipComp.find((c) => c.label === "or");
    assert(orItem, `expected 'or' snippet in ${JSON.stringify(snipComp)}`);
    assert.strictEqual(orItem.kind, 15);
    assert.strictEqual(orItem.insertTextFormat, 2);
    assert.strictEqual(orItem.filterText, "x.or");
    assert.deepStrictEqual(orItem.textEdit, {
      range: { start: { line: 1, character: 4 }, end: { line: 1, character: 6 } },
      newText: "x or $0",
    });

    // 5. Concept outline symbol kind + distinct + doc comment completion documentation.
    const conceptSrc = [
      "use std.fmt",
      "type Secret = distinct string {",
      "    fn format(self, mut w: fmt.Writer) {",
      "        w.write_bytes(self)",
      "    }",
      "}",
      "pub concept Show {",
      "    fn format(self, mut w: fmt.Writer)",
      "}",
      "// Greets the caller.",
      "fn greet() {}",
      "fn main() {",
      "    s := Secret(\"hi\")",
      "    print(s)",
      "    greet()",
      "}",
      "",
    ].join("\n");
    const diagP5 = nextDiagnostics();
    client.notify("textDocument/didChange", {
      textDocument: { uri, version: 5 },
      contentChanges: [{ text: conceptSrc }],
    });
    const d5 = await diagP5;
    assert.deepStrictEqual(d5.diagnostics, []);
    const conceptSyms = await client.request("textDocument/documentSymbol", {
      textDocument: { uri },
    });
    const showSym = conceptSyms.find((s) => s.name === "Show");
    assert(showSym && showSym.kind === 11, `expected concept SymbolKind 11: ${JSON.stringify(conceptSyms)}`);
    const declLoc = await client.request("textDocument/declaration", {
      textDocument: { uri },
      position: { line: 2, character: 9 },
    });
    assert(
      declLoc && declLoc.uri === uri && declLoc.range.start.line === 7,
      `expected declaration on Secret.format to resolve to Show.format (line 7): ${JSON.stringify(declLoc)}`
    );
    const docLinks = await client.request("textDocument/documentLink", {
      textDocument: { uri },
    });
    assert(
      Array.isArray(docLinks) && docLinks.some((l) => l.range.start.line === 0 && l.target.endsWith(".den")),
      `expected documentLink for use std.fmt: ${JSON.stringify(docLinks)}`
    );
    const diagP6 = nextDiagnostics();
    client.notify("textDocument/didChange", {
      textDocument: { uri, version: 6 },
      contentChanges: [{ text: conceptSrc.replace("    greet()", "    gre") }],
    });
    await diagP6;
    const greetComp = await client.request("textDocument/completion", {
      textDocument: { uri },
      position: { line: 14, character: 7 },
    });
    const greetItem = greetComp.find((c) => c.label === "greet");
    assert(
      greetItem && greetItem.documentation && greetItem.documentation.value === "Greets the caller.",
      `expected documentation on greet completion: ${JSON.stringify(greetItem)}`
    );
  } finally {
    await client.stop();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }

  await testAutoRestartAndStderrLogging();

  console.log("ALL VSCODE LSP CLIENT TESTS PASSED");
}

function makeFakeLspScript(dir) {
  const scriptPath = path.join(dir, "fake_lsp.js");
  const script = `#!/usr/bin/env node
let buf = Buffer.alloc(0);
function send(msg) {
  const body = Buffer.from(JSON.stringify(msg), "utf8");
  process.stdout.write("Content-Length: " + body.length + "\\r\\n\\r\\n");
  process.stdout.write(body);
}
process.stdin.on("data", (chunk) => {
  buf = Buffer.concat([buf, chunk]);
  while (true) {
    const sep = buf.indexOf("\\r\\n\\r\\n");
    if (sep === -1) return;
    const hdr = buf.slice(0, sep).toString("ascii");
    const m = /content-length:\\s*(\\d+)/i.exec(hdr);
    if (!m) { buf = buf.slice(sep + 4); continue; }
    const len = parseInt(m[1], 10);
    if (buf.length < sep + 4 + len) return;
    const msg = JSON.parse(buf.slice(sep + 4, sep + 4 + len).toString("utf8"));
    buf = buf.slice(sep + 4 + len);
    if (msg.method === "initialize") {
      send({ jsonrpc: "2.0", id: msg.id, result: { capabilities: { hoverProvider: true } } });
    } else if (msg.method === "shutdown") {
      send({ jsonrpc: "2.0", id: msg.id, result: null });
    } else if (msg.method === "exit") {
      process.exit(0);
    } else if (msg.method === "test/ping") {
      send({ jsonrpc: "2.0", id: msg.id, result: { pid: process.pid } });
    } else if (msg.method === "test/crash") {
      const lines = (msg.params && msg.params.stderrLines) || [];
      for (const line of lines) {
        process.stderr.write(line + "\\n");
      }
      process.exit((msg.params && msg.params.code) || 1);
    }
  }
});
`;
  fs.writeFileSync(scriptPath, script, { mode: 0o755 });
  return scriptPath;
}

async function testAutoRestartAndStderrLogging() {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "denim_vscode_restart_"));
  const fakeBin = makeFakeLspScript(tmpDir);

  let fakeNow = 100000;
  const logs = [];
  const exits = [];
  let restartCount = 0;
  const restartWaiters = [];
  const exitWaiters = [];

  const waitForRestart = () =>
    new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("timed out waiting for restart")), 5000);
      restartWaiters.push((caps) => {
        clearTimeout(timer);
        resolve(caps);
      });
    });

  const waitForExit = () =>
    new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("timed out waiting for exit")), 5000);
      exitWaiters.push((info) => {
        clearTimeout(timer);
        resolve(info);
      });
    });

  const client = new LspClient({
    bin: fakeBin,
    autoRestart: true,
    maxRestartsPerMinute: 3,
    restartWindowMs: 60000,
    restartDelayMs: 10,
    maxStderrLines: 5,
    now: () => fakeNow,
    onLog(line) {
      logs.push(line);
    },
    onExit(code, signal, stderrLines) {
      const info = { code, signal, stderrLines };
      exits.push(info);
      if (exitWaiters.length > 0) {
        exitWaiters.shift()(info);
      }
    },
    onRestart(caps) {
      restartCount += 1;
      if (restartWaiters.length > 0) {
        restartWaiters.shift()(caps);
      }
    },
  });

  try {
    await client.start();
    const p0 = await client.request("test/ping", {});

    // Crash #1 with 7 stderr lines; only last 5 should be kept and logged with exit code 42.
    const r1 = waitForRestart();
    client.notify("test/crash", {
      code: 42,
      stderrLines: ["line-1", "line-2", "line-3", "line-4", "line-5", "line-6", "line-7"],
    });
    await r1;
    assert.strictEqual(restartCount, 1);
    const p1 = await client.request("test/ping", {});
    assert.notStrictEqual(p1.pid, p0.pid);
    assert.strictEqual(exits[0].code, 42);
    assert.deepStrictEqual(exits[0].stderrLines, ["line-3", "line-4", "line-5", "line-6", "line-7"]);
    assert(logs.some((l) => l.includes("code=42")), `expected code=42 in logs: ${logs}`);
    assert(logs.some((l) => l.includes("line-7")) && !logs.some((l) => l.includes("line-1")), `bad stderr tail in logs: ${logs}`);

    // Crash #2 at +10s -> restarts (2/3).
    fakeNow += 10000;
    const r2 = waitForRestart();
    client.notify("test/crash", { code: 2, stderrLines: ["boom-2"] });
    await r2;
    assert.strictEqual(restartCount, 2);

    // Crash #3 at +20s -> restarts (3/3).
    fakeNow += 10000;
    const r3 = waitForRestart();
    client.notify("test/crash", { code: 3, stderrLines: ["boom-3"] });
    await r3;
    assert.strictEqual(restartCount, 3);

    // Crash #4 at +30s (still within 60s of crash #1) -> must NOT restart.
    fakeNow += 10000;
    const e4 = waitForExit();
    client.notify("test/crash", { code: 4, stderrLines: ["boom-4"] });
    await e4;
    await new Promise((r) => setTimeout(r, 80));
    assert.strictEqual(restartCount, 3, "must not exceed 3 restarts per minute");
    assert.strictEqual(client.proc, null, "process should stay stopped after cap");
    assert(
      logs.some((l) => l.includes("stopped restarting after 3 exits in the last minute")),
      `expected restart cap log: ${logs}`
    );
    assert(logs.some((l) => l.includes("code=4")) && logs.some((l) => l.includes("boom-4")));

    // After > 60s elapse and a manual start, the sliding window expires so restarts work again.
    fakeNow += 65000;
    await client.start();
    const r5 = waitForRestart();
    client.notify("test/crash", { code: 5, stderrLines: ["boom-5"] });
    await r5;
    assert.strictEqual(restartCount, 4, "restart window should reset after 60s");

    // Intentional stop does not log unexpected exit or restart.
    const exitsBeforeStop = exits.length;
    await client.stop();
    await new Promise((r) => setTimeout(r, 50));
    assert.strictEqual(exits.length, exitsBeforeStop);
    assert.strictEqual(restartCount, 4);

    // Cancelled request settles immediately with code -32800 instead of hanging.
    await client.start();
    let cancelCb = null;
    const token = {
      isCancellationRequested: false,
      onCancellationRequested(cb) {
        cancelCb = cb;
        return { dispose() {} };
      },
    };
    const pendingReq = client.request("test/neverReply", {}, 10000, token);
    assert(typeof cancelCb === "function", "expected cancellation listener");
    cancelCb();
    let cancelledErr = null;
    try {
      await pendingReq;
    } catch (err) {
      cancelledErr = err;
    }
    assert(cancelledErr && cancelledErr.cancelled && cancelledErr.code === -32800, `expected cancelled error, got: ${cancelledErr}`);
    assert.strictEqual(client.pending.size, 0, "cancelled request must be removed from pending map");
    await client.stop();
  } finally {
    await client.stop();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
