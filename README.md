# Denim LSP & Editor Support

Language server (`denim-lsp`) and editor extension for the [Denim](https://github.com/denimlang/denim) programming language (`.den`).

- [lsp/](lsp/): `denim-lsp` language server written in Denim (16 LSP capabilities: diagnostics, formatting, hover with prover facts, completion, go-to-definition, type definition, implementations, references, semantic rename, signature help, hierarchical document symbols, workspace symbols, highlights, selection ranges, folding).
- [vscode/](vscode/README.md): Open VSX / VS Code / VSCodium / Antigravity / Cursor / Windsurf extension (`denimlang.denim`), which automatically downloads matching `denim-lsp` binaries from [GitHub Releases](https://github.com/denimlang/denim-lsp/releases).
- [TODO.md](TODO.md): Roadmap toward a `rust-analyzer`-class LSP.

## Install

Install **Denim** (`denimlang.denim`) from [Open VSX](https://open-vsx.org/extension/denimlang/denim), or from the CLI:

```sh
codium --install-extension denimlang.denim
```

`denim-lsp` downloads automatically on first `.den` file open.

## Build & Test from Source

```sh
denim build lsp
python3 lsp/test/test_lsp.py --bin lsp/out/release/denim_lsp
node vscode/test/installer.test.js
node vscode/test/client.test.js
```

## License

MIT — see [LICENSE](LICENSE).
