#!/usr/bin/env python3
"""End-to-end pipe test suite for denim-lsp (Steps 1, 2, and 3).

Builds ~/denim/editor/lsp with `denim build`, spawns the binary over real
stdin/stdout pipes, sends Content-Length framed JSON-RPC 2.0 LSP messages,
and verifies replies, diagnostics (against `denim check --json --stdin`),
framing edge cases, and exit codes.
"""

import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

LSP_DIR = Path(__file__).resolve().parent.parent


# macOS can take several seconds to scan a new script or binary before its first run.
READ_TIMEOUT = 30.0


def encode_frame(payload: dict, header_name: str = "Content-Length", extra_headers: str = "") -> bytes:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    header = f"{header_name}: {len(body)}\r\n{extra_headers}\r\n".encode("ascii")
    return header + body


def read_exact_fd(fd: int, count: int, timeout: float = READ_TIMEOUT) -> bytes:
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while len(buf) < count:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"timed out waiting for {count - len(buf)} more bytes")
        ready, _, _ = select.select([fd], [], [], rem)
        if not ready:
            raise TimeoutError(f"timed out waiting for {count - len(buf)} more bytes")
        chunk = os.read(fd, count - len(buf))
        if not chunk:
            raise EOFError(f"unexpected EOF while reading LSP body ({len(buf)}/{count})")
        buf.extend(chunk)
    return bytes(buf)


def read_line_fd(fd: int, timeout: float = READ_TIMEOUT) -> bytes:
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"timed out waiting for LSP header line (got {bytes(buf)!r})")
        ready, _, _ = select.select([fd], [], [], rem)
        if not ready:
            raise TimeoutError(f"timed out waiting for LSP header line (got {bytes(buf)!r})")
        ch = os.read(fd, 1)
        if not ch:
            raise EOFError("unexpected EOF while reading LSP headers")
        buf.extend(ch)
        if ch == b"\n":
            return bytes(buf)


def read_frame(stream, timeout: float = READ_TIMEOUT) -> dict:
    fd = stream.fileno()
    headers = {}
    while True:
        line = read_line_fd(fd, timeout=timeout)
        if line in (b"\r\n", b"\n"):
            break
        decoded = line.decode("ascii").strip()
        name, value = decoded.split(":", 1)
        headers[name.strip().lower()] = value.strip()
    assert "content-length" in headers, f"missing Content-Length header: {headers}"
    length = int(headers["content-length"])
    body = read_exact_fd(fd, length, timeout=timeout)
    return json.loads(body.decode("utf-8"))


def path_to_uri(path: Path) -> str:
    return "file://" + urllib.parse.quote(str(path))


def run_denim_check_json(path: Path, source: str) -> dict:
    res = subprocess.run(
        ["denim", "check", "--json", "--stdin", str(path)],
        input=source.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert res.stdout, f"denim check produced empty stdout; stderr={res.stderr.decode()}"
    return json.loads(res.stdout.decode("utf-8"))


def utf8_col_to_utf16(source: str, line_1: int, col_1: int) -> int:
    lines = source.splitlines()
    if line_1 <= 0 or line_1 > len(lines) or col_1 <= 1:
        return 0
    raw_line = lines[line_1 - 1].encode("utf-8")
    prefix = raw_line[: col_1 - 1].decode("utf-8", errors="replace")
    return len(prefix.encode("utf-16-le")) // 2


def expected_lsp_diags(path: Path, source: str) -> list:
    raw = run_denim_check_json(path, source)
    top_file = raw.get("file", "")
    sev_map = {"error": 1, "warning": 2, "info": 3, "hint": 4}
    out = []
    for d in raw["diagnostics"]:
        df = d.get("file", "")
        if df and df != top_file and df != str(path):
            continue
        sl = max(0, d["line"] - 1)
        sc = utf8_col_to_utf16(source, d["line"], d["col"])
        el = max(0, d["end_line"] - 1)
        ec = utf8_col_to_utf16(source, d["end_line"], d["end_col"])
        if el > sl:
            el = sl
            lines = source.splitlines()
            raw_line = lines[sl] if sl < len(lines) else ""
            ec = len(raw_line.encode("utf-16-le")) // 2
        if el < sl or (el == sl and ec < sc):
            el, ec = sl, sc

        msg = d["message"]
        if d.get("context"):
            msg += f"\n{d['context']}"
        for fx in d.get("fixes", []):
            txt = fx.get("text")
            if not txt:
                continue
            trimmed = txt.lstrip(" \t")
            if not trimmed:
                continue
            fx_file = fx.get("file") or ""
            fx_line = fx.get("line") or 0
            if fx_file and df and fx_file != df:
                prefix = f"fix {fx_file}:{fx_line}" if fx_line > 0 else f"fix {fx_file}"
            elif fx_line > 0 and fx_line != d["line"]:
                prefix = f"fix {fx_line}"
            else:
                prefix = "fix"
            msg += f"\n{prefix}: {trimmed}"
        if d.get("hint"):
            msg += f"\nhint: {d['hint']}"

        diag_obj = {
            "range": {
                "start": {"line": sl, "character": sc},
                "end": {"line": el, "character": ec},
            },
            "severity": sev_map.get(d["severity"], 1),
            "source": "denim",
            "message": msg,
        }
        related = []
        for lbl in d.get("labels", []):
            lbl_text = lbl.get("text") or ""
            if not lbl_text:
                continue
            lf = lbl.get("file") or ""
            l_sl = max(0, lbl["line"] - 1)
            l_el = max(0, lbl["end_line"] - 1)
            if not lf or lf == top_file or lf == str(path):
                l_uri = path_to_uri(path)
                l_sc = utf8_col_to_utf16(source, lbl["line"], lbl["col"])
                l_ec = utf8_col_to_utf16(source, lbl["end_line"], lbl["end_col"])
            else:
                l_uri = path_to_uri(Path(lf))
                ext_src = Path(lf).read_text(encoding="utf-8") if Path(lf).is_file() else ""
                l_sc = utf8_col_to_utf16(ext_src, lbl["line"], lbl["col"]) if ext_src else max(0, lbl["col"] - 1)
                l_ec = utf8_col_to_utf16(ext_src, lbl["end_line"], lbl["end_col"]) if ext_src else max(0, lbl["end_col"] - 1)
            if l_el < l_sl or (l_el == l_sl and l_ec < l_sc):
                l_el, l_ec = l_sl, l_sc
            related.append(
                {
                    "location": {
                        "uri": l_uri,
                        "range": {
                            "start": {"line": l_sl, "character": l_sc},
                            "end": {"line": l_el, "character": l_ec},
                        },
                    },
                    "message": lbl_text,
                }
            )
        if related:
            diag_obj["relatedInformation"] = related
        out.append(diag_obj)
    return out


def build_lsp(out_bin: Path) -> None:
    res = subprocess.run(
        ["denim", "build", str(LSP_DIR), "-o", str(out_bin)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if res.returncode != 0:
        sys.stderr.write(res.stdout.decode("utf-8", errors="replace"))
        sys.stderr.write(res.stderr.decode("utf-8", errors="replace"))
        raise RuntimeError(f"denim build failed with exit code {res.returncode}")


def test_full_lifecycle_and_diagnostics(lsp_bin: Path, tmp_dir: Path) -> None:
    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    try:
        # 1. Request before initialize -> ServerNotInitialized (-32002).
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        pre_init = read_frame(proc.stdout)
        assert pre_init["id"] == 99
        assert pre_init["error"]["code"] == -32002, f"unexpected pre-init reply: {pre_init}"

        # 2. Initialize (also test lowercase header name + extra Content-Type header + chunked write).
        init_frame = encode_frame(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}},
            header_name="content-length",
            extra_headers="Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n",
        )
        # Split into tiny chunks to verify buffered partial-read framing.
        for i in range(0, len(init_frame), 7):
            proc.stdin.write(init_frame[i : i + 7])
            proc.stdin.flush()

        init_reply = read_frame(proc.stdout)
        assert init_reply["id"] == 1
        caps = init_reply["result"]["capabilities"]
        assert caps["textDocumentSync"] == {
            "openClose": True,
            "change": 2,
            "save": {"includeText": True},
        }, f"bad caps: {caps}"
        assert caps["documentFormattingProvider"] is True, f"missing formatting cap: {caps}"
        assert caps["documentSymbolProvider"] is True, f"missing documentSymbol cap: {caps}"
        assert caps["codeActionProvider"] == {
            "codeActionKinds": ["quickfix", "refactor.rewrite", "refactor.extract", "source.organizeImports"]
        }, f"bad codeAction cap: {caps}"
        assert caps["hoverProvider"] is True, f"missing hover cap: {caps}"
        assert caps["definitionProvider"] is True, f"missing definition cap: {caps}"
        assert caps["typeDefinitionProvider"] is True, f"missing typeDefinition cap: {caps}"
        assert caps["implementationProvider"] is True, f"missing implementation cap: {caps}"
        assert caps["referencesProvider"] is True, f"missing references cap: {caps}"
        assert caps["renameProvider"] == {"prepareProvider": True}, f"bad rename cap: {caps}"
        assert caps["documentHighlightProvider"] is True, f"missing documentHighlight cap: {caps}"
        assert caps["foldingRangeProvider"] is True, f"missing foldingRange cap: {caps}"
        assert caps["selectionRangeProvider"] is True, f"missing selectionRange cap: {caps}"
        assert caps["signatureHelpProvider"] == {"triggerCharacters": ["(", ","]}, f"bad signatureHelp cap: {caps}"
        assert caps["workspaceSymbolProvider"] is True, f"missing workspaceSymbol cap: {caps}"
        assert caps["completionProvider"] == {"triggerCharacters": ["."], "resolveProvider": True}, f"bad completion cap: {caps}"

        # 3. Initialized notification + unknown notification + methodless response message
        #    (all 3 must produce NO reply) + unknown request with string id (must produce -32601).
        #    Pipeline all 4 frames in a single write to test back-to-back framing.
        pipelined = (
            encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            + encode_frame({"jsonrpc": "2.0", "method": "$/setTrace", "params": {"value": "off"}})
            + encode_frame({"jsonrpc": "2.0", "id": 777, "result": {"ok": True}})
            + encode_frame({"jsonrpc": "2.0", "id": "str-id-1", "method": "workspace/nonexistent", "params": {}})
        )
        proc.stdin.write(pipelined)
        proc.stdin.flush()

        unknown_reply = read_frame(proc.stdout)
        assert unknown_reply["id"] == "str-id-1", f"string id not preserved (or methodless msg answered): {unknown_reply}"
        assert unknown_reply["error"]["code"] == -32601, f"expected -32601: {unknown_reply}"

        # 4. didOpen with a type/syntax error in a path containing a space (%20 URI decoding).
        spaced_dir = tmp_dir / "my pkg"
        spaced_dir.mkdir(parents=True, exist_ok=True)
        doc_path = spaced_dir / "sample.den"
        doc_uri = path_to_uri(doc_path)

        bad_src = 'fn main() {\n    x: int = "bad"\n}\n'
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": doc_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": bad_src,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()

        diag_msg = read_frame(proc.stdout)
        assert diag_msg["method"] == "textDocument/publishDiagnostics"
        assert diag_msg["params"]["uri"] == doc_uri
        want = expected_lsp_diags(doc_path, bad_src)
        assert len(want) >= 1, "expected denim check to report an error for bad_src"
        assert "\nhint: " in diag_msg["params"]["diagnostics"][0]["message"], (
            f"expected hint line under message: {diag_msg['params']['diagnostics']}"
        )
        assert diag_msg["params"]["diagnostics"] == want, (
            f"diagnostics mismatch:\n  got:  {diag_msg['params']['diagnostics']}\n  want: {want}"
        )

        # 4b. didChange with a fix-producing error -> verifies `fix <line>: ...` under message.
        fix_src = "fn main() {\n    x := 1\n    x = 2\n}\n"
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": doc_uri, "version": 2},
                        "contentChanges": [{"text": fix_src}],
                    },
                }
            )
        )
        proc.stdin.flush()
        fix_msg = read_frame(proc.stdout)
        assert fix_msg["params"]["diagnostics"] == expected_lsp_diags(doc_path, fix_src)
        assert fix_msg["params"]["diagnostics"][0]["message"].endswith("\nfix 2: mut x := 1"), (
            f"expected fix line under message: {fix_msg['params']['diagnostics']}"
        )

        # 5. didChange fixing the error -> diagnostics must clear to [].
        good_src = "fn main() {\n    x := 42\n    _ := x\n}\n"
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": doc_uri, "version": 3},
                        "contentChanges": [{"text": good_src}],
                    },
                }
            )
        )
        proc.stdin.flush()

        clear_msg = read_frame(proc.stdout)
        assert clear_msg["method"] == "textDocument/publishDiagnostics"
        assert clear_msg["params"]["uri"] == doc_uri
        assert clear_msg["params"]["diagnostics"] == [], f"expected empty diags: {clear_msg}"

        # 6. Hand-written expected UTF-16 range on a line with both `é` (2 UTF-8 bytes -> 1 UTF-16)
        #    and `🚀` (4 UTF-8 bytes -> 2 UTF-16 units).
        #    Line 4: `    _ := f("café 🚀", bad_var)`
        #    UTF-16 offsets: `    _ := f("` (12) + `caf` (3) + `é` (1) + ` ` (1) + `🚀` (2) + `", ` (3) = 22
        #    `bad_var` is 7 chars -> 22..29 (UTF-8 byte offsets would be 25..32).
        utf8_bad_src = (
            "fn f(a: string, b: int) -> int {\n"
            "    return a.len + b\n"
            "}\n"
            "fn main() {\n"
            '    _ := f("café 🚀", bad_var)\n'
            "}\n"
        )
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": doc_uri, "version": 4},
                        "contentChanges": [{"text": utf8_bad_src}],
                    },
                }
            )
        )
        proc.stdin.flush()

        utf8_msg = read_frame(proc.stdout)
        utf8_diags = utf8_msg["params"]["diagnostics"]
        assert len(utf8_diags) == 1, f"expected 1 diagnostic on UTF-8 line, got: {utf8_diags}"
        assert utf8_diags[0]["range"] == {
            "start": {"line": 4, "character": 22},
            "end": {"line": 4, "character": 29},
        }, f"hand-written UTF-16 range mismatch: {utf8_diags[0]}"
        assert utf8_diags == expected_lsp_diags(doc_path, utf8_bad_src)

        # 7. Multi-file package (with package.toml): error in file A + clean file B ->
        #    opening B publishes one line-1 package-does-not-build summary naming A's error;
        #    opening A publishes only A's error without `known` (no extra line).
        pkg_dir = tmp_dir / "multipkg"
        (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
        (pkg_dir / "package.toml").write_text(
            '[package]\nname = "multipkg"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        a_path = pkg_dir / "src" / "a.den"
        b_path = pkg_dir / "src" / "b.den"
        a_broken = "fn helper() -> int {\n    return bad_symbol\n}\n"
        b_clean = "fn main() {\n    _ := helper()\n}\n"
        a_path.write_text(a_broken, encoding="utf-8")
        b_path.write_text(b_clean, encoding="utf-8")

        b_uri = path_to_uri(b_path)
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": b_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": b_clean,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        b_diag = read_frame(proc.stdout)
        assert b_diag["params"]["uri"] == b_uri
        b_diags = b_diag["params"]["diagnostics"]
        assert len(b_diags) == 1, f"expected 1 package-error summary in b.den: {b_diag}"
        assert b_diags[0]["range"]["start"]["line"] == 0 and b_diags[0]["severity"] == 1
        assert (
            "the package does not build:" in b_diags[0]["message"]
            and "bad_symbol" in b_diags[0]["message"]
            and "a.den:2)" in b_diags[0]["message"]
        ), f"unexpected package-error summary in b.den: {b_diags[0]}"

        a_uri = path_to_uri(a_path)
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": a_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": a_broken,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        a_diag = read_frame(proc.stdout)
        want_a = expected_lsp_diags(a_path, a_broken)
        assert len(want_a) == 1
        assert a_diag["params"]["uri"] == a_uri
        assert a_diag["params"]["diagnostics"] == want_a, (
            f"multi-file a.den mismatch:\n  got:  {a_diag['params']['diagnostics']}\n  want: {want_a}"
        )

        # 7b. Reject 295: verify `labels` become LSP `relatedInformation` (verbatim text + location)
        #     without copying render.rs wording into `message`.
        reject_295 = Path.home() / "denim" / "lang" / "tests" / "reject" / "295_r11_captured_closure_mut_arg_callee_arena.den"
        assert reject_295.is_file(), f"missing reject 295 test file: {reject_295}"
        r295_src = reject_295.read_text(encoding="utf-8")
        r295_uri = path_to_uri(reject_295)
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": r295_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": r295_src,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        r295_msg = read_frame(proc.stdout)
        r295_diags = r295_msg["params"]["diagnostics"]
        assert len(r295_diags) == 1, f"expected 1 diagnostic for reject 295: {r295_diags}"
        r295_d = r295_diags[0]
        assert r295_d["range"]["start"]["line"] == 16  # 1-based line 17
        assert "relatedInformation" in r295_d, f"missing relatedInformation: {r295_d}"
        rel = r295_d["relatedInformation"]
        assert len(rel) == 2, f"expected 2 relatedInformation entries: {rel}"
        assert rel[0] == {
            "location": {
                "uri": r295_uri,
                "range": {
                    "start": {"line": 14, "character": 8},
                    "end": {"line": 14, "character": 13},
                },
            },
            "message": "`saved` declared here",
        }, f"bad relatedInformation[0] (line 15): {rel[0]}"
        assert rel[1] == {
            "location": {
                "uri": r295_uri,
                "range": {
                    "start": {"line": 9, "character": 8},
                    "end": {"line": 9, "character": 12},
                },
            },
            "message": "called inside `run`'s arena here",
        }, f"bad relatedInformation[1] (line 10): {rel[1]}"
        assert "`saved` declared on line 15" not in r295_d["message"], (
            f"render.rs label wording must not be copied into message: {r295_d['message']}"
        )
        assert r295_diags == expected_lsp_diags(reject_295, r295_src)

        # 7c. Verify `context` appears directly under `message` (via unproved = "error").
        ctx_dir = tmp_dir / "ctxpkg"
        (ctx_dir / "src").mkdir(parents=True, exist_ok=True)
        (ctx_dir / "package.toml").write_text(
            '[package]\nname = "ctxpkg"\nversion = "0.1.0"\n\n[checks]\nunproved = "error"\n',
            encoding="utf-8",
        )
        ctx_path = ctx_dir / "src" / "main.den"
        ctx_src = "fn add1(x: int) -> int {\n    return x + 1\n}\nfn main() {\n    _ := add1(1)\n}\n"
        ctx_path.write_text(ctx_src, encoding="utf-8")
        ctx_uri = path_to_uri(ctx_path)
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": ctx_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": ctx_src,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        ctx_msg = read_frame(proc.stdout)
        ctx_diags = ctx_msg["params"]["diagnostics"]
        assert len(ctx_diags) >= 1, f"expected unproved error with context: {ctx_diags}"
        ctx_lines = ctx_diags[0]["message"].split("\n")
        assert len(ctx_lines) >= 2 and ctx_lines[1] == "in add1", (
            f"expected context line `in add1` directly under message: {ctx_diags[0]['message']!r}"
        )
        assert ctx_diags == expected_lsp_diags(ctx_path, ctx_src)

        # 8. didClose clears diagnostics for doc_uri.
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didClose",
                    "params": {"textDocument": {"uri": doc_uri}},
                }
            )
        )
        proc.stdin.flush()
        closed_msg = read_frame(proc.stdout)
        assert closed_msg["method"] == "textDocument/publishDiagnostics"
        assert closed_msg["params"]["uri"] == doc_uri
        assert closed_msg["params"]["diagnostics"] == []

        # 9. shutdown -> result: null; subsequent request -> -32600; exit -> rc 0.
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 2, "method": "shutdown"}))
        proc.stdin.flush()
        shut_reply = read_frame(proc.stdout)
        assert shut_reply == {"jsonrpc": "2.0", "id": 2, "result": None}, f"bad shutdown reply: {shut_reply}"

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 3, "method": "textDocument/hover"}))
        proc.stdin.flush()
        post_shut = read_frame(proc.stdout)
        assert post_shut["id"] == 3 and post_shut["error"]["code"] == -32600

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        rc = proc.wait(timeout=5)
        stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
        assert rc == 0, f"expected exit code 0 after shutdown+exit, got {rc}; stderr={stderr_text}"
        assert stderr_text == "", f"unexpected stderr output: {stderr_text}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def apply_text_edits(text: str, edits: list) -> str:
    """Apply LSP TextEdits (UTF-16 positions) to `text`."""
    lines = text.splitlines(keepends=True)

    def pos_to_offset(line: int, ch: int) -> int:
        if line >= len(lines):
            return len(text)
        base = sum(len(l) for l in lines[:line])
        raw_line = lines[line].rstrip("\r\n")
        u16 = raw_line.encode("utf-16-le")
        prefix = u16[: ch * 2].decode("utf-16-le")
        return base + len(prefix)

    spans = []
    for e in edits:
        s = pos_to_offset(e["range"]["start"]["line"], e["range"]["start"]["character"])
        t = pos_to_offset(e["range"]["end"]["line"], e["range"]["end"]["character"])
        spans.append((s, t, e["newText"]))
    for s, t, new_text in sorted(spans, key=lambda x: x[0], reverse=True):
        text = text[:s] + new_text + text[t:]
    return text


def test_step2_features_and_stale_skip(lsp_bin: Path, tmp_dir: Path) -> None:
    real_denim = shutil.which("denim")
    assert real_denim is not None, "denim not found on PATH"
    log_file = tmp_dir / "denim_calls.log"
    wrapper = tmp_dir / "logged-denim"
    wrapper.write_text(
        f'#!/bin/sh\necho "$*" >> "{log_file}"\nexec "{real_denim}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "capabilities": {},
                        "initializationOptions": {"denimPath": str(wrapper)},
                    },
                }
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        assert init_reply["id"] == 1

        # 1. Stale check skipping: pipeline didOpen (error) + didChange (error) + didChange (clean)
        #    in one write -> only the newest clean version should be checked and published.
        stale_path = tmp_dir / "stale.den"
        stale_uri = path_to_uri(stale_path)
        burst = (
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": stale_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": "fn main() {\n    _ := bad1\n}\n",
                        }
                    },
                }
            )
            + encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": stale_uri, "version": 2},
                        "contentChanges": [{"text": "fn main() {\n    _ := bad2\n}\n"}],
                    },
                }
            )
            + encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": stale_uri, "version": 3},
                        "contentChanges": [{"text": "fn main() {}\n"}],
                    },
                }
            )
        )
        proc.stdin.write(burst)
        proc.stdin.flush()

        diag = read_frame(proc.stdout)
        assert diag["method"] == "textDocument/publishDiagnostics"
        assert diag["params"]["uri"] == stale_uri
        assert diag["params"]["diagnostics"] == [], f"stale edit was checked instead of newest: {diag}"
        calls = [l for l in log_file.read_text(encoding="utf-8").splitlines() if l.startswith("check ") and "--meta" not in l]
        assert len(calls) == 1, f"expected exactly 1 denim check call for 3 pipelined edits, got {len(calls)}: {calls}"

        # 2. textDocument/formatting via `denim fmt --stdin` (EXP-15 comma rules).
        fmt_path = tmp_dir / "fmt_sample.den"
        fmt_uri = path_to_uri(fmt_path)
        unformatted = (
            "struct Pt {\n"
            "    x: int,\n"
            "    y: int,\n"
            "}\n"
            "fn main() {\n"
            "    p := Pt{\n"
            "        x: 1,\n"
            "        y: 2\n"
            "    }\n"
            "    _ := p\n"
            "}\n"
        )
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": fmt_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": unformatted,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)  # diagnostics

        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "textDocument/formatting",
                    "params": {
                        "textDocument": {"uri": fmt_uri},
                        "options": {"tabSize": 4, "insertSpaces": True},
                    },
                }
            )
        )
        proc.stdin.flush()
        fmt_reply = read_frame(proc.stdout)
        assert fmt_reply["id"] == 10
        edits = fmt_reply["result"]
        assert len(edits) == 1, f"expected 1 formatting edit, got: {edits}"
        formatted = apply_text_edits(unformatted, edits)
        expected_fmt = (
            "struct Pt {\n"
            "    x: int\n"
            "    y: int\n"
            "}\n"
            "fn main() {\n"
            "    p := Pt{\n"
            "        x: 1,\n"
            "        y: 2,\n"
            "    }\n"
            "    _ := p\n"
            "}\n"
        )
        assert formatted == expected_fmt, f"formatted mismatch:\n{formatted!r}\nvs\n{expected_fmt!r}"

        # Send formatted text back and verify formatting returns [] (no-op).
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": fmt_uri, "version": 2},
                        "contentChanges": [{"text": formatted}],
                    },
                }
            )
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "textDocument/formatting",
                    "params": {
                        "textDocument": {"uri": fmt_uri},
                        "options": {"tabSize": 4, "insertSpaces": True},
                    },
                }
            )
        )
        proc.stdin.flush()
        fmt_noop = read_frame(proc.stdout)
        assert fmt_noop == {"jsonrpc": "2.0", "id": 11, "result": []}, f"expected [] for formatted file: {fmt_noop}"

        # Syntax error -> formatting returns [] without crashing.
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": fmt_uri, "version": 3},
                        "contentChanges": [{"text": "fn main( {\n"}],
                    },
                }
            )
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "textDocument/formatting",
                    "params": {
                        "textDocument": {"uri": fmt_uri},
                        "options": {"tabSize": 4, "insertSpaces": True},
                    },
                }
            )
        )
        proc.stdin.flush()
        fmt_err = read_frame(proc.stdout)
        assert fmt_err == {"jsonrpc": "2.0", "id": 12, "result": []}, f"expected [] on syntax error: {fmt_err}"

        # 3. textDocument/documentSymbol from `outline`.
        sym_path = tmp_dir / "symbols.den"
        sym_uri = path_to_uri(sym_path)
        sym_src = (
            "const LIMIT: int = 10\n"
            "type Percent = int in 0..=100\n"
            "concept Show {\n"
            "    fn show(self) -> string\n"
            "}\n"
            "enum Mode {\n"
            "    Fast\n"
            "    Safe\n"
            "}\n"
            "struct Counter {\n"
            "    val: int\n"
            "\n"
            "    fn bump(mut self) {\n"
            "        self.val += 1\n"
            "    }\n"
            "}\n"
            "fn main() {\n"
            "    _ := LIMIT\n"
            "}\n"
        )
        # Pipeline didOpen + documentSymbol together to also test on-demand check flush.
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": sym_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": sym_src,
                        }
                    },
                }
            )
            + encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 20,
                    "method": "textDocument/documentSymbol",
                    "params": {"textDocument": {"uri": sym_uri}},
                }
            )
        )
        proc.stdin.flush()

        # On-demand check publishes diagnostics first, then documentSymbol reply follows.
        sym_diag = read_frame(proc.stdout)
        assert sym_diag["method"] == "textDocument/publishDiagnostics"
        assert sym_diag["params"]["uri"] == sym_uri
        sym_reply = read_frame(proc.stdout)
        assert sym_reply["id"] == 20
        syms = sym_reply["result"]
        got_names_kinds = [(s["name"], s["kind"]) for s in syms]
        assert got_names_kinds == [
            ("LIMIT", 14),
            ("Percent", 26),
            ("Show", 11),
            ("Mode", 10),
            ("Counter", 23),
            ("Counter.bump", 6),
            ("main", 12),
        ], f"unexpected documentSymbol list: {got_names_kinds}"
        for s in syms:
            r = s["range"]
            sr = s["selectionRange"]
            assert (r["start"]["line"], r["start"]["character"]) <= (sr["start"]["line"], sr["start"]["character"])
            assert (sr["end"]["line"], sr["end"]["character"]) <= (r["end"]["line"], r["end"]["character"])

        # 4. textDocument/codeAction quick fixes from `fixes`.
        ca_path = tmp_dir / "quickfix.den"
        ca_uri = path_to_uri(ca_path)
        ca_src = "fn main() {\n    x := 1\n    x = 2\n    _ := x\n}\n"
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": ca_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": ca_src,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        ca_diag = read_frame(proc.stdout)
        assert len(ca_diag["params"]["diagnostics"]) == 1

        # Cursor on diagnostic line 2 (`x = 2`) -> returns quickfix editing line 1 (`    mut x := 1`).
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 30,
                    "method": "textDocument/codeAction",
                    "params": {
                        "textDocument": {"uri": ca_uri},
                        "range": {
                            "start": {"line": 2, "character": 4},
                            "end": {"line": 2, "character": 5},
                        },
                        "context": {"diagnostics": [], "only": ["quickfix"]},
                    },
                }
            )
        )
        proc.stdin.flush()
        ca_reply = read_frame(proc.stdout)
        assert ca_reply["id"] == 30
        actions = ca_reply["result"]
        assert len(actions) == 1, f"expected 1 quickfix action, got: {actions}"
        act = actions[0]
        assert act["kind"] == "quickfix"
        assert act["title"] == "Fix: mut x := 1", f"unexpected title: {act}"
        changes = act["edit"]["changes"][ca_uri]
        fixed_src = apply_text_edits(ca_src, changes)
        assert fixed_src == "fn main() {\n    mut x := 1\n    x = 2\n    _ := x\n}\n", f"bad quickfix result: {fixed_src!r}"

        # Non-overlapping range (line 0) -> [].
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 31,
                    "method": "textDocument/codeAction",
                    "params": {
                        "textDocument": {"uri": ca_uri},
                        "range": {
                            "start": {"line": 0, "character": 0},
                            "end": {"line": 0, "character": 2},
                        },
                        "context": {"diagnostics": []},
                    },
                }
            )
        )
        proc.stdin.flush()
        ca_none = read_frame(proc.stdout)
        assert ca_none == {"jsonrpc": "2.0", "id": 31, "result": []}

        # Filtered out by context.only = ["refactor"] -> [].
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 32,
                    "method": "textDocument/codeAction",
                    "params": {
                        "textDocument": {"uri": ca_uri},
                        "range": {
                            "start": {"line": 2, "character": 4},
                            "end": {"line": 2, "character": 5},
                        },
                        "context": {"diagnostics": [], "only": ["refactor"]},
                    },
                }
            )
        )
        proc.stdin.flush()
        ca_filtered = read_frame(proc.stdout)
        assert ca_filtered == {"jsonrpc": "2.0", "id": 32, "result": []}

        # Applying the quickfix via didChange clears the diagnostic.
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": ca_uri, "version": 2},
                        "contentChanges": [{"text": fixed_src}],
                    },
                }
            )
        )
        proc.stdin.flush()
        ca_fixed_diag = read_frame(proc.stdout)
        assert ca_fixed_diag["params"]["diagnostics"] == [], f"expected clean check after quickfix: {ca_fixed_diag}"

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
        assert proc.wait(timeout=5) == 0
        assert stderr_text == "", f"unexpected stderr: {stderr_text}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_completion_auto_import(lsp_bin: Path, tmp_dir: Path) -> None:
    proc = subprocess.Popen(
        [str(lsp_bin)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        proc.stdin.write(
            encode_frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}})
        )
        proc.stdin.flush()
        assert read_frame(proc.stdout)["id"] == 1

        # (file text, cursor line, label, line the `use` must be inserted at, inserted text)
        cases = [
            ("fn main() {\n    x := none\n}\n", 1, "mem.none", 0, "use std.mem\n\n"),
            ("fn main() {\n    x := mem.no\n}\n", 1, "none", 0, "use std.mem\n\n"),
            ("// Header.\n\nfn main() {\n    x := none\n}\n", 3, "mem.none", 2, "use std.mem\n\n"),
            ("// Doc.\nfn main() {\n    x := none\n}\n", 2, "mem.none", 0, "use std.mem\n\n"),
            ("use std.fs\n\nfn main() {\n    x := none\n}\n", 3, "mem.none", 1, "use std.mem\n"),
            ("use std.mem\n\nfn main() {\n    x := none\n}\n", 3, "mem.none", None, None),
        ]
        for n, (src, line, label, use_line, use_text) in enumerate(cases):
            uri = path_to_uri(tmp_dir / f"auto_import_{n}.den")
            doc = {"uri": uri, "languageId": "denim", "version": 1, "text": src}
            pos = {"line": line, "character": len(src.split("\n")[line])}
            proc.stdin.write(
                encode_frame({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": doc}})
                + encode_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": 10 + n,
                        "method": "textDocument/completion",
                        "params": {"textDocument": {"uri": uri}, "position": pos},
                    }
                )
            )
            proc.stdin.flush()
            reply = read_frame(proc.stdout)
            while reply.get("id") != 10 + n:
                reply = read_frame(proc.stdout)
            item = next(i for i in reply["result"] if i["label"] == label)
            edits = item.get("additionalTextEdits")
            if use_line is None:
                assert edits is None, item
            else:
                assert edits[0]["range"]["start"] == {"line": use_line, "character": 0}, (n, edits)
                assert edits[0]["newText"] == use_text, (n, edits)
    finally:
        proc.kill()
        proc.wait()


def test_step3_hover_and_completion(lsp_bin: Path, tmp_dir: Path) -> None:
    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        assert init_reply["id"] == 1

        # 1. Single-file hover on proved check, unproved check (known + missing), outline items,
        #    and null on empty/non-matching positions.
        src_path = tmp_dir / "step3_hover.den"
        src_uri = path_to_uri(src_path)
        src = (
            "const LIMIT: int = 10\n"                        # line 0
            "struct Counter {\n"                             # line 1
            "    val: int\n"                                 # line 2
            "\n"                                             # line 3
            "    fn bump(mut self) {\n"                      # line 4
            "        self.val += 1\n"                        # line 5
            "    }\n"                                        # line 6
            "}\n"                                            # line 7
            "fn get_unchecked(a: []int, idx: int, take: bool) -> int {\n"  # line 8
            "    if take { return a[idx] }\n"                # line 9 (bounds: runtime, known + missing)
            "    return 0\n"                                 # line 10
            "}\n"                                            # line 11
            "fn proved_add() -> int {\n"                     # line 12
            "    mut s := 0\n"                               # line 13
            "    for i in 0..5 {\n"                          # line 14
            "        s += i\n"                               # line 15 (overflow: proved)
            "    }\n"                                        # line 16
            "    return s\n"                                 # line 17
            "}\n"                                            # line 18
            "fn main() {\n"                                  # line 19
            "    mut c := Counter{ val: LIMIT }\n"           # line 20
            "    c.bump()\n"                                 # line 21
            "    xs := [1, 2, 3]\n"                           # line 22
            "    _ := get_unchecked(xs, proved_add(), false)\n"  # line 23
            "}\n"                                            # line 24
            'test "smoke" {\n'                               # line 25
            "    assert(1 == 1)\n"                           # line 26
            "}\n"                                            # line 27
        )
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": src_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": src,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        step3_diag = read_frame(proc.stdout)  # diagnostics
        assert step3_diag["params"]["diagnostics"] == [], f"unexpected step3 test diagnostics: {step3_diag}"

        def request_hover(req_id: int, uri: str, line: int, ch: int):
            proc.stdin.write(
                encode_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "textDocument/hover",
                        "params": {
                            "textDocument": {"uri": uri},
                            "position": {"line": line, "character": ch},
                        },
                    }
                )
            )
            proc.stdin.flush()
            reply = read_frame(proc.stdout)
            assert reply["id"] == req_id
            return reply["result"]

        # 1a. Hover on unproved bounds check `a[idx]` (line 9, on `idx` at char 21).
        h_bounds = request_hover(10, src_uri, 9, 21)
        assert h_bounds is not None, "expected hover on bounds check"
        val_bounds = h_bounds["contents"]["value"]
        assert "Bounds check at runtime" in val_bounds, f"bad bounds hover: {val_bounds!r}"
        # An older compiler sends no guard, so its `missing` text is shown.
        assert re.search(r"Needs `idx >= 0(, and| &&) idx < a.len`", val_bounds), f"missing fact absent: {val_bounds!r}"
        assert "a.len >= 0" not in val_bounds, f"trivial fact should be omitted: {val_bounds!r}"

        # 1b. Hover on proved overflow check `s += i` (line 15, char 10).
        h_proved = request_hover(11, src_uri, 15, 10)
        assert h_proved is not None, "expected hover on proved overflow check"
        val_proved = h_proved["contents"]["value"]
        assert "Overflow check proved" in val_proved, f"bad proved hover: {val_proved!r}"
        assert "Needs" not in val_proved, f"proved check should not show missing: {val_proved!r}"

        # 1c. Hover on struct `Counter` (line 20, char 15): signature in denim block, no file path.
        h_struct = request_hover(12, src_uri, 20, 15)
        assert h_struct is not None, "expected hover on Counter"
        val_struct = h_struct["contents"]["value"]
        assert "```denim\nstruct Counter" in val_struct, f"bad struct hover: {val_struct!r}"
        assert "step3_hover.den" not in val_struct, f"file path leaked into hover: {val_struct!r}"

        # 1d. Hover on method `c.bump()` (line 21, on `bump` at char 7): signature in denim block, no file path.
        h_method = request_hover(13, src_uri, 21, 7)
        assert h_method is not None, "expected hover on c.bump()"
        val_method = h_method["contents"]["value"]
        assert "fn Counter.bump(mut self)" in val_method, f"bad method hover: {val_method!r}"
        assert "step3_hover.den" not in val_method, f"file path leaked into hover: {val_method!r}"

        # 1e. Hover on outline function `get_unchecked` (line 23, char 12).
        h_fn = request_hover(14, src_uri, 23, 12)
        assert h_fn is not None, "expected hover on get_unchecked"
        val_fn = h_fn["contents"]["value"]
        assert "fn get_unchecked(a: []int, idx: int, take: bool) -> int" in val_fn, f"bad fn hover: {val_fn!r}"

        # 1f. Hover on leading whitespace of line 9 (`if` before check) -> null.
        h_none = request_hover(15, src_uri, 9, 1)
        assert h_none is None, f"expected null hover on whitespace, got: {h_none}"

        # 2. Completion from `outline` (general, prefix-filtered, dot on type, dot on var,
        #    and preserved outline during transient syntax error mid-typing).
        def request_comp(req_id: int, uri: str, line: int, ch: int):
            proc.stdin.write(
                encode_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "textDocument/completion",
                        "params": {
                            "textDocument": {"uri": uri},
                            "position": {"line": line, "character": ch},
                        },
                    }
                )
            )
            proc.stdin.flush()
            reply = read_frame(proc.stdout)
            assert reply["id"] == req_id
            return reply["result"]

        # 2a. General completion at start of line 21 (empty prefix): includes top-level items, builtins, keywords; excludes tests & methods.
        comp_all = request_comp(20, src_uri, 20, 0)
        labels_all = [item["label"] for item in comp_all]
        for expected in ("LIMIT", "Counter", "get_unchecked", "proved_add", "main", "print", "assert", "int", "return"):
            assert expected in labels_all, f"missing {expected} in completions: {labels_all}"
        assert "smoke" not in labels_all, f"test item must not appear in completions: {labels_all}"
        assert "Counter.bump" not in labels_all and "bump" not in labels_all, (
            f"methods should not appear in non-dot completions: {labels_all}"
        )

        # 2b. Prefix completion after `get` on line 23 (`    _ := get_unchecked...`, char 13 = after `get`).
        comp_pref = request_comp(21, src_uri, 23, 13)
        assert [item["label"] for item in comp_pref] == ["get_unchecked"], f"bad prefix completion: {comp_pref}"
        assert comp_pref[0]["kind"] == 3  # Function

        # 2c. Dot completion after `c.` on line 21 (`    c.bump()`, char 6 = right after `.`): field `val` + method `bump`.
        comp_dot = request_comp(22, src_uri, 21, 6)
        dot_labels = [item["label"] for item in comp_dot]
        assert "val" in dot_labels and "bump" in dot_labels, f"expected field val and method bump: {comp_dot}"
        bump_item = next(item for item in comp_dot if item["label"] == "bump")
        val_item = next(item for item in comp_dot if item["label"] == "val")
        assert bump_item["kind"] == 2  # Method
        assert val_item["kind"] == 5   # Field

        # 2d. Mid-typing transient syntax error (`    c.`) returns exact Counter members (val + bump).
        typing_src = src.replace("    c.bump()\n", "    c.\n")
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": src_uri, "version": 2},
                        "contentChanges": [{"text": typing_src}],
                    },
                }
            )
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)  # syntax error diagnostics

        comp_typing = request_comp(23, src_uri, 21, 6)
        typing_labels = [item["label"] for item in comp_typing]
        assert "val" in typing_labels and "bump" in typing_labels, (
            f"completion failed during transient syntax error: {comp_typing}"
        )

        # 2e. `use std.`, `io.`, `mem.`, `mem.Arena.`, `io.Error.`, and `s.` (`io.Output` value) completions.
        std_path = tmp_dir / "std_comp.den"
        std_uri = path_to_uri(std_path)
        std_src = (
            "use std.\n"            # line 0: `use std.`
            "use std.io\n"          # line 1
            "use std.mem\n"         # line 2
            "fn main() {\n"         # line 3
            "    s := io.stdout()\n"  # line 4
            "    io.\n"             # line 5
            "    mem.\n"            # line 6
            "    mem.Arena.\n"      # line 7
            "    io.Error.\n"       # line 8
            "    s.\n"              # line 9
            "}\n"
        )
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": std_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": std_src,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        std_mods = [i["label"] for i in request_comp(24, std_uri, 0, 8)]
        for mod in ("fmt", "fs", "io", "math", "mem", "os", "path", "proc", "rand", "sim", "strings", "utf8"):
            assert mod in std_mods, f"missing std.{mod} in use std. completion: {std_mods}"
        assert "core" not in std_mods, f"internal core must not appear in use std.: {std_mods}"

        io_syms = [i["label"] for i in request_comp(25, std_uri, 5, 7)]
        for sym in ("stdout", "stderr", "stdin", "Input", "Output", "Error"):
            assert sym in io_syms, f"missing io.{sym}: {io_syms}"

        mem_syms = [i["label"] for i in request_comp(26, std_uri, 6, 8)]
        for sym in ("heap", "Arena", "FixedBuf", "Limit"):
            assert sym in mem_syms, f"missing mem.{sym}: {mem_syms}"

        arena_static = [i["label"] for i in request_comp(27, std_uri, 7, 14)]
        assert arena_static == ["new"], f"expected mem.Arena.new, got: {arena_static}"

        io_err = [i["label"] for i in request_comp(28, std_uri, 8, 13)]
        for variant in ("Io", "Closed", "Invalid"):
            assert variant in io_err, f"missing io.Error.{variant}: {io_err}"

        # Clean file (without incomplete `use std.` and dot lines) so sema types `s := io.stdout()`.
        stream_src = (
            "use std.io\n"
            "fn main() {\n"
            "    s := io.stdout()\n"
            "    s.\n"
            "}\n"
        )
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": std_uri, "version": 2},
                        "contentChanges": [{"text": stream_src}],
                    },
                }
            )
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        stream_members = [i["label"] for i in request_comp(29, std_uri, 3, 6)]
        for m in ("write", "close"):
            assert m in stream_members, f"missing Output.{m}: {stream_members}"

        # 3. Multi-file package: sibling-file hover + completion, and file-local `known` line numbers (I15).
        mf_dir = tmp_dir / "mf_step3"
        (mf_dir / "src").mkdir(parents=True, exist_ok=True)
        (mf_dir / "package.toml").write_text(
            '[package]\nname = "mf_step3"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        a_path = mf_dir / "src" / "a.den"
        b_path = mf_dir / "src" / "b.den"
        a_src = (
            "// pad 1\n"
            "// pad 2\n"
            "// pad 3\n"
            "// pad 4\n"
            "// pad 5\n"
            "fn pad() -> int {\n"
            "    return 1\n"
            "}\n"
        )
        b_src = (
            "use std.os\n"                               # line 0 (1-based 1)
            "fn check_it(x: int) {\n"                    # line 1 (1-based 2)
            "    y := x\n"                               # line 2 (1-based 3)
            "    assert(y > 10)\n"                       # line 3 (1-based 4)
            "}\n"                                        # line 4 (1-based 5)
            "fn main() {\n"                              # line 5 (1-based 6)
            "    check_it(os.args().len + pad())\n"      # line 6 (1-based 7)
            "}\n"                                        # line 7 (1-based 8)
        )
        a_path.write_text(a_src, encoding="utf-8")
        b_path.write_text(b_src, encoding="utf-8")
        b_uri = path_to_uri(b_path)

        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": b_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": b_src,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)  # diagnostics

        # 3a. Hover on `os.args().len + pad()` (line 6, char 16): known fact must say `(line 7)`, not `(line 15)`.
        h_mf_chk = request_hover(30, b_uri, 6, 16)
        assert h_mf_chk is not None, "expected multi-file check hover"
        val_mf_chk = h_mf_chk["contents"]["value"]
        assert "Overflow check at runtime" in val_mf_chk, f"bad mf check hover: {val_mf_chk!r}"
        assert "pad() == 1 (line 7)" in val_mf_chk and "line 15" not in val_mf_chk, (
            f"known fact line was not file-local: {val_mf_chk!r}"
        )

        # 3b. Hover on sibling function `pad` (line 6, char 31): shows signature from `src/a.den`.
        h_mf_pad = request_hover(31, b_uri, 6, 31)
        assert h_mf_pad is not None, "expected sibling-file hover on pad"
        val_mf_pad = h_mf_pad["contents"]["value"]
        assert "```denim\nfn pad() -> int\n```" in val_mf_pad and "a.den" not in val_mf_pad, (
            f"bad sibling-file hover: {val_mf_pad!r}"
        )

        # 3c. Completion in `b.den` includes sibling-file `pad`.
        comp_mf = request_comp(32, b_uri, 6, 32)  # after `pa` in `pad()`
        assert [item["label"] for item in comp_mf] == ["pad"], f"missing sibling completion: {comp_mf}"

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
        assert proc.wait(timeout=5) == 0
        assert stderr_text == "", f"unexpected stderr: {stderr_text}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_completion_snippets(lsp_bin: Path, tmp_dir: Path) -> None:
    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout and proc.stderr
    try:
        proc.stdin.write(encode_frame({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"processId": os.getpid(), "rootUri": None, "capabilities": {}},
        }))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}}))
        proc.stdin.flush()

        def request_comp(req_id: int, uri: str, line: int, character: int) -> list:
            proc.stdin.write(encode_frame({
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "textDocument/completion",
                "params": {
                    "textDocument": {"uri": uri},
                    "position": {"line": line, "character": character},
                },
            }))
            proc.stdin.flush()
            while True:
                msg = read_frame(proc.stdout)
                if msg.get("id") == req_id:
                    return msg["result"]

        # 1. Option receiver in a void function: or, if, switch as LSP snippets, no `?`.
        opt_path = tmp_dir / "snip_opt.den"
        opt_uri = path_to_uri(opt_path)
        opt_src = "fn f(x: Option[int]) {\n    x.\n}\n"
        proc.stdin.write(encode_frame({
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": opt_uri, "languageId": "denim", "version": 1, "text": opt_src}},
        }))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        items = request_comp(2, opt_uri, 1, 6)
        by_label = {item["label"]: item for item in items}
        for label in ("or", "if", "switch"):
            assert label in by_label, f"missing {label} snippet: {items}"
            it = by_label[label]
            assert it["kind"] == 15, f"expected Snippet kind 15 for {label}: {it}"
            assert it["insertTextFormat"] == 2, f"expected insertTextFormat 2 for {label}: {it}"
            assert it["filterText"] == f"x.{label}", f"bad filterText for {label}: {it}"
            assert it["textEdit"]["range"] == {
                "start": {"line": 1, "character": 4},
                "end": {"line": 1, "character": 6},
            }, f"bad textEdit range for {label}: {it}"
        assert by_label["or"]["textEdit"]["newText"] == "x or $0", by_label["or"]
        assert "if ${1:v} := x {" in by_label["if"]["textEdit"]["newText"], by_label["if"]
        assert "switch x {" in by_label["switch"]["textEdit"]["newText"], by_label["switch"]
        assert "?" not in by_label, f"unexpected `?` in void fn: {items}"

        # 2. Option-returning fn adds `?` snippet.
        opt_ret_src = "fn f(x: Option[int]) -> Option[int] {\n    x.\n    return None\n}\n"
        proc.stdin.write(encode_frame({
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {"textDocument": {"uri": opt_uri, "version": 2}, "contentChanges": [{"text": opt_ret_src}]},
        }))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        items_ret = request_comp(3, opt_uri, 1, 6)
        by_label_ret = {item["label"]: item for item in items_ret}
        assert "?" in by_label_ret, f"missing `?` snippet: {items_ret}"
        q_item = by_label_ret["?"]
        assert q_item["kind"] == 15 and q_item["insertTextFormat"] == 2, q_item
        assert q_item["filterText"] == "x.?", q_item
        assert q_item["textEdit"] == {
            "range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 6}},
            "newText": "x?",
        }, q_item

        # 3. Result receiver with prefix (`r.sw`) and plain method (`r.`) separation.
        res_src = "enum E { Bad }\nfn f(r: Result[int, E]) -> Result[int, E] {\n    r.sw\n    return r\n}\n"
        proc.stdin.write(encode_frame({
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {"textDocument": {"uri": opt_uri, "version": 3}, "contentChanges": [{"text": res_src}]},
        }))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        items_res = request_comp(4, opt_uri, 2, 8)
        assert len(items_res) == 1 and items_res[0]["label"] == "switch", f"bad Result prefix items: {items_res}"
        sw = items_res[0]
        assert sw["kind"] == 15 and sw["insertTextFormat"] == 2, sw
        assert sw["filterText"] == "r.switch", sw
        assert sw["textEdit"]["range"] == {
            "start": {"line": 2, "character": 4},
            "end": {"line": 2, "character": 8},
        }, sw

        # Plain method on Result (`is_ok`) stays non-snippet.
        res_dot_src = "enum E { Bad }\nfn f(r: Result[int, E]) {\n    r.\n}\n"
        proc.stdin.write(encode_frame({
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {"textDocument": {"uri": opt_uri, "version": 4}, "contentChanges": [{"text": res_dot_src}]},
        }))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        items_res_dot = request_comp(5, opt_uri, 2, 6)
        by_res = {item["label"]: item for item in items_res_dot}
        assert "is_ok" in by_res and "insertTextFormat" not in by_res["is_ok"], by_res.get("is_ok")
        assert "textEdit" not in by_res["is_ok"], by_res["is_ok"]

        # 4. UTF-16 replaceStart with non-BMP emoji before the receiver on the same line.
        utf16_src = 'fn f(x: Option[int]) {\n    _ := "😀"; x.\n}\n'
        proc.stdin.write(encode_frame({
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {"textDocument": {"uri": opt_uri, "version": 5}, "contentChanges": [{"text": utf16_src}]},
        }))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        # Line 1: `    _ := "` (10) + `😀` (2 UTF-16) + `"; ` (3) = 15 UTF-16 before `x.`.
        items_u16 = request_comp(6, opt_uri, 1, 17)
        by_u16 = {item["label"]: item for item in items_u16}
        assert "or" in by_u16, f"missing UTF-16 snippet: {items_u16}"
        assert by_u16["or"]["textEdit"]["range"] == {
            "start": {"line": 1, "character": 15},
            "end": {"line": 1, "character": 17},
        }, by_u16["or"]
        assert by_u16["or"]["filterText"] == "x.or", by_u16["or"]

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
        assert proc.wait(timeout=5) == 0
        assert stderr_text == "", f"unexpected stderr: {stderr_text}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_custom_denim_path(lsp_bin: Path, tmp_dir: Path) -> None:
    real_denim = shutil.which("denim")
    assert real_denim is not None, "denim not found on PATH"
    marker = tmp_dir / "wrapper_used.txt"
    wrapper = tmp_dir / "custom-denim"
    wrapper.write_text(
        f"#!/bin/sh\necho invoked > {marker}\nexec {real_denim} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "capabilities": {},
                        "initializationOptions": {"denimPath": str(wrapper)},
                    },
                }
            )
        )
        proc.stdin.flush()
        reply = read_frame(proc.stdout)
        assert reply["id"] == 1 and "result" in reply

        doc_path = tmp_dir / "custom_path_test.den"
        doc_uri = path_to_uri(doc_path)
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": doc_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": "fn main() {}\n",
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        diag = read_frame(proc.stdout)
        assert diag["method"] == "textDocument/publishDiagnostics"
        assert diag["params"]["diagnostics"] == []
        assert marker.is_file(), "initializationOptions.denimPath wrapper was not invoked"

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 2, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def run_failure_case(lsp_bin: Path, doc_path: Path, doc_text: str, denim_path) -> tuple:
    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        init_params: dict = {"capabilities": {}}
        if denim_path is not None:
            init_params["initializationOptions"] = {"denimPath": denim_path}
        proc.stdin.write(
            encode_frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init_params})
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        assert init_reply["id"] == 1

        doc_uri = path_to_uri(doc_path)
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": doc_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": doc_text,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        diag_msg = read_frame(proc.stdout)
        assert diag_msg["method"] == "textDocument/publishDiagnostics"
        assert diag_msg["params"]["uri"] == doc_uri

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 2, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
        assert proc.wait(timeout=5) == 0
        return diag_msg, stderr_text
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_check_failure_reporting(lsp_bin: Path, tmp_dir: Path) -> None:
    sample_path = tmp_dir / "fail_case.den"
    sample_src = "fn main() {}\n"

    # 1. Repro: package layout error with stray pathprobe.den at package root (reported via JSON).
    walker_pkg = tmp_dir / "walker_repro"
    (walker_pkg / "src").mkdir(parents=True)
    (walker_pkg / "package.toml").write_text(
        '[package]\nname = "walker"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    walker_main = walker_pkg / "src" / "main.den"
    walker_src = "fn main() {}\n"
    walker_main.write_text(walker_src, encoding="utf-8")
    (walker_pkg / "pathprobe.den").write_text("fn main() {}\n", encoding="utf-8")
    walker_diag, _walker_err = run_failure_case(lsp_bin, walker_main, walker_src, None)
    diags = walker_diag["params"]["diagnostics"]
    assert len(diags) == 1, f"expected 1 line-1 diagnostic for walker repro: {diags}"
    assert diags[0]["range"]["start"]["line"] == 0 and diags[0]["severity"] == 1
    assert (
        "the package does not build:" in diags[0]["message"]
        and "pathprobe.den" in diags[0]["message"]
        and "src/" in diags[0]["message"]
    ), f"expected package build error naming pathprobe.den and src/: {diags[0]}"

    # 1b. Multiple errors in another file: line-1 summary names the first and counts the rest.
    multi_pkg = tmp_dir / "other_errs_pkg"
    (multi_pkg / "src").mkdir(parents=True)
    (multi_pkg / "package.toml").write_text(
        '[package]\nname = "other_errs"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    multi_main = multi_pkg / "src" / "main.den"
    multi_src = "fn main() {}\n"
    multi_main.write_text(multi_src, encoding="utf-8")
    (multi_pkg / "src" / "bad.den").write_text(
        "fn f() -> int {\n    a: int = \"x\"\n    b: int = \"y\"\n    return a + b\n}\n",
        encoding="utf-8",
    )
    multi_diag, _ = run_failure_case(lsp_bin, multi_main, multi_src, None)
    mdiags = multi_diag["params"]["diagnostics"]
    assert len(mdiags) == 1, f"expected 1 line-1 diagnostic for other-file errors: {mdiags}"
    assert mdiags[0]["range"]["start"]["line"] == 0 and mdiags[0]["severity"] == 1
    assert (
        "the package does not build:" in mdiags[0]["message"]
        and "bad.den:2)" in mdiags[0]["message"]
        and "and 1 more in other files" in mdiags[0]["message"]
    ), f"expected summary with bad.den:2 and remaining count: {mdiags[0]}"

    # 2. Could not start binary: names the tried path in both stderr and line-1 diagnostic.
    missing_bin = str(tmp_dir / "no-such-denim-binary")
    start_diag, start_err = run_failure_case(lsp_bin, sample_path, sample_src, missing_bin)
    diags = start_diag["params"]["diagnostics"]
    assert len(diags) == 1, f"expected 1 diagnostic for missing binary: {diags}"
    assert diags[0]["range"]["start"]["line"] == 0 and diags[0]["severity"] == 1
    assert "could not start" in diags[0]["message"] and missing_bin in diags[0]["message"], (
        f"bad start-failure diagnostic: {diags[0]}"
    )
    assert "could not start" in start_err and missing_bin in start_err, (
        f"bad start-failure stderr log: {start_err!r}"
    )

    # 3. Empty stdout with multi-line stderr (including leading blank line).
    empty_wrapper = tmp_dir / "denim-empty-stdout"
    empty_wrapper.write_text(
        "#!/bin/sh\n"
        "printf '\\nfirst error line from denim\\nsecond detail line\\n' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    empty_wrapper.chmod(empty_wrapper.stat().st_mode | stat.S_IXUSR)
    empty_diag, empty_err = run_failure_case(lsp_bin, sample_path, sample_src, str(empty_wrapper))
    diags = empty_diag["params"]["diagnostics"]
    assert len(diags) == 1, f"expected 1 diagnostic for empty stdout: {diags}"
    assert diags[0]["range"]["start"]["line"] == 0 and diags[0]["severity"] == 1
    assert diags[0]["message"] == "first error line from denim", f"bad empty-stdout diag: {diags[0]}"
    assert (
        "empty stdout" in empty_err
        and "first error line from denim" in empty_err
        and "second detail line" in empty_err
    ), f"bad empty-stdout stderr log: {empty_err!r}"

    # 4a. Bad JSON with stderr: stderr logs where JSON failed, line-1 diagnostic holds first stderr line.
    bad_json_wrapper = tmp_dir / "denim-bad-json"
    bad_json_wrapper.write_text(
        "#!/bin/sh\n"
        "printf '{\\n  \"version\": oops\\n}'\n"
        "printf 'compiler panic on stdout\\nmore details\\n' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    bad_json_wrapper.chmod(bad_json_wrapper.stat().st_mode | stat.S_IXUSR)
    bj_diag, bj_err = run_failure_case(lsp_bin, sample_path, sample_src, str(bad_json_wrapper))
    diags = bj_diag["params"]["diagnostics"]
    assert len(diags) == 1, f"expected 1 diagnostic for bad JSON: {diags}"
    assert diags[0]["range"]["start"]["line"] == 0 and diags[0]["severity"] == 1
    assert diags[0]["message"] == "compiler panic on stdout", f"bad JSON diag with stderr: {diags[0]}"
    assert "bad JSON" in bj_err and "line 2, col 14" in bj_err and "byte 15" in bj_err, (
        f"expected bad JSON location in stderr log: {bj_err!r}"
    )

    # 4b. Bad JSON with empty stderr: line-1 diagnostic reports where JSON parsing failed.
    bad_json_quiet = tmp_dir / "denim-bad-json-quiet"
    bad_json_quiet.write_text(
        "#!/bin/sh\n"
        "printf '{\"version\": 1, \"diagnostics\": ['\n"
        "exit 0\n",
        encoding="utf-8",
    )
    bad_json_quiet.chmod(bad_json_quiet.stat().st_mode | stat.S_IXUSR)
    bjq_diag, bjq_err = run_failure_case(lsp_bin, sample_path, sample_src, str(bad_json_quiet))
    diags = bjq_diag["params"]["diagnostics"]
    assert len(diags) == 1, f"expected 1 diagnostic for bad JSON (quiet stderr): {diags}"
    assert diags[0]["range"]["start"]["line"] == 0 and diags[0]["severity"] == 1
    assert "bad JSON" in diags[0]["message"] and "line 1, col 32" in diags[0]["message"], (
        f"expected bad JSON location in diagnostic: {diags[0]}"
    )
    assert "bad JSON" in bjq_err and "line 1, col 32" in bjq_err, (
        f"expected bad JSON location in stderr log: {bjq_err!r}"
    )


def utf16_col_of(source: str, line_0: int, needle: str) -> tuple[int, int]:
    """Return (start_utf16, end_utf16) of `needle` on 0-based `line_0`."""
    line = source.splitlines()[line_0]
    idx = line.index(needle)
    start_u16 = len(line[:idx].encode("utf-16-le")) // 2
    end_u16 = len(line[: idx + len(needle)].encode("utf-16-le")) // 2
    return start_u16, end_u16


def test_definition(lsp_bin: Path, tmp_dir: Path) -> None:
    pkg_dir = tmp_dir / "defpkg"
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.toml").write_text(
        '[package]\nname = "defpkg"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    helper_path = pkg_dir / "src" / "helper.den"
    helper_src = (
        '/* café 😀 */ fn remote_add(tag: string, x: int) -> int {\n'
        "    return tag.len + x\n"
        "}\n"
    )
    helper_path.write_text(helper_src, encoding="utf-8")

    main_path = pkg_dir / "src" / "main.den"
    main_src = (
        "use std.fs\n"                                                  # line 0
        "\n"                                                            # line 1
        "fn main() {\n"                                                 # line 2
        '    /* café 😀 */ local_val := 41\n'                           # line 3
        '    sum := remote_add("café 😀", local_val)\n'                 # line 4
        '    if "café 😀".len > 0 { _ := remote_add("ok", sum) }\n'     # line 5
        '    if "café 😀".len > 0 { _ := fs.read("café 😀") }\n'        # line 6
        "}\n"                                                           # line 7
    )
    main_path.write_text(main_src, encoding="utf-8")
    if sys.platform == "darwin":
        assert str(main_path).startswith("/var/"), f"expected /var/... path on macOS, got {main_path}"
    main_uri = path_to_uri(main_path)
    helper_uri = path_to_uri(helper_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        assert init_reply["id"] == 1
        assert init_reply["result"]["capabilities"]["definitionProvider"] is True

        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": main_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": main_src,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        diag = read_frame(proc.stdout)
        assert diag["params"]["diagnostics"] == [], f"unexpected defpkg diagnostics: {diag}"

        def request_def(req_id: int, uri: str, line: int, ch: int):
            proc.stdin.write(
                encode_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "textDocument/definition",
                        "params": {
                            "textDocument": {"uri": uri},
                            "position": {"line": line, "character": ch},
                        },
                    }
                )
            )
            proc.stdin.flush()
            reply = read_frame(proc.stdout)
            assert reply["id"] == req_id, f"unexpected definition reply id: {reply}"
            return reply["result"]

        # 1. Local variable on a line containing non-ASCII text (2-byte UTF-8 + 4-byte emoji),
        #    whose declaration is also after non-ASCII text on line 3.
        use_local_s, _ = utf16_col_of(main_src, 4, "local_val")
        def_local_s, def_local_e = utf16_col_of(main_src, 3, "local_val")
        local_loc = request_def(2, main_uri, 4, use_local_s + 2)
        assert local_loc == {
            "uri": main_uri,
            "range": {
                "start": {"line": 3, "character": def_local_s},
                "end": {"line": 3, "character": def_local_e},
            },
        }, f"bad local definition: {local_loc}"

        # 2. Function in another file, queried after non-ASCII text on line 5,
        #    and declared after non-ASCII text on helper.den line 0.
        use_remote_s, _ = utf16_col_of(main_src, 5, "remote_add")
        def_remote_s, def_remote_e = utf16_col_of(helper_src, 0, "remote_add")
        remote_loc = request_def(3, main_uri, 5, use_remote_s + 3)
        assert remote_loc == {
            "uri": helper_uri,
            "range": {
                "start": {"line": 0, "character": def_remote_s},
                "end": {"line": 0, "character": def_remote_e},
            },
        }, f"bad cross-file definition (caller path + UTF-16 check): {remote_loc}"

        # 3. Std member (`fs.read`) queried after non-ASCII text on line 6.
        use_read_s, _ = utf16_col_of(main_src, 6, "read")
        std_loc = request_def(4, main_uri, 6, use_read_s + 1)
        assert std_loc is not None, "expected std member definition"
        std_file = Path(urllib.parse.unquote(std_loc["uri"].removeprefix("file://")))
        assert std_file.is_file(), f"std definition file missing: {std_loc}"
        assert std_file.as_posix().endswith("std/fs/fs.den"), f"unexpected std file: {std_loc}"
        std_text = std_file.read_text(encoding="utf-8")
        std_line_0 = std_loc["range"]["start"]["line"]
        std_s, std_e = utf16_col_of(std_text, std_line_0, "read")
        assert std_loc["range"] == {
            "start": {"line": std_line_0, "character": std_s},
            "end": {"line": std_line_0, "character": std_e},
        }, f"bad std definition range: {std_loc}"

        # 4. Null positions (keyword, literal, whitespace, unknown doc).
        kw_s, _ = utf16_col_of(main_src, 5, "if")
        assert request_def(5, main_uri, 5, kw_s) is None
        lit_s, _ = utf16_col_of(main_src, 3, "41")
        assert request_def(6, main_uri, 3, lit_s) is None
        assert request_def(7, main_uri, 1, 0) is None
        assert request_def(8, path_to_uri(pkg_dir / "src" / "missing.den"), 0, 0) is None

        # 5. Unsaved buffer edit via didChange (not written to disk) resolves via --stdin.
        unsaved_src = main_src.replace(
            '    /* café 😀 */ local_val := 41\n',
            '    /* café 😀 */ unsaved_local := 41\n    local_val := unsaved_local\n',
        )
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": main_uri, "version": 2},
                        "contentChanges": [{"text": unsaved_src}],
                    },
                }
            )
        )
        proc.stdin.flush()
        diag2 = read_frame(proc.stdout)
        assert diag2["params"]["diagnostics"] == [], f"unexpected unsaved diagnostics: {diag2}"

        use_u_s, _ = utf16_col_of(unsaved_src, 4, "unsaved_local")
        def_u_s, def_u_e = utf16_col_of(unsaved_src, 3, "unsaved_local")
        unsaved_loc = request_def(9, main_uri, 4, use_u_s + 2)
        assert unsaved_loc == {
            "uri": main_uri,
            "range": {
                "start": {"line": 3, "character": def_u_s},
                "end": {"line": 3, "character": def_u_e},
            },
        }, f"bad unsaved definition: {unsaved_loc}"

        proc.stdin.write(
            encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"})
            + encode_frame({"jsonrpc": "2.0", "method": "exit"})
        )
        proc.stdin.flush()
        shut = read_frame(proc.stdout)
        assert shut["id"] == 99 and shut["result"] is None
        rc = proc.wait(timeout=5)
        assert rc == 0, f"expected clean exit 0, got {rc}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_use_import_definition(lsp_bin: Path, tmp_dir: Path) -> None:
    root = tmp_dir / "usedef"

    # 1. dep_lib: has src/lib.den + src/extra.den -> jumps to src/lib.den.
    dep_lib = root / "dep_lib"
    (dep_lib / "src").mkdir(parents=True, exist_ok=True)
    (dep_lib / "package.toml").write_text('[package]\nname = "dep_lib"\nversion = "0.1.0"\n', encoding="utf-8")
    (dep_lib / "src" / "lib.den").write_text("pub const A: int = 1\n", encoding="utf-8")
    (dep_lib / "src" / "extra.den").write_text("pub const B: int = 2\n", encoding="utf-8")

    # 2. dep_named: has src/dep_named.den + src/other.den -> jumps to src/dep_named.den.
    dep_named = root / "dep_named"
    (dep_named / "src").mkdir(parents=True, exist_ok=True)
    (dep_named / "package.toml").write_text('[package]\nname = "dep_named"\nversion = "0.1.0"\n', encoding="utf-8")
    (dep_named / "src" / "dep_named.den").write_text("pub const N: int = 3\n", encoding="utf-8")
    (dep_named / "src" / "other.den").write_text("pub const O: int = 4\n", encoding="utf-8")

    # 3. dep_single: has a single src/only.den -> jumps to src/only.den.
    dep_single = root / "dep_single"
    (dep_single / "src").mkdir(parents=True, exist_ok=True)
    (dep_single / "package.toml").write_text('[package]\nname = "dep_single"\nversion = "0.1.0"\n', encoding="utf-8")
    (dep_single / "src" / "only.den").write_text("pub const S: int = 5\n", encoding="utf-8")

    # 4. elog: multi-file package with no lib.den or elog.den -> jumps to elog/package.toml.
    dep_elog = root / "app" / "elog"
    (dep_elog / "src").mkdir(parents=True, exist_ok=True)
    (dep_elog / "package.toml").write_text('[package]\nname = "elog"\nversion = "0.1.0"\n', encoding="utf-8")
    (dep_elog / "src" / "codec.den").write_text("pub const VALUE: int = 6\n", encoding="utf-8")
    (dep_elog / "src" / "format.den").write_text("pub const FMT: int = 7\n", encoding="utf-8")
    (dep_elog / "src" / "journal.den").write_text("pub const JRN: int = 8\n", encoding="utf-8")

    app_dir = root / "app"
    (app_dir / "src").mkdir(parents=True, exist_ok=True)
    (app_dir / "package.toml").write_text(
        '[package]\nname = "app"\nversion = "0.1.0"\n\n'
        '[deps]\n'
        'dep_lib = { path = "../dep_lib" }\n'
        'dep_named = { path = "../dep_named" }\n'
        'dep_single = { path = "../dep_single" }\n'
        'elog = { path = "elog", allow = ["fs"] }\n',
        encoding="utf-8",
    )
    main_path = app_dir / "src" / "main.den"
    main_src = (
        "use dep_lib\n"       # line 0
        "use dep_named\n"     # line 1
        "use dep_single\n"    # line 2
        "use elog\n"          # line 3
        "use std.os\n"        # line 4
        "\n"                  # line 5
        "fn main() {\n"       # line 6
        "    _ := dep_lib.A + dep_named.N + dep_single.S + elog.VALUE\n"  # line 7
        "    _ := os.args()\n"                                             # line 8
        "}\n"                 # line 9
    )
    main_path.write_text(main_src, encoding="utf-8")
    main_uri = path_to_uri(main_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "rootUri": path_to_uri(app_dir),
                        "capabilities": {},
                    },
                }
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        assert init_reply["id"] == 1

        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": main_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": main_src,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        diag = read_frame(proc.stdout)
        assert diag["params"]["diagnostics"] == [], f"unexpected diagnostics: {diag}"

        def request_def(req_id: int, line: int, ch: int):
            proc.stdin.write(
                encode_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "textDocument/definition",
                        "params": {
                            "textDocument": {"uri": main_uri},
                            "position": {"line": line, "character": ch},
                        },
                    }
                )
            )
            proc.stdin.flush()
            reply = read_frame(proc.stdout)
            assert reply["id"] == req_id
            return reply["result"]

        zero_range = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}

        # 1-4: Local path deps follow lib.den -> <name>.den -> sole .den -> package.toml.
        assert request_def(10, 0, 5) == {"uri": path_to_uri(dep_lib / "src" / "lib.den"), "range": zero_range}
        assert request_def(11, 1, 5) == {"uri": path_to_uri(dep_named / "src" / "dep_named.den"), "range": zero_range}
        assert request_def(12, 2, 5) == {"uri": path_to_uri(dep_single / "src" / "only.den"), "range": zero_range}
        assert request_def(13, 3, 5) == {"uri": path_to_uri(dep_elog / "package.toml"), "range": zero_range}

        # 5: `use std.os` jumps to std/os/os.den whether cursor is on `os` or `std`.
        for req_id, ch in ((14, 9), (15, 5)):
            std_loc = request_def(req_id, 4, ch)
            assert std_loc is not None, f"expected std use definition at col {ch}"
            assert std_loc["range"] == zero_range, f"expected line 0 range: {std_loc}"
            std_file = Path(urllib.parse.unquote(std_loc["uri"].removeprefix("file://")))
            assert std_file.is_file(), f"std file missing: {std_loc}"
            assert std_file.as_posix().endswith("std/os/os.den"), f"unexpected std file: {std_loc}"

        # 6: `elog` at call site still jumps to `use elog` (line 3), so a second jump enters the library.
        elog_use_col, _ = utf16_col_of(main_src, 7, "elog")
        call_loc = request_def(16, 7, elog_use_col + 1)
        assert call_loc == {
            "uri": main_uri,
            "range": {"start": {"line": 3, "character": 4}, "end": {"line": 3, "character": 8}},
        }, f"expected qualifier definition to jump to `use elog`: {call_loc}"

        # 7: Go to References on `use elog` still finds both `use elog` and `elog.VALUE`.
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 17,
                    "method": "textDocument/references",
                    "params": {
                        "textDocument": {"uri": main_uri},
                        "position": {"line": 3, "character": 5},
                        "context": {"includeDeclaration": True},
                    },
                }
            )
        )
        proc.stdin.flush()
        refs_reply = read_frame(proc.stdout)
        assert refs_reply["id"] == 17
        ref_lines = sorted(r["range"]["start"]["line"] for r in refs_reply["result"])
        assert ref_lines == [3, 7], f"expected references on lines [3, 7], got {refs_reply['result']}"

        # 8: Unresolved `use missing_dep` returns null (never self-location).
        broken_src = "use missing_dep\n" + main_src
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": main_uri, "version": 2},
                        "contentChanges": [{"text": broken_src}],
                    },
                }
            )
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)  # diagnostics for broken_src
        assert request_def(18, 0, 6) is None, "unresolved `use` must return null, not self-location"

        proc.stdin.write(
            encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"})
            + encode_frame({"jsonrpc": "2.0", "method": "exit"})
        )
        proc.stdin.flush()
        shut = read_frame(proc.stdout)
        assert shut["id"] == 99 and shut["result"] is None
        rc = proc.wait(timeout=5)
        assert rc == 0, f"expected clean exit 0, got {rc}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_hover_sema(lsp_bin: Path, tmp_dir: Path) -> None:
    pkg_dir = tmp_dir / "hoverpkg"
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.toml").write_text(
        '[package]\nname = "hoverpkg"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    main_path = pkg_dir / "src" / "main.den"
    main_src = (
        "use std.io\n"                                                   # line 0
        "\n"                                                             # line 1
        "// Adds one to x.\n"                                            # line 2
        "fn add_one(x: int) -> int {\n"                                  # line 3
        "    return x + 1\n"                                             # line 4
        "}\n"                                                            # line 5
        "\n"                                                             # line 6
        "fn sum_items(items: []int) -> int {\n"                          # line 7
        "    mut total := 0\n"                                           # line 8
        "    for i in 0..items.len {\n"                                  # line 9
        "        total += items[i]\n"                                    # line 10
        "    }\n"                                                        # line 11
        "    return total\n"                                             # line 12
        "}\n"                                                            # line 13
        "\n"                                                             # line 14
        "fn main() {\n"                                                  # line 15
        '    /* café 😀 */ v := add_one(41)\n'                           # line 16
        "    _ := io.stdout().write_all(\"hi\")\n"                       # line 17
        "    xs := [1, 2, 3]\n"                                          # line 18
        "    _ := sum_items(xs) + v\n"                                   # line 19
        "}\n"                                                            # line 20
    )
    main_path.write_text(main_src, encoding="utf-8")
    main_uri = path_to_uri(main_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        assert init_reply["id"] == 1

        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": main_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": main_src,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        diag = read_frame(proc.stdout)
        assert diag["params"]["diagnostics"] == [], f"unexpected hoverpkg diagnostics: {diag}"

        def request_hover(req_id: int, line: int, ch: int):
            proc.stdin.write(
                encode_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "textDocument/hover",
                        "params": {
                            "textDocument": {"uri": main_uri},
                            "position": {"line": line, "character": ch},
                        },
                    }
                )
            )
            proc.stdin.flush()
            reply = read_frame(proc.stdout)
            assert reply["id"] == req_id, f"unexpected hover reply id: {reply}"
            return reply["result"]

        # 1. Hover on a fn with doc comment after non-ASCII text (2-byte UTF-8 + 4-byte emoji),
        #    checking both UTF-16 query column and returned UTF-16 range, with no file path.
        fn_s, fn_e = utf16_col_of(main_src, 16, "add_one")
        h_fn = request_hover(2, 16, fn_s + 2)
        assert h_fn is not None, "expected hover on add_one"
        val_fn = h_fn["contents"]["value"]
        assert val_fn.startswith("```denim\nfn add_one(x: int) -> int\n```\n\n---\n\nAdds one to x."), (
            f"bad fn+doc hover: {val_fn!r}"
        )
        assert ".den" not in val_fn, f"file path leaked into fn hover: {val_fn!r}"
        assert h_fn.get("range") == {
            "start": {"line": 16, "character": fn_s},
            "end": {"line": 16, "character": fn_e},
        }, f"bad UTF-16 hover range: {h_fn}"

        # 2. Hover on a std method (`write_all`) showing `std.io` header above signature and no file path.
        wa_s, _ = utf16_col_of(main_src, 17, "write_all")
        h_std = request_hover(3, 17, wa_s + 2)
        assert h_std is not None, "expected hover on io.Output.write_all"
        val_std = h_std["contents"]["value"]
        assert val_std.startswith("```denim\nstd.io\n") and "write_all" in val_std, f"bad std method hover: {val_std!r}"
        assert ".den" not in val_std, f"file path leaked into std hover: {val_std!r}"

        # 3. Hover on a local with prover facts (`i` inside `for i in 0..items.len`).
        i_s, _ = utf16_col_of(main_src, 10, "[i]")
        h_local = request_hover(4, 10, i_s + 1)
        assert h_local is not None, "expected hover on loop local i"
        val_local = h_local["contents"]["value"]
        assert "```denim\n" in val_local and "i:" in val_local, f"bad local hover: {val_local!r}"
        assert "\n\n---\n\nknown\n" in val_local, f"missing known facts section: {val_local!r}"
        known_section = val_local.split("\n\n---\n\nknown\n", 1)[1].split("\n\n", 1)[0]
        fact_lines = known_section.splitlines()
        assert any("i" in line and "items.len" in line for line in fact_lines), (
            f"expected prover fact for i in 0..items.len, got: {val_local!r}"
        )
        assert ".den" not in val_local, f"file path leaked into local hover: {val_local!r}"

        # 4. Hover on a keyword (`return` on line 4) returns null.
        kw_s, _ = utf16_col_of(main_src, 4, "return")
        assert request_hover(5, 4, kw_s + 1) is None

        # 5. Completion for `add_one` includes its doc comment as LSP `documentation`.
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "textDocument/completion",
                    "params": {
                        "textDocument": {"uri": main_uri},
                        "position": {"line": 16, "character": fn_s + 2},
                    },
                }
            )
        )
        proc.stdin.flush()
        comp_reply = read_frame(proc.stdout)
        assert comp_reply["id"] == 6
        add_one_comp = next((item for item in comp_reply["result"] if item["label"] == "add_one"), None)
        assert add_one_comp is not None and add_one_comp.get("documentation") == {
            "kind": "markdown",
            "value": "Adds one to x.",
        }, f"expected completion documentation for add_one: {add_one_comp}"

        proc.stdin.write(
            encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"})
            + encode_frame({"jsonrpc": "2.0", "method": "exit"})
        )
        proc.stdin.flush()
        shut = read_frame(proc.stdout)
        assert shut["id"] == 99 and shut["result"] is None
        rc = proc.wait(timeout=5)
        assert rc == 0, f"expected clean exit 0, got {rc}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_concepts_hover_and_claim_quickfix(lsp_bin: Path, tmp_dir: Path) -> None:
    """Hover leaves out concepts; codeAction offers "claim `Show` here"."""
    pkg_dir = tmp_dir / "claimpkg"
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.toml").write_text(
        '[package]\nname = "claimpkg"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    main_path = pkg_dir / "src" / "main.den"
    main_src = (
        "pub concept Show {\n"                         # line 0
        "    fn show(self) -> int\n"               # line 1
        "}\n"                                      # line 2
        "\n"                                       # line 3
        "pub struct Plain {\n"                         # line 4
        "    a: int\n"                             # line 5
        "\n"                                       # line 6
        "    pub fn show(self) -> int {\n"             # line 7
        "        return self.a\n"                  # line 8
        "    }\n"                                  # line 9
        "}\n"                                      # line 10
        "\n"                                       # line 11
        "pub struct Has: Key {\n"                      # line 12
        "    a: int\n"                             # line 13
        "\n"                                       # line 14
        "    pub fn show(self) -> int {\n"             # line 15
        "        return self.a\n"                  # line 16
        "    }\n"                                  # line 17
        "}\n"                                      # line 18
        "\n"                                       # line 19
        "pub type Al = int\n"                          # line 20
        "\n"                                       # line 21
        "pub fn main() {}\n"                           # line 22
    )
    main_path.write_text(main_src, encoding="utf-8")
    main_uri = path_to_uri(main_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        assert read_frame(proc.stdout)["id"] == 1
        proc.stdin.write(
            encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            "uri": main_uri,
                            "languageId": "denim",
                            "version": 1,
                            "text": main_src,
                        }
                    },
                }
            )
        )
        proc.stdin.flush()
        diag = read_frame(proc.stdout)
        assert diag["params"]["diagnostics"] == [], f"unexpected claimpkg diagnostics: {diag}"

        next_id = [10]

        def request(method: str, params: dict):
            next_id[0] += 1
            proc.stdin.write(
                encode_frame({"jsonrpc": "2.0", "id": next_id[0], "method": method, "params": params})
            )
            proc.stdin.flush()
            reply = read_frame(proc.stdout)
            assert reply["id"] == next_id[0], f"unexpected reply id: {reply}"
            return reply["result"]

        def hover(line: int, ch: int):
            return request(
                "textDocument/hover",
                {"textDocument": {"uri": main_uri}, "position": {"line": line, "character": ch}},
            )

        def actions(line: int, ch: int):
            return request(
                "textDocument/codeAction",
                {
                    "textDocument": {"uri": main_uri},
                    "range": {"start": {"line": line, "character": ch}, "end": {"line": line, "character": ch}},
                    "context": {"diagnostics": []},
                },
            )

        # Hover shows the declaration, not which concepts it meets.
        for line, text in ((4, "struct Plain"), (7, "fn Plain.show"), (12, "struct ")):
            h = hover(line, 12)
            assert h is not None, f"expected hover on line {line}"
            value = h["contents"]["value"]
            assert text in value, value
            assert "concepts" not in value and "`Key`" not in value and "`Show`" not in value, value

        # A type with no claims gets `: Show` after its name.
        acts = actions(4, 12)
        titles = [a["title"] for a in acts]
        assert titles == ["claim `Key` here", "claim `Show` here"], f"unexpected actions: {titles}"
        show = acts[1]
        edits = show["edit"]["changes"][main_uri]
        assert edits == [
            {
                "range": {"start": {"line": 4, "character": 16}, "end": {"line": 4, "character": 16}},
                "newText": ": Show",
            }
        ], f"bad claim edit: {edits}"
        assert apply_text_edits(main_src, edits).splitlines()[4] == "pub struct Plain: Show {"

        # A type with a claim gets `, Show` after it, and never its claimed concept again.
        acts = actions(12, 12)
        assert [a["title"] for a in acts] == ["claim `Show` here"], f"unexpected actions: {acts}"
        edits = acts[0]["edit"]["changes"][main_uri]
        assert apply_text_edits(main_src, edits).splitlines()[12] == "pub struct Has: Key, Show {"

        # On a method line the same edit goes to the type's first line.
        acts = actions(7, 12)
        assert [a["title"] for a in acts] == ["claim `Show` here"], f"unexpected actions: {acts}"
        edits = acts[0]["edit"]["changes"][main_uri]
        assert apply_text_edits(main_src, edits).splitlines()[4] == "pub struct Plain: Show {"

        # An alias, a function and a blank line get none.
        assert actions(20, 12) == []
        assert actions(22, 8) == []
        assert actions(3, 0) == []

        proc.stdin.write(
            encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"})
            + encode_frame({"jsonrpc": "2.0", "method": "exit"})
        )
        proc.stdin.flush()
        assert read_frame(proc.stdout)["id"] == 99
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_exit_without_shutdown(lsp_bin: Path) -> None:
    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None
    try:
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        rc = proc.wait(timeout=5)
        assert rc == 1, f"expected exit code 1 when exiting without shutdown, got {rc}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_phase0_and_phase1(lsp_bin: Path, tmp_dir: Path) -> None:
    ws_dir = tmp_dir / "phase1_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    ws_uri = path_to_uri(ws_dir)

    src_path = ws_dir / "app.den"
    src_uri = path_to_uri(src_path)
    src = (
        "// Header comment line 1\n"
        "// Header comment line 2\n"
        "use std.io\n"
        "\n"
        "enum Color {\n"
        "    Red\n"
        "    Blue\n"
        "}\n"
        "\n"
        "struct Counter {\n"
        "    val: int\n"
        "\n"
        "    /// Add delta to counter.\n"
        "    fn add(mut self, delta: int, scale: int) -> int {\n"
        "        self.val += delta * scale\n"
        "        return self.val\n"
        "    }\n"
        "}\n"
        "\n"
        "fn helper(a: int, b: int) -> int {\n"
        "    return a + b\n"
        "}\n"
        "\n"
        "fn main() {\n"
        "    mut c := Counter{val: 1}\n"
        "    // helper in comment should not highlight\n"
        "    r1 := helper(10, 20)\n"
        "    r2 := c.add(r1, 2)\n"
        "    _ := Color.Red\n"
        "    _ := r2\n"
        "    _ := io.stdout()\n"
        "}\n"
    )
    src_path.write_text(src, encoding="utf-8")

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    def send(msg: dict) -> None:
        proc.stdin.write(encode_frame(msg))
        proc.stdin.flush()

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "processId": None,
                    "rootUri": ws_uri,
                    "workspaceFolders": [{"uri": ws_uri, "name": "phase1_ws"}],
                    "capabilities": {},
                },
            }
        )
        init_res = read_frame(proc.stdout)
        assert init_res["id"] == 1
        pkg_toml = (LSP_DIR / "package.toml").read_text(encoding="utf-8")
        expected_ver = next(
            l.split("=", 1)[1].strip().strip('"')
            for l in pkg_toml.splitlines()
            if l.strip().startswith("version")
        )
        assert init_res["result"]["serverInfo"]["version"] == expected_ver
        send({"jsonrpc": "2.0", "method": "initialized", "params": {}})

        # 1. didOpen with version -> publishDiagnostics includes version.
        send(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": src_uri,
                        "languageId": "denim",
                        "version": 1,
                        "text": src,
                    }
                },
            }
        )
        diag1 = read_frame(proc.stdout)
        assert diag1["method"] == "textDocument/publishDiagnostics"
        assert diag1["params"]["version"] == 1
        assert diag1["params"]["diagnostics"] == [], f"unexpected diags: {diag1}"

        # 2. Incremental didChange: edit `10` -> `15` on line 26 (`    r1 := helper(10, 20)`).
        send(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didChange",
                "params": {
                    "textDocument": {"uri": src_uri, "version": 2},
                    "contentChanges": [
                        {
                            "range": {
                                "start": {"line": 26, "character": 17},
                                "end": {"line": 26, "character": 19},
                            },
                            "text": "15",
                        }
                    ],
                },
            }
        )
        diag2 = read_frame(proc.stdout)
        assert diag2["method"] == "textDocument/publishDiagnostics"
        assert diag2["params"]["version"] == 2
        assert diag2["params"]["diagnostics"] == [], f"incremental edit broke check: {diag2}"

        # 3. $/cancelRequest + didSave (no error; didSave triggers fresh check).
        send({"jsonrpc": "2.0", "method": "$/cancelRequest", "params": {"id": 999}})
        send({"jsonrpc": "2.0", "method": "textDocument/didSave", "params": {"textDocument": {"uri": src_uri}}})
        diag3 = read_frame(proc.stdout)
        assert diag3["method"] == "textDocument/publishDiagnostics"
        assert diag3["params"]["diagnostics"] == []

        # 4. Hierarchical documentSymbol (struct fields & enum variants in children + detail).
        send(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "textDocument/documentSymbol",
                "params": {"textDocument": {"uri": src_uri}},
            }
        )
        ds = read_frame(proc.stdout)["result"]
        by_name = {s["name"]: s for s in ds}
        assert "Color" in by_name and "children" in by_name["Color"], f"missing Color children: {ds}"
        assert [c["name"] for c in by_name["Color"]["children"]] == ["Red", "Blue"]
        assert all(c["kind"] == 22 for c in by_name["Color"]["children"])
        assert "Counter" in by_name and "children" in by_name["Counter"], f"missing Counter children: {ds}"
        assert [c["name"] for c in by_name["Counter"]["children"]] == ["val"]
        assert by_name["Counter"]["children"][0]["kind"] == 8
        assert "fn helper" in by_name["helper"].get("detail", "")

        # 5. foldingRange (header comment + brace blocks).
        send(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "textDocument/foldingRange",
                "params": {"textDocument": {"uri": src_uri}},
            }
        )
        folds = read_frame(proc.stdout)["result"]
        assert any(f["startLine"] == 0 and f["endLine"] == 1 and f.get("kind") == "comment" for f in folds), f"missing comment fold: {folds}"
        assert any(f["startLine"] == 9 and f["endLine"] == 16 for f in folds), f"missing struct Counter fold: {folds}"
        assert any(f["startLine"] == 23 and f["endLine"] == 30 for f in folds), f"missing main fold: {folds}"

        # 6. documentHighlight (c on line 24 is Write kind 3; c on line 27 is Read kind 2).
        send(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "textDocument/documentHighlight",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 24, "character": 8},
                },
            }
        )
        hls = read_frame(proc.stdout)["result"]
        assert len(hls) == 2, f"expected 2 highlights for `c`: {hls}"
        assert hls[0]["kind"] == 3 and hls[0]["range"]["start"]["line"] == 24
        assert hls[1]["kind"] == 2 and hls[1]["range"]["start"]["line"] == 27

        # 7. selectionRange on `c.add` (line 27, char 12 inside `add`).
        send(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "textDocument/selectionRange",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "positions": [{"line": 27, "character": 13}],
                },
            }
        )
        sels = read_frame(proc.stdout)["result"]
        assert len(sels) == 1
        chain = []
        cur = sels[0]
        while cur is not None:
            chain.append(cur["range"])
            cur = cur.get("parent")
        assert len(chain) >= 4, f"expected nested selection chain: {chain}"
        assert chain[0] == {"start": {"line": 27, "character": 12}, "end": {"line": 27, "character": 15}}
        assert chain[1] == {"start": {"line": 27, "character": 10}, "end": {"line": 27, "character": 15}}

        # 8. signatureHelp on `helper(15, 20)` at arg 1 (line 26, char 21) and `c.add(r1, 2)` at arg 1 (line 27, char 20).
        send(
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "textDocument/signatureHelp",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 26, "character": 21},
                },
            }
        )
        sh1 = read_frame(proc.stdout)["result"]
        assert sh1 is not None and len(sh1["signatures"]) == 1, f"bad sig help 1: {sh1}"
        assert sh1["activeParameter"] == 1
        assert [p["label"] for p in sh1["signatures"][0]["parameters"]] == ["a: int", "b: int"]

        send(
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "textDocument/signatureHelp",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 27, "character": 20},
                },
            }
        )
        sh2 = read_frame(proc.stdout)["result"]
        assert sh2 is not None and len(sh2["signatures"]) == 1, f"bad sig help 2: {sh2}"
        assert sh2["activeParameter"] == 1
        assert [p["label"] for p in sh2["signatures"][0]["parameters"]] == ["delta: int", "scale: int"]

        # 9. workspace/symbol search for `count` -> finds Counter and Counter.add.
        send(
            {
                "jsonrpc": "2.0",
                "id": 16,
                "method": "workspace/symbol",
                "params": {"query": "count"},
            }
        )
        ws_syms = read_frame(proc.stdout)["result"]
        ws_names = [s["name"] for s in ws_syms]
        assert "Counter" in ws_names, f"expected Counter in workspace symbols: {ws_syms}"

        # 10. typeDefinition on `c` (line 27, char 10) -> struct Counter (line 9).
        send(
            {
                "jsonrpc": "2.0",
                "id": 17,
                "method": "textDocument/typeDefinition",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 27, "character": 10},
                },
            }
        )
        tdef = read_frame(proc.stdout)["result"]
        assert tdef is not None and tdef["uri"] == src_uri and tdef["range"]["start"]["line"] == 9, f"bad typeDef: {tdef}"

        # 11. implementation on `Counter` (line 9, char 8) -> its declaration, where its methods are.
        send(
            {
                "jsonrpc": "2.0",
                "id": 18,
                "method": "textDocument/implementation",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 9, "character": 8},
                },
            }
        )
        impls = read_frame(proc.stdout)["result"]
        assert len(impls) == 1 and impls[0]["range"]["start"]["line"] == 9, f"bad impls: {impls}"

        # 12. references on `helper` (line 26, char 12) -> def (line 19) + call (line 26); skips comment on line 25!
        send(
            {
                "jsonrpc": "2.0",
                "id": 19,
                "method": "textDocument/references",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 26, "character": 12},
                    "context": {"includeDeclaration": True},
                },
            }
        )
        refs_all = read_frame(proc.stdout)["result"]
        assert [r["range"]["start"]["line"] for r in refs_all] == [19, 26], f"bad refs(all): {refs_all}"

        send(
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "textDocument/references",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 26, "character": 12},
                    "context": {"includeDeclaration": False},
                },
            }
        )
        refs_no_decl = read_frame(proc.stdout)["result"]
        assert [r["range"]["start"]["line"] for r in refs_no_decl] == [26], f"bad refs(no decl): {refs_no_decl}"

        # 13. prepareRename + rename on `helper` -> renames lines 21 & 28; rejects stdlib `stdout` and keyword `fn`.
        send(
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "textDocument/prepareRename",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 26, "character": 12},
                },
            }
        )
        prep = read_frame(proc.stdout)["result"]
        assert prep is not None and prep["placeholder"] == "helper", f"bad prepareRename: {prep}"

        send(
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "textDocument/prepareRename",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 30, "character": 13},
                },
            }
        )
        prep_std = read_frame(proc.stdout)["result"]
        assert prep_std is None, f"expected None refusing stdlib rename: {prep_std}"

        send(
            {
                "jsonrpc": "2.0",
                "id": 23,
                "method": "textDocument/rename",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 26, "character": 12},
                    "newName": "compute_sum",
                },
            }
        )
        ren = read_frame(proc.stdout)["result"]
        assert ren is not None and src_uri in ren["changes"], f"bad rename: {ren}"
        edits = ren["changes"][src_uri]
        assert [e["range"]["start"]["line"] for e in edits] == [19, 26]
        assert all(e["newText"] == "compute_sum" for e in edits)

        send(
            {
                "jsonrpc": "2.0",
                "id": 24,
                "method": "textDocument/rename",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 26, "character": 12},
                    "newName": "fn",
                },
            }
        )
        ren_kw = read_frame(proc.stdout)
        assert ren_kw["error"]["code"] == -32602, f"expected invalid ident error: {ren_kw}"

        # 14. semanticTokens/full -> verify semantic classification of namespace, struct, enum, method, function, param, variable, property.
        send(
            {
                "jsonrpc": "2.0",
                "id": 25,
                "method": "textDocument/semanticTokens/full",
                "params": {"textDocument": {"uri": src_uri}},
            }
        )
        sem = read_frame(proc.stdout)["result"]
        data = sem["data"]
        assert len(data) > 0 and len(data) % 5 == 0, f"bad semanticTokens: {sem}"
        decoded = []
        line_acc = 0
        col_acc = 0
        for k in range(0, len(data), 5):
            dl, dc, ln, tt, tm = data[k : k + 5]
            line_acc += dl
            col_acc = dc if dl > 0 else col_acc + dc
            decoded.append((line_acc, col_acc, ln, tt, tm))
        # Line 2: `use std.io` -> `std` and `io` are namespace (0)
        assert any(l == 2 and tt == 0 for (l, c, ln, tt, tm) in decoded), f"missing namespace token: {decoded[:10]}"
        # Line 9: `struct Counter` -> Counter is struct (2) with declaration (1)
        assert any(l == 9 and tt == 2 and (tm & 1) for (l, c, ln, tt, tm) in decoded), f"missing struct decl token"
        # Line 15: `fn add(mut self, delta: int, scale: int)` -> add is method (7), delta is parameter (9)
        assert any(l == 13 and tt == 7 and (tm & 1) for (l, c, ln, tt, tm) in decoded), f"missing method decl token"
        assert any(l == 13 and tt == 9 and (tm & 1) for (l, c, ln, tt, tm) in decoded), f"missing param decl token"
        # Line 28: `helper` call is function (6)
        assert any(l == 26 and tt == 6 for (l, c, ln, tt, tm) in decoded), f"missing fn call token"
        # Line 29: `c` is mutable variable (10, mod & 4), `add` is method (7)
        assert any(l == 27 and tt == 10 and (tm & 4) for (l, c, ln, tt, tm) in decoded), f"missing mut var token"
        assert any(l == 27 and tt == 7 for (l, c, ln, tt, tm) in decoded), f"missing method call token"

        # 15. inlayHint -> inferred `: int` on `r1 := helper(...)` & `r2 := c.add(...)` (and skips obvious `c := Counter{...}`).
        send(
            {
                "jsonrpc": "2.0",
                "id": 26,
                "method": "textDocument/inlayHint",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "range": {"start": {"line": 23, "character": 0}, "end": {"line": 31, "character": 0}},
                },
            }
        )
        hints = read_frame(proc.stdout)["result"]
        type_hints = [h for h in hints if isinstance(h.get("data"), dict) and h["data"].get("kind") == "type"]
        assert any(h["position"]["line"] == 26 and h["label"] == ": int" for h in type_hints), f"expected `: int` hint on r1: {hints}"
        assert any(h["position"]["line"] == 27 and h["label"] == ": int" for h in type_hints), f"expected `: int` hint on r2: {hints}"
        assert not any(h["position"]["line"] == 24 for h in type_hints), f"should skip obvious struct constructor on c: {hints}"

        # 15b. inlayHint/resolve on a local type (`Counter`) -> returns full struct hover tooltip + definition location.
        send(
            {
                "jsonrpc": "2.0",
                "id": 261,
                "method": "inlayHint/resolve",
                "params": {"data": {"kind": "type", "uri": src_uri, "type": "Counter"}},
            }
        )
        res_hint = read_frame(proc.stdout)["result"]
        assert "tooltip" in res_hint and "struct Counter" in res_hint["tooltip"]["value"], f"bad resolved hint tooltip: {res_hint}"
        assert "location" in res_hint and res_hint["location"]["range"]["start"]["line"] == 9, f"bad resolved hint loc: {res_hint}"

        # 15c. inlayHint/resolve on a stdlib type (`io.Output`) -> resolves stdlib hover + location.
        send(
            {
                "jsonrpc": "2.0",
                "id": 262,
                "method": "inlayHint/resolve",
                "params": {"data": {"kind": "type", "uri": src_uri, "type": "io.Output"}},
            }
        )
        res_std = read_frame(proc.stdout)["result"]
        assert "tooltip" in res_std and "Output" in res_std["tooltip"]["value"], f"bad std resolved hint: {res_std}"
        assert "{" in res_std["tooltip"]["value"], f"expected full struct body in std resolved tooltip: {res_std}"
        assert "location" in res_std and res_std["location"]["uri"].endswith(".den"), f"bad std resolved loc: {res_std}"

        # 16. codeLens -> `▶ Run` on `fn main()`.
        send(
            {
                "jsonrpc": "2.0",
                "id": 27,
                "method": "textDocument/codeLens",
                "params": {"textDocument": {"uri": src_uri}},
            }
        )
        lenses = read_frame(proc.stdout)["result"]
        assert len(lenses) == 1 and lenses[0]["range"]["start"]["line"] == 23, f"bad codeLens: {lenses}"
        assert lenses[0]["command"]["command"] == "denim.runFile"

        # 17. Inlay hints stability across >15 bindings when scrolling overlapping ranges.
        many_path = ws_dir / "many.den"
        many_uri = path_to_uri(many_path)
        many_lines = ["fn val(n: int) -> int { return n + 1 }", "fn main() {"]
        for k in range(16):
            many_lines.append(f"    v{k} := val({k})")
            many_lines.append(f"    _ := v{k}")
        many_lines.append("}")
        many_src = "\n".join(many_lines) + "\n"
        many_path.write_text(many_src, encoding="utf-8")
        send(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {"uri": many_uri, "languageId": "denim", "version": 1, "text": many_src}
                },
            }
        )
        _ = read_frame(proc.stdout)
        send(
            {
                "jsonrpc": "2.0",
                "id": 28,
                "method": "textDocument/inlayHint",
                "params": {
                    "textDocument": {"uri": many_uri},
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 40, "character": 0}},
                },
            }
        )
        many_hints = [h for h in read_frame(proc.stdout)["result"] if isinstance(h.get("data"), dict) and h["data"].get("kind") == "type"]
        assert len(many_hints) == 16, f"expected all 16 inlay hints without truncation, got {len(many_hints)}"

        # Clean shutdown
        send({"jsonrpc": "2.0", "id": 99, "method": "shutdown", "params": None})
        _ = read_frame(proc.stdout)
        send({"jsonrpc": "2.0", "method": "exit", "params": None})
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_compiler_meta_dynamic(lsp_bin: Path, tmp_dir: Path) -> None:
    """Verify `denim check --json --meta` dynamically extends keywords, builtin types, and builtin fns."""
    meta_dir = tmp_dir / "meta_test"
    meta_dir.mkdir(parents=True, exist_ok=True)
    real_denim = shutil.which("denim") or str(Path.home() / ".local" / "bin" / "denim")
    wrapper = meta_dir / "denim-meta-wrapper.sh"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "check" ] && [ "$2" = "--json" ] && [ "$3" = "--meta" ]; then\n'
        '  printf \'{"keywords":["yield"],"primitiveTypes":["f128"],"builtinTypes":["Decimal"],"builtinFns":["dbg"]}\\n\'\n'
        "  exit 0\n"
        "fi\n"
        f'exec "{real_denim}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    src_path = meta_dir / "meta_demo.den"
    src_uri = path_to_uri(src_path)
    src_text = (
        "fn main() {\n"
        "    x := 1\n"
        "    _ := x\n"
        "}\n"
    )
    src_path.write_text(src_text, encoding="utf-8")

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        def send(msg: dict) -> None:
            proc.stdin.write(encode_frame(msg))
            proc.stdin.flush()

        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "processId": None,
                    "rootUri": path_to_uri(meta_dir),
                    "initializationOptions": {"denimPath": str(wrapper)},
                    "capabilities": {},
                },
            }
        )
        init_res = read_frame(proc.stdout)
        assert init_res["id"] == 1
        send({"jsonrpc": "2.0", "method": "initialized", "params": {}})

        send(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {"uri": src_uri, "languageId": "denim", "version": 1, "text": src_text}
                },
            }
        )
        _ = read_frame(proc.stdout)

        # Rename to dynamically-loaded keyword `yield` must be rejected.
        send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "textDocument/rename",
                "params": {
                    "textDocument": {"uri": src_uri},
                    "position": {"line": 1, "character": 4},
                    "newName": "yield",
                },
            }
        )
        ren_err = read_frame(proc.stdout)
        assert "error" in ren_err, f"expected rename to reject dynamic keyword `yield`: {ren_err}"

        # Semantic tokens must classify dynamic builtinTypes (`Decimal`, `f128`) and builtinFns (`dbg`)
        # with defaultLibrary modifier (8), and skip dynamic keyword `yield`.
        sem_path = meta_dir / "sem_meta.den"
        sem_uri = path_to_uri(sem_path)
        sem_text = (
            "fn f(a: Decimal, b: f128) {\n"
            "    dbg(a)\n"
            "    yield\n"
            "}\n"
        )
        sem_path.write_text(sem_text, encoding="utf-8")
        send(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {"uri": sem_uri, "languageId": "denim", "version": 1, "text": sem_text}
                },
            }
        )
        _ = read_frame(proc.stdout)
        send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "textDocument/semanticTokens/full",
                "params": {"textDocument": {"uri": sem_uri}},
            }
        )
        sem_data = read_frame(proc.stdout)["result"]["data"]
        decoded = []
        line = 0
        col = 0
        for i in range(0, len(sem_data), 5):
            dl, dc, ln, tt, tm = sem_data[i : i + 5]
            line += dl
            col = dc if dl > 0 else col + dc
            decoded.append((line, col, ln, tt, tm))
        # Line 0: `Decimal` at col 8 (len 7) -> type(1) + defaultLibrary(8)
        assert (0, 8, 7, 1, 8) in decoded, f"expected Decimal as builtin type: {decoded}"
        # Line 0: `f128` at col 20 (len 4) -> type(1) + defaultLibrary(8)
        assert (0, 20, 4, 1, 8) in decoded, f"expected f128 as builtin primitive type: {decoded}"
        # Line 1: `dbg` at col 4 (len 3) -> function(6) + defaultLibrary(8)
        assert (1, 4, 3, 6, 8) in decoded, f"expected dbg as builtin fn: {decoded}"
        # Line 2: `yield` at col 4 must be skipped as a keyword
        assert not any(t[0] == 2 for t in decoded), f"expected dynamic keyword yield to be skipped: {decoded}"

        send({"jsonrpc": "2.0", "id": 99, "method": "shutdown", "params": None})
        _ = read_frame(proc.stdout)
        send({"jsonrpc": "2.0", "method": "exit", "params": None})
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


class LspSession:
    """A running server, for tests that send one request at a time."""

    def __init__(self, lsp_bin: Path, denim_path: Path | None = None, root_uri: str | None = None) -> None:
        self.proc = subprocess.Popen(
            [str(lsp_bin)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self.next_id = 100
        options = {} if denim_path is None else {"denimPath": str(denim_path)}
        init_params = {"capabilities": {}, "initializationOptions": options}
        if root_uri is not None:
            init_params["rootUri"] = root_uri
        self.request("initialize", init_params)
        self.notify("initialized", {})

    def send_raw(self, data: bytes) -> None:
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def notify(self, method: str, params: dict) -> None:
        self.send_raw(encode_frame({"jsonrpc": "2.0", "method": method, "params": params}))

    def request_raw(self, method: str, params, req_id=None) -> dict:
        if req_id is None:
            self.next_id += 1
            req_id = self.next_id
        self.send_raw(encode_frame({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}))
        while True:
            reply = read_frame(self.proc.stdout)
            if reply.get("method") != "textDocument/publishDiagnostics":
                assert reply["id"] == req_id, reply
                return reply

    def request(self, method: str, params, req_id=None):
        return self.request_raw(method, params, req_id=req_id).get("result")

    def open(self, uri: str, text: str) -> list:
        self.notify(
            "textDocument/didOpen",
            {"textDocument": {"uri": uri, "languageId": "denim", "version": 1, "text": text}},
        )
        return read_frame(self.proc.stdout)["params"]["diagnostics"]

    def change(self, uri: str, text: str) -> list:
        self.notify(
            "textDocument/didChange",
            {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": text}]},
        )
        return read_frame(self.proc.stdout)["params"]["diagnostics"]

    def hover(self, uri: str, line: int, ch: int) -> str:
        result = self.request(
            "textDocument/hover",
            {"textDocument": {"uri": uri}, "position": {"line": line, "character": ch}},
        )
        return "" if result is None else result["contents"]["value"]

    def check_hints(self, uri: str) -> dict:
        hints = self.request(
            "textDocument/inlayHint",
            {
                "textDocument": {"uri": uri},
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 1000, "character": 0}},
            },
        )
        by_line = {}
        for h in hints:
            if h.get("data") == "check":
                line = h["position"]["line"]
                assert line not in by_line, f"two check hints on line {line}: {hints}"
                by_line[line] = h
        return by_line

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)


CHECKS_SRC = (
    "fn pick(a: []int, w: []int) -> int { for I in w { for J in w {\n"  # line 0
    "    mut s := a[I] + a[J]\n"                    # line 1
    "    s += a[a[I]]\n"                              # line 2
    '    print("{a[J]} done")\n'                      # line 3
    "    s += a[\n"                                     # line 4
    "        I\n"                                     # line 5
    "    ]\n"                                           # line 6
    "    if s > 0 { return s } } }\n"                   # line 7
    "    return 0 }\n"                                  # line 8
    "fn main() {\n"                                     # line 9
    "    xs := [1, 2, 3]\n"                             # line 10
    "    _ := pick(xs, xs)\n"              # line 11
    "}\n"                                               # line 12
)


def test_check_ranges_and_hints(lsp_bin: Path, tmp_dir: Path) -> None:
    path = tmp_dir / "check_ranges.den"
    uri = path_to_uri(path)
    lsp = LspSession(lsp_bin)
    try:
        assert lsp.open(uri, CHECKS_SRC) == []

        # Line 1 `    mut s := a[I] + a[J]`: bounds inside `[...]`, overflow on the `+`.
        assert "Bounds check at runtime" in lsp.hover(uri, 1, 15)
        assert "Needs `I >= 0" in lsp.hover(uri, 1, 15)
        assert "Needs `J >= 0" in lsp.hover(uri, 1, 22)
        between = lsp.hover(uri, 1, 18)  # on `+`
        assert "Overflow check" in between and "Bounds" not in between, between
        # Left of every check: nothing is borrowed from further right or left.
        assert "check" not in lsp.hover(uri, 1, 9)

        # `a[a[I]]`: the inner index wins inside it, the outer one elsewhere.
        assert "Bounds check" in lsp.hover(uri, 2, 11)
        assert "Needs `a[I] >= 0" not in lsp.hover(uri, 2, 11)
        assert "Needs `a[I] >= 0" in lsp.hover(uri, 2, 9)

        # A check inside string interpolation ends at its `]`.
        assert "Bounds check" in lsp.hover(uri, 3, 14)
        assert "check" not in lsp.hover(uri, 3, 18)

        # A check spanning lines is found on its later lines.
        assert "Bounds check" in lsp.hover(uri, 5, 8)

        hints = lsp.check_hints(uri)
        assert hints[1]["label"] == "· bounds, overflow", hints
        assert hints[2]["label"].startswith("· ") and hints[2]["label"].count("bounds") == 1, hints
        tip = hints[1]["tooltip"]["value"]
        assert tip.count("Bounds check at runtime") == 2 and "Overflow check at runtime" in tip, tip
    finally:
        lsp.close()


def test_index_hover_names(lsp_bin: Path, tmp_dir: Path) -> None:
    uri = path_to_uri(tmp_dir / "index_hover.den")
    src = (
        "fn first(b: []int) -> int {\n"
        "    return b[0]\n"
        "}\n"
        "fn main() {\n"
        "    n := 5\n"
        "    print(first([n]))\n"
        "}\n"
    )
    lsp = LspSession(lsp_bin)
    try:
        assert lsp.open(uri, src) == []
        assert lsp.hover(uri, 1, 11).startswith("```denim\nb: []int\n```")
        for ch in (12, 14):  # `[` and `]`
            on_bracket = lsp.hover(uri, 1, ch)
            assert on_bracket.startswith("```denim\nb[0]: int\n```"), on_bracket
            assert "Bounds check" in on_bracket, on_bracket
        # The index literal shows the check alone; away from checks it keeps its type.
        assert lsp.hover(uri, 1, 13).startswith("Bounds check")
        assert "int" in lsp.hover(uri, 4, 9)
    finally:
        lsp.close()


HISTORY_SRC = """\
struct A { x: int }
fn next(xs: []int, m: int) -> int {
    mut n := m
    if n >= 0 && n < xs.len && n < 100 {
        n += 1
        return xs[n]
    }
    return 0
}
fn show(list: [3]int, from: [1]int) {
    mut a := A{x: 0}
    unsafe {
        a.x = from[0]
        p := RawMutPtr(a).slice(1)
        print(list[a.x])
        print(p[0].x)
    }
}
fn main() {
    print(next([1, 2, 3], 1))
    show([1, 2, 3], [1])
}
"""


def test_check_history_guard_and_bindings(lsp_bin: Path, tmp_dir: Path) -> None:
    """What the compiler says about a check, or the plain text when an older one says nothing."""
    path = tmp_dir / "check_history.den"
    uri = path_to_uri(path)
    real_denim = shutil.which("denim")
    out = subprocess.run(
        [real_denim, "check", "--json", "--stdin", str(path)], input=HISTORY_SRC, capture_output=True, text=True
    )
    report = json.loads(out.stdout)
    has_history = "bindings" in report
    log = tmp_dir / "denim_calls.txt"
    log.write_text("")
    wrapper = tmp_dir / "logging-denim"
    wrapper.write_text(f"#!/bin/sh\necho \"$*\" >> '{log}'\nexec '{real_denim}' \"$@\"\n", encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)

    lsp = LspSession(lsp_bin, wrapper)
    try:
        assert lsp.open(uri, HISTORY_SRC) == []

        def actions(line: int, ch: int) -> list:
            at = {"line": line, "character": ch}
            return lsp.request(
                "textDocument/codeAction",
                {
                    "textDocument": {"uri": uri},
                    "range": {"start": at, "end": at},
                    "context": {"diagnostics": []},
                },
            )

        hints = lsp.request(
            "textDocument/inlayHint",
            {
                "textDocument": {"uri": uri},
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 100, "character": 0}},
            },
        )
        types = [h["label"] if isinstance(h["label"], str) else h["label"][0]["value"] for h in hints if h.get("data") != "check"]
        assert ": int" in types, hints
        assert ("--hover" in log.read_text()) != has_history, log.read_text()

        ended = lsp.hover(uri, 5, 18)
        raw = lsp.hover(uri, 14, 19)
        if not has_history:
            assert "Bounds check at runtime\n\nNeeds `n < xs.len`" in ended, ended
            assert "Held until" not in ended and "raw pointer" not in raw, (ended, raw)
            assert actions(5, 18) == []
            return
        assert "Bounds check at runtime: index could be equal to length\n\nNeeds `n < xs.len`" in ended, ended
        assert "Held until line 5: `n += 1`" in ended, ended
        assert "A raw pointer may change `a`, so its value is not tracked." in raw, raw

        # From anywhere on the line, the edit replaces the whole statement.
        for ch in (18, 4):
            (fix,) = actions(5, ch)
            assert fix["title"] == "guard with `if n < xs.len`", fix
            (edit,) = fix["edit"]["changes"][uri]
            assert edit["range"] == {"start": {"line": 5, "character": 8}, "end": {"line": 5, "character": 20}}, edit
            assert edit["newText"] == "if n < xs.len {\n            return xs[n]\n        }", edit
        assert actions(7, 4) == []

        # Moved with its line while the code does not compile.
        broken = HISTORY_SRC.replace("    show([1", "    show(+[1")
        assert lsp.change(uri, broken) != []
        assert lsp.change(uri, "// one\n" + broken) != []
        moved = lsp.hover(uri, 6, 18)
        assert "Held until line 6: `n += 1`" in moved, moved
        assert actions(6, 18) == []
    finally:
        lsp.close()


def test_checks_survive_errors(lsp_bin: Path, tmp_dir: Path) -> None:
    path = tmp_dir / "check_retained.den"
    uri = path_to_uri(path)
    lsp = LspSession(lsp_bin)
    try:
        assert lsp.open(uri, CHECKS_SRC) == []
        clean = lsp.check_hints(uri)
        proved_before = lsp.hover(uri, 11, 12)

        # Line 2 edited into a syntax error, then two lines inserted above: two edits,
        # as an editor sends them.
        edited = CHECKS_SRC.replace("    s += a[a[I]]\n", "    s += a[a[I]] +\n    )\n")
        assert edited != CHECKS_SRC
        assert lsp.change(uri, edited) != []
        assert lsp.change(uri, "// one\n// two\n" + edited) != []
        kept = lsp.check_hints(uri)
        assert kept[3]["label"] == clean[1]["label"], (kept, clean)  # moved down with its line
        assert 4 not in kept, f"edited line must lose its hint: {kept}"
        assert 1 not in kept, kept
        assert sorted(kept) == [3, 7], kept
        stale = lsp.hover(uri, 3, 15)
        assert "From the last check that compiled." in stale, stale
        # A check proved before the edit is never shown as proved while stale.
        assert "proved" not in lsp.hover(uri, 13, 12), (proved_before, lsp.hover(uri, 13, 12))

        # The next clean check replaces everything.
        assert lsp.change(uri, CHECKS_SRC) == []
        assert lsp.check_hints(uri) == clean
        assert "last check that compiled" not in lsp.hover(uri, 1, 15)

        # A clean file without checks clears them.
        assert lsp.change(uri, "fn main() {\n}\n") == []
        assert lsp.check_hints(uri) == {}
    finally:
        lsp.close()


def test_json_edge_cases(lsp_bin: Path, tmp_dir: Path) -> None:
    path = tmp_dir / "json_edges.den"
    uri = path_to_uri(path)
    lsp = LspSession(lsp_bin)
    try:
        src = 'fn main() {\n    print("\U0001f600 \u00e9 \\t \\\\ \\"q\\"")\n}\n'
        # json.dumps writes the emoji as a surrogate pair and escapes the rest.
        frame = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": uri, "languageId": "denim", "version": 1, "text": src}},
            },
            ensure_ascii=True,
        ).encode("ascii")
        assert b"\\ud83d\\ude00" in frame
        lsp.send_raw(b"Content-Length: %d\r\n\r\n" % len(frame) + frame)
        assert read_frame(lsp.proc.stdout)["params"]["diagnostics"] == []
        edits = lsp.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 4, "insertSpaces": True}},
        )
        assert edits == [], f"decoded text should already be formatted: {edits}"

        for req_id in ('abc-"quoted"\\id', 7, 0):
            lsp.request("textDocument/documentSymbol", {"textDocument": {"uri": uri}}, req_id=req_id)

        for bad in (b"{", b'{"id":1,}', b'{"a":"\\u12"}', b"[1] trailing", b"[" * 200):
            lsp.send_raw(b"Content-Length: %d\r\n\r\n" % len(bad) + bad)
            reply = read_frame(lsp.proc.stdout)
            assert reply["error"]["code"] == -32700 and reply["id"] is None, (bad, reply)
        # The server is still usable afterwards.
        lsp.request("textDocument/documentSymbol", {"textDocument": {"uri": uri}})
    finally:
        lsp.close()


def test_package_docs_definition_refs_and_rename(lsp_bin: Path, tmp_dir: Path) -> None:
    root = tmp_dir / "pkgdocs"

    # Workspace package with `<pkg>.den` Markdown header (lists + backticks).
    helper_dir = root / "helper"
    (helper_dir / "src").mkdir(parents=True, exist_ok=True)
    (helper_dir / "package.toml").write_text(
        '[package]\nname = "helper"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    helper_den = helper_dir / "src" / "helper.den"
    helper_den.write_text(
        "// Small helper package.\n"
        "//\n"
        "// - `foo()` returns `1`\n"
        "// - `bar()` returns `2`\n"
        "\n"
        "pub fn foo() -> int {\n"
        "    return 1\n"
        "}\n",
        encoding="utf-8",
    )
    (helper_dir / "src" / "extra.den").write_text(
        "// Internal file header that must not be used as package docs.\n"
        "\n"
        "pub fn bar() -> int {\n"
        "    return 2\n"
        "}\n",
        encoding="utf-8",
    )

    # Workspace package without `<pkg>.den` -> no package doc, definition stays on `use`.
    nodoc_dir = root / "nodoc"
    (nodoc_dir / "src").mkdir(parents=True, exist_ok=True)
    (nodoc_dir / "package.toml").write_text(
        '[package]\nname = "nodoc"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (nodoc_dir / "src" / "only.den").write_text(
        "// File header in non-matching file.\n"
        "\n"
        "pub const VAL: int = 7\n",
        encoding="utf-8",
    )

    app_dir = root / "app"
    (app_dir / "src").mkdir(parents=True, exist_ok=True)
    (app_dir / "package.toml").write_text(
        '[package]\nname = "app"\nversion = "0.1.0"\n\n'
        '[deps]\n'
        'helper = { path = "../helper" }\n'
        'nodoc = { path = "../nodoc" }\n',
        encoding="utf-8",
    )
    main_path = app_dir / "src" / "main.den"
    main_src = (
        "use std.cli\n"                     # line 0
        "use helper\n"                       # line 1
        "use nodoc\n"                        # line 2
        "\n"                                 # line 3
        "fn main() {\n"                      # line 4
        "    _ := cli.parser([..]string{})\n"     # line 5
        "    _ := helper.foo() + nodoc.VAL + other()\n"  # line 6
        "}\n"                                # line 7
    )
    extra_path = app_dir / "src" / "extra.den"
    extra_src = (
        "use std.cli\n"                     # line 0
        "use helper\n"                       # line 1
        "\n"                                 # line 2
        "fn other() -> int {\n"              # line 3
        "    _ := cli.parser([..]string{})\n"     # line 4
        "    return helper.bar()\n"          # line 5
        "}\n"                                # line 6
    )
    main_path.write_text(main_src, encoding="utf-8")
    extra_path.write_text(extra_src, encoding="utf-8")
    main_uri = path_to_uri(main_path)
    extra_uri = path_to_uri(extra_path)

    lsp = LspSession(lsp_bin, root_uri=path_to_uri(root))
    try:
        diags = lsp.open(main_uri, main_src)
        assert diags == [], f"unexpected diagnostics: {diags}"

        # 1. Hover on `std.cli` renders Markdown header and covers all of `std.cli`.
        std_hover = lsp.request(
            "textDocument/hover",
            {"textDocument": {"uri": main_uri}, "position": {"line": 0, "character": 9}},
        )
        assert std_hover is not None, std_hover
        assert std_hover["contents"]["kind"] == "markdown", std_hover
        std_val = std_hover["contents"]["value"]
        assert std_val.startswith("```denim\nuse std.cli\n```\n\n---\n\n"), std_val
        assert "`[]string`" in std_val and "`parser(argv)`" in std_val, std_val
        assert std_hover["range"] == {
            "start": {"line": 0, "character": 4},
            "end": {"line": 0, "character": 11},
        }, std_hover

        # Hover on `cli` at call site also renders `std.cli` Markdown docs.
        cli_call_hover = lsp.hover(main_uri, 5, 11)
        assert cli_call_hover.startswith("```denim\nuse std.cli\n```\n\n---\n\n"), cli_call_hover
        assert "`[]string`" in cli_call_hover, cli_call_hover

        # Hover on workspace package `helper` renders Markdown list + backticks from `helper.den`.
        for line, ch in ((1, 5), (6, 12)):
            hval = lsp.hover(main_uri, line, ch)
            assert hval.startswith("```denim\nuse helper\n```\n\n---\n\n"), hval
            assert "- `foo()` returns `1`" in hval and "- `bar()` returns `2`" in hval, hval
            assert "Internal file header" not in hval, hval

        # Hover on workspace package `nodoc` (no `nodoc.den`) has no doc text.
        nodoc_hover = lsp.hover(main_uri, 2, 5)
        assert nodoc_hover == "```denim\nuse nodoc\n```", nodoc_hover

        # 2. Go-to-definition handles empty 1:1 range for `<pkg>.den` and falls back to `use` for `nodoc`.
        zero_range = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}
        cli_def = lsp.request(
            "textDocument/definition",
            {"textDocument": {"uri": main_uri}, "position": {"line": 5, "character": 11}},
        )
        assert cli_def is not None and cli_def["range"] == zero_range, cli_def
        assert cli_def["uri"].endswith("std/cli/cli.den"), cli_def

        helper_def = lsp.request(
            "textDocument/definition",
            {"textDocument": {"uri": main_uri}, "position": {"line": 6, "character": 12}},
        )
        assert helper_def == {"uri": path_to_uri(helper_den), "range": zero_range}, helper_def

        nodoc_def = lsp.request(
            "textDocument/definition",
            {"textDocument": {"uri": main_uri}, "position": {"line": 6, "character": 27}},
        )
        assert nodoc_def == {
            "uri": main_uri,
            "range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 9}},
        }, nodoc_def

        # 3. Refuse prepareRename and rename on package names (workspace packages with & without `<pkg>.den`, plus std).
        for line, ch in ((0, 9), (1, 5), (2, 5), (5, 11), (6, 12), (6, 27)):
            prep = lsp.request(
                "textDocument/prepareRename",
                {"textDocument": {"uri": main_uri}, "position": {"line": line, "character": ch}},
            )
            assert prep is None, f"expected prepareRename None at {line}:{ch}, got {prep}"
            ren_reply = lsp.request_raw(
                "textDocument/rename",
                {
                    "textDocument": {"uri": main_uri},
                    "position": {"line": line, "character": ch},
                    "newName": "renamed_pkg",
                },
            )
            assert "error" in ren_reply and ren_reply["error"]["code"] == -32602, (
                f"expected rename refusal at {line}:{ch}, got {ren_reply}"
            )

        # 4. Find-references on a package name finds all uses across files.
        helper_refs = lsp.request(
            "textDocument/references",
            {
                "textDocument": {"uri": main_uri},
                "position": {"line": 6, "character": 12},
                "context": {"includeDeclaration": True},
            },
        )
        helper_ref_pairs = sorted((r["uri"], r["range"]["start"]["line"]) for r in helper_refs)
        assert helper_ref_pairs == sorted([
            (main_uri, 1),
            (main_uri, 6),
            (extra_uri, 1),
            (extra_uri, 5),
        ]), f"expected cross-file helper refs, got {helper_refs}"

        cli_refs = lsp.request(
            "textDocument/references",
            {
                "textDocument": {"uri": main_uri},
                "position": {"line": 5, "character": 11},
                "context": {"includeDeclaration": True},
            },
        )
        cli_ref_pairs = sorted((r["uri"], r["range"]["start"]["line"]) for r in cli_refs)
        assert cli_ref_pairs == sorted([
            (main_uri, 0),
            (main_uri, 5),
            (extra_uri, 0),
            (extra_uri, 4),
        ]), f"expected cross-file std.cli refs, got {cli_refs}"
    finally:
        lsp.close()


def test_hover_method_invariant(lsp_bin: Path, tmp_dir: Path) -> None:
    real_denim = shutil.which("denim")
    assert real_denim is not None
    # An older compiler sends no `cond`, the source of the type's `assert`. A wrapper takes it
    # out to stand in for one.
    wrapper = tmp_dir / "denim_without_cond"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys\n"
        f"out = subprocess.run([{real_denim!r}] + sys.argv[1:], input=sys.stdin.buffer.read(), capture_output=True)\n"
        "text = out.stdout\n"
        "if '--json' in sys.argv and '--meta' not in sys.argv:\n"
        "    reply = json.loads(text)\n"
        "    for check in reply.get('checks', []):\n"
        "        check.pop('cond', None)\n"
        "    text = json.dumps(reply).encode()\n"
        "sys.stdout.buffer.write(text)\n",
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    check_invariant_hover(lsp_bin, tmp_dir, {}, "✓ Keeps `i >= 0`")
    check_invariant_hover(lsp_bin, tmp_dir, {"denimPath": str(wrapper)}, "Type invariant check proved")


def check_invariant_hover(lsp_bin: Path, tmp_dir: Path, options: dict, said: str) -> None:
    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        src_uri = path_to_uri(tmp_dir / "invariant_hover.den")
        src = (
            "struct Cursor {\n"                  # line 0
            "    i: int\n"                       # line 1
            "    assert(i >= 0)\n"               # line 2
            "\n"                                 # line 3
            "    fn reset(mut self, b: bool) {\n"  # line 4
            "        if b {\n"                   # line 5
            "            self.i = 0\n"           # line 6
            "            return\n"               # line 7
            "        }\n"                        # line 8
            "        self.i = 1\n"               # line 9
            "    }\n"                            # line 10
            "}\n"                                # line 11
            "fn main() {\n"                      # line 12
            "    mut c := Cursor{ i: 0 }\n"      # line 13
            "    c.reset(true)\n"                # line 14
            "}\n"                                # line 15
        )
        proc.stdin.write(
            encode_frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}, "initializationOptions": options}})
            + encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {"textDocument": {"uri": src_uri, "languageId": "denim", "version": 1, "text": src}},
                }
            )
        )
        proc.stdin.flush()
        read_frame(proc.stdout)  # initialize
        read_frame(proc.stdout)  # diagnostics

        def hover(req_id: int, line: int, ch: int) -> str:
            proc.stdin.write(
                encode_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "textDocument/hover",
                        "params": {"textDocument": {"uri": src_uri}, "position": {"line": line, "character": ch}},
                    }
                )
            )
            proc.stdin.flush()
            reply = read_frame(proc.stdout)
            return "" if reply["result"] is None else reply["result"]["contents"]["value"]

        # Two returns, one line in the hover.
        name = hover(2, 4, 7)
        assert name.count(said) == 1, f"bad method name hover: {name!r}"
        body = hover(3, 6, 17)
        assert said not in body, f"invariant shown in method body: {body!r}"
    finally:
        proc.kill()
        proc.wait()


def test_hover_with_syntax_error(lsp_bin: Path, tmp_dir: Path) -> None:
    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        src_uri = path_to_uri(tmp_dir / "broken_hover.den")
        src = (
            "use std.cli\n"                                        # line 0
            "use std.fs\n"                                         # line 1
            "use std.os\n"                                         # line 2
            "fn main() {\n"                                        # line 3
            "    mut p := cli.parser(os.args())\n"                 # line 4
            "    switch true {\n"                                  # line 5
            "    case true:\n"                                     # line 6
            "        file_arg := if fs.read(p.next()) then\n"      # line 7
            "    case false:\n"                                    # line 8
            "    }\n"                                              # line 9
            "}\n"                                                  # line 10
        )
        proc.stdin.write(
            encode_frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}})
            + encode_frame(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didOpen",
                    "params": {"textDocument": {"uri": src_uri, "languageId": "denim", "version": 1, "text": src}},
                }
            )
        )
        proc.stdin.flush()
        read_frame(proc.stdout)  # initialize
        read_frame(proc.stdout)  # diagnostics

        for req_id, word, said in ((2, "read", "fn read(path: string)"), (3, "next", "fn Parser.next(mut self)")):
            col = src.split("\n")[7].index(word)
            proc.stdin.write(
                encode_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "textDocument/hover",
                        "params": {"textDocument": {"uri": src_uri}, "position": {"line": 7, "character": col + 1}},
                    }
                )
            )
            proc.stdin.flush()
            result = read_frame(proc.stdout)["result"]
            assert result is not None and said in result["contents"]["value"], f"bad hover on {word}: {result}"
            assert result["range"]["start"] == {"line": 7, "character": col}, result
    finally:
        proc.kill()
        proc.wait()


def test_save_resync_cancel_and_multiline_clamp(lsp_bin: Path, tmp_dir: Path) -> None:
    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout and proc.stderr
    try:
        proc.stdin.write(encode_frame({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"processId": None, "rootUri": None, "capabilities": {}},
        }))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}}))
        proc.stdin.flush()

        # 1. Multi-line syntax error must be clamped to start_line.
        doc_path = tmp_dir / "save_cancel.den"
        doc_uri = doc_path.as_uri()
        bad_src = "fn main() {\n    a := 1\n    b := a +\n    c := 2\n    _ := c\n}\n"
        proc.stdin.write(encode_frame({
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {
                "textDocument": {
                    "uri": doc_uri,
                    "languageId": "denim",
                    "version": 1,
                    "text": bad_src,
                }
            },
        }))
        proc.stdin.flush()
        d1 = read_frame(proc.stdout)
        assert d1["method"] == "textDocument/publishDiagnostics"
        assert len(d1["params"]["diagnostics"]) >= 1
        for diag in d1["params"]["diagnostics"]:
            r = diag["range"]
            assert r["start"]["line"] == r["end"]["line"], f"expected single-line clamped range: {r}"

        # 2. didSave with `text` resyncs buffer and clears diagnostics.
        good_src = "fn main() {\n    a := 1\n    b := a + 2\n    _ := b\n}\n"
        proc.stdin.write(encode_frame({
            "jsonrpc": "2.0",
            "method": "textDocument/didSave",
            "params": {
                "textDocument": {"uri": doc_uri},
                "text": good_src,
            },
        }))
        proc.stdin.flush()
        d2 = read_frame(proc.stdout)
        assert d2["method"] == "textDocument/publishDiagnostics"
        assert d2["params"]["diagnostics"] == [], f"expected didSave text to clear errors: {d2}"

        # 3. Queued $/cancelRequest cancels an earlier request in the same batch with -32800.
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 900,
                "method": "textDocument/hover",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "position": {"line": 2, "character": 4},
                },
            })
            + encode_frame({
                "jsonrpc": "2.0",
                "method": "$/cancelRequest",
                "params": {"id": 900},
            })
        )
        proc.stdin.flush()
        cancel_reply = read_frame(proc.stdout)
        assert cancel_reply["id"] == 900
        assert cancel_reply["error"]["code"] == -32800, f"expected RequestCancelled: {cancel_reply}"

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 999, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_declaration(lsp_bin: Path, tmp_dir: Path) -> None:
    """textDocument/declaration resolves concept method declarations, call sites, and falls back to definitions."""
    pkg_dir = tmp_dir / "decl_pkg"
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.toml").write_text(
        '[package]\nname = "declpkg"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    main_path = pkg_dir / "src" / "main.den"
    main_src = (
        "pub concept Show {\n"                         # line 0
        "    fn show(self) -> int\n"                   # line 1
        "}\n"                                          # line 2
        "\n"                                           # line 3
        "pub concept Other {\n"                        # line 4
        "    fn show(self) -> int\n"                   # line 5
        "}\n"                                          # line 6
        "\n"                                           # line 7
        "pub struct Has: Show {\n"                     # line 8
        "    a: int\n"                                 # line 9
        "    pub fn show(self) -> int {\n"             # line 10
        "        return self.a\n"                      # line 11
        "    }\n"                                      # line 12
        "}\n"                                          # line 13
        "\n"                                           # line 14
        "pub struct Plain {\n"                         # line 15
        "    a: int\n"                                 # line 16
        "    pub fn show(self) -> int {\n"             # line 17
        "        return self.a\n"                      # line 18
        "    }\n"                                      # line 19
        "}\n"                                          # line 20
        "\n"                                           # line 21
        "fn helper() -> int {\n"                       # line 22
        "    return 42\n"                              # line 23
        "}\n"                                          # line 24
        "\n"                                           # line 25
        "pub fn main() {\n"                            # line 26
        "    h := Has{a: 1}\n"                         # line 27
        "    _ := h.show()\n"                          # line 28
        "    _ := helper()\n"                          # line 29
        "}\n"                                          # line 30
    )
    main_path.write_text(main_src, encoding="utf-8")
    main_uri = path_to_uri(main_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        assert init_reply["id"] == 1
        assert init_reply["result"]["capabilities"]["declarationProvider"] is True, init_reply

        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": main_uri,
                        "languageId": "denim",
                        "version": 1,
                        "text": main_src,
                    }
                },
            })
        )
        proc.stdin.flush()
        diag = read_frame(proc.stdout)
        assert diag["method"] == "textDocument/publishDiagnostics"

        def req_decl(req_id: int, line: int, ch: int):
            proc.stdin.write(
                encode_frame({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "textDocument/declaration",
                    "params": {
                        "textDocument": {"uri": main_uri},
                        "position": {"line": line, "character": ch},
                    },
                })
            )
            proc.stdin.flush()
            reply = read_frame(proc.stdout)
            assert reply["id"] == req_id, f"unexpected declaration reply: {reply}"
            return reply["result"]

        # 1. Method impl on `Has: Show` (line 10, `show` at col 11) -> claimed concept `Show.show` (line 1, col 7..11).
        claimed_decl = req_decl(10, 10, 12)
        assert isinstance(claimed_decl, dict), f"expected single Location for claimed concept: {claimed_decl}"
        assert claimed_decl["uri"] == main_uri
        assert claimed_decl["range"] == {
            "start": {"line": 1, "character": 7},
            "end": {"line": 1, "character": 11},
        }, f"bad claimed concept declaration: {claimed_decl}"

        # 2. Method impl on `Plain` (no explicit claim, line 17) -> both `Show.show` (line 1) and `Other.show` (line 5).
        unclaimed_decl = req_decl(11, 17, 12)
        assert isinstance(unclaimed_decl, list) and len(unclaimed_decl) == 2, f"expected 2 concept locations: {unclaimed_decl}"
        lines = sorted(loc["range"]["start"]["line"] for loc in unclaimed_decl)
        assert lines == [1, 5], f"expected lines [1, 5]: {unclaimed_decl}"

        # 3. Call site `h.show()` (line 28, `show` at col 12) -> jumps through Has.show to `Show.show` (line 1).
        call_decl = req_decl(12, 28, 13)
        assert isinstance(call_decl, dict), f"expected Location for h.show() declaration: {call_decl}"
        assert call_decl["range"]["start"]["line"] == 1, f"expected Show.show line 1: {call_decl}"

        # 4. Regular function call `helper()` (line 29) -> falls back to `fn helper()` (line 22).
        helper_decl = req_decl(13, 29, 12)
        assert isinstance(helper_decl, dict), f"expected Location for helper() fallback: {helper_decl}"
        assert helper_decl["range"]["start"]["line"] == 22, f"expected helper line 22: {helper_decl}"

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_document_links(lsp_bin: Path, tmp_dir: Path) -> None:
    """textDocument/documentLink returns clickable links for use imports and comment URLs."""
    pkg_dir = tmp_dir / "link_pkg"
    dep_dir = tmp_dir / "link_dep"
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (dep_dir / "src").mkdir(parents=True, exist_ok=True)
    (dep_dir / "package.toml").write_text(
        '[package]\nname = "mylib"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    dep_lib = dep_dir / "src" / "lib.den"
    dep_lib.write_text("pub fn ping() -> int { return 1 }\n", encoding="utf-8")
    (pkg_dir / "package.toml").write_text(
        '[package]\nname = "linkpkg"\nversion = "0.1.0"\n\n'
        '[deps]\nmylib = { path = "../link_dep" }\n',
        encoding="utf-8",
    )
    main_path = pkg_dir / "src" / "main.den"
    main_src = (
        "// Docs: https://denimlang.org/docs/guide.\n"  # line 0
        "/* Also see (http://example.com/a_(b)) */\n"   # line 1
        "use std.os\n"                                  # line 2
        "use mylib\n"                                   # line 3
        "pub fn main() {\n"                             # line 4
        "    _ := mylib.ping()\n"                       # line 5
        "}\n"                                           # line 6
    )
    main_path.write_text(main_src, encoding="utf-8")
    main_uri = path_to_uri(main_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        assert init_reply["id"] == 1
        assert init_reply["result"]["capabilities"]["documentLinkProvider"] == {"resolveProvider": False}, init_reply

        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": main_uri,
                        "languageId": "denim",
                        "version": 1,
                        "text": main_src,
                    }
                },
            })
        )
        proc.stdin.flush()
        diag = read_frame(proc.stdout)
        assert diag["method"] == "textDocument/publishDiagnostics"

        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 20,
                "method": "textDocument/documentLink",
                "params": {"textDocument": {"uri": main_uri}},
            })
        )
        proc.stdin.flush()
        reply = read_frame(proc.stdout)
        assert reply["id"] == 20, reply
        links = reply["result"]
        assert isinstance(links, list), links
        targets = {link["target"]: link["range"] for link in links}

        # Local dep link
        assert path_to_uri(dep_lib) in targets, f"missing local dep link: {links}"
        assert targets[path_to_uri(dep_lib)] == {
            "start": {"line": 3, "character": 4},
            "end": {"line": 3, "character": 9},
        }
        # Stdlib link
        std_links = [l for l in links if l["range"]["start"]["line"] == 2]
        assert len(std_links) == 1 and std_links[0]["target"].endswith(".den"), f"missing std.fmt link: {links}"
        # Comment URL links (trailing '.' stripped, balanced '(b)' kept while outer ')' stripped)
        assert "https://denimlang.org/docs/guide" in targets, f"missing https url link: {links}"
        assert "http://example.com/a_(b)" in targets, f"missing balanced-paren url link: {links}"

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_rich_and_pull_diagnostics(lsp_bin: Path, tmp_dir: Path) -> None:
    """Rich diagnostics (code, codeDescription.href, tags) and pull textDocument/diagnostic."""
    fake_dir = tmp_dir / "rich_diag_pkg"
    fake_dir.mkdir(parents=True, exist_ok=True)
    fake_denim = fake_dir / "fake_denim.py"
    fake_denim.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if '--meta' in args:\n"
        "    print(json.dumps({'keywords': [], 'primitiveTypes': [], 'builtinTypes': [], 'builtinFns': []}))\n"
        "    sys.exit(0)\n"
        "target = args[-1] if args else 'main.den'\n"
        "out = {\n"
        "    'file': target,\n"
        "    'diagnostics': [\n"
        "        {\n"
        "            'file': target,\n"
        "            'line': 1,\n"
        "            'col': 5,\n"
        "            'end_line': 1,\n"
        "            'end_col': 9,\n"
        "            'severity': 'warning',\n"
        "            'code': 'W0101',\n"
        "            'message': 'unused variable `temp`',\n"
        "        },\n"
        "        {\n"
        "            'file': target,\n"
        "            'line': 2,\n"
        "            'col': 5,\n"
        "            'end_line': 2,\n"
        "            'end_col': 12,\n"
        "            'severity': 'warning',\n"
        "            'code': 'W0202',\n"
        "            'href': 'https://docs.example/W0202',\n"
        "            'tags': ['deprecated'],\n"
        "            'message': 'old API',\n"
        "        },\n"
        "    ],\n"
        "    'outline': [],\n"
        "    'checks': [],\n"
        "}\n"
        "print(json.dumps(out))\n",
        encoding="utf-8",
    )
    fake_denim.chmod(0o755)
    doc_path = fake_dir / "main.den"
    doc_src = "fn main() {\n    temp := 1\n    old_api()\n}\n"
    doc_path.write_text(doc_src, encoding="utf-8")
    doc_uri = path_to_uri(doc_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "capabilities": {},
                    "initializationOptions": {"denimPath": str(fake_denim)},
                },
            })
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        assert init_reply["id"] == 1
        assert init_reply["result"]["capabilities"]["diagnosticProvider"] == {
            "interFileDependencies": True,
            "workspaceDiagnostics": False,
        }, init_reply

        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": doc_uri,
                        "languageId": "denim",
                        "version": 1,
                        "text": doc_src,
                    }
                },
            })
        )
        proc.stdin.flush()
        push_diag = read_frame(proc.stdout)
        assert push_diag["method"] == "textDocument/publishDiagnostics"
        items = push_diag["params"]["diagnostics"]
        assert len(items) == 2, items
        assert items[0]["code"] == "W0101"
        assert items[0]["codeDescription"] == {"href": "https://denimlang.org/errors/W0101"}
        assert items[0]["tags"] == [1], items[0]
        assert items[1]["code"] == "W0202"
        assert items[1]["codeDescription"] == {"href": "https://docs.example/W0202"}
        assert items[1]["tags"] == [2], items[1]

        # Pull diagnostics returns the exact same rich diagnostics.
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 30,
                "method": "textDocument/diagnostic",
                "params": {"textDocument": {"uri": doc_uri}},
            })
        )
        proc.stdin.flush()
        pull_reply = read_frame(proc.stdout)
        assert pull_reply["id"] == 30, pull_reply
        assert pull_reply["result"]["kind"] == "full"
        assert pull_reply["result"]["items"] == items, pull_reply

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_range_and_on_type_formatting(lsp_bin: Path, tmp_dir: Path) -> None:
    """textDocument/rangeFormatting formats only selected lines; onTypeFormatting continues /// and re-indents }."""
    pkg_dir = tmp_dir / "fmt_extra_pkg"
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.toml").write_text(
        '[package]\nname = "fmtextra"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    doc_path = pkg_dir / "src" / "main.den"
    doc_src = (
        "fn a() {\n"        # line 0
        "  x:=1\n"          # line 1 (poorly formatted)
        "  _ := x\n"        # line 2
        "}\n"               # line 3
        "/// Doc line 1\n"  # line 4
        "    \n"            # line 5 (after Enter on doc comment)
        "fn b() {\n"        # line 6
        "  y:=2\n"          # line 7 (poorly formatted, outside range!)
        "  _ := y\n"        # line 8
        "    }\n"           # line 9 (misindented closing brace)
    )
    doc_path.write_text(doc_src, encoding="utf-8")
    doc_uri = path_to_uri(doc_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        caps = init_reply["result"]["capabilities"]
        assert caps["documentRangeFormattingProvider"] is True, caps
        assert caps["documentOnTypeFormattingProvider"]["firstTriggerCharacter"] == "\n", caps

        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": doc_uri,
                        "languageId": "denim",
                        "version": 1,
                        "text": doc_src,
                    }
                },
            })
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        # 1. Range formatting only lines 1..2 -> must not touch lines 7..9.
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 40,
                "method": "textDocument/rangeFormatting",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "range": {"start": {"line": 1, "character": 0}, "end": {"line": 2, "character": 8}},
                    "options": {"tabSize": 4, "insertSpaces": True},
                },
            })
        )
        proc.stdin.flush()
        rf_reply = read_frame(proc.stdout)
        assert rf_reply["id"] == 40, rf_reply
        rf_edits = rf_reply["result"]
        assert len(rf_edits) == 1, rf_edits
        assert rf_edits[0]["range"]["start"]["line"] == 1
        assert rf_edits[0]["range"]["end"]["line"] <= 3
        assert "    x := 1" in rf_edits[0]["newText"], rf_edits
        assert "y :=" not in rf_edits[0]["newText"], rf_edits

        # 2. On-type formatting after Enter on line 5 (following `/// Doc line 1` on line 4).
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 41,
                "method": "textDocument/onTypeFormatting",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "position": {"line": 5, "character": 4},
                    "ch": "\n",
                    "options": {"tabSize": 4, "insertSpaces": True},
                },
            })
        )
        proc.stdin.flush()
        ot_reply = read_frame(proc.stdout)
        assert ot_reply["id"] == 41, ot_reply
        assert ot_reply["result"] == [{
            "range": {"start": {"line": 5, "character": 0}, "end": {"line": 5, "character": 4}},
            "newText": "/// ",
        }], ot_reply

        # 3. On-type formatting on `}` at line 9 re-indents only line 9.
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 42,
                "method": "textDocument/onTypeFormatting",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "position": {"line": 9, "character": 5},
                    "ch": "}",
                    "options": {"tabSize": 4, "insertSpaces": True},
                },
            })
        )
        proc.stdin.flush()
        brace_reply = read_frame(proc.stdout)
        assert brace_reply["id"] == 42, brace_reply
        assert len(brace_reply["result"]) == 1, brace_reply
        assert brace_reply["result"][0]["range"]["start"]["line"] == 9
        assert brace_reply["result"][0]["newText"].startswith("}"), brace_reply

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_postfix_and_completion_resolve(lsp_bin: Path, tmp_dir: Path) -> None:
    """Postfix completions (expr.if, expr.return, expr.own, expr.dbg) and completionItem/resolve."""
    pkg_dir = tmp_dir / "postfix_pkg"
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.toml").write_text(
        '[package]\nname = "postfixpkg"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    doc_path = pkg_dir / "src" / "main.den"
    doc_src = (
        "/// Computes the magic value.\n"
        "pub fn magic() -> int {\n"
        "    return 7\n"
        "}\n"
        "pub fn main() {\n"
        "    flag := true\n"
        "    flag.if\n"
        "}\n"
    )
    doc_path.write_text(doc_src, encoding="utf-8")
    doc_uri = path_to_uri(doc_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        assert init_reply["result"]["capabilities"]["completionProvider"]["resolveProvider"] is True, init_reply

        # Open clean version first so pkg_symbols is populated with `magic`.
        clean_src = doc_src.replace("    flag.if\n", "    _ := flag\n")
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": doc_uri,
                        "languageId": "denim",
                        "version": 1,
                        "text": clean_src,
                    }
                },
            })
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        # 1. completionItem/resolve attaches doc comment and detail for `magic`.
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 50,
                "method": "completionItem/resolve",
                "params": {"label": "magic", "kind": 3},
            })
        )
        proc.stdin.flush()
        res_reply = read_frame(proc.stdout)
        assert res_reply["id"] == 50, res_reply
        resolved = res_reply["result"]
        assert "Computes the magic value." in resolved["documentation"]["value"], resolved

        # 2. Postfix completion on `flag.if` (line 6, char 11).
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "method": "textDocument/didChange",
                "params": {
                    "textDocument": {"uri": doc_uri, "version": 2},
                    "contentChanges": [{"text": doc_src}],
                },
            })
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 51,
                "method": "textDocument/completion",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "position": {"line": 6, "character": 11},
                },
            })
        )
        proc.stdin.flush()
        comp_reply = read_frame(proc.stdout)
        assert comp_reply["id"] == 51, comp_reply
        items = comp_reply["result"]
        if_item = next((c for c in items if c["label"] == "if"), None)
        assert if_item is not None, f"missing postfix `if`: {items}"
        assert if_item["insertTextFormat"] == 2
        assert if_item["textEdit"]["range"] == {
            "start": {"line": 6, "character": 4},
            "end": {"line": 6, "character": 11},
        }, if_item
        assert if_item["textEdit"]["newText"].startswith("if flag {"), if_item

        # 3. Postfix completion right after `flag.` offers all 7 postfix templates.
        dot_src = doc_src.replace("    flag.if\n", "    flag.\n")
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "method": "textDocument/didChange",
                "params": {
                    "textDocument": {"uri": doc_uri, "version": 3},
                    "contentChanges": [{"text": dot_src}],
                },
            })
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 52,
                "method": "textDocument/completion",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "position": {"line": 6, "character": 9},
                },
            })
        )
        proc.stdin.flush()
        dot_reply = read_frame(proc.stdout)
        labels = {c["label"] for c in dot_reply["result"]}
        for expected in ("if", "switch", "return", "own", "mut", "for", "dbg"):
            assert expected in labels, f"missing postfix `{expected}` in {labels}"

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_rich_code_actions(lsp_bin: Path, tmp_dir: Path) -> None:
    """Rich code actions: source.organizeImports, refactor.rewrite (invert if/else), refactor.extract (local var)."""
    pkg_dir = tmp_dir / "ca_rich_pkg"
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.toml").write_text(
        '[package]\nname = "carich"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    doc_path = pkg_dir / "src" / "main.den"
    doc_src = (
        "use std.os\n"                    # line 0
        "use std.fmt\n"                   # line 1
        "use std.os\n"                    # line 2 (duplicate)
        "\n"                              # line 3
        "pub fn demo(x: int) -> int {\n"  # line 4
        "    if x < 10 {\n"               # line 5
        "        return x + 1\n"          # line 6
        "    } else {\n"                  # line 7
        "        return x - 1\n"          # line 8
        "    }\n"                         # line 9
        "}\n"                             # line 10
    )
    doc_path.write_text(doc_src, encoding="utf-8")
    doc_uri = path_to_uri(doc_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        assert read_frame(proc.stdout)["id"] == 1

        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": doc_uri,
                        "languageId": "denim",
                        "version": 1,
                        "text": doc_src,
                    }
                },
            })
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        # 1. source.organizeImports deduplicates and sorts `use std.fmt` before `use std.os`.
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 60,
                "method": "textDocument/codeAction",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
                    "context": {"diagnostics": [], "only": ["source.organizeImports"]},
                },
            })
        )
        proc.stdin.flush()
        org_reply = read_frame(proc.stdout)
        assert org_reply["id"] == 60, org_reply
        org_actions = org_reply["result"]
        assert len(org_actions) == 1 and org_actions[0]["kind"] == "source.organizeImports", org_actions
        org_edit = org_actions[0]["edit"]["changes"][doc_uri][0]
        assert org_edit["newText"] == "use std.fmt\nuse std.os\n", org_edit

        # 2. refactor.rewrite on `if x < 10 { ... } else { ... }` (line 5) inverts to `if x >= 10` and swaps branches.
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 61,
                "method": "textDocument/codeAction",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "range": {"start": {"line": 5, "character": 4}, "end": {"line": 5, "character": 4}},
                    "context": {"diagnostics": [], "only": ["refactor.rewrite"]},
                },
            })
        )
        proc.stdin.flush()
        inv_reply = read_frame(proc.stdout)
        assert inv_reply["id"] == 61, inv_reply
        inv_actions = inv_reply["result"]
        assert len(inv_actions) == 1 and inv_actions[0]["kind"] == "refactor.rewrite", inv_actions
        inv_text = inv_actions[0]["edit"]["changes"][doc_uri][0]["newText"]
        assert inv_text.startswith("if x >= 10 {\n        return x - 1\n    } else {\n        return x + 1\n    }"), inv_text

        # 3. refactor.extract on `x + 1` (line 6, chars 15..20).
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 62,
                "method": "textDocument/codeAction",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "range": {"start": {"line": 6, "character": 15}, "end": {"line": 6, "character": 20}},
                    "context": {"diagnostics": [], "only": ["refactor.extract"]},
                },
            })
        )
        proc.stdin.flush()
        ext_reply = read_frame(proc.stdout)
        assert ext_reply["id"] == 62, ext_reply
        ext_actions = ext_reply["result"]
        assert len(ext_actions) == 1 and ext_actions[0]["kind"] == "refactor.extract", ext_actions
        ext_text = ext_actions[0]["edit"]["changes"][doc_uri][0]["newText"]
        assert ext_text == "        extracted := x + 1\n        return extracted\n", repr(ext_text)

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_parameter_inlay_hints(lsp_bin: Path, tmp_dir: Path) -> None:
    """Parameter name inlay hints appear at call sites and skip arguments matching the param name."""
    pkg_dir = tmp_dir / "param_hint_pkg"
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.toml").write_text(
        '[package]\nname = "paramhint"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    doc_path = pkg_dir / "src" / "main.den"
    doc_src = (
        "fn add(left: int, right: int) -> int {\n"  # line 0
        "    return left + right\n"                 # line 1
        "}\n"                                       # line 2
        "pub fn main() {\n"                         # line 3
        "    left := 10\n"                          # line 4
        "    _ := add(left, 20)\n"                  # line 5 (`left` skipped, `right:` shown before 20)
        "    _ := add(1, 2)\n"                      # line 6 (`left:` and `right:` both shown)
        "}\n"                                       # line 7
    )
    doc_path.write_text(doc_src, encoding="utf-8")
    doc_uri = path_to_uri(doc_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        assert read_frame(proc.stdout)["id"] == 1

        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": doc_uri,
                        "languageId": "denim",
                        "version": 1,
                        "text": doc_src,
                    }
                },
            })
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 70,
                "method": "textDocument/inlayHint",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 7, "character": 0}},
                },
            })
        )
        proc.stdin.flush()
        reply = read_frame(proc.stdout)
        assert reply["id"] == 70, reply
        param_hints = [h for h in reply["result"] if h.get("data") == "param"]
        assert len(param_hints) == 3, f"expected 3 param hints: {param_hints}"
        # Line 5: only `right:` at col 19 (since `left` matches param name)
        l5 = [h for h in param_hints if h["position"]["line"] == 5]
        assert len(l5) == 1 and l5[0]["label"] == "right:" and l5[0]["position"]["character"] == 19, l5
        # Line 6: `left:` at col 13 and `right:` at col 16
        l6 = [(h["label"], h["position"]["character"]) for h in param_hints if h["position"]["line"] == 6]
        assert l6 == [("left:", 13), ("right:", 16)], l6

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_call_and_type_hierarchy(lsp_bin: Path, tmp_dir: Path) -> None:
    """Call hierarchy (prepare, incoming, outgoing) and Type hierarchy (prepare, supertypes, subtypes)."""
    pkg_dir = tmp_dir / "hier_pkg"
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.toml").write_text(
        '[package]\nname = "hierpkg"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    doc_path = pkg_dir / "src" / "main.den"
    doc_src = (
        "pub concept Show {\n"          # line 0
        "    fn show(self) -> int\n"    # line 1
        "}\n"                           # line 2
        "pub struct Item: Show {\n"     # line 3
        "    v: int\n"                  # line 4
        "    pub fn show(self) -> int {\n"  # line 5
        "        return self.v\n"       # line 6
        "    }\n"                       # line 7
        "}\n"                           # line 8
        "fn leaf() -> int {\n"          # line 9
        "    return 1\n"                # line 10
        "}\n"                           # line 11
        "fn middle() -> int {\n"        # line 12
        "    return leaf()\n"           # line 13
        "}\n"                           # line 14
        "pub fn main() {\n"             # line 15
        "    _ := middle()\n"           # line 16
        "}\n"                           # line 17
    )
    doc_path.write_text(doc_src, encoding="utf-8")
    doc_uri = path_to_uri(doc_path)

    proc = subprocess.Popen(
        [str(lsp_bin)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(
            encode_frame(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}}
            )
            + encode_frame({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        )
        proc.stdin.flush()
        init_reply = read_frame(proc.stdout)
        caps = init_reply["result"]["capabilities"]
        assert caps["callHierarchyProvider"] is True, caps
        assert caps["typeHierarchyProvider"] is True, caps

        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": doc_uri,
                        "languageId": "denim",
                        "version": 1,
                        "text": doc_src,
                    }
                },
            })
        )
        proc.stdin.flush()
        _ = read_frame(proc.stdout)

        # 1. Prepare call hierarchy on `middle` (line 12, char 4).
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 80,
                "method": "textDocument/prepareCallHierarchy",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "position": {"line": 12, "character": 4},
                },
            })
        )
        proc.stdin.flush()
        prep_call = read_frame(proc.stdout)["result"]
        assert len(prep_call) == 1 and prep_call[0]["name"] == "middle", prep_call
        mid_item = prep_call[0]

        # 2. Incoming calls to `middle` -> `main`.
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 81,
                "method": "callHierarchy/incomingCalls",
                "params": {"item": mid_item},
            })
        )
        proc.stdin.flush()
        incoming = read_frame(proc.stdout)["result"]
        assert len(incoming) == 1 and incoming[0]["from"]["name"] == "main", incoming

        # 3. Outgoing calls from `middle` -> `leaf`.
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 82,
                "method": "callHierarchy/outgoingCalls",
                "params": {"item": mid_item},
            })
        )
        proc.stdin.flush()
        outgoing = read_frame(proc.stdout)["result"]
        assert len(outgoing) == 1 and outgoing[0]["to"]["name"] == "leaf", outgoing

        # 4. Prepare type hierarchy on `Item` (line 3, char 12) -> supertypes = `[Show]`.
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 83,
                "method": "textDocument/prepareTypeHierarchy",
                "params": {
                    "textDocument": {"uri": doc_uri},
                    "position": {"line": 3, "character": 12},
                },
            })
        )
        proc.stdin.flush()
        prep_type = read_frame(proc.stdout)["result"]
        assert len(prep_type) == 1 and prep_type[0]["name"] == "Item", prep_type

        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 84,
                "method": "typeHierarchy/supertypes",
                "params": {"item": prep_type[0]},
            })
        )
        proc.stdin.flush()
        supers = read_frame(proc.stdout)["result"]
        assert len(supers) == 1 and supers[0]["name"] == "Show", supers

        # 5. Subtypes of `Show` -> `[Item]`.
        proc.stdin.write(
            encode_frame({
                "jsonrpc": "2.0",
                "id": 85,
                "method": "typeHierarchy/subtypes",
                "params": {"item": supers[0]},
            })
        )
        proc.stdin.flush()
        subs = read_frame(proc.stdout)["result"]
        assert len(subs) == 1 and subs[0]["name"] == "Item", subs

        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "id": 99, "method": "shutdown"}))
        proc.stdin.flush()
        _ = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({"jsonrpc": "2.0", "method": "exit"}))
        proc.stdin.flush()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def main() -> int:
    prebuilt = None
    if len(sys.argv) == 3 and sys.argv[1] == "--bin":
        prebuilt = Path(sys.argv[2])
    elif len(sys.argv) != 1:
        sys.stderr.write("usage: test_lsp.py [--bin <path>]\n")
        return 2

    with tempfile.TemporaryDirectory(prefix="denim_lsp_test_") as td:
        tmp_dir = Path(td)
        if prebuilt is not None:
            lsp_bin = prebuilt
            print(f"Testing prebuilt binary {lsp_bin} ...")
        else:
            lsp_bin = tmp_dir / "denim-lsp"
            print(f"Building {LSP_DIR} -> {lsp_bin} ...")
            build_lsp(lsp_bin)

        print("Running lifecycle + diagnostics + UTF-8 + multi-file + reject-295 + context pipe tests ...")
        test_full_lifecycle_and_diagnostics(lsp_bin, tmp_dir)

        print("Running Step 2 tests (stale skip, formatting, documentSymbol, codeAction) ...")
        test_step2_features_and_stale_skip(lsp_bin, tmp_dir)

        print("Running Step 3 tests (hover on checks, completion and hover from outline) ...")
        test_step3_hover_and_completion(lsp_bin, tmp_dir)
        test_hover_method_invariant(lsp_bin, tmp_dir)
        test_hover_with_syntax_error(lsp_bin, tmp_dir)

        print("Running completion snippet tests (Option/Result textEdit, insertTextFormat, UTF-16) ...")
        test_completion_snippets(lsp_bin, tmp_dir)
        test_completion_auto_import(lsp_bin, tmp_dir)

        print("Running definition tests (local, cross-file, std, null, UTF-16) ...")
        test_definition(lsp_bin, tmp_dir)

        print("Running use-import definition tests (lib.den, <name>.den, sole .den, package.toml, std, refs) ...")
        test_use_import_definition(lsp_bin, tmp_dir)

        print("Running hover tests (fn+doc, std package, prover facts, keyword null, UTF-16) ...")
        test_hover_sema(lsp_bin, tmp_dir)

        print("Running concept hover and claim quick-fix tests ...")
        test_concepts_hover_and_claim_quickfix(lsp_bin, tmp_dir)

        print("Running initializationOptions.denimPath test ...")
        test_custom_denim_path(lsp_bin, tmp_dir)

        print("Running check failure reporting tests (walker repro, missing bin, empty stdout, bad JSON) ...")
        test_check_failure_reporting(lsp_bin, tmp_dir)

        print("Running exit-without-shutdown test ...")
        test_exit_without_shutdown(lsp_bin)

        print("Running Phase 0 & Phase 1 tests (incremental sync, hierarchy, folding, highlights, selection, sigHelp, workspaceSymbol, typeDef, impl, refs, rename) ...")
        test_phase0_and_phase1(lsp_bin, tmp_dir)

        print("Running dynamic compiler metadata (--meta) tests ...")
        test_compiler_meta_dynamic(lsp_bin, tmp_dir)

        print("Running check range, merged hint, retained check and JSON edge case tests ...")
        test_check_ranges_and_hints(lsp_bin, tmp_dir)
        test_index_hover_names(lsp_bin, tmp_dir)
        test_check_history_guard_and_bindings(lsp_bin, tmp_dir)
        test_checks_survive_errors(lsp_bin, tmp_dir)
        test_json_edge_cases(lsp_bin, tmp_dir)

        print("Running package docs hover, definition, cross-file refs and refused rename tests ...")
        test_package_docs_definition_refs_and_rename(lsp_bin, tmp_dir)

        print("Running didSave resync, $/cancelRequest, and multi-line diagnostic clamp tests ...")
        test_save_resync_cancel_and_multiline_clamp(lsp_bin, tmp_dir)

        print("Running declaration tests (claimed/unclaimed concept methods, call sites, fallback) ...")
        test_declaration(lsp_bin, tmp_dir)

        print("Running documentLink tests (use imports + comment URLs) ...")
        test_document_links(lsp_bin, tmp_dir)

        print("Running rich & pull diagnostics tests (code, href, tags, textDocument/diagnostic) ...")
        test_rich_and_pull_diagnostics(lsp_bin, tmp_dir)

        print("Running rangeFormatting & onTypeFormatting tests ...")
        test_range_and_on_type_formatting(lsp_bin, tmp_dir)

        print("Running postfix completion & completionItem/resolve tests ...")
        test_postfix_and_completion_resolve(lsp_bin, tmp_dir)

        print("Running rich codeAction tests (organizeImports, invert if/else, extract local) ...")
        test_rich_code_actions(lsp_bin, tmp_dir)

        print("Running parameter inlay hints tests ...")
        test_parameter_inlay_hints(lsp_bin, tmp_dir)

        print("Running callHierarchy & typeHierarchy tests ...")
        test_call_and_type_hierarchy(lsp_bin, tmp_dir)

    print("ALL LSP PIPE TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
