const { execFile } = require("child_process");
const path = require("path");
const vscode = require("vscode");

// Language and tool names live here so renaming is a one-place edit.
const LANG_ID = "proto";
const SETTING_SECTION = "proto";
const DEFAULT_BIN = "proto";
const DIAGNOSTIC_SOURCE = "proto";

const HEADER_RE = /^(\S.*):(\d+):(\d+):\s+(?:(hint):\s*)?(.+)$/;
const FIX_GUTTER_RE = /^\s*fix(?:\s+(\d+))?\s*│\s*(.+)$/;
const FIX_PLUS_RE = /^\s*\+\s+(.+)$/;
const HINT_LINE_RE = /^\s*hint:\s*(.+)$/;

/**
 * Parse `proto check` text output (full CNT-10 or `--short`) into plain diagnostic records.
 * Each record has: { severity, message, fixes, file, line, col } (0-based line/col).
 */
function parseDiagnostics(output) {
  const results = [];
  let current = null;

  function flush() {
    if (current) {
      results.push(current);
      current = null;
    }
  }

  for (const rawLine of output.split(/\r?\n/)) {
    const header = rawLine.match(HEADER_RE);
    if (header) {
      flush();
      current = {
        severity: header[4] === "hint" ? "hint" : "error",
        message: header[5].trim(),
        fixes: [],
        file: header[1].trim(),
        line: Math.max(0, Number(header[2]) - 1),
        col: Math.max(0, Number(header[3]) - 1),
      };
      continue;
    }

    if (!current) continue;

    const fixGutter = rawLine.match(FIX_GUTTER_RE);
    if (fixGutter) {
      const label = fixGutter[1] ? `fix (line ${fixGutter[1]})` : "fix";
      current.fixes.push(`${label}: ${fixGutter[2].trim()}`);
      continue;
    }

    const fixPlus = rawLine.match(FIX_PLUS_RE);
    if (fixPlus) {
      current.fixes.push(`fix: ${fixPlus[1].trim()}`);
      continue;
    }

    const hintLine = rawLine.match(HINT_LINE_RE);
    if (hintLine) {
      current.fixes.push(`hint: ${hintLine[1].trim()}`);
    }
  }

  flush();
  return results;
}

function toVsCodeDiagnostic(doc, item) {
  const maxLine = Math.max(0, doc.lineCount - 1);
  const line = item.line === null ? 0 : Math.min(item.line, maxLine);
  const col = item.col === null ? 0 : item.col;
  const pos = new vscode.Position(line, col);
  const range =
    doc.getWordRangeAtPosition(pos) ||
    new vscode.Range(pos, pos.translate(0, 1));

  const text = item.fixes.length
    ? `${item.message}\n${item.fixes.join("\n")}`
    : item.message;

  const severity =
    item.severity === "hint"
      ? vscode.DiagnosticSeverity.Information
      : vscode.DiagnosticSeverity.Error;

  const diag = new vscode.Diagnostic(range, text, severity);
  diag.source = DIAGNOSTIC_SOURCE;
  return diag;
}

function matchesDocument(entryFile, docPath) {
  if (!entryFile) return true;
  return (
    path.resolve(entryFile) === path.resolve(docPath) ||
    entryFile === path.basename(docPath)
  );
}

function activate(context) {
  const collection = vscode.languages.createDiagnosticCollection(DIAGNOSTIC_SOURCE);
  const runVersion = new Map();
  let missingBinWarned = false;

  function checkDocument(doc) {
    if (doc.languageId !== LANG_ID || doc.uri.scheme !== "file") {
      return;
    }

    const key = doc.uri.toString();
    const version = (runVersion.get(key) || 0) + 1;
    runVersion.set(key, version);

    const bin =
      vscode.workspace.getConfiguration(SETTING_SECTION).get("path") ||
      DEFAULT_BIN;
    const filePath = doc.uri.fsPath;

    execFile(bin, ["check", filePath], { cwd: path.dirname(filePath) }, (err, stdout, stderr) => {
      if (runVersion.get(key) !== version) return;

      if (err && err.code === "ENOENT") {
        collection.delete(doc.uri);
        if (!missingBinWarned) {
          missingBinWarned = true;
          vscode.window.showWarningMessage(
            `Could not find "${bin}". Set "${SETTING_SECTION}.path" to your compiler binary.`
          );
        }
        return;
      }

      const output = `${stdout || ""}\n${stderr || ""}`;
      const parsed = parseDiagnostics(output).filter((d) =>
        matchesDocument(d.file, filePath)
      );

      if (parsed.length === 0) {
        collection.delete(doc.uri);
      } else {
        collection.set(
          doc.uri,
          parsed.map((item) => toVsCodeDiagnostic(doc, item))
        );
      }
    });
  }

  context.subscriptions.push(
    collection,
    vscode.workspace.onDidSaveTextDocument(checkDocument),
    vscode.workspace.onDidOpenTextDocument(checkDocument),
    vscode.workspace.onDidCloseTextDocument((doc) => {
      collection.delete(doc.uri);
      runVersion.delete(doc.uri.toString());
    }),
    vscode.workspace.onDidChangeConfiguration((e) => {
      if (e.affectsConfiguration(`${SETTING_SECTION}.path`)) {
        missingBinWarned = false;
        vscode.workspace.textDocuments.forEach(checkDocument);
      }
    })
  );

  vscode.workspace.textDocuments.forEach(checkDocument);
}

function deactivate() {}

module.exports = { activate, deactivate, parseDiagnostics };
