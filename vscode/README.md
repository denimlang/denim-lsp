# Denim

Language support for the [Denim](https://github.com/denimlang/denim) programming language (`.den`) in VS Code, VSCodium, Antigravity, Cursor, and Windsurf.

## Features

- **Syntax highlighting** for `.den` source files and `.facts` files (C declarations), each with its own file icon
- **Code snippets** and bracket/comment editing configuration
- **Language server (`denim-lsp`) integration**:
  - Automatic `denim-lsp` download from [GitHub Releases](https://github.com/denimlang/denim-lsp/releases) when not installed locally
  - Live diagnostics, prover hover facts, and quick fixes
  - Go to definition, type definition, and implementations
  - Find all references and safe cross-file semantic rename
  - Signature help, completion, and code formatting
  - Hierarchical document symbols, workspace symbol search, document highlights, selection ranges, and folding ranges

## Requirements

When you open a `.den` file, the extension automatically looks for `denim-lsp` (in `denim.lspPath`, `~/.local/bin/denim-lsp`, or `PATH`) and otherwise downloads the matching release binary from [denimlang/denim-lsp Releases](https://github.com/denimlang/denim-lsp/releases).

For full diagnostics and formatting, the `denim` compiler should also be installed on `PATH`, in `~/.local/bin/denim`, or configured via `denim.path`.

## Extension Settings

| Setting | Default | Description |
|---|---|---|
| `denim.path` | `"denim"` | Path to the `denim` compiler binary (falls back to `~/.local/bin/denim`). |
| `denim.lspPath` | `""` | Path to the `denim-lsp` binary. Leave empty to auto-detect or download from GitHub Releases. |
| `denim.autoDownloadLsp` | `true` | Automatically download a matching `denim-lsp` binary from GitHub Releases when none is found locally. |

## Commands

- **Denim: Download / Update Language Server** (`denim.downloadLsp`) — downloads or refreshes the managed `denim-lsp` binary and restarts the language server.

## License

MIT — see [LICENSE](LICENSE).
