# Changelog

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
