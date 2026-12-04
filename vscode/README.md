# Proto VSCodium Extension

Syntax highlighting, snippets, and check-on-save diagnostics for `proto-lang` (`.pk`).

## Install

Symlink this folder into VSCodium's extensions directory and reload VSCodium:

```sh
mkdir -p ~/.vscode-oss/extensions
ln -s "$(pwd)/editor/vscode" ~/.vscode-oss/extensions/proto-0.1.0
```

## Settings

| Setting | Default | Description |
|---|---|---|
| `proto.path` | `"proto"` | Path to the `proto` binary (e.g., `/path/to/proto-lang/target/debug/proto`). |

## Renaming the language or extension

- **Name / file extension / setting:** update `package.json` (`name`, `languages`, `grammars`, `snippets`, `configuration`) and the 4 constants at the top of `extension.js`.
- **Syntax:** edit the named sections in `syntaxes/proto.tmLanguage.json` and `snippets/proto.json`.
