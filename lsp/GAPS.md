# Open Gaps in `editor/lsp`

Only standard library and compiler gaps still worked around in `editor/lsp/src/` today.

| Gap | Local workaround | Closed in |
|---|---|---|
| No `Map` collection (`std.map`) | `Server.docs` uses a `[..]OpenDoc` list with linear lookup | M8 |
| No buffered I/O (`Reader` / `Writer`, `read_line`, `read_exact`, `write_all`) | `FrameReader` and `write_all` in `framing.pk` | M8 |
| No official JSON package | Flat-arena JSON parser and byte encoder in `json.pk` | Post-M8 (separate official package) |
| No non-blocking read / `poll` in `std.io` | `FrameReader.try_read_buffered_message` drains frames already buffered in memory | Post-M9 (async I/O) |
