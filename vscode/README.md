# Denim

Language support for the [Denim](https://github.com/denimlang/denim) programming language (`.den`) in VS Code, VSCodium, Antigravity, Cursor, and Windsurf.

## Features

- **Syntax highlighting** for `.den` source files
- **Code snippets** and bracket/comment editing configuration
- **Language server (`denim-lsp`) integration**:
  - Live diagnostics
  - Code formatting
  - Document symbols / outline
  - Quick fixes
  - Hover information
  - Code completion

## Requirements

Syntax highlighting and snippets work out of the box. For full language server features, install the `denim` compiler and `denim-lsp` (either on your `PATH`, in `~/.local/bin/denim-lsp`, or via the settings below).

To build `denim-lsp` from [denimlang/denim-lsp](https://github.com/denimlang/denim-lsp):

```sh
denim build lsp
```

## Extension Settings

| Setting | Default | Description |
|---|---|---|
| `denim.path` | `"denim"` | Path to the `denim` compiler binary (falls back to `~/.local/bin/denim`). |
| `denim.lspPath` | `""` | Path to the `denim-lsp` binary (auto-detects `../lsp/out/denim_lsp` or `~/.local/bin/denim-lsp` if empty). |

## License

MIT — see [LICENSE](LICENSE).
