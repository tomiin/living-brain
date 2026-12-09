# widgetc error E042: null socket on build

Verified 2026-03-14 with widgetc 1.4.2 and python 3.12.

## Symptom
`widgetc build` stops with `E042 null socket` when the config has no `[sprocket]` section.

## Fix
Add an empty `[sprocket]` section to `widget.toml`. The compiler reads the section even when
it is empty. Checked by running the build again: it passed.

## Why
The source of widgetc 1.4.2 opens the sprocket socket before it checks the config, so a
missing section means a null socket.
