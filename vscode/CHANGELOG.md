# Changelog

## 0.3.13

- First published build with syntax highlighting and a file icon for `.facts` files.

## 0.3.12

- Syntax highlighting and a file icon for `.facts` files.

## 0.3.11

- **Release:** Synced `denim-lsp` and editor grammars with the latest Denim compiler and stdlib.

## Unreleased

- **Check hover:** shows only the check under the cursor, as "Bounds check at runtime" with what it needs, without trivial facts.
- **Type hover:** no longer lists the concepts a type meets.
- **Index hover:** `[` or `]` shows `b[0]: T`, and a number under a check no longer shows its own type.
- **One hint per line:** `· bounds, overflow`, with every check in its tooltip.
- **Why a check is at runtime** (needs a compiler with `check --json` reasons): the hover says what could go wrong, the line until which it held, or that a raw pointer may change the value.
- **Guard quick fix** (same compiler): `guard with `if i < a.len`` wraps the statement, offered only when the result compiles with that check proved.
- **Faster type hints** (same compiler): types come with the check result, not one compiler call per name.
- **Checks stay while typing:** when the code does not compile, the last runtime checks stay on unchanged lines.

## 0.3.10

- **Latest `std.core` & builtin awareness:** Updated `denim-lsp` fallback tables and TextMate grammar with `Pool`, `Handle`, `AddPool`, `Id`, `Ptr`, `MutPtr`, `Map`, `Set`, `MapEntry`, `MapIter`, `SetIter`, `SplitOnce`, `Split`, `Lines`, `Chars`, `AllocError`, `w8`–`w64`, `never`, and `std.core` prelude functions (`hash_int`, `hash_string`, `binary_search`, `lower_bound`, `sort*`).

## 0.3.9

- **Cleaner `▶ Run` & `▶ Test` terminal commands:** Only shell-quote arguments when needed, invoke `denim` directly when using the default `denim.path`, and shorten file paths to workspace-relative or `~/...` paths (e.g. `denim run src/main.den` instead of `'/Users/.../denim' 'run' '/Users/.../main.den'`).

## 0.3.8

- **Cleaner inlay hint hover by default:** Removed VS Code's hardcoded `Go to Definition (cmd + click)` hover footer by attaching only the rich compact hover tooltip by default (with full struct/enum bodies resolved from the declaration site). Added opt-in `denim.inlayHints.clickable` (`false` by default) for Cmd/Ctrl+Click on type hints.
- **24h background `denim-lsp` auto-updater:** Checks GitHub Releases once every 24 hours in the background (via `/releases/latest` redirect—zero API rate limits), verifies `SHA256SUMS`, updates the cached binary atomically, and prompts to restart the server (`denim.autoUpdateLsp`, default `true`).
- **Dynamic compiler metadata (`denim check --json --meta`):** `denim-lsp` queries the installed `denim` binary once on `initialize` to learn new keywords, primitive/builtin types, and builtin functions automatically, falling back gracefully on older compilers.
- **Cross-repo release CI:** Added `.github/workflows/release.yml` supporting `v*` tags and `repository_dispatch` (`denim-release` from `denimlang/denim`) to rebuild and publish fresh binaries automatically.

## 0.3.7

- Fixed duplicate/triple hover popups on inlay hints: attach `location` cleanly on the `InlayHintLabelPart` without duplicating `hint.tooltip` + `part.tooltip` on top of VS Code's built-in definition preview.

## 0.3.6

- **Hoverable & Cmd-clickable inlay hints (`inlayHint/resolve`):** Hovering any inferred type hint (including local types like `Action` and stdlib types like `args.Args` / `fs.DirEntry`) shows the full compiler hover tooltip on demand, and Cmd+Click jumps straight to its definition.
- **Compact hover boxes:** Multi-line unit `enum` definitions fold cleanly onto wrapped lines and tall `struct`/`enum` previews cap at 4 body lines + `// +N more` so hover popups stay tight at high zoom.
- **Airier inlay hints:** Skip redundant hints when the RHS already names the type (`mut action := Action.Help`, `Counter{...}`) and set `[denim]` default `editor.inlayHints.padding: false` to eliminate chunky boxed padding.

## 0.3.5

- Refined `minimal` inlay hints to skip primitive scalar types (`int`, `string`, `bool`, `u8`..`f64`, `void`, `never`) while keeping collections (`[]T`, `[..]T`, `Map`, `Set`), structs/enums, `Option[...]`, and `Result[...]` (with `maxLength` default raised to `48`).

## 0.3.4

- **Butter-smooth inlay hint scrolling:** Switched to a synchronous 150-line chunk cache with in-flight deduplication in `vscode/extension.js` so scrolling across cached chunks returns synchronously on the same render frame with zero IPC and zero flicker.
- **Calmer, less verbose hints by default:** Added `denim.inlayHints.types` (`"minimal"` | `"all"` | `"off"`, default `"minimal"`) and `denim.inlayHints.maxLength` (`24`), skipping noisy/obvious bindings (comparisons, simple arithmetic, `if ... then "..."`, `list()`/`map()`/`set()`, overly long types) and toning runtime check hints down to a quiet `· <kind>` with full solver details on hover.

## 0.3.3

- Fixed inlay hints disappearing when scrolling up and down: removed the 12-binding viewport truncation cap in `denim-lsp`, added client-side per-version range caching, and return `undefined` on cancellation/error so VS Code preserves rendered hints during fast scrolls.

## 0.3.2

- **Inlay Hints (`textDocument/inlayHint`):** Subtle inferred `: Type` hints on non-obvious `:=` bindings (cached per edit) and unobtrusive `runtime: <kind>` hints with full solver fact tooltips on unproved checks (`denim.inlayHints.types` and `denim.inlayHints.runtimeChecks`).
- **Inline `▶ Run` & `▶ Test` CodeLenses (`textDocument/codeLens`):** Clickable Run/Test buttons above `fn main` and `test "..."` blocks launching directly in the integrated Denim terminal (`denim.codeLens.enabled`).
- **Dark 2026 & bracket colorization polish:** Fixed `const` / `ALL_CAPS` constants clashing with pale-blue strings in Dark 2026 and added `unbalancedBracketScopes` so brackets inside raw backtick strings and comments no longer get yellow bracket highlights.
- **Typing ergonomics:** Added `onEnterRules` in `language-configuration.json` for automatic `/// ` doc-comment and `/* ... */` continuation plus improved `case`/`default` indentation.

## 0.3.1

- Overhauled TextMate syntax highlighting ([`denim.tmLanguage.json`](syntaxes/denim.tmLanguage.json)) for vivid, theme-native coloring of function/method calls, parameter lists, properties, enum variants, `use` namespaces, `ALL_CAPS` constants, `///` doc comments, and `{...}` string interpolations.
- Added LSP Semantic Highlighting (`textDocument/semanticTokens/full`) in `denim-lsp` + VS Code client for semantic differentiation of namespaces, types, structs, enums, concepts, enum members, functions, methods, properties, parameters, and mutable vs immutable variables.

## 0.3.0

- **Phase 0 & Phase 1 LSP upgrade (6 → 16 capabilities):**
  - Go to Definition (`textDocument/definition`), Type Definition (`textDocument/typeDefinition`), and Implementations (`textDocument/implementation`).
  - Workspace-wide semantic Find All References (`textDocument/references`) and Safe Semantic Rename (`textDocument/prepareRename` + `textDocument/rename`).
  - Signature Help (`textDocument/signatureHelp`) with active parameter tracking and doc comments.
  - Workspace Symbol Search (`workspace/symbol`) and hierarchical Document Outline (`struct` fields & `enum` variants + full signatures).
  - Document Highlight (`Read`/`Write`), Smart Selection Ranges, and Folding Ranges (blocks, comments, imports).
  - Incremental document sync (`change: 2`), versioned diagnostics, `didSave` / file watcher re-checks, `$/cancelRequest` forwarding, and Windows URI handling.

## 0.2.2

- Added light and dark SVG file icons (`denim-light.svg` / `denim-dark.svg`) for `.den` files via `contributes.languages[].icon`.

## 0.2.1

- Automatically download `denim-lsp` from [GitHub Releases](https://github.com/denimlang/denim-lsp/releases) on first activation when no local binary is found, with SHA-256 verification and versioned caching.
- Added the `Denim: Download / Update Language Server` command (`denim.downloadLsp`) and `denim.autoDownloadLsp` setting.
- Improved missing-LSP notification with direct retry, GitHub Releases, and settings actions.

## 0.2.0

- Initial Open VSX release of the Denim language extension (`denimlang.denim`).
- Syntax highlighting (TextMate grammar), bracket/comment language configuration, and snippets for `.den` files.
- `denim-lsp` integration: live diagnostics, formatting, document symbols, quick fixes, hover, and completion.
