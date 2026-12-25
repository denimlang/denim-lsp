const os = require("os");
const path = require("path");
const vscode = require("vscode");
const { LspClient, resolveDenimBin } = require("./lsp_client");
const {
  DEFAULT_RELEASES_BASE_URL,
  findLocalLspBin,
  getCachedLspBin,
  compareSemver,
  downloadLspBinary,
  checkAndUpdateLspBinary,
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
    case 8:
      return vscode.SymbolKind.Field;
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
    case 22:
      return vscode.SymbolKind.EnumMember;
    case 23:
      return vscode.SymbolKind.Struct;
    case 26:
      return vscode.SymbolKind.TypeParameter;
    default:
      return vscode.SymbolKind.Variable;
  }
}

function toDocumentSymbol(s) {
  const sym = new vscode.DocumentSymbol(
    s.name || "",
    s.detail || "",
    toSymbolKind(s.kind),
    toRange(s.range),
    toRange(s.selectionRange || s.range)
  );
  if (Array.isArray(s.children) && s.children.length > 0) {
    sym.children = s.children.map(toDocumentSymbol);
  }
  return sym;
}

function toLocation(loc) {
  if (!loc || !loc.uri || !loc.range) return null;
  return new vscode.Location(vscode.Uri.parse(loc.uri), toRange(loc.range));
}

function toWorkspaceEdit(edit) {
  if (!edit || !edit.changes) return null;
  const wsEdit = new vscode.WorkspaceEdit();
  for (const [uriStr, edits] of Object.entries(edit.changes)) {
    const targetUri = vscode.Uri.parse(uriStr);
    for (const e of edits) {
      wsEdit.replace(targetUri, toRange(e.range), e.newText || "");
    }
  }
  return wsEdit;
}

function toSelectionRange(node) {
  if (!node || !node.range) return null;
  const parent = node.parent ? toSelectionRange(node.parent) : undefined;
  return new vscode.SelectionRange(toRange(node.range), parent);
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
  if (d.code !== undefined && d.code !== null && d.code !== "") {
    if (d.codeDescription && typeof d.codeDescription.href === "string" && d.codeDescription.href.length > 0) {
      diag.code = {
        value: d.code,
        target: vscode.Uri.parse(d.codeDescription.href),
      };
    } else {
      diag.code = d.code;
    }
  }
  if (Array.isArray(d.tags) && d.tags.length > 0) {
    const tags = [];
    for (const t of d.tags) {
      if (t === 1) tags.push(vscode.DiagnosticTag.Unnecessary);
      else if (t === 2) tags.push(vscode.DiagnosticTag.Deprecated);
    }
    if (tags.length > 0) diag.tags = tags;
  }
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

function isCancelledError(err) {
  return Boolean(err && (err.cancelled || err.code === -32800));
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
      autoUpdateLsp: cfg.get("autoUpdateLsp", true),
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
    if (
      !forceDownload &&
      cached &&
      cached.version &&
      compareSemver(cached.version, extensionVersion) >= 0
    ) {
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

  function sendDidChange(event) {
    const doc = event.document;
    if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return;
    resolvedHintCache.clear();
    const syncCap = activeClient.capabilities && activeClient.capabilities.textDocumentSync;
    const syncKind = typeof syncCap === "number" ? syncCap : syncCap && syncCap.change;
    const contentChanges =
      syncKind === 2 && Array.isArray(event.contentChanges) && event.contentChanges.length > 0
        ? event.contentChanges.map((c) => ({
            range: {
              start: { line: c.range.start.line, character: c.range.start.character },
              end: { line: c.range.end.line, character: c.range.end.character },
            },
            text: c.text,
          }))
        : [{ text: doc.getText() }];
    activeClient.notify("textDocument/didChange", {
      textDocument: {
        uri: doc.uri.toString(),
        version: doc.version,
      },
      contentChanges,
    });
  }

  const lastSavedAt = new Map();

  function sendDidSave(doc) {
    if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return;
    const uriStr = doc.uri.toString();
    lastSavedAt.set(uriStr, Date.now());
    inlayHintCache.delete(uriStr);
    resolvedHintCache.clear();
    activeClient.notify("textDocument/didSave", {
      textDocument: { uri: uriStr },
      text: doc.getText(),
    });
  }

  function sendDidClose(doc) {
    if (!isDenimFile(doc)) return;
    collection.delete(doc.uri);
    inlayHintCache.delete(doc.uri.toString());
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
    const workspaceFolders = (vscode.workspace.workspaceFolders || []).map((f) => ({
      uri: f.uri.toString(),
      name: f.name,
    }));
    const client = new LspClient({
      bin: lspBin,
      denimPath: denimBin,
      workspaceFolders,
      autoRestart: true,
      onNotification(method, params) {
        if (method === "textDocument/publishDiagnostics" && params && params.uri) {
          const uri = vscode.Uri.parse(params.uri);
          if (typeof params.version === "number") {
            const openDoc = vscode.workspace.textDocuments.find(
              (d) => d.uri.toString() === params.uri
            );
            if (openDoc && openDoc.version > params.version) {
              return;
            }
          }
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
      } else if (
        (resolved.source === "cache" || resolved.source === "cache-fallback") &&
        getSettings().autoUpdateLsp
      ) {
        checkAndUpdateLspBinary({
          storageDir,
          extensionVersion,
          onLog(line) {
            output.appendLine(line);
          },
        }).then((upd) => {
          if (upd && upd.status === "updated" && gen === startGeneration) {
            vscode.window
              .showInformationMessage(
                `Updated denim-lsp (${upd.previousVersion} → ${upd.latestVersion}).`,
                "Restart Server"
              )
              .then((choice) => {
                if (choice === "Restart Server") {
                  startServer();
                }
              });
          }
        });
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
      async provideDocumentFormattingEdits(doc, options, token) {
        if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
        try {
          const edits = await activeClient.request(
            "textDocument/formatting",
            {
              textDocument: { uri: doc.uri.toString() },
              options: {
                tabSize: options.tabSize,
                insertSpaces: options.insertSpaces,
              },
            },
            15000,
            token
          );
          if (!Array.isArray(edits)) return [];
          return edits.map(
            (e) => new vscode.TextEdit(toRange(e.range), e.newText || "")
          );
        } catch (err) {
          if (activeClient && activeClient.ready && !isCancelledError(err)) {
            output.appendLine(`[denim-lsp] formatting failed: ${err.message}`);
          }
          return [];
        }
      },
    }
  );

  const rangeFormattingProvider = vscode.languages.registerDocumentRangeFormattingEditProvider(
    LANG_ID,
    {
      async provideDocumentRangeFormattingEdits(doc, range, options, token) {
        if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
        try {
          const edits = await activeClient.request(
            "textDocument/rangeFormatting",
            {
              textDocument: { uri: doc.uri.toString() },
              range: {
                start: { line: range.start.line, character: range.start.character },
                end: { line: range.end.line, character: range.end.character },
              },
              options: {
                tabSize: options.tabSize,
                insertSpaces: options.insertSpaces,
              },
            },
            15000,
            token
          );
          if (!Array.isArray(edits)) return [];
          return edits.map(
            (e) => new vscode.TextEdit(toRange(e.range), e.newText || "")
          );
        } catch (err) {
          if (activeClient && activeClient.ready && !isCancelledError(err)) {
            output.appendLine(`[denim-lsp] rangeFormatting failed: ${err.message}`);
          }
          return [];
        }
      },
    }
  );

  const onTypeFormattingProvider = vscode.languages.registerOnTypeFormattingEditProvider(
    LANG_ID,
    {
      async provideOnTypeFormattingEdits(doc, position, ch, options, token) {
        if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
        try {
          const edits = await activeClient.request(
            "textDocument/onTypeFormatting",
            {
              textDocument: { uri: doc.uri.toString() },
              position: { line: position.line, character: position.character },
              ch,
              options: {
                tabSize: options.tabSize,
                insertSpaces: options.insertSpaces,
              },
            },
            15000,
            token
          );
          if (!Array.isArray(edits)) return [];
          return edits.map(
            (e) => new vscode.TextEdit(toRange(e.range), e.newText || "")
          );
        } catch (err) {
          if (activeClient && activeClient.ready && !isCancelledError(err)) {
            output.appendLine(`[denim-lsp] onTypeFormatting failed: ${err.message}`);
          }
          return [];
        }
      },
    },
    "\n",
    "}"
  );

  const symbolProvider = vscode.languages.registerDocumentSymbolProvider(LANG_ID, {
    async provideDocumentSymbols(doc, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
      try {
        const syms = await activeClient.request(
          "textDocument/documentSymbol",
          {
            textDocument: { uri: doc.uri.toString() },
          },
          15000,
          token
        );
        if (!Array.isArray(syms)) return [];
        return syms.map(toDocumentSymbol);
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] documentSymbol failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  const documentLinkProvider = vscode.languages.registerDocumentLinkProvider(LANG_ID, {
    async provideDocumentLinks(doc, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
      try {
        const res = await activeClient.request(
          "textDocument/documentLink",
          {
            textDocument: { uri: doc.uri.toString() },
          },
          15000,
          token
        );
        if (!Array.isArray(res)) return [];
        const links = [];
        for (const item of res) {
          if (!item || !item.range || !item.target) continue;
          const link = new vscode.DocumentLink(toRange(item.range), vscode.Uri.parse(item.target));
          if (item.tooltip) link.tooltip = item.tooltip;
          links.push(link);
        }
        return links;
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] documentLink failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  const declarationProvider = vscode.languages.registerDeclarationProvider(LANG_ID, {
    async provideDeclaration(doc, position, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return null;
      try {
        const res = await activeClient.request(
          "textDocument/declaration",
          {
            textDocument: { uri: doc.uri.toString() },
            position: { line: position.line, character: position.character },
          },
          15000,
          token
        );
        if (Array.isArray(res)) {
          return res.map(toLocation).filter(Boolean);
        }
        return toLocation(res);
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] declaration failed: ${err.message}`);
        }
        return null;
      }
    },
  });

  const definitionProvider = vscode.languages.registerDefinitionProvider(LANG_ID, {
    async provideDefinition(doc, position, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return null;
      try {
        const res = await activeClient.request(
          "textDocument/definition",
          {
            textDocument: { uri: doc.uri.toString() },
            position: { line: position.line, character: position.character },
          },
          15000,
          token
        );
        if (Array.isArray(res)) {
          return res.map(toLocation).filter(Boolean);
        }
        return toLocation(res);
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] definition failed: ${err.message}`);
        }
        return null;
      }
    },
  });

  const typeDefinitionProvider = vscode.languages.registerTypeDefinitionProvider(LANG_ID, {
    async provideTypeDefinition(doc, position, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return null;
      try {
        const res = await activeClient.request(
          "textDocument/typeDefinition",
          {
            textDocument: { uri: doc.uri.toString() },
            position: { line: position.line, character: position.character },
          },
          15000,
          token
        );
        if (Array.isArray(res)) {
          return res.map(toLocation).filter(Boolean);
        }
        return toLocation(res);
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] typeDefinition failed: ${err.message}`);
        }
        return null;
      }
    },
  });

  const implementationProvider = vscode.languages.registerImplementationProvider(LANG_ID, {
    async provideImplementation(doc, position, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
      try {
        const res = await activeClient.request(
          "textDocument/implementation",
          {
            textDocument: { uri: doc.uri.toString() },
            position: { line: position.line, character: position.character },
          },
          15000,
          token
        );
        if (!Array.isArray(res)) return toLocation(res) ? [toLocation(res)] : [];
        return res.map(toLocation).filter(Boolean);
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] implementation failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  const referenceProvider = vscode.languages.registerReferenceProvider(LANG_ID, {
    async provideReferences(doc, position, ctx, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
      try {
        const res = await activeClient.request(
          "textDocument/references",
          {
            textDocument: { uri: doc.uri.toString() },
            position: { line: position.line, character: position.character },
            context: { includeDeclaration: Boolean(ctx && ctx.includeDeclaration) },
          },
          30000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res.map(toLocation).filter(Boolean);
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] references failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  const renameProvider = vscode.languages.registerRenameProvider(LANG_ID, {
    async prepareRename(doc, position, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) {
        throw new Error("Denim language server is not ready.");
      }
      const res = await activeClient.request(
        "textDocument/prepareRename",
        {
          textDocument: { uri: doc.uri.toString() },
          position: { line: position.line, character: position.character },
        },
        15000,
        token
      );
      if (!res || !res.range) {
        throw new Error("Cannot rename this symbol.");
      }
      return {
        range: toRange(res.range),
        placeholder: res.placeholder || "",
      };
    },
    async provideRenameEdits(doc, position, newName, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return null;
      const res = await activeClient.request(
        "textDocument/rename",
        {
          textDocument: { uri: doc.uri.toString() },
          position: { line: position.line, character: position.character },
          newName,
        },
        30000,
        token
      );
      return toWorkspaceEdit(res);
    },
  });

  const highlightProvider = vscode.languages.registerDocumentHighlightProvider(LANG_ID, {
    async provideDocumentHighlights(doc, position, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
      try {
        const res = await activeClient.request(
          "textDocument/documentHighlight",
          {
            textDocument: { uri: doc.uri.toString() },
            position: { line: position.line, character: position.character },
          },
          10000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res.map((h) => {
          const kind =
            h.kind === 3
              ? vscode.DocumentHighlightKind.Write
              : h.kind === 2
              ? vscode.DocumentHighlightKind.Read
              : vscode.DocumentHighlightKind.Text;
          return new vscode.DocumentHighlight(toRange(h.range), kind);
        });
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] documentHighlight failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  const foldingRangeProvider = vscode.languages.registerFoldingRangeProvider(LANG_ID, {
    async provideFoldingRanges(doc, _ctx, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
      try {
        const res = await activeClient.request(
          "textDocument/foldingRange",
          {
            textDocument: { uri: doc.uri.toString() },
          },
          10000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res.map((r) => {
          const kind =
            r.kind === "comment"
              ? vscode.FoldingRangeKind.Comment
              : r.kind === "imports"
              ? vscode.FoldingRangeKind.Imports
              : r.kind === "region"
              ? vscode.FoldingRangeKind.Region
              : undefined;
          return new vscode.FoldingRange(r.startLine, r.endLine, kind);
        });
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] foldingRange failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  const selectionRangeProvider = vscode.languages.registerSelectionRangeProvider(LANG_ID, {
    async provideSelectionRanges(doc, positions, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
      try {
        const res = await activeClient.request(
          "textDocument/selectionRange",
          {
            textDocument: { uri: doc.uri.toString() },
            positions: positions.map((p) => ({ line: p.line, character: p.character })),
          },
          10000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res.map(toSelectionRange).filter(Boolean);
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] selectionRange failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  const signatureHelpProvider = vscode.languages.registerSignatureHelpProvider(
    LANG_ID,
    {
      async provideSignatureHelp(doc, position, token) {
        if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return null;
        try {
          const res = await activeClient.request(
            "textDocument/signatureHelp",
            {
              textDocument: { uri: doc.uri.toString() },
              position: { line: position.line, character: position.character },
            },
            15000,
            token
          );
          if (!res || !Array.isArray(res.signatures) || res.signatures.length === 0) {
            return null;
          }
          const help = new vscode.SignatureHelp();
          help.activeSignature = res.activeSignature || 0;
          help.activeParameter = res.activeParameter || 0;
          help.signatures = res.signatures.map((s) => {
            const docText =
              s.documentation && typeof s.documentation === "object"
                ? new vscode.MarkdownString(s.documentation.value || "")
                : s.documentation || undefined;
            const info = new vscode.SignatureInformation(s.label || "", docText);
            if (Array.isArray(s.parameters)) {
              info.parameters = s.parameters.map(
                (p) => new vscode.ParameterInformation(p.label || "")
              );
            }
            return info;
          });
          return help;
        } catch (err) {
          if (activeClient && activeClient.ready) {
            output.appendLine(`[denim-lsp] signatureHelp failed: ${err.message}`);
          }
          return null;
        }
      },
    },
    "(",
    ","
  );

const SEMANTIC_TOKEN_LEGEND = new vscode.SemanticTokensLegend(
  [
    "namespace",
    "type",
    "struct",
    "enum",
    "interface",
    "enumMember",
    "function",
    "method",
    "property",
    "parameter",
    "variable",
  ],
  ["declaration", "readonly", "modification", "defaultLibrary", "static"]
);

const workspaceSymbolProvider = vscode.languages.registerWorkspaceSymbolProvider({
    async provideWorkspaceSymbols(query, token) {
      if (!activeClient || !activeClient.ready) return [];
      try {
        const res = await activeClient.request(
          "workspace/symbol",
          { query: query || "" },
          15000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res
          .filter((s) => s && s.location && s.location.uri && s.location.range)
          .map(
            (s) =>
              new vscode.SymbolInformation(
                s.name || "",
                toSymbolKind(s.kind),
                s.containerName || "",
                toLocation(s.location)
              )
          );
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] workspace/symbol failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  const codeActionProvider = vscode.languages.registerCodeActionsProvider(
    LANG_ID,
    {
      async provideCodeActions(doc, range, ctx, token) {
        if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
        const only = ctx.only ? [ctx.only.value] : undefined;
        try {
          const actions = await activeClient.request(
            "textDocument/codeAction",
            {
              textDocument: { uri: doc.uri.toString() },
              range: {
                start: { line: range.start.line, character: range.start.character },
                end: { line: range.end.line, character: range.end.character },
              },
              context: only ? { diagnostics: [], only } : { diagnostics: [] },
            },
            15000,
            token
          );
          if (!Array.isArray(actions)) return [];
          return actions.map((a) => {
            const kind =
              typeof a.kind === "string" && a.kind.length > 0
                ? new vscode.CodeActionKind(a.kind)
                : vscode.CodeActionKind.QuickFix;
            const action = new vscode.CodeAction(a.title || "Fix", kind);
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
          if (activeClient && activeClient.ready && !isCancelledError(err)) {
            output.appendLine(`[denim-lsp] codeAction failed: ${err.message}`);
          }
          return [];
        }
      },
    },
    {
      providedCodeActionKinds: [
        vscode.CodeActionKind.QuickFix,
        vscode.CodeActionKind.RefactorRewrite,
        vscode.CodeActionKind.RefactorExtract,
        vscode.CodeActionKind.SourceOrganizeImports,
      ],
    }
  );

  const hoverProvider = vscode.languages.registerHoverProvider(LANG_ID, {
    async provideHover(doc, position, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return null;
      try {
        const res = await activeClient.request(
          "textDocument/hover",
          {
            textDocument: { uri: doc.uri.toString() },
            position: { line: position.line, character: position.character },
          },
          10000,
          token
        );
        if (!res || !res.contents) return null;
        const value =
          typeof res.contents === "string"
            ? res.contents
            : res.contents.value || "";
        if (!value) return null;
        return new vscode.Hover(new vscode.MarkdownString(value));
      } catch (err) {
        if (activeClient && activeClient.ready && !isCancelledError(err)) {
          output.appendLine(`[denim-lsp] hover failed: ${err.message}`);
        }
        return null;
      }
    },
  });

  const completionProvider = vscode.languages.registerCompletionItemProvider(
    LANG_ID,
    {
      async provideCompletionItems(doc, position, token) {
        if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
        try {
          const items = await activeClient.request(
            "textDocument/completion",
            {
              textDocument: { uri: doc.uri.toString() },
              position: { line: position.line, character: position.character },
            },
            10000,
            token
          );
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
            // Auto-import: the `use` line added when the item is accepted.
            if (entry.additionalTextEdits) {
              item.additionalTextEdits = entry.additionalTextEdits.map((e) =>
                vscode.TextEdit.replace(toRange(e.range), e.newText)
              );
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
            item._lspEntry = entry;
            return item;
          });
        } catch (err) {
          if (activeClient && activeClient.ready && !isCancelledError(err)) {
            output.appendLine(`[denim-lsp] completion failed: ${err.message}`);
          }
          return [];
        }
      },
      async resolveCompletionItem(item, token) {
        if (!activeClient || !activeClient.ready || !item || !item._lspEntry) return item;
        if (item.documentation) return item;
        try {
          const resolved = await activeClient.request(
            "completionItem/resolve",
            item._lspEntry,
            5000,
            token
          );
          if (resolved && resolved.detail && !item.detail) {
            item.detail = resolved.detail;
          }
          if (resolved && resolved.documentation) {
            const docVal =
              typeof resolved.documentation === "string"
                ? resolved.documentation
                : resolved.documentation.value || "";
            if (docVal) {
              item.documentation = new vscode.MarkdownString(docVal);
            }
          }
        } catch (err) {
          if (activeClient && activeClient.ready && !isCancelledError(err)) {
            output.appendLine(`[denim-lsp] completionItem/resolve failed: ${err.message}`);
          }
        }
        return item;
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

  const semanticTokensProvider = vscode.languages.registerDocumentSemanticTokensProvider(
    LANG_ID,
    {
      async provideDocumentSemanticTokens(doc, token) {
        if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return null;
        try {
          const res = await activeClient.request(
            "textDocument/semanticTokens/full",
            {
              textDocument: { uri: doc.uri.toString() },
            },
            10000,
            token
          );
          if (!res || !Array.isArray(res.data)) return null;
          return new vscode.SemanticTokens(new Uint32Array(res.data));
        } catch (err) {
          if (activeClient && activeClient.ready) {
            output.appendLine(`[denim-lsp] semanticTokens failed: ${err.message}`);
          }
          return null;
        }
      },
    },
    SEMANTIC_TOKEN_LEGEND
  );

  const CHUNK_LINES = 150;
  const inlayHintEmitter = new vscode.EventEmitter();
  // uri -> { version, chunks: Map<number, Array<object>>, inFlight: Map<number, Promise<void>> }
  const inlayHintCache = new Map();

  function getDocHintState(doc) {
    const uriStr = doc.uri.toString();
    let state = inlayHintCache.get(uriStr);
    if (!state || state.version !== doc.version) {
      state = { version: doc.version, chunks: new Map(), inFlight: new Map() };
      inlayHintCache.set(uriStr, state);
    }
    return state;
  }

  const PRIMITIVE_TYPE_LABELS = new Set([
    ": int",
    ": i8",
    ": i16",
    ": i32",
    ": i64",
    ": u8",
    ": u16",
    ": u32",
    ": u64",
    ": w8",
    ": w16",
    ": w32",
    ": w64",
    ": f32",
    ": f64",
    ": bool",
    ": string",
    ": void",
    ": never",
  ]);

  function isCalmSkippableBinding(doc, line, label) {
    if (PRIMITIVE_TYPE_LABELS.has(label)) {
      return true;
    }
    if (line < 0 || line >= doc.lineCount) return false;
    const text = doc.lineAt(line).text;
    const eqIdx = text.indexOf(":=");
    if (eqIdx < 0) return false;
    const rhs = text.slice(eqIdx + 2).trim();
    const typeOnly = label.startsWith(": ") ? label.slice(2).trim() : label.trim();
    const dotIdx = typeOnly.lastIndexOf(".");
    const shortType = dotIdx >= 0 ? typeOnly.slice(dotIdx + 1) : typeOnly;
    // Skip redundant hints when the RHS already explicitly names the type
    // (e.g. `Action.Help`, `Counter{...}`, `cli.Parser.new(...)`).
    if (
      rhs.startsWith(`${typeOnly}.`) ||
      rhs.startsWith(`${typeOnly}{`) ||
      rhs.startsWith(`${shortType}.`) ||
      rhs.startsWith(`${shortType}{`)
    ) {
      return true;
    }
    return false;
  }

  const resolvedHintCache = new Map(); // `${uri}|${type}` -> { tooltip, location }

  function buildInlayHintsForRange(doc, state, range, mode, showChecks, showParams, maxLen) {
    const startChunk = Math.floor(range.start.line / CHUNK_LINES);
    const endChunk = Math.floor(range.end.line / CHUNK_LINES);
    const out = [];
    for (let c = startChunk; c <= endChunk; c++) {
      const rawList = state.chunks.get(c);
      if (!rawList) continue;
      for (const h of rawList) {
        if (!h || !h.position || !h.label) continue;
        const line = h.position.line;
        if (line < range.start.line || line > range.end.line) continue;

        const isTypeHint =
          h.data === "type" || (h.data && typeof h.data === "object" && h.data.kind === "type");
        if (isTypeHint) {
          if (mode === "off") continue;
          const rawLabel = String(h.label);
          if (mode === "minimal") {
            if (rawLabel.length > maxLen + 2) continue;
            if (isCalmSkippableBinding(doc, line, rawLabel)) continue;
          }
          const pos = new vscode.Position(line, h.position.character);
          const typeText = rawLabel.startsWith(": ") ? rawLabel.slice(2) : rawLabel;
          const typePart = new vscode.InlayHintLabelPart(typeText);
          const parts = rawLabel.startsWith(": ")
            ? [new vscode.InlayHintLabelPart(": "), typePart]
            : [typePart];
          const hint = new vscode.InlayHint(pos, parts, vscode.InlayHintKind.Type);
          hint.paddingLeft = false;
          hint.paddingRight = false;
          if (h.data && typeof h.data === "object") {
            hint._denimResolveData = h.data;
            hint._denimTypePart = typePart;
          }
          out.push(hint);
        } else if (h.data === "param") {
          if (!showParams) continue;
          const pos = new vscode.Position(line, h.position.character);
          const hint = new vscode.InlayHint(pos, String(h.label), vscode.InlayHintKind.Parameter);
          hint.paddingLeft = false;
          hint.paddingRight = true;
          out.push(hint);
        } else if (h.data === "check") {
          if (!showChecks) continue;
          // The server sends the final text; older servers' `runtime: ...` labels show as they are.
          const pos = new vscode.Position(line, h.position.character);
          const hint = new vscode.InlayHint(pos, String(h.label), vscode.InlayHintKind.Parameter);
          hint.paddingLeft = true;
          hint.paddingRight = false;
          if (h.tooltip) {
            const tipVal =
              typeof h.tooltip === "string" ? h.tooltip : h.tooltip.value || "";
            if (tipVal) {
              hint.tooltip = new vscode.MarkdownString(tipVal);
            }
          }
          out.push(hint);
        }
      }
    }
    return out;
  }

  function fetchChunk(doc, state, chunkIdx) {
    if (state.chunks.has(chunkIdx)) return Promise.resolve();
    const existing = state.inFlight.get(chunkIdx);
    if (existing) return existing;

    const uriStr = doc.uri.toString();
    const cStart = chunkIdx * CHUNK_LINES;
    const cEnd = Math.min(doc.lineCount - 1, cStart + CHUNK_LINES - 1);
    const p = activeClient
      .request(
        "textDocument/inlayHint",
        {
          textDocument: { uri: uriStr },
          range: {
            start: { line: cStart, character: 0 },
            end: { line: Math.max(cStart, cEnd), character: 10000 },
          },
        },
        20000
      )
      .then((res) => {
        if (Array.isArray(res)) {
          state.chunks.set(chunkIdx, res);
        }
      })
      .catch((err) => {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] inlayHint chunk ${chunkIdx} failed: ${err.message}`);
        }
      })
      .finally(() => {
        state.inFlight.delete(chunkIdx);
      });
    state.inFlight.set(chunkIdx, p);
    return p;
  }

  const inlayHintsProvider = vscode.languages.registerInlayHintsProvider(LANG_ID, {
    onDidChangeInlayHints: inlayHintEmitter.event,
    provideInlayHints(doc, range, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return undefined;
      const cfg = vscode.workspace.getConfiguration(SETTING_SECTION);
      const rawTypes = cfg.get("inlayHints.types", "minimal");
      const mode =
        rawTypes === false || rawTypes === "off"
          ? "off"
          : rawTypes === "all"
          ? "all"
          : "minimal";
      const showChecks = cfg.get("inlayHints.runtimeChecks", true);
      const showParams = cfg.get("inlayHints.parameters", true);
      const maxLen = cfg.get("inlayHints.maxLength", 48);
      if (mode === "off" && !showChecks && !showParams) return [];

      const state = getDocHintState(doc);
      const startChunk = Math.floor(range.start.line / CHUNK_LINES);
      const endChunk = Math.floor(range.end.line / CHUNK_LINES);

      const missing = [];
      for (let c = startChunk; c <= endChunk; c++) {
        if (!state.chunks.has(c)) {
          missing.push(c);
        }
      }

      // Fast synchronous path: zero Promise overhead, zero scroll flicker.
      if (missing.length === 0) {
        return buildInlayHintsForRange(doc, state, range, mode, showChecks, showParams, maxLen);
      }

      const fetchPromise = Promise.all(missing.map((c) => fetchChunk(doc, state, c))).then(() => {
        if (token && token.isCancellationRequested) return undefined;
        return buildInlayHintsForRange(doc, state, range, mode, showChecks, showParams, maxLen);
      });
      if (!token || typeof token.onCancellationRequested !== "function") {
        return fetchPromise;
      }
      return new Promise((resolve) => {
        const sub = token.onCancellationRequested(() => {
          sub.dispose();
          resolve(undefined);
        });
        fetchPromise.then(
          (val) => {
            sub.dispose();
            resolve(val);
          },
          () => {
            sub.dispose();
            resolve(undefined);
          }
        );
      });
    },
    async resolveInlayHint(hint, token) {
      if (!hint || !hint._denimResolveData || !activeClient || !activeClient.ready) {
        return hint;
      }
      const data = hint._denimResolveData;
      const cacheKey = `${data.uri}|${data.type}`;
      let resolved = resolvedHintCache.get(cacheKey);
      if (!resolved) {
        try {
          const res = await activeClient.request(
            "inlayHint/resolve",
            { data },
            10000,
            token
          );
          if (res && typeof res === "object") {
            const tipVal =
              res.tooltip && typeof res.tooltip === "object"
                ? res.tooltip.value || ""
                : typeof res.tooltip === "string"
                ? res.tooltip
                : "";
            resolved = {
              tooltip: tipVal ? new vscode.MarkdownString(tipVal) : undefined,
              location: res.location ? toLocation(res.location) : undefined,
            };
            resolvedHintCache.set(cacheKey, resolved);
          }
        } catch (err) {
          if (activeClient && activeClient.ready) {
            output.appendLine(`[denim-lsp] inlayHint/resolve failed: ${err.message}`);
          }
          return hint;
        }
      }
      const clickable = vscode.workspace
        .getConfiguration(SETTING_SECTION)
        .get("inlayHints.clickable", false);
      if (resolved && hint._denimTypePart) {
        if (clickable && resolved.location) {
          hint._denimTypePart.location = resolved.location;
        } else if (resolved.tooltip) {
          hint._denimTypePart.tooltip = resolved.tooltip;
        }
      }
      return hint;
    },
  });

  const codeLensEmitter = new vscode.EventEmitter();
  const codeLensProvider = vscode.languages.registerCodeLensProvider(LANG_ID, {
    onDidChangeCodeLenses: codeLensEmitter.event,
    async provideCodeLenses(doc, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
      const cfg = vscode.workspace.getConfiguration(SETTING_SECTION);
      if (!cfg.get("codeLens.enabled", true)) return [];
      try {
        const res = await activeClient.request(
          "textDocument/codeLens",
          {
            textDocument: { uri: doc.uri.toString() },
          },
          10000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res
          .filter((l) => l && l.range && l.command)
          .map(
            (l) =>
              new vscode.CodeLens(toRange(l.range), {
                title: l.command.title || "Run",
                command: l.command.command,
                arguments: l.command.arguments || [],
              })
          );
      } catch (err) {
        if (activeClient && activeClient.ready) {
          output.appendLine(`[denim-lsp] codeLens failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  function formatShellArg(arg) {
    const s = String(arg);
    if (/^[a-zA-Z0-9._~\/:@%+=,-]+$/.test(s)) {
      return s;
    }
    return `'${s.replace(/'/g, "'\\''")}'`;
  }

  function displayPathForTerminal(filePath) {
    const folders = vscode.workspace.workspaceFolders;
    if (folders && folders.length > 0) {
      const root = folders[0].uri.fsPath;
      const rel = path.relative(root, filePath);
      if (rel && !rel.startsWith("..") && !path.isAbsolute(rel)) {
        return rel;
      }
    }
    if (process.platform !== "win32") {
      const home = os.homedir();
      if (home && filePath.startsWith(home + path.sep)) {
        const rest = filePath.slice(home.length + 1);
        if (/^[a-zA-Z0-9._\/:@%+=,-]+$/.test(rest)) {
          return `~/${rest}`;
        }
      }
    }
    return filePath;
  }

  function runInDenimTerminal(subcommand, filePath) {
    const cfg = vscode.workspace.getConfiguration(SETTING_SECTION);
    const rawPath = (cfg.get("path") || "").trim();
    const binForShell = !rawPath || rawPath === "denim" ? "denim" : rawPath;
    const targetArg = displayPathForTerminal(filePath);
    const cmdLine = [binForShell, subcommand, targetArg].map(formatShellArg).join(" ");
    let term = vscode.window.terminals.find((t) => t.name === "Denim");
    if (!term) {
      term = vscode.window.createTerminal("Denim");
    }
    term.show(true);
    term.sendText(cmdLine, true);
  }

  const runFileCmd = vscode.commands.registerCommand(
    `${SETTING_SECTION}.runFile`,
    (filePath) => {
      const target =
        filePath ||
        (vscode.window.activeTextEditor &&
          vscode.window.activeTextEditor.document.uri.fsPath);
      if (target) {
        runInDenimTerminal("run", target);
      }
    }
  );

  const runTestCmd = vscode.commands.registerCommand(
    `${SETTING_SECTION}.runTest`,
    (filePath) => {
      const target =
        filePath ||
        (vscode.window.activeTextEditor &&
          vscode.window.activeTextEditor.document.uri.fsPath);
      if (target) {
        runInDenimTerminal("test", target);
      }
    }
  );

  const reloadWorkspaceCmd = vscode.commands.registerCommand(
    `${SETTING_SECTION}.reloadWorkspace`,
    async () => {
      inlayHintCache.clear();
      resolvedHintCache.clear();
      await startServer();
      vscode.window.showInformationMessage("Denim language server reloaded.");
    }
  );

  const statusBarItem = vscode.window.createStatusBarItem(
    vscode.StatusBarAlignment.Left,
    10
  );
  statusBarItem.text = "$(code) Denim";
  statusBarItem.tooltip = "Denim Language Server Status";
  statusBarItem.command = `${SETTING_SECTION}.serverStatus`;
  statusBarItem.show();

  const serverStatusCmd = vscode.commands.registerCommand(
    `${SETTING_SECTION}.serverStatus`,
    async () => {
      const state = activeClient && activeClient.ready ? "running" : "stopped";
      const openCount = vscode.workspace.textDocuments.filter(isDenimFile).length;
      const choice = await vscode.window.showInformationMessage(
        `Denim LSP (${extensionVersion}): ${state} — ${openCount} open .den file(s).`,
        "Reload Workspace",
        "Show Output"
      );
      if (choice === "Reload Workspace") {
        await vscode.commands.executeCommand(`${SETTING_SECTION}.reloadWorkspace`);
      } else if (choice === "Show Output") {
        output.show(true);
      }
    }
  );

  function toCallHierarchyItem(it) {
    return new vscode.CallHierarchyItem(
      toSymbolKind(it.kind),
      it.name || "",
      it.detail || "",
      vscode.Uri.parse(it.uri),
      toRange(it.range),
      toRange(it.selectionRange || it.range)
    );
  }

  function fromHierarchyItem(item) {
    return {
      name: item.name,
      kind: 12,
      uri: item.uri.toString(),
      range: {
        start: { line: item.range.start.line, character: item.range.start.character },
        end: { line: item.range.end.line, character: item.range.end.character },
      },
      selectionRange: {
        start: { line: item.selectionRange.start.line, character: item.selectionRange.start.character },
        end: { line: item.selectionRange.end.line, character: item.selectionRange.end.character },
      },
    };
  }

  const callHierarchyProvider = vscode.languages.registerCallHierarchyProvider(LANG_ID, {
    async prepareCallHierarchy(doc, position, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
      try {
        const res = await activeClient.request(
          "textDocument/prepareCallHierarchy",
          {
            textDocument: { uri: doc.uri.toString() },
            position: { line: position.line, character: position.character },
          },
          15000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res.map(toCallHierarchyItem);
      } catch (err) {
        if (activeClient && activeClient.ready && !isCancelledError(err)) {
          output.appendLine(`[denim-lsp] prepareCallHierarchy failed: ${err.message}`);
        }
        return [];
      }
    },
    async provideCallHierarchyIncomingCalls(item, token) {
      if (!activeClient || !activeClient.ready) return [];
      try {
        const res = await activeClient.request(
          "callHierarchy/incomingCalls",
          { item: fromHierarchyItem(item) },
          15000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res.map(
          (entry) =>
            new vscode.CallHierarchyIncomingCall(
              toCallHierarchyItem(entry.from),
              (entry.fromRanges || []).map(toRange)
            )
        );
      } catch (err) {
        if (activeClient && activeClient.ready && !isCancelledError(err)) {
          output.appendLine(`[denim-lsp] incomingCalls failed: ${err.message}`);
        }
        return [];
      }
    },
    async provideCallHierarchyOutgoingCalls(item, token) {
      if (!activeClient || !activeClient.ready) return [];
      try {
        const res = await activeClient.request(
          "callHierarchy/outgoingCalls",
          { item: fromHierarchyItem(item) },
          15000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res.map(
          (entry) =>
            new vscode.CallHierarchyOutgoingCall(
              toCallHierarchyItem(entry.to),
              (entry.fromRanges || []).map(toRange)
            )
        );
      } catch (err) {
        if (activeClient && activeClient.ready && !isCancelledError(err)) {
          output.appendLine(`[denim-lsp] outgoingCalls failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  function toTypeHierarchyItem(it) {
    return new vscode.TypeHierarchyItem(
      toSymbolKind(it.kind),
      it.name || "",
      it.detail || "",
      vscode.Uri.parse(it.uri),
      toRange(it.range),
      toRange(it.selectionRange || it.range)
    );
  }

  const typeHierarchyProvider = vscode.languages.registerTypeHierarchyProvider(LANG_ID, {
    async prepareTypeHierarchy(doc, position, token) {
      if (!activeClient || !activeClient.ready || !isDenimFile(doc)) return [];
      try {
        const res = await activeClient.request(
          "textDocument/prepareTypeHierarchy",
          {
            textDocument: { uri: doc.uri.toString() },
            position: { line: position.line, character: position.character },
          },
          15000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res.map(toTypeHierarchyItem);
      } catch (err) {
        if (activeClient && activeClient.ready && !isCancelledError(err)) {
          output.appendLine(`[denim-lsp] prepareTypeHierarchy failed: ${err.message}`);
        }
        return [];
      }
    },
    async provideTypeHierarchySupertypes(item, token) {
      if (!activeClient || !activeClient.ready) return [];
      try {
        const res = await activeClient.request(
          "typeHierarchy/supertypes",
          { item: fromHierarchyItem(item) },
          15000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res.map(toTypeHierarchyItem);
      } catch (err) {
        if (activeClient && activeClient.ready && !isCancelledError(err)) {
          output.appendLine(`[denim-lsp] supertypes failed: ${err.message}`);
        }
        return [];
      }
    },
    async provideTypeHierarchySubtypes(item, token) {
      if (!activeClient || !activeClient.ready) return [];
      try {
        const res = await activeClient.request(
          "typeHierarchy/subtypes",
          { item: fromHierarchyItem(item) },
          15000,
          token
        );
        if (!Array.isArray(res)) return [];
        return res.map(toTypeHierarchyItem);
      } catch (err) {
        if (activeClient && activeClient.ready && !isCancelledError(err)) {
          output.appendLine(`[denim-lsp] subtypes failed: ${err.message}`);
        }
        return [];
      }
    },
  });

  const watcher = vscode.workspace.createFileSystemWatcher("**/*.{den,toml}");
  const notifyWatchedChange = (uri, type) => {
    if (!activeClient || !activeClient.ready) return;
    const uriStr = uri.toString();
    if (type === 2) {
      const savedTs = lastSavedAt.get(uriStr);
      if (savedTs && Date.now() - savedTs < 1000) {
        return;
      }
    }
    activeClient.notify("workspace/didChangeWatchedFiles", {
      changes: [{ uri: uriStr, type }],
    });
  };
  watcher.onDidCreate((uri) => notifyWatchedChange(uri, 1));
  watcher.onDidChange((uri) => notifyWatchedChange(uri, 2));
  watcher.onDidDelete((uri) => notifyWatchedChange(uri, 3));

  context.subscriptions.push(
    collection,
    output,
    statusBarItem,
    downloadCmd,
    runFileCmd,
    runTestCmd,
    reloadWorkspaceCmd,
    serverStatusCmd,
    inlayHintEmitter,
    codeLensEmitter,
    watcher,
    formattingProvider,
    rangeFormattingProvider,
    onTypeFormattingProvider,
    symbolProvider,
    documentLinkProvider,
    declarationProvider,
    definitionProvider,
    typeDefinitionProvider,
    implementationProvider,
    referenceProvider,
    renameProvider,
    highlightProvider,
    foldingRangeProvider,
    selectionRangeProvider,
    signatureHelpProvider,
    workspaceSymbolProvider,
    callHierarchyProvider,
    typeHierarchyProvider,
    semanticTokensProvider,
    inlayHintsProvider,
    codeLensProvider,
    codeActionProvider,
    hoverProvider,
    completionProvider,
    vscode.workspace.onDidOpenTextDocument(sendDidOpen),
    vscode.workspace.onDidChangeTextDocument(sendDidChange),
    vscode.workspace.onDidSaveTextDocument(sendDidSave),
    vscode.workspace.onDidCloseTextDocument(sendDidClose),
    vscode.workspace.onDidChangeConfiguration((e) => {
      if (
        e.affectsConfiguration(`${SETTING_SECTION}.inlayHints`)
      ) {
        inlayHintCache.clear();
        resolvedHintCache.clear();
        inlayHintEmitter.fire();
      }
      if (e.affectsConfiguration(`${SETTING_SECTION}.codeLens`)) {
        codeLensEmitter.fire();
      }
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
