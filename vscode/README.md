# Proto Editor Extension (Antigravity / VS Code / VSCodium)

Syntax highlighting, snippets, and `proto-lsp` integration (live diagnostics, formatting, document symbols, quick fixes, hover on checks and outline, and completion) for `proto-lang` (`.pk`).

## Build the language server

```sh
proto build editor/lsp
```

## Install

Symlink this folder into your editor's extensions directory and reload:

```sh
mkdir -p ~/.antigravity-ide/extensions
ln -s "$(pwd)/editor/vscode" ~/.antigravity-ide/extensions/proto-0.2.0
```

## Settings

| Setting | Default | Description |
|---|---|---|
| `proto.path` | `"proto"` | Path to the `proto` binary (falls back to `~/.local/bin/proto`). |
| `proto.lspPath` | `""` | Path to the `proto-lsp` binary (auto-detects `../lsp/out/proto_lsp` or `~/.local/bin/proto-lsp`). |

## Renaming the language or extension

- **Name / file extension / setting:** update `package.json` (`name`, `languages`, `grammars`, `snippets`, `configuration`) and the 4 constants at the top of `extension.js`.
- **Syntax:** edit the named sections in `syntaxes/proto.tmLanguage.json` and `snippets/proto.json`.
