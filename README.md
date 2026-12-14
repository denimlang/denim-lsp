# proto-lang editor support

- [install.pk](install.pk): Installer written in `proto-lang` that builds `proto-lsp` and installs the editor extension for your chosen OS (`macos`, `linux`, `windows`) and editor (`vscodium`, `vscode`, `antigravity`, `cursor`, `windsurf`, or custom path).
- [lsp/](lsp/): `proto-lsp` language server (written in `proto-lang`).
- [vscode/](vscode/README.md): VS Code / VSCodium / Antigravity extension (syntax highlighting, snippets, and `proto-lsp` integration).

## Quick install

Run the proto-lang installer interactively:

```sh
proto run editor/install.pk
```

Or pass flags directly:

```sh
proto run editor/install.pk -- --os macos --editor vscodium
proto run editor/install.pk -- --os linux --editor vscode
proto run editor/install.pk -- --os windows --editor vscode
proto run editor/install.pk -- --help
```

Run its unit tests with:

```sh
proto test editor/install.pk
```
