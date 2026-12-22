# Denim LSP & Editor Support

Language server (`denim-lsp`) and editor extension for the [Denim](https://github.com/denimlang/denim) programming language (`.den`).

- [lsp/](lsp/): `denim-lsp` language server written in Denim (16 LSP capabilities: diagnostics, formatting, hover with prover facts, completion, go-to-definition, type definition, implementations, references, semantic rename, signature help, hierarchical document symbols, workspace symbols, highlights, selection ranges, folding).
- [vscode/](vscode/README.md): Open VSX / VS Code / VSCodium / Antigravity / Cursor / Windsurf extension (`denimlang.denim`), which automatically downloads matching `denim-lsp` binaries from [GitHub Releases](https://github.com/denimlang/denim-lsp/releases).
- [TODO.md](TODO.md): Roadmap toward a `rust-analyzer`-class LSP.

## Editor setup

Every editor needs the `denim` compiler: `denim-lsp` runs it for diagnostics, hover, completion and formatting. Put it on `PATH`.

- [VS Code, VSCodium, Cursor, Windsurf, Antigravity](#vs-code-and-forks)
- [Helix](#helix)
- [Other editors](#other-editors)

### Installing `denim-lsp`

The VS Code extension does this for you. For other editors, put a `denim-lsp` binary on `PATH`. [Releases](https://github.com/denimlang/denim-lsp/releases/latest) currently has a prebuilt one for Apple silicon Macs only:

```sh
mkdir -p ~/.local/bin
curl -fL https://github.com/denimlang/denim-lsp/releases/latest/download/denim-lsp-darwin-arm64 -o ~/.local/bin/denim-lsp
chmod +x ~/.local/bin/denim-lsp
```

On other platforms, [build it from source](#build--test-from-source) and copy `lsp/out/release/denim_lsp` to `PATH` as `denim-lsp`.

### VS Code and forks

Install **Denim** (`denimlang.denim`) from [Open VSX](https://open-vsx.org/extension/denimlang/denim), or from the CLI:

```sh
codium --install-extension denimlang.denim
```

`denim-lsp` downloads automatically on first `.den` file open. Settings are listed in the [extension README](vscode/README.md).

### Helix

Add to `~/.config/helix/languages.toml` (on Windows, `%AppData%\helix\languages.toml`):

```toml
[language-server.denim-lsp]
command = "denim-lsp"

[[language]]
name = "denim"
scope = "source.denim"
file-types = ["den"]
roots = ["package.toml"]
comment-token = "//"
block-comment-tokens = { start = "/*", end = "*/" }
indent = { tab-width = 4, unit = "    " }
language-servers = ["denim-lsp"]
```

Check the setup with `hx --health denim`: `denim-lsp` should have a ✓. After changing the file, restart Helix.

If `denim` is not on `PATH`, give the server its full path:

```toml
[language-server.denim-lsp.config]
denimPath = "/path/to/denim"
```

To format on save, add `auto-format = true` to the `[[language]]` entry. To show inlay hints, set this in `config.toml`:

```toml
[editor.lsp]
display-inlay-hints = true
```

Helix has no syntax highlighting for Denim yet: it needs a Tree-sitter grammar, which does not exist.

### Other editors

Any LSP client can run `denim-lsp`:

- Command: `denim-lsp`, no arguments, over stdio
- Files: `*.den`, language ID `denim`
- Project root: the directory containing `package.toml`
- Initialization option (optional): `denimPath`, the path to the `denim` compiler

## Build & Test from Source

```sh
denim build lsp
python3 lsp/test/test_lsp.py --bin lsp/out/release/denim_lsp
node vscode/test/installer.test.js
node vscode/test/client.test.js
```

## License

MIT — see [LICENSE](LICENSE).
