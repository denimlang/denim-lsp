# `denim-lsp` Roadmap: From Subprocess Wrapper to `rust-analyzer`-Class LSP

This roadmap charts the path from today's working `denim-lsp` (`0.2.x`) to a fast, resilient, deeply semantic IDE engine on par with `rust-analyzer`—while leaning into Denim's unique strengths (static proof/check facts and explicit `own` move semantics).

---

## Current Baseline (`v0.2.2`)

What works today:
- **Transport & Lifecycle:** JSON-RPC 2.0 over stdio (`Content-Length` framing), `initialize` / `initialized` / `shutdown` / `exit`, full-document sync (`change: 1`).
- **Diagnostics:** Live `publishDiagnostics` from `denim check --json --stdin`, including `relatedInformation`, quick-fix metadata, and prover check status (`proved` vs `runtime`, `known`, `missing`).
- **Editor Features:**
  - `textDocument/formatting` (`denim fmt --stdin`)
  - `textDocument/documentSymbol` (flat outline)
  - `textDocument/codeAction` (compiler `quickfix` edits)
  - `textDocument/hover` (sema signature/doc/package/prover facts + check hover)
  - `textDocument/completion` (`.` trigger, snippet completions)
  - `textDocument/definition` (implemented in `denim-lsp`, **not yet wired into `vscode/extension.js`**)
- **Distribution:** Published on Open VSX (`denimlang.denim`), auto-downloads `denim-lsp` from GitHub Releases with SHA-256 verification, ships light/dark `.den` file icons.

Key architectural constraints today (see also [`lsp/GAPS.md`](lsp/GAPS.md)):
- Every check, hover, completion, definition, and format spawns a fresh `denim` subprocess (high latency on large projects, no cross-request caching).
- Single-threaded blocking stdio loop (no `$/cancelRequest`, no background indexing, no debouncing beyond draining already-buffered frames).
- Unsaved edits in File A are invisible when checking File B (only the active file is piped via `--stdin`).
- `Server.docs` uses linear scan over `[..]OpenDoc` (waiting on `std.map`).

---

## Phase 0 — Immediate Quick Wins & Parity

Low-effort, high-impact fixes on top of the current architecture:

- [x] **Wire `textDocument/definition` in [`vscode/extension.js`](vscode/extension.js):** Registered `vscode.languages.registerDefinitionProvider` alongside all Phase 1 providers.
- [x] **Incremental document sync (`textDocumentSync.change = 2`):** Apply ranged edits in-place (`apply_text_edit` in `lsp/src/bytes.den`) across `contentChanges` while remaining compatible with full-document sync.
- [x] **Readable checks:** hover shows only the innermost check under the cursor, one merged inlay hint per line, and the last checks stay on unchanged lines while the code does not compile.
  - [ ] Move to the `denimlang/json` package once it builds with the current compiler (see [`lsp/GAPS.md`](lsp/GAPS.md)).
  - [x] Guard quick fix, check reasons, exact check ranges and binding types from `check --json`.
- [x] **Stale-request cancellation & diagnostic versioning:**
  - Handle `$/cancelRequest` cleanly (and wire VS Code cancellation tokens in `vscode/lsp_client.js`).
  - Include document `version` in `publishDiagnostics` and ignore stale diagnostics in `vscode/extension.js`.
  - [ ] True time-based `didChange` debouncing + cooperative cancellation of in-flight checks (awaits async I/O / worker threads in Phase 4).
- [x] **`textDocument/didSave` & `workspace/didChangeWatchedFiles`:** Re-check open documents when files or `package.toml` change on disk.
- [x] **Keep `serverInfo.version` in sync with `lsp/package.toml`** (`0.3.0`).
- [x] **Multi-platform Release CI:** Added [`.github/workflows/release.yml`](.github/workflows/release.yml) supporting `v*` tags, manual `workflow_dispatch`, and cross-repo `repository_dispatch` (`denim-release` from `denimlang/denim`) to build `denim-lsp` binaries + `SHA256SUMS`, run the test suite, update GitHub Releases, and publish to Open VSX.
  - [ ] Add `darwin-x64`, `linux-arm64`, `win32-arm64` runners once `denimlang/denim` publishes prebuilt compiler binaries for those targets.
- [x] **Zero-Drift Compiler & Toolchain Sync:**
  - [x] **Dynamic compiler metadata consumer (`denim check --json --meta`):** `denim-lsp` queries `denim check --json --meta` once on `initialize` to ingest newly added `keywords`, `primitiveTypes`, `builtinTypes`, and `builtinFns`, falling back seamlessly to built-in tables on older compilers.
  - [x] **24h background `denim-lsp` auto-updater:** `vscode/lsp_installer.js` checks `/releases/latest` redirect once every 24h in the background (zero GitHub API rate limits), verifies `SHA256SUMS`, swaps the managed binary atomically, and offers a one-click server restart (`denim.autoUpdateLsp`).
  - [x] **Cross-repo rebuild workflow:** `.github/workflows/release.yml` listens for `repository_dispatch` (`denim-release`) from `denimlang/denim`.
  - [ ] **Compiler-side `--meta` emission & release dispatch trigger** in `denimlang/denim` (emit `{ keywords, primitiveTypes, builtinTypes, builtinFns }` from the compiler lexer/prelude + trigger `repository_dispatch` on compiler releases, plus optional TextMate grammar sync script).
  - [ ] **Endgame (`denim lsp`):** Ship `denim-lsp` directly inside the `denim` toolchain / in-process frontend (Phase 4) so drift is impossible by construction.
- [x] **Windows URI/path compatibility audit:** Updated `uri_to_path` / `path_to_uri` in `lsp/src/bytes.den` for Windows drive letters (`file:///C:/...`), backslash normalization, and `.exe` resolution in `vscode/lsp_installer.js`.

---

## Phase 1 — Core Navigation & Refactoring (IDE Table Stakes)

Everything a developer expects when jumping around a real multi-file codebase:

- [x] **Find All References (`textDocument/references`):**
  - Workspace-wide semantic reference search (honoring `includeDeclaration`, pre-filtered by lexed identifier matches and verified via `denim check --definition`).
  - [ ] Distinguish read/write/move kinds once compiler emits semantic reference roles.
- [x] **Go to Type Definition (`textDocument/typeDefinition`):** Jump from a variable/expression directly to its `struct` / `enum` / `concept` declaration via semantic hover type extraction + package/workspace lookup.
- [x] **Go to Implementation (`textDocument/implementation`):**
  - From a `concept` or `struct` / `enum` → all matching `impl Type` / `impl Concept for Type` blocks across the workspace.
- [x] **Go to Declaration (`textDocument/declaration`):** Resolves concept method declarations from concrete `struct`/`enum`/`distinct` methods (preferring explicitly claimed concepts) and method call sites, supports `extern` function declarations, and falls back to semantic definition; wired into `vscode/extension.js`.
- [x] **Semantic Rename (`textDocument/prepareRename` + `textDocument/rename`):**
  - Validates identifier legality and rejects renaming stdlib/external symbols in `prepareRename` and keyword/invalid `newName` in `rename`.
  - Cross-file `WorkspaceEdit` verified semantically via canonical definition matching.
- [x] **Workspace Symbol Search (`workspace/symbol`):** Case-insensitive `Cmd+T` / `Ctrl+T` lookup across cached package `outline` symbols + workspace `.den` file scanner.
- [x] **Hierarchical `DocumentSymbol`:** Nest struct fields (`Field`) and enum variants (`EnumMember`) inside their enclosing `struct`/`enum` ranges, with full signatures in `detail`.
- [x] **Signature Help (`textDocument/signatureHelp`):**
  - Triggers on `(` and `,`, tracks `activeParameter`, queries semantic callee signature via `denim check --hover`, strips leading `self`/`mut self`/`own self` on method calls, and displays doc comments.
- [x] **Document Highlight (`textDocument/documentHighlight`):** Highlight all lexed occurrences of the symbol under cursor in the active file (skipping comments/strings) with `Read` vs `Write` kinds.
- [x] **Smart Selection Range (`textDocument/selectionRange`):** Expanding chain (`ident` → dotted chain → trimmed line → enclosing `()`/`[]`/`{}` inner & outer → full document).
- [x] **Folding Ranges (`textDocument/foldingRange`):** Fold `{ ... }` blocks, consecutive `//` comment blocks, multi-line `/* ... */` comments, and consecutive `use` import blocks.

---

## Phase 2 — Visual Richness (The `rust-analyzer` Feel)

Make Denim code self-documenting at a glance without hovering:

- [x] **Semantic Highlighting (`textDocument/semanticTokens/full`):**
  - Implemented in `denim-lsp` + `vscode/extension.js` for namespaces, types, structs, enums, concepts (`interface`), enum members, functions, methods, properties, parameters, and variables with `declaration`, `readonly`, `modification` (`mut`), `defaultLibrary`, and `static` modifiers.
  - [ ] Add `textDocument/semanticTokens/full/delta` and `textDocument/semanticTokens/range` once backed by the incremental CST engine.
- [x] **Inlay Hints (`textDocument/inlayHint` + `inlayHint/resolve`):**
  - Calm inferred `: Type` hints on compound/user `:=` bindings (synchronous 150-line chunk cache for zero scroll flicker, skipping primitives and redundant RHS in `"minimal"` mode, compact hover cards via `inlayHint/resolve`, opt-in Cmd+Click via `denim.inlayHints.clickable`).
  - **Denim-exclusive Prover Inlay Hints:** Quiet `· <kind>` hints on unproved checks with full Markdown solver tooltips (`known` + `missing` facts), independently toggleable via `denim.inlayHints.types` / `denim.inlayHints.runtimeChecks`.
  - [x] Parameter name inlay hints at call sites (using cached outline/package signatures, skipping arguments matching the parameter name, toggleable via `denim.inlayHints.parameters`).
  - [ ] Chained method return types.
- [x] **Code Lenses (`textDocument/codeLens`):**
  - `▶ Run` above `fn main()` and `▶ Test` above `test "..."` blocks (`denim.runFile` / `denim.runTest` in integrated terminal, toggleable via `denim.codeLens.enabled`).
  - [ ] `N references` / `N implementations` lenses (opt-in once backed by incremental engine).
- [x] **Rich Diagnostics:**
  - [x] Diagnostic `code` + `codeDescription.href` (wired from compiler JSON to LSP + VS Code).
  - [x] Diagnostic `tags`: `Unnecessary` (fade out unused/unreachable warnings) and `Deprecated` (strikethrough) in LSP + VS Code.
  - [x] Pull diagnostics (`textDocument/diagnostic`) alongside push diagnostics.
  - [ ] Multi-file workspace diagnostics on save/background check (`workspace/diagnostic`).
- [x] **Document Links (`textDocument/documentLink`):** Clickable `use` paths (local path dependencies and `std.*` including type-only packages) and `http(s)://` URLs inside line/block comments, wired into `vscode/extension.js`.

---

## Phase 3 — Smart Completions, Assists & Refactorings

Move from "list of names" to genuine coding acceleration:

- [ ] **Intelligent Completion Engine:**
  - [x] **Auto-import completions:** Suggest symbols from `std.*`, attaching `additionalTextEdits` to insert the `use` import automatically.
  - [ ] **Type-expected ranking & filtering:** Rank expressions matching the expected type (return type, argument type, `switch` target) to the top; offer `.Variant` enum completions automatically when the enum type is known.
  - [x] **Postfix completions:** `expr.if`, `expr.switch`, `expr.return`, `expr.own`, `expr.mut`, `expr.for`, `expr.dbg` expanding into full snippets (skipping types and imported package qualifiers).
  - [ ] **Receiver & concept method completion:** Complete methods from inherent `impl`s, implemented concepts, and auto-deref targets; clearly show `self` / `mut self` / `own self`.
  - [ ] **Smart keyword & structural completions:** `fn`, `impl`, `switch` arms, struct literal field completion (including "Fill struct fields" snippet!).
  - [x] **Lazy docs (`completionItem/resolve`):** Resolve symbol detail and doc comments lazily on selection in `denim-lsp` + `vscode/extension.js`.
  - [ ] **Trigger characters:** Expand beyond `.` to cover `:`, ` `, `/`, etc. where contextually appropriate.
- [ ] **Rich Code Actions & Assists (`textDocument/codeAction`):**
  - `quickfix`:
    - [x] All compiler-suggested fixes (mutability, `own` move, missing imports, typo suggestions).
    - [x] **Denim Prover Quick Fixes:** Offer to insert the missing guard (`if i < a.len { ... }`) or precondition so a `runtime` check becomes statically `proved`!
    - [ ] Fill missing `switch` cases (exhaustive match arms).
    - [ ] Implement missing `concept` methods inside a type block.
    - [ ] Add missing struct fields in struct literals.
    - [ ] Remove unused `use` import / prefix unused binding with `_`.
  - `refactor` / `refactor.extract` / `refactor.inline` / `refactor.rewrite`:
    - [x] Extract expression into a local variable (`refactor.extract`).
    - [x] Invert `if` / `else` condition and swap branches (`refactor.rewrite`).
    - [ ] Extract selection into a new `fn` / inline local variable.
    - [ ] Add explicit type annotation / remove redundant type annotation.
    - [ ] Convert `if` chain ↔ `switch`.
    - [ ] Generate constructor / `format` method for a `struct`.
  - [x] `source.organizeImports` (sort `use std.*` before local `use`, deduplicate imports, wired in LSP + VS Code).
  - [ ] `source.fixAll` and lazy resolution (`codeAction/resolve`).
- [x] **Formatting Enhancements:**
  - [x] `textDocument/rangeFormatting` (format only selected lines, wired into `vscode/extension.js`).
  - [x] `textDocument/onTypeFormatting` (continue `///` doc comments on Enter, re-indent closing `}`, wired into `vscode/extension.js`).

---

## Phase 4 — The `rust-analyzer` Architecture Shift (In-Process Incremental Engine)

This is the single biggest leap—the difference between a 200ms–1000ms subprocess wrapper and a <15ms IDE engine that works even while code is half-typed:

- [ ] **Eliminate per-request `denim` subprocesses:**
  - Embed the Denim compiler frontend as an in-process library (or keep a long-lived stateful compiler worker) instead of invoking `denim check --json` on every keystroke, hover, and completion.
- [ ] **Resilient, Lossless Syntax Tree (CST / Green-Red Tree):**
  - Parse broken, incomplete, mid-keystroke code (e.g., `foo.`) without bailing out—preserving exact spans, comments, and whitespace like `rowan`.
  - Recover cleanly inside function bodies so a syntax error in `fn a()` never breaks completions or types in `fn b()`.
- [ ] **Incremental Query Database (Salsa-style Memoization):**
  - Separate **Item Tree / Signatures** (module graph, struct/enum/concept layouts, function signatures) from **Function Bodies** (type inference, borrow/ownership check, prover).
  - **Early cutoff:** Editing inside a function body only re-typechecks that single function—never re-parsing or re-checking the rest of the workspace.
  - Cache stdlib and dependency metadata across requests (and optionally persist warm index on disk).
- [ ] **Virtual File System (VFS) Overlay:**
  - Track all open unsaved buffers in memory and feed the entire overlay to the analyzer so editing a struct in `types.den` immediately updates completions/diagnostics in `main.den` before saving!
- [ ] **Workspace & Package Graph Loader:**
  - Discover workspace roots via `package.toml` / `package.lock`, resolve local path dependencies, external packages, and the Denim stdlib automatically.
  - Support multi-root VS Code workspaces cleanly.
- [ ] **Concurrency & Preemptive Cancellation:**
  - Separate main I/O loop from a worker thread pool (once Denim stdlib gains threads/async I/O).
  - Snapshot-based read queries (MVCC): incoming edits bump a global revision and cooperatively cancel in-flight analysis queries in milliseconds.
- [ ] **Close `lsp/GAPS.md` technical debt:**
  - Replace linear `OpenDoc` list with `Map[string, OpenDoc]`.
  - Replace hand-rolled `lsp/src/json.den` with the official [`denimlang/json`](https://github.com/denimlang/json) package (strict RFC 8259 flat-tape parser + `ObjectIndex`).
  - Replace blocking stdin + buffer-drain hack with real non-blocking/async I/O.

---

## Phase 5 — Power Features & Multi-Editor Ecosystem

Once the incremental engine is humming, unlock power-user features that set the ecosystem apart:

- [x] **Call Hierarchy (`textDocument/prepareCallHierarchy`, `incomingCalls`, `outgoingCalls`):** Explore who calls a function and what it calls across the workspace (wired in `denim-lsp` + `vscode/extension.js`).
- [x] **Type Hierarchy (`textDocument/prepareTypeHierarchy`, `supertypes`, `subtypes`):** Browse claimed concepts and implementing types across the workspace (wired in `denim-lsp` + `vscode/extension.js`).
- [ ] **File Rename Refactoring (`workspace/willRenameFiles`):** Automatically update `use` statements and module declarations when a `.den` file is moved or renamed in the Explorer.
- [ ] **Denim-Specific Inspector Commands (VS Code + custom LSP requests):**
  - **`Denim: Prover Report` / Proof Tree View:** Sidebar view listing all `proved` vs `runtime` checks in the current file or workspace, with one-click jump to unproved checks and full solver fact breakdown.
  - **`Denim: View Syntax Tree` & `Denim: View HIR / Lowered C`:** Live side-by-side virtual document updated as you type (just like `rust-analyzer: View Syntax Tree` / `View MIR`).
  - **`Denim: Inspect Ownership & Moves`:** Visualize where a value is borrowed, mutated, and moved (`own`).
  - [x] **`Denim: Reload Workspace` & `Denim: Server Status`:** Status bar indicator + commands showing server state, extension version, open `.den` file count, output log, and quick workspace reload.
- [ ] **Testing & Debugging Integration:**
  - VS Code native **Testing API** (`vscode.tests`) discovering and running `denim test` cases inline with pass/fail gutters.
  - **Debug Adapter integration** (generate/launch `lldb-dap` / `CodeLLDB` configs with Denim DWARF symbols & pretty-printers for slices/lists/enums).
- [ ] **VS Code Client Upgrade & Multi-Editor Support:**
  - Evaluate adopting `vscode-languageclient` (bundled via esbuild) once capabilities expand past 10+ LSP methods, or keep the lightweight custom client with structured capability dispatch.
  - First-class setup docs & configs for **Neovim** (`nvim-lspconfig` PR), **Helix** (`languages.toml`), **Zed** (Denim Zed extension), **Emacs** (`eglot`/`lsp-mode`), and **Sublime LSP**.
- [ ] **Quality, Performance & Reliability Engineering:**
  - Latency budgets & regression benchmarks: `<15ms` completion/hover, `<50ms` single-file recheck, `<500ms` cold workspace index.
  - Corpus & differential fuzzing on parser + LSP framing (truncated frames, invalid UTF-16 surrogate pairs, random edits mid-token).
  - End-to-end LSP test suite covering every advertised capability across macOS, Linux, and Windows.
  - Graceful panic recovery per request (one buggy query returns an LSP error rather than crashing the entire language server).
