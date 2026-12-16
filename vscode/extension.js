const vscode = require("vscode");
const { LspClient, resolveDenimBin } = require("./lsp_client");
const {
  DEFAULT_RELEASES_BASE_URL,
  findLocalLspBin,
  getCachedLspBin,
  downloadLspBinary,
} = require("./lsp_installer");

// Language and tool names live here so renaming is a one-place edit.
const LANG_ID = "denim";
const SETTING_SECTION = "denim";
const DIAGNOSTIC_SOURCE = "denim";

let activeClient = null;

function toRange(r) {
  return new vscode.Range(
    new vscode.Position(r.start.line, r.start.character),
    new vscode.Position(r.end.line, r.end.character)
  );
}

function toDiagnosticSeverity(sev) {
  switch (sev) {
    case 1:
      return vscode.DiagnosticSeverity.Error;
    case 2:
      return vscode.DiagnosticSeverity.Warning;
    case 3:
      return vscode.DiagnosticSeverity.Information;
    case 4:
      return vscode.DiagnosticSeverity.Hint;
    default:
      return vscode.DiagnosticSeverity.Error;
  }
}

function toSymbolKind(kind) {
  switch (kind) {
    case 6:
      return vscode.SymbolKind.Method;
    case 10:
      return vscode.SymbolKind.Enum;
    case 11:
      return vscode.SymbolKind.Interface;
    case 12:
      return vscode.SymbolKind.Function;
    case 13:
      return vscode.SymbolKind.Variable;
    case 14:
      return vscode.SymbolKind.Constant;
    case 23:
      return vscode.SymbolKind.Struct;
    case 26:
      return vscode.SymbolKind.TypeParameter;
    default:
      return vscode.SymbolKind.Variable;
  }
}

function toCompletionKind(kind) {
  switch (kind) {
    case 2:
      return vscode.CompletionItemKind.Method;
    case 3:
      return vscode.CompletionItemKind.Function;
    case 5:
      return vscode.CompletionItemKind.Field;
    case 6:
      return vscode.CompletionItemKind.Variable;
    case 8:
      return vscode.CompletionItemKind.Interface;
    case 9:
      return vscode.CompletionItemKind.Module;
    case 13:
      return vscode.CompletionItemKind.Enum;
    case 14:
      return vscode.CompletionItemKind.Keyword;
    case 15:
      return vscode.CompletionItemKind.Snippet;
    case 20:
      return vscode.CompletionItemKind.EnumMember;
    case 21:
      return vscode.CompletionItemKind.Constant;
    case 22:
      return vscode.CompletionItemKind.Struct;
    case 25:
      return vscode.CompletionItemKind.TypeParameter;
    default:
      return vscode.CompletionItemKind.Text;
  }
}

function lspDiagToVsCode(d) {
  const diag = new vscode.Diagnostic(
    toRange(d.range),
    d.message || "",
    toDiagnosticSeverity(d.severity)
  );
  diag.source = d.source || DIAGNOSTIC_SOURCE;
  if (Array.isArray(d.relatedInformation) && d.relatedInformation.length > 0) {
    diag.relatedInformation = d.relatedInformation.map(
      (rel) =>
        new vscode.DiagnosticRelatedInformation(
          new vscode.Location(vscode.Uri.parse(rel.location.uri), toRange(rel.location.range)),
          rel.message || ""
        )
    );
  }
  return diag;
}

function isDenimFile(doc) {
  return doc && doc.languageId === LANG_ID && doc.uri.scheme === "file";
}

function activate(context) {
  const collection = vscode.languages.createDiagnosticCollection(DIAGNOSTIC_SOURCE);
  const output = vscode.window.createOutputChannel("Denim");
  const extensionVersion =
    (context.extension &&
      context.extension.packageJSON &&
      context.extension.packageJSON.version) ||
    "0.0.0";
  const storageDir = context.globalStorageUri ? context.globalStorageUri.fsPath : "";
  let missingWarned = false;
  let startGeneration = 0;

  function getSettings() {
    const cfg = vscode.workspace.getConfiguration(SETTING_SECTION);
    return {
      configuredLspPath: cfg.get("lspPath") || "",
      autoDownloadLsp: cfg.get("autoDownloadLsp", true),
      denimBin: resolveDenimBin(cfg.get("path")),
    };
  }

  async function downloadWithProgress() {
    return vscode.window.withProgress(
      {
        location: vscode.ProgressLocation.Notification,
        title: `Downloading denim-lsp (v${extensionVersion})...`,
        cancellable: false,
      },
      async (progress) => {
        let lastPct = 0;
        return downloadLspBinary({
          storageDir,
          extensionVersion,
          onLog(line) {
            output.appendLine(line);
          },
          onProgress(downloaded, total) {
            if (total > 0) {
              const pct = Math.min(100, Math.floor((downloaded / total) * 100));
              if (pct > lastPct) {
                progress.report({ increment: pct - lastPct, message: `${pct}%` });
                lastPct = pct;
              }
            }
          },
        });
      }
    );
  }

  async function resolveOrDownloadLsp({ forceDownload = false } = {}) {
    const { configuredLspPath, autoDownloadLsp } = getSettings();

    if (!forceDownload) {
      const local = findLocalLspBin(configuredLspPath, __dirname);
      if (local) {
        return { bin: local.path, source: local.source };
      }
    }

    const cached = getCachedLspBin(storageDir);
    if (!forceDownload && cached && cached.version === extensionVersion) {
      return { bin: cached.path, source: "cache" };
    }

    if (forceDownload || autoDownloadLsp) {
      try {
        const res = await downloadWithProgress();
        return { bin: res.path, source: "downloaded" };
      } catch (err) {
        output.appendLine(`[denim-lsp] auto-download failed: ${err.message}`);
        if (!forceDownload && cached) {
          output.appendLine(
            `[denim-lsp] falling back to cached binary (${cached.version || "unknown"}): ${cached.path}`
          );
          return { bin: cached.path, source: "cache-fallback" };
        }
        return { bin: null, error: err };
      }
    }

    if (cached) {
      return { bin: cached.path, source: "cache" };
    }

    return { bin: null, error: null };
  }

  function sendDidOpen(doc) {
    if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return;
    activeClient.notify("textDocument/didOpen", {
      textDocument: {
        uri: doc.uri.toString(),
        languageId: LANG_ID,
        version: doc.version,
        text: doc.getText(),
      },
    });
  }

  function sendDidChange(doc) {
    if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return;
    activeClient.notify("textDocument/didChange", {
      textDocument: {
        uri: doc.uri.toString(),
        version: doc.version,
      },
      contentChanges: [{ text: doc.getText() }],
    });
  }

  function sendDidClose(doc) {
    if (!isDenimFile(doc)) return;
    collection.delete(doc.uri);
    if (activeClient && activeClient.ready) {
      activeClient.notify("textDocument/didClose", {
        textDocument: { uri: doc.uri.toString() },
      });
    }
  }

  async function showMissingLspWarning(detail) {
    if (missingWarned) return;
    missingWarned = true;
    const { autoDownloadLsp } = getSettings();
    const actions = autoDownloadLsp
      ? ["Retry Download", "Open Releases", "Open Settings"]
      : ["Download Now", "Open Releases", "Open Settings"];
    const choice = await vscode.window.showWarningMessage(
      `${detail} Set "${SETTING_SECTION}.lspPath" or download denim-lsp from GitHub Releases.`,
      ...actions
    );
    if (choice === "Download Now" || choice === "Retry Download") {
      missingWarned = false;
      await startServer({ forceDownload: true });
    } else if (choice === "Open Releases") {
      vscode.env.openExternal(vscode.Uri.parse(DEFAULT_RELEASES_BASE_URL));
    } else if (choice === "Open Settings") {
      vscode.commands.executeCommand(
        "workbench.action.openSettings",
        `${SETTING_SECTION}.lspPath`
      );
    }
  }

  async function startServer({ forceDownload = false } = {}) {
    const gen = ++startGeneration;
    if (activeClient) {
      await activeClient.stop();
      activeClient = null;
    }

    const { denimBin } = getSettings();
    const resolved = await resolveOrDownloadLsp({ forceDownload });
    if (gen !== startGeneration) {
      return;
    }

    if (!resolved.bin) {
      const reason = resolved.error
        ? `Could not download denim-lsp (${resolved.error.message}).`
        : "Could not find denim-lsp.";
      await showMissingLspWarning(reason);
      return;
    }

    const lspBin = resolved.bin;
    output.appendLine(
      `[denim-lsp] starting "${lspBin}" (${resolved.source}) with denim="${denimBin}"`
    );
    const client = new LspClient({
      bin: lspBin,
      denimPath: denimBin,
      autoRestart: true,
      onNotification(method, params) {
        if (method === "textDocument/publishDiagnostics" && params && params.uri) {
          const uri = vscode.Uri.parse(params.uri);
          const diags = Array.isArray(params.diagnostics)
            ? params.diagnostics.map(lspDiagToVsCode)
            : [];
          collection.set(uri, diags);
        }
      },
      onError(err) {
        output.appendLine(`[denim-lsp] ${err.message}`);
      },
      onLog(line) {
        output.appendLine(line);
      },
      onRestart() {
        vscode.workspace.textDocuments.forEach(sendDidOpen);
      },
    });
    activeClient = client;

    try {
      await client.start();
      if (gen !== startGeneration) {
        await client.stop();
        return;
      }
      vscode.workspace.textDocuments.forEach(sendDidOpen);
      if (forceDownload) {
        vscode.window.showInformationMessage("Denim language server downloaded and started.");
      }
    } catch (err) {
      if (activeClient === client) {
        activeClient = null;
      }
      output.appendLine(`[denim-lsp] failed to start "${lspBin}": ${err.message}`);
      await showMissingLspWarning(`Could not start denim-lsp ("${lspBin}").`);
    }
  }

  const formattingProvider = vscode.languages.registerDocumentFormattingEditProvider(
    LANG_ID,
    {
      async provideDocumentFormattingEdits(doc, options) {
        if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
        try {
          const edits = await activeClient.request("textDocument/formatting", {
            textDocument: { uri: doc.uri.toString() },
            options: {
              tabSize: options.tabSize,
              insertSpaces: options.insertSpaces,
            },
          });
          if (!Array.isArray(edits)) return [];
          return edits.map(
            (e) => new vscode.TextEdit(toRange(e.range), e.newText || "")
          );
        } catch (err) {
          if (activeClient && activeClient.ready) {
            output.appendLine(`[denim-lsp] formatting failed: ${err.message}`);
          }
          return [];
        }
      },
    }
  );

  const symbolProvider = vscode.languages.registerDocumentSymbolProvider(LANG_ID, {
    async provideDocumentSymbols(doc) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
      try {
        const syms = await activeClient.request("textDocument/documentSymbol", {
          textDocument: { uri: doc.uri.toString() },
        });
        if (!Array.isArray(syms)) return [];
        return syms.map(
          (s) =>
            new vscode.DocumentSymbol(
              s.name || "",
              s.detail || "",
              toSymbolKind(s.kind),
              toRange(s.range),
              toRange(s.selectionRange || s.range)
            )
        );
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] documentSymbol failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  const codeActionProvider = vscode.languages.registerCodeActionsProvider(
    LANG_ID,
    {
      async provideCodeActions(doc, range, ctx) {
        if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
        const only = ctx.only ? [ctx.only.value] : undefined;
        try {
          const actions = await activeClient.request("textDocument/codeAction", {
            textDocument: { uri: doc.uri.toString() },
            range: {
              start: { line: range.start.line, character: range.start.character },
              end: { line: range.end.line, character: range.end.character },
            },
            context: only ? { diagnostics: [], only } : { diagnostics: [] },
          });
          if (!Array.isArray(actions)) return [];
          return actions.map((a) => {
            const action = new vscode.CodeAction(
              a.title || "Fix",
              vscode.CodeActionKind.QuickFix
            );
            if (a.edit && a.edit.changes) {
              const wsEdit = new vscode.WorkspaceEdit();
              for (const [uriStr, edits] of Object.entries(a.edit.changes)) {
                const targetUri = vscode.Uri.parse(uriStr);
                for (const e of edits) {
                  wsEdit.replace(targetUri, toRange(e.range), e.newText || "");
                }
              }
              action.edit = wsEdit;
            }
            return action;
          });
        } catch (err) {
          if (activeClient && activeClient.ready) {
            output.appendLine(`[denim-lsp] codeAction failed: ${err.message}`);
          }
          return [];
        }
      },
    },
    { providedCodeActionKinds: [vscode.CodeActionKind.QuickFix] }
  );

  const hoverProvider = vscode.languages.registerHoverProvider(LANG_ID, {
    async provideHover(doc, position) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return null;
      try {
        const res = await activeClient.request("textDocument/hover", {
          textDocument: { uri: doc.uri.toString() },
          position: { line: position.line, character: position.character },
        });
        if (!res || !res.contents) return null;
        const value =
          typeof res.contents === "string"
            ? res.contents
            : res.contents.value || "";
        if (!value) return null;
        return new vscode.Hover(new vscode.MarkdownString(value));
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] hover failed: ${err.message}`);
        }
        return null;
      }
    },
  });

  const completionProvider = vscode.languages.registerCompletionItemProvider(
    LANG_ID,
    {
      async provideCompletionItems(doc, position) {
        if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
        try {
          const items = await activeClient.request("textDocument/completion", {
            textDocument: { uri: doc.uri.toString() },
            position: { line: position.line, character: position.character },
          });
          if (!Array.isArray(items)) return [];
          return items.map((entry) => {
            const item = new vscode.CompletionItem(
              entry.label,
              toCompletionKind(entry.kind)
            );
            if (entry.detail) {
              item.detail = entry.detail;
            }
            if (entry.documentation) {
              const docVal =
                typeof entry.documentation === "string"
                  ? entry.documentation
                  : entry.documentation.value || "";
              if (docVal) {
                item.documentation = new vscode.MarkdownString(docVal);
              }
            }
            if (entry.sortText) {
              item.sortText = entry.sortText;
            }
            if (entry.filterText) {
              item.filterText = entry.filterText;
            }
            const isSnippet = entry.insertTextFormat === 2;
            if (entry.textEdit && entry.textEdit.range) {
              item.range = toRange(entry.textEdit.range);
              const text = entry.textEdit.newText || "";
              item.insertText = isSnippet ? new vscode.SnippetString(text) : text;
            } else if (entry.insertText !== undefined) {
              item.insertText = isSnippet
                ? new vscode.SnippetString(entry.insertText)
                : entry.insertText;
            }
            return item;
          });
        } catch (err) {
          if (activeClient && activeClient.ready) {
            output.appendLine(`[denim-lsp] completion failed: ${err.message}`);
          }
          return [];
        }
      },
    },
    "."
  );

  const downloadCmd = vscode.commands.registerCommand(
    `${SETTING_SECTION}.downloadLsp`,
    async () => {
      missingWarned = false;
      await startServer({ forceDownload: true });
    }
  );

  context.subscriptions.push(
    collection,
    output,
    downloadCmd,
    formattingProvider,
    symbolProvider,
    codeActionProvider,
    hoverProvider,
    completionProvider,
    vscode.workspace.onDidOpenTextDocument(sendDidOpen),
    vscode.workspace.onDidChangeTextDocument((e) => sendDidChange(e.document)),
    vscode.workspace.onDidCloseTextDocument(sendDidClose),
    vscode.workspace.onDidChangeConfiguration((e) => {
      if (
        e.affectsConfiguration(`${SETTING_SECTION}.path`) ||
        e.affectsConfiguration(`${SETTING_SECTION}.lspPath`) ||
        e.affectsConfiguration(`${SETTING_SECTION}.autoDownloadLsp`)
      ) {
        missingWarned = false;
        startServer();
      }
    })
  );

  startServer();
}

async function deactivate() {
  if (activeClient) {
    const client = activeClient;
    activeClient = null;
    await client.stop();
  }
}

module.exports = { activate, deactivate };
