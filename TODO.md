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

- [ ] **Wire `textDocument/definition` in [`vscode/extension.js`](vscode/extension.js):** `denim-lsp` already implements and advertises `definitionProvider: true`, but `extension.js` hasn't registered `vscode.languages.registerDefinitionProvider` yet.
- [ ] **Incremental document sync (`textDocumentSync.change = 2`):** Apply ranged edits in-place instead of shipping the entire file text on every keystroke.
- [ ] **Debouncing & stale-request cancellation:**
  - Debounce `didChange` diagnostics (e.g., 100–150ms) instead of spawning `denim check` on every burst.
  - Implement `$/cancelRequest` so superseded hover/completion/check requests abort immediately.
  - Include document `version` in `publishDiagnostics` so out-of-order responses can never overwrite newer editor state.
- [ ] **`textDocument/didSave` & `workspace/didChangeWatchedFiles`:** Re-check dependents when files or `package.toml` change on disk.
- [ ] **Keep `serverInfo.version` in sync with `lsp/package.toml`** (currently hardcoded `"0.2.0"` in `lsp/src/main.den`).
- [ ] **Multi-platform Release CI:** Add a GitHub Actions workflow in `denimlang/denim-lsp` building and publishing `denim-lsp` binaries + `SHA256SUMS` for:
  - `darwin-arm64`, `darwin-x64`
  - `linux-x64`, `linux-arm64`
  - `win32-x64`, `win32-arm64`
  - Automated Open VSX publish on version tags (`v*`).
- [ ] **Windows compatibility audit:** Verify `path_to_uri` / `uri_to_path` drive letters (`file:///C:/...`), `\r\n` line endings, and `.exe` resolution in `lsp_client.js` and `lsp/src/check.den`.

---

## Phase 1 — Core Navigation & Refactoring (IDE Table Stakes)

Everything a developer expects when jumping around a real multi-file codebase:

- [ ] **Find All References (`textDocument/references`):**
  - Workspace-wide semantic reference search (including optional `includeDeclaration`).
  - Distinguish reads, writes/mutations, and `own` moves.
- [ ] **Go to Type Definition (`textDocument/typeDefinition`):** Jump from a variable/expression directly to its `struct` / `enum` / `concept` declaration.
- [ ] **Go to Implementation (`textDocument/implementation`):**
  - From a `concept` or concept method → all `impl Concept for Type` blocks.
  - From a `struct` / `enum` → all its `impl` blocks.
- [ ] **Go to Declaration (`textDocument/declaration`):** Support FFI/extern or concept method declarations vs concrete implementations.
- [ ] **Semantic Rename (`textDocument/prepareRename` + `textDocument/rename`):**
  - Validate identifier legality and reject renaming stdlib/external symbols in `prepareRename`.
  - Cross-file `WorkspaceEdit` across locals, fields, methods, types, modules, and `use` paths—handling field shorthand and shadowing safely.
- [ ] **Workspace Symbol Search (`workspace/symbol`):** Fuzzy `Cmd+T` / `Ctrl+T` lookup for functions, structs, enums, concepts, constants, and methods across the workspace (and optionally dependencies).
- [ ] **Hierarchical `DocumentSymbol`:** Nest methods inside `impl` blocks, fields inside `struct`s, variants inside `enum`s, and local functions inside outer functions (instead of a flat list).
- [ ] **Signature Help (`textDocument/signatureHelp`):**
  - Trigger on `(` and `,` (and `<` / `[` for generic type arguments).
  - Highlight active parameter, show parameter docs, `mut` / `own` parameter modifiers, and overloads/generic instantiations.
- [ ] **Document Highlight (`textDocument/documentHighlight`):** Highlight all occurrences of the symbol under cursor in the active file with `Read` vs `Write` kinds.
- [ ] **Smart Selection Range (`textDocument/selectionRange`):** AST-aware expand/shrink selection (`ident` → `call` → `expr` → `stmt` → `block` → `fn`).
- [ ] **Folding Ranges (`textDocument/foldingRange`):** Fold functions, `impl` blocks, `struct`/`enum` definitions, `switch` arms, multi-line `use` imports, and doc comment blocks.

---

## Phase 2 — Visual Richness (The `rust-analyzer` Feel)

Make Denim code self-documenting at a glance without hovering:

- [ ] **Semantic Highlighting (`textDocument/semanticTokens/full` & `full/delta`):**
  - Classify variables, parameters, properties, functions, methods, structs, enums, enum members, concepts, type parameters, lifetimes/ownership markers, keywords, operators.
  - Semantic modifiers: `mutable` (underlined like `rust-analyzer`), `consuming` (`own` moves), `declaration`, `definition`, `defaultLibrary`, `deprecated`, `unused`.
  - Support `textDocument/semanticTokens/range` for instant viewport coloring on huge files.
- [ ] **Inlay Hints (`textDocument/inlayHint`):**
  - Inferred types on `:=` bindings (e.g., `x: [..]u8 := list()`).
  - Parameter name hints at call sites (skipping obvious matches).
  - Chained method-call intermediate return types.
  - Implicit borrow / `own` move hints where helpful.
  - **Denim-exclusive Prover Inlay Hints (toggleable):** Subtle inline badges on checked expressions (`✓ proved` vs `⚠ runtime`) so developers see proof coverage while coding.
  - Interactive inlay hints with `location` so Cmd-clicking an inferred type jumps straight to its definition.
- [ ] **Code Lenses (`textDocument/codeLens`):**
  - `▶ Run` / `Debug` above `fn main()`.
  - `▶ Run Test` above unit tests (`denim test`).
  - `N references` / `N implementations` above types and concepts (opt-in setting).
- [ ] **Rich Diagnostics:**
  - Stable diagnostic `code` (e.g., `E0104`) + `codeDescription.href` linking to Denim error index docs.
  - Diagnostic `tags`: `Unnecessary` (fade out unused imports, dead code, unreachable arms) and `Deprecated` (strikethrough).
  - Pull diagnostics (`textDocument/diagnostic` + `workspace/diagnostic`) alongside push diagnostics.
  - Multi-file workspace diagnostics on save/background check (not just currently open files).
- [ ] **Document Links (`textDocument/documentLink`):** Clickable `use` paths and file/URL links inside doc comments.

---

## Phase 3 — Smart Completions, Assists & Refactorings

Move from "list of names" to genuine coding acceleration:

- [ ] **Intelligent Completion Engine:**
  - **Auto-import completions:** Suggest symbols from other workspace modules and `std.*`, attaching `additionalTextEdits` to insert/merge the `use` import automatically.
  - **Type-expected ranking & filtering:** Rank expressions matching the expected type (return type, argument type, `switch` target) to the top; offer `.Variant` enum completions automatically when the enum type is known.
  - **Postfix completions:** `expr.if`, `expr.switch`, `expr.return`, `expr.own`, `expr.mut`, `expr.for`, `expr.dbg` expanding into full snippets.
  - **Receiver & concept method completion:** Complete methods from inherent `impl`s, implemented concepts, and auto-deref targets; clearly show `self` / `mut self` / `own self`.
  - **Smart keyword & structural completions:** `fn`, `impl`, `switch` arms, struct literal field completion (including "Fill struct fields" snippet!).
  - **Lazy docs (`completionItem/resolve`):** Keep initial completion payload small and resolve full Markdown docs/prover info on selection.
  - **Trigger characters:** Expand beyond `.` to cover `:`, ` `, `/`, etc. where contextually appropriate.
- [ ] **Rich Code Actions & Assists (`textDocument/codeAction`):**
  - `quickfix`:
    - All compiler-suggested fixes (mutability, `own` move, missing imports, typo suggestions).
    - **Denim Prover Quick Fixes:** Offer to insert the missing guard (`if i < a.len { ... }`) or precondition so a `runtime` check becomes statically `proved`!
    - Fill missing `switch` cases (exhaustive match arms).
    - Implement missing `concept` methods inside an `impl` block.
    - Add missing struct fields in struct literals.
    - Qualify or import unresolved symbol (`use std.fs`).
    - Remove unused `use` import / prefix unused binding with `_`.
  - `refactor` / `refactor.extract` / `refactor.inline` / `refactor.rewrite`:
    - Extract selection into a new `fn` (inferring parameters, `mut`/`own` modes, and return type).
    - Extract expression into a local variable / inline local variable.
    - Add explicit type annotation / remove redundant type annotation.
    - Convert `if` chain ↔ `switch`.
    - Invert `if` condition / flip binary expression.
    - Generate `impl` block / constructor / `format` method for a `struct`.
    - Split or merge `use` import statements.
  - `source.organizeImports` & `source.fixAll` (run automatically on save if enabled).
  - Lazy resolution (`codeAction/resolve`) so expensive refactors don't slow down cursor movement.
- [ ] **Formatting Enhancements:**
  - `textDocument/rangeFormatting` (format only selected lines/nodes).
  - `textDocument/onTypeFormatting` (auto-indent blocks, continue `///` doc comments on Enter, auto-format on `;` or `}`).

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
  - Replace linear `OpenDoc` list with `std.map`.
  - Swap hand-rolled `json.den` for the official Denim JSON package when available.
  - Replace blocking stdin + buffer-drain hack with real non-blocking/async I/O.

---

## Phase 5 — Power Features & Multi-Editor Ecosystem

Once the incremental engine is humming, unlock power-user features that set the ecosystem apart:

- [ ] **Call Hierarchy (`textDocument/prepareCallHierarchy`, `incomingCalls`, `outgoingCalls`):** Explore who calls a function and what it calls across the workspace.
- [ ] **Type Hierarchy (`textDocument/prepareTypeHierarchy`, `supertypes`, `subtypes`):** Browse concept inheritance and implementing types.
- [ ] **File Rename Refactoring (`workspace/willRenameFiles`):** Automatically update `use` statements and module declarations when a `.den` file is moved or renamed in the Explorer.
- [ ] **Denim-Specific Inspector Commands (VS Code + custom LSP requests):**
  - **`Denim: Prover Report` / Proof Tree View:** Sidebar view listing all `proved` vs `runtime` checks in the current file or workspace, with one-click jump to unproved checks and full solver fact breakdown.
  - **`Denim: View Syntax Tree` & `Denim: View HIR / Lowered C`:** Live side-by-side virtual document updated as you type (just like `rust-analyzer: View Syntax Tree` / `View MIR`).
  - **`Denim: Inspect Ownership & Moves`:** Visualize where a value is borrowed, mutated, and moved (`own`).
  - **`Denim: Reload Workspace` & `Denim: Server Status`:** Status bar indicator showing indexing progress, active `denim` / `denim-lsp` versions, and quick restart.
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
