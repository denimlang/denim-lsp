# Denim Editor Extension (Antigravity / VS Code / VSCodium)

Syntax highlighting, snippets, and `denim-lsp` integration (live diagnostics, formatting, document symbols, quick fixes, hover on checks and outline, and completion) for `Denim` (`.den`).

## Build the language server

```sh
denim build editor/lsp
```

## Install

Symlink this folder into your editor's extensions directory and reload:

```sh
mkdir -p ~/.antigravity-ide/extensions
ln -s "$(pwd)/editor/vscode" ~/.antigravity-ide/extensions/denim-0.2.0
```

## Settings

| Setting | Default | Description |
|---|---|---|
| `denim.path` | `"denim"` | Path to the `denim` binary (falls back to `~/.local/bin/denim`). |
| `denim.lspPath` | `""` | Path to the `denim-lsp` binary (auto-detects `../lsp/out/denim_lsp` or `~/.local/bin/denim-lsp`). |

## Renaming the language or extension

- **Name / file extension / setting:** update `package.json` (`name`, `languages`, `grammars`, `snippets`, `configuration`) and the 4 constants at the top of `extension.js`.
- **Syntax:** edit the named sections in `syntaxes/denim.tmLanguage.json` and `snippets/denim.json`.
