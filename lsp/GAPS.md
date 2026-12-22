# Open Gaps in `editor/lsp`

Only standard library and compiler gaps still worked around in `editor/lsp/src/` today.

| Gap | Local workaround | Closed in |
|---|---|---|
| No `Map` collection (`std.map`) | `Server.docs` uses a `[..]OpenDoc` list with linear lookup | M8 |
| `denimlang/json` (commit `87a789c`) does not compile: it uses `impl` blocks, which the compiler removed, and parameters named `target`, now reserved | Flat-arena JSON parser and byte encoder stay in `json.den` | A `denimlang/json` release that builds |
| `check --json` reports no checks when there are errors | `check_view.den` keeps the last checks for unchanged lines | Compiler |
| No non-blocking read / `poll` in `std.io` | `FrameReader.try_read_buffered_message` drains frames already buffered in memory | Post-M9 (async I/O) |
