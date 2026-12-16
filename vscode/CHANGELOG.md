# Changelog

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
