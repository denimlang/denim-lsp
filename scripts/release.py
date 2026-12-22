#!/usr/bin/env python3
"""Sync denim-lsp & editor grammars from the Denim compiler/stdlib, test, commit, tag, and push.

Pushing a `v*` tag triggers `.github/workflows/release.yml`, which builds cross-platform
`denim-lsp` binaries, publishes the GitHub Release, and publishes the VSIX to Open VSX.

Examples:
    # Full sync + test + patch bump + commit + tag + push (triggers GitHub Release & Open VSX)
    python3 scripts/release.py

    # Rebuild ../lang first, then sync and release a minor version with custom changelog notes
    python3 scripts/release.py --build-lang --bump minor --notes "Add Foo and Bar to std.core"

    # Only sync LSP/grammar files from compiler metadata (no version bump, commit, or push)
    python3 scripts/release.py --sync-only

    # Preview changes without modifying git history or pushing
    python3 scripts/release.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SYNTAX_DEN = ROOT / "lsp" / "src" / "syntax.den"
TM_GRAMMAR = ROOT / "vscode" / "syntaxes" / "denim.tmLanguage.json"
TS_GRAMMAR = ROOT / "tree-sitter-denim" / "grammar.js"
TS_HIGHLIGHTS = ROOT / "tree-sitter-denim" / "queries" / "highlights.scm"
VSCODE_PKG = ROOT / "vscode" / "package.json"
VSCODE_CHANGELOG = ROOT / "vscode" / "CHANGELOG.md"

# Syntactic/reserved keywords not always emitted by `denim check --json --meta`.
EXTRA_LSP_KEYWORDS = ("as", "extern", "void")
EXTRA_TS_KEYWORDS = ("as", "distinct", "extern")


def run(cmd: list[str], *, cwd: Path = ROOT, capture: bool = False) -> subprocess.CompletedProcess[str]:
    print(f"+ {' '.join(cmd)}")
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        text=True,
        capture_output=capture,
        check=True,
    )


def dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def fetch_compiler_meta(denim_bin: str) -> dict[str, list[str]]:
    res = run([denim_bin, "check", "--json", "--meta"], capture=True)
    data = json.loads(res.stdout)
    for key in ("keywords", "primitiveTypes", "builtinTypes", "builtinFns"):
        if key not in data or not isinstance(data[key], list):
            raise RuntimeError(f"Unexpected `denim check --json --meta` output: missing {key!r}")
    return {
        "keywords": dedupe(data["keywords"]),
        "primitiveTypes": dedupe(data["primitiveTypes"]),
        "builtinTypes": dedupe(data["builtinTypes"]),
        "builtinFns": dedupe(data["builtinFns"]),
    }


def format_denim_matcher_body(names: list[str], per_line: int = 4, indent: str = "    ") -> str:
    lines: list[str] = []
    for i in range(0, len(names), per_line):
        chunk = names[i : i + per_line]
        cond = " || ".join(f'bytes_eq(bs, "{n}")' for n in chunk)
        lines.append(f"{indent}if {cond} {{")
        lines.append(f"{indent}    return true")
        lines.append(f"{indent}}}")
    lines.append(f"{indent}return false")
    return "\n".join(lines)


def extract_bytes_eq_names(fn_body: str) -> list[str]:
    return re.findall(r'bytes_eq\(bs,\s*"([^"]+)"\)', fn_body)


def replace_denim_fn(src: str, fn_name: str, body_lines: str) -> tuple[str, list[str]]:
    pattern = re.compile(
        rf"(fn {re.escape(fn_name)}\(bs: \[\]u8\) -> bool \{{\n)(.*?)(\n\}})",
        re.DOTALL,
    )
    m = pattern.search(src)
    if not m:
        raise RuntimeError(f"Could not find `fn {fn_name}` in {SYNTAX_DEN}")
    old_names = extract_bytes_eq_names(m.group(2))
    if fn_name == "is_denim_keyword":
        new_body = "    if bs.len == 0 {\n        return false\n    }\n" + body_lines
    else:
        new_body = body_lines
    updated = src[: m.start(2)] + new_body + src[m.end(2) :]
    return updated, old_names


def update_syntax_den(meta: dict[str, list[str]], dry_run: bool) -> tuple[bool, dict[str, tuple[list[str], list[str]]]]:
    src = SYNTAX_DEN.read_text(encoding="utf-8")
    orig = src

    lsp_keywords = dedupe([k for k in meta["keywords"] if k != "self"] + list(EXTRA_LSP_KEYWORDS))
    lsp_types = dedupe(meta["primitiveTypes"] + meta["builtinTypes"])
    lsp_fns = dedupe(meta["builtinFns"])

    src, old_kw = replace_denim_fn(src, "is_denim_keyword", format_denim_matcher_body(lsp_keywords))
    src, old_ty = replace_denim_fn(src, "is_builtin_type", format_denim_matcher_body(lsp_types))
    src, old_fn = replace_denim_fn(src, "is_builtin_fn_name", format_denim_matcher_body(lsp_fns))

    diffs = {
        "keywords": ([x for x in lsp_keywords if x not in old_kw], [x for x in old_kw if x not in lsp_keywords]),
        "types": ([x for x in lsp_types if x not in old_ty], [x for x in old_ty if x not in lsp_types]),
        "fns": ([x for x in lsp_fns if x not in old_fn], [x for x in old_fn if x not in lsp_fns]),
    }

    changed = src != orig
    if changed and not dry_run:
        SYNTAX_DEN.write_text(src, encoding="utf-8")
    return changed, diffs


def replace_tm_rule(src: str, scope_name: str, new_match: str) -> str:
    pattern = re.compile(
        rf'("name":\s*"{re.escape(scope_name)}",\s*\n\s*"match":\s*")([^"]*)(")',
    )
    m = pattern.search(src)
    if not m:
        raise RuntimeError(f"Could not find TextMate scope {scope_name!r} in {TM_GRAMMAR}")
    escaped = json.dumps(new_match)[1:-1]
    return src[: m.start(2)] + escaped + src[m.end(2) :]


def update_tm_grammar(meta: dict[str, list[str]], dry_run: bool) -> bool:
    src = TM_GRAMMAR.read_text(encoding="utf-8")
    orig = src

    prim_re = r"\b(?:" + "|".join(meta["primitiveTypes"]) + r")\b"
    builtin_ty_re = r"\b(?:" + "|".join(meta["builtinTypes"]) + r")\b"
    builtin_fn_re = r"\b(?:" + "|".join(meta["builtinFns"]) + r")\b(?=\s*(?:\[|\())"

    src = replace_tm_rule(src, "storage.type.primitive.denim", prim_re)
    src = replace_tm_rule(src, "support.type.builtin.denim", builtin_ty_re)
    src = replace_tm_rule(src, "support.function.builtin.denim", builtin_fn_re)

    # Validate JSON before writing.
    json.loads(src)

    changed = src != orig
    if changed and not dry_run:
        TM_GRAMMAR.write_text(src, encoding="utf-8")
    return changed


def wrap_quoted(items: list[str], indent: str, sep: str = " ", max_width: int = 80) -> str:
    lines: list[str] = []
    cur = indent
    for item in items:
        token = f'"{item}"'
        if cur == indent:
            cur += token
        elif len(cur) + len(sep) + len(token) <= max_width:
            cur += sep + token
        else:
            lines.append(cur)
            cur = indent + token
    if cur != indent:
        lines.append(cur)
    return "\n".join(lines)


def update_ts_highlights(meta: dict[str, list[str]], dry_run: bool) -> bool:
    src = TS_HIGHLIGHTS.read_text(encoding="utf-8")
    orig = src

    lower_builtins = dedupe(meta["primitiveTypes"] + [t for t in meta["builtinTypes"] if t and t[0].islower()])
    block = (
        "((identifier) @type.builtin\n"
        "  (#any-of? @type.builtin\n"
        + wrap_quoted(lower_builtins, "    ", sep=" ")
        + "))"
    )
    pattern = re.compile(r"\(\(identifier\) @type\.builtin\n\s*\(#any-of\? @type\.builtin\n.*?\)\)", re.DOTALL)
    if not pattern.search(src):
        raise RuntimeError(f"Could not find `@type.builtin` rule in {TS_HIGHLIGHTS}")
    src = pattern.sub(block, src, count=1)

    changed = src != orig
    if changed and not dry_run:
        TS_HIGHLIGHTS.write_text(src, encoding="utf-8")
    return changed


def update_ts_grammar(meta: dict[str, list[str]], dry_run: bool) -> bool:
    src = TS_GRAMMAR.read_text(encoding="utf-8")
    orig = src

    ts_keywords = sorted((set(meta["keywords"]) - {"true", "false", "self"}) | set(EXTRA_TS_KEYWORDS))
    # Format with 8 items per line, matching existing grammar.js style.
    lines: list[str] = []
    for i in range(0, len(ts_keywords), 8):
        chunk = ts_keywords[i : i + 8]
        lines.append("        " + ", ".join(f'"{k}"' for k in chunk) + ",")
    replacement = "    keyword: (_) =>\n      choice(\n" + "\n".join(lines) + "\n      ),"

    pattern = re.compile(r"    keyword: \(_\) =>\n      choice\(\n.*?\n      \),", re.DOTALL)
    if not pattern.search(src):
        raise RuntimeError(f"Could not find `keyword:` rule in {TS_GRAMMAR}")
    src = pattern.sub(replacement, src, count=1)

    changed = src != orig
    if changed and not dry_run:
        TS_GRAMMAR.write_text(src, encoding="utf-8")
        run(["npx", "--yes", "tree-sitter-cli@0.25", "generate"], cwd=ROOT / "tree-sitter-denim")
    return changed


def bump_semver(version: str, bump: str) -> str:
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version.strip())
    if not m:
        raise RuntimeError(f"Invalid semver version: {version!r}")
    major, minor, patch = map(int, m.groups())
    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    if bump == "patch":
        return f"{major}.{minor}.{patch + 1}"
    if re.fullmatch(r"\d+\.\d+\.\d+", bump):
        return bump
    raise RuntimeError(f"Invalid bump target: {bump!r} (expected patch, minor, major, or X.Y.Z)")


def build_changelog_note(diffs: dict[str, tuple[list[str], list[str]]], custom_notes: str | None) -> str:
    if custom_notes:
        return f"- {custom_notes}"
    parts: list[str] = []
    for label, key in (("keywords", "keywords"), ("builtin types", "types"), ("builtin functions", "fns")):
        added, removed = diffs[key]
        if added:
            parts.append(f"added {label} ({', '.join(f'`{x}`' for x in added)})")
        if removed:
            parts.append(f"removed {label} ({', '.join(f'`{x}`' for x in removed)})")
    if parts:
        return "- **Stdlib & compiler metadata sync:** " + "; ".join(parts) + "."
    return "- **Release:** Synced `denim-lsp` and editor grammars with the latest Denim compiler and stdlib."


def update_version_and_changelog(new_version: str, note_line: str, dry_run: bool) -> None:
    pkg_text = VSCODE_PKG.read_text(encoding="utf-8")
    new_pkg_text, count = re.subn(
        r'("version":\s*")([^"]+)(")',
        rf"\g<1>{new_version}\g<3>",
        pkg_text,
        count=1,
    )
    if count != 1:
        raise RuntimeError(f"Failed to update version in {VSCODE_PKG}")

    cl_text = VSCODE_CHANGELOG.read_text(encoding="utf-8")
    header = "# Changelog\n\n"
    if not cl_text.startswith(header):
        raise RuntimeError(f"Unexpected header in {VSCODE_CHANGELOG}")
    entry = f"## {new_version}\n\n{note_line}\n\n"
    new_cl_text = header + entry + cl_text[len(header) :]

    if not dry_run:
        VSCODE_PKG.write_text(new_pkg_text, encoding="utf-8")
        VSCODE_CHANGELOG.write_text(new_cl_text, encoding="utf-8")


def ensure_clean_git_tree() -> None:
    res = run(["git", "status", "--porcelain"], capture=True)
    if res.stdout.strip():
        raise RuntimeError(
            "Working tree has uncommitted changes. Commit/stash them first, or pass --allow-dirty.\n"
            + res.stdout
        )


def current_branch() -> str:
    res = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture=True)
    branch = res.stdout.strip()
    if not branch or branch == "HEAD":
        raise RuntimeError("Detached HEAD; checkout a branch before releasing.")
    return branch


def tag_exists(tag: str) -> bool:
    res = subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"], cwd=str(ROOT), capture_output=True)
    return res.returncode == 0


def run_build_and_tests(denim_bin: str) -> None:
    run([denim_bin, "build", "lsp"])
    run([sys.executable, "lsp/test/test_lsp.py", "--bin", "lsp/out/release/denim_lsp"])
    run(["node", "vscode/test/installer.test.js"])
    run(["node", "vscode/test/client.test.js"])


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync denim-lsp/grammars from Denim stdlib and publish a release.")
    parser.add_argument("--denim", default="denim", help="Path to denim compiler binary (default: denim)")
    parser.add_argument("--lang-dir", default=str(ROOT.parent / "lang"), help="Path to denim lang repo (default: ../lang)")
    parser.add_argument("--build-lang", action="store_true", help="Run `cargo build --release` in --lang-dir before syncing")
    parser.add_argument("--bump", default="patch", help="Version bump: patch, minor, major, or explicit X.Y.Z (default: patch)")
    parser.add_argument("--notes", default=None, help="Custom changelog bullet text for vscode/CHANGELOG.md")
    parser.add_argument("--message", default=None, help="Custom git commit message")
    parser.add_argument("--sync-only", action="store_true", help="Only sync files from compiler metadata (no version bump, commit, or push)")
    parser.add_argument("--skip-tests", action="store_true", help="Skip building and running LSP/VS Code tests")
    parser.add_argument("--no-push", action="store_true", help="Commit and tag locally without pushing to origin")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow running with existing uncommitted changes")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files, committing, or pushing")
    args = parser.parse_args()

    if not args.sync_only and not args.allow_dirty and not args.dry_run:
        ensure_clean_git_tree()

    if args.build_lang:
        lang_dir = Path(args.lang_dir).resolve()
        if not lang_dir.is_dir():
            raise RuntimeError(f"--lang-dir does not exist: {lang_dir}")
        if args.dry_run:
            print(f"[dry-run] Would run `cargo build --release` in {lang_dir}")
        else:
            run(["cargo", "build", "--release"], cwd=lang_dir)

    meta = fetch_compiler_meta(args.denim)
    print(
        f"Loaded compiler metadata: {len(meta['keywords'])} keywords, "
        f"{len(meta['primitiveTypes'])} primitive types, "
        f"{len(meta['builtinTypes'])} builtin types, "
        f"{len(meta['builtinFns'])} builtin fns."
    )

    touched: list[Path] = []
    syntax_changed, diffs = update_syntax_den(meta, args.dry_run)
    if syntax_changed:
        touched.append(SYNTAX_DEN)
    tm_changed = update_tm_grammar(meta, args.dry_run)
    if tm_changed:
        touched.append(TM_GRAMMAR)
    hl_changed = update_ts_highlights(meta, args.dry_run)
    if hl_changed:
        touched.append(TS_HIGHLIGHTS)
    ts_changed = update_ts_grammar(meta, args.dry_run)
    if ts_changed:
        touched.extend([TS_GRAMMAR, ROOT / "tree-sitter-denim" / "src"])

    for label, key in (("keywords", "keywords"), ("types", "types"), ("fns", "fns")):
        added, removed = diffs[key]
        if added or removed:
            print(f"  {label}: +{added} -{removed}")
    if touched:
        print("Synced files:", ", ".join(str(p.relative_to(ROOT)) for p in touched))
    else:
        print("All LSP/grammar files are already up to date with compiler metadata.")

    if not args.skip_tests:
        if args.dry_run:
            print("[dry-run] Would build denim-lsp and run LSP + VS Code tests.")
        else:
            run_build_and_tests(args.denim)

    if args.sync_only:
        return 0

    pkg = json.loads(VSCODE_PKG.read_text(encoding="utf-8"))
    old_version = pkg["version"]
    new_version = bump_semver(old_version, args.bump)
    tag = f"v{new_version}"
    if tag_exists(tag):
        raise RuntimeError(f"Git tag {tag} already exists.")

    note_line = build_changelog_note(diffs, args.notes)
    commit_msg = args.message or f"Release {tag}: sync stdlib & compiler metadata"

    print(f"Preparing release {old_version} -> {new_version} (tag {tag})")
    print(f"Changelog: {note_line}")

    update_version_and_changelog(new_version, note_line, args.dry_run)
    touched.extend([VSCODE_PKG, VSCODE_CHANGELOG])

    if args.dry_run:
        branch = current_branch()
        print(f"[dry-run] Would commit {len(touched)} paths with message: {commit_msg!r}")
        print(f"[dry-run] Would tag {tag} and push {branch} + {tag} to origin.")
        return 0

    stage_paths = [str(Path(p).relative_to(ROOT)) for p in dedupe([str(p) for p in touched])]
    run(["git", "add", "--", *stage_paths])
    run(["git", "commit", "-m", commit_msg])
    run(["git", "tag", tag])

    if args.no_push:
        print(f"Committed and tagged {tag} locally (--no-push).")
    else:
        branch = current_branch()
        run(["git", "push", "origin", branch, tag])
        print(f"Pushed {branch} and {tag}. GitHub Actions will build binaries, update GitHub Releases, and publish to Open VSX.")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as exc:
        print(f"Command failed (exit {exc.returncode}): {' '.join(exc.cmd)}", file=sys.stderr)
        raise SystemExit(exc.returncode)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
