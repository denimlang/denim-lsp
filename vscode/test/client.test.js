const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { pathToFileURL } = require("url");
const { LspClient, resolveLspBin, resolveProtoBin } = require("../lsp_client");

async function main() {
  const extDir = path.resolve(__dirname, "..");
  const lspBin = resolveLspBin("", extDir);
  assert(
    lspBin.endsWith(path.join("lsp", "out", "proto_lsp")),
    `expected sibling proto_lsp binary, got: ${lspBin}`
  );

  // Verify JSON manifests parse cleanly.
  for (const rel of [
    "package.json",
    "language-configuration.json",
    path.join("syntaxes", "proto.tmLanguage.json"),
  ]) {
    JSON.parse(fs.readFileSync(path.join(extDir, rel), "utf8"));
  }

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "proto_vscode_test_"));
  const filePath = path.join(tmpDir, "demo.pk");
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
    protoPath: resolveProtoBin("proto"),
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
    assert.deepStrictEqual(caps.completionProvider, { triggerCharacters: ["."] });

    // 1. Open document with an unproved bounds check and a quick-fixable mutability error.
    const srcWithErr = [
      "struct Counter {",
      "    val: int",
      "}",
      "impl Counter {",
      "    fn bump(mut self) {",
      "        self.val += 1",
      "    }",
      "}",
      "fn get_at(a: []int, i: int) -> int {",
      "    return a[i]",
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
      textDocument: { uri, languageId: "proto", version: 1, text: srcWithErr },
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
      "    mut c := Counter{ val: x }\n    c.bump()\n    xs := [1, 2]\n    _ := get_at(xs, c.val)\n"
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

    const checkHover = await client.request("textDocument/hover", {
      textDocument: { uri },
      position: { line: 9, character: 13 },
    });
    assert(checkHover && checkHover.contents.value.includes("bounds check: runtime"));

    const fnHover = await client.request("textDocument/hover", {
      textDocument: { uri },
      position: { line: 17, character: 11 },
    });
    assert(fnHover && fnHover.contents.value.includes("fn get_at(a: []int, i: int) -> int"));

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
    for (const mod of ["fs", "io", "mem", "os", "path", "proc", "sim", "strings", "utf8"]) {
      assert(stdLabels.includes(mod), `expected std.${mod} in ${stdLabels}`);
    }

    const fmtEdits = await client.request("textDocument/formatting", {
      textDocument: { uri },
      options: { tabSize: 4, insertSpaces: true },
    });
    assert(Array.isArray(fmtEdits));
  } finally {
    await client.stop();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }

  console.log("ALL VSCODE LSP CLIENT TESTS PASSED");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
