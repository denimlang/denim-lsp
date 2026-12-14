# Denim editor support

- [install.pk](install.pk): Installer written in Denim that builds `denim-lsp` and installs the editor extension for your chosen OS (`macos`, `linux`, `windows`) and editor (`vscodium`, `vscode`, `antigravity`, `cursor`, `windsurf`, or custom path).
- [lsp/](lsp/): `denim-lsp` language server (written in Denim).
- [vscode/](vscode/README.md): VS Code / VSCodium / Antigravity extension (syntax highlighting, snippets, and `denim-lsp` integration).

## Quick install

Run the Denim installer interactively:

```sh
denim run editor/install.pk
```

Or pass flags directly:

```sh
denim run editor/install.pk -- --os macos --editor vscodium
denim run editor/install.pk -- --os linux --editor vscode
denim run editor/install.pk -- --os windows --editor vscode
denim run editor/install.pk -- --help
```

Run its unit tests with:

```sh
denim test editor/install.pk
```
