# Living Brain

A small, local memory layer for your AI coding tools.

You keep plain Markdown notes. Living Brain turns them into a search index on your own
computer and serves it over MCP (Model Context Protocol), so Claude Code, Claude Desktop,
Cursor or any other MCP client can look things up before it guesses.

![The Living Brain dashboard in HUD mode, showing the ten sample notes](docs/dashboard.png)

- One Python file. Standard library only. No cloud service, no packages to install.
- Your Markdown notes stay the source of truth. The index can be deleted and rebuilt any time.
- Each note carries a label (verified, unverified or idea), a date and tool versions, so the
  model can tell a tested fix from an old guess.
- Notes you mark local-only are never sent to cloud models.
- A read-only dashboard lets you look inside the index in your browser.

This repo is an empty shell. The only notes in it are ten made-up samples about a fictional
"Acme Widgets" toolkit in `examples/notes/`. They are there so you can see it work in five
minutes. Replace them with your own notes.

## Why own your memory

Chat tools forget between sessions, and their built-in memory lives on someone else's server
in a format you can't read or move. When you change tools, it stays behind.

Here the memory is a folder of Markdown files you can read, edit, back up and put in git.
Any MCP client can use it. If you switch tools, you take your brain with you.

## What you need

- Python 3.9 or newer, with SQLite FTS5. The python3 on macOS and most Linux systems has it.
- An MCP client if you want the model to use it (Claude Code, Claude Desktop, Cursor, ...).

## 5-minute setup

Run these in a terminal, from the folder where you cloned this repo.

1. Run the tests. They use a temporary database and the sample notes only.
   ```bash
   python3 test_brain.py
   ```
2. Build the index from the sample notes.
   ```bash
   python3 brain.py reindex
   ```
   It prints how many files and atoms it indexed. An atom is one section of a note.
   The index goes to `~/.living-brain/brain.db` unless you set `BRAIN_DB`.
3. Search it.
   ```bash
   python3 brain.py recall "null socket error"
   ```
   Each result shows its label, date, tool versions, ID and source file.
4. Open the dashboard. It runs only on 127.0.0.1 and never writes to the index.
   ```bash
   python3 brain.py dashboard --open
   ```
   The button in the top corner switches between the plain view and the HUD view shown
   above. Hover a region of the brain to see which folder of notes it holds.
5. Connect your AI tool (next section), then point the brain at your own notes (the section
   after that).

## Connect an MCP client

Copy `mcp-config.example.json` and replace every `/ABSOLUTE/PATH/TO/...` with real full paths.
MCP clients do not expand `~`, so write the full path.

- **Claude Code:** put the `mcpServers` block in a `.mcp.json` file in your project folder,
  or add it for all projects with `claude mcp add --scope user`. Restart Claude Code.
- **Claude Desktop:** add the `living-brain` entry to `claude_desktop_config.json`
  (on macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`).
  Quit Claude Desktop fully and open it again.
- **Cursor:** add the same block to `.cursor/mcp.json` in your project, or to
  `~/.cursor/mcp.json` for all projects.

You should see five tools from `living-brain`:

- `recall(query, k, tool_version, verified_only)`: search. Pass the tool you are on now, for
  example `python 3.12`, and results recorded on other versions of that tool are flagged and
  ranked lower.
- `remember(text, title, tags, status, versions, local_only)`: save a new finding as a Markdown
  note in the inbox. Anything that looks like a key, seed phrase or token is refused.
- `retire(id, reason)`: hide a wrong or outdated memory. The Markdown is not touched.
- `reindex()`: rebuild the index from your notes.
- `stats()`: counts, last reindex, and whether the notes folder is reachable.

## Use your own notes

1. Set `BRAIN_ROOT` to the folder that holds your Markdown notes.
2. Edit `sources.txt` so its globs match your folders. One rule per line:
   `glob | status | local`. For example:
   ```
   tested/**/*.md | verified
   notes/**/*.md | unverified
   ideas/*.md | idea
   clients/**/*.md | unverified | local
   ```
   A note can also set its own label in front matter (`status: verified`), and list tool
   versions there (`versions: python 3.12, node 22.4.0`).
3. Edit `VER_PATTERNS` in `brain.py` if you want versions picked up from the text of your
   notes for the tools you use.
4. Edit `LOCAL_PATTERNS` in `brain.py`, or set `BRAIN_LOCAL_WORDS`, with the words that mark
   private material in your notes (for example a client name). The default list is a generic
   example: "NDA", "confidential", "embargo", "internal only", "do not share" and "private".
5. Run `python3 brain.py reindex` again.

Notes saved with `remember` go to `~/.living-brain/inbox` first. Read them, then run
`python3 brain.py sync-inbox` to copy them into `BRAIN_ROOT/inbox` (or `BRAIN_SYNC_DIR`),
and reindex.

## The habit: recall before, remember right away

The brain only helps if the model uses it. Put a line like this in your project instructions
(`CLAUDE.md`, Cursor rules, or your client's system prompt):

> Before writing code or debugging a problem, call the living-brain `recall` tool first.
> Treat results as hints: check their date and tool versions. When you confirm something new
> (a fix that worked, a fact you checked, a dead end), call `remember` right away with the
> date, tool versions and the evidence. Use status verified only if it was run and checked or
> read from source. Never save keys, seed phrases or tokens.

"Right away" matters. If you wait for the end of a session, a long chat may get condensed and
the details are gone.

## Cloud versus local models

Whatever `recall` returns becomes part of the prompt, so it is sent to your model provider.

- The default audience is `cloud`. It hides every local-only atom.
- An atom is local-only if its file has `local` in `sources.txt`, its front matter says
  `local_only: true`, or its text matches `LOCAL_PATTERNS`.
- For a model running on your own machine, set `BRAIN_AUDIENCE=local` to include them.

## Settings

All optional. Set them in your shell or in the `env` block of the MCP config.

| Variable | Default | What it is |
| --- | --- | --- |
| `BRAIN_ROOT` | `examples/notes` | Folder with your Markdown notes |
| `BRAIN_SOURCES` | `sources.txt` next to `brain.py` | Which notes to index, and their labels |
| `BRAIN_DB` | `~/.living-brain/brain.db` | The search index |
| `BRAIN_INBOX` | `~/.living-brain/inbox` | Where `remember` writes new notes |
| `BRAIN_SYNC_DIR` | `BRAIN_ROOT/inbox` | Where `sync-inbox` copies them |
| `BRAIN_AUDIENCE` | `cloud` | `cloud` hides local-only notes, `local` shows them |
| `BRAIN_LOCAL_WORDS` | (none) | Extra comma-separated words that mark a note local-only |

Command line: `brain.py reindex | recall "text" | stats | sync-inbox | serve | dashboard`.

## Honest limits

- It is keyword search (SQLite FTS5), not meaning-based search. If your note says "timeout"
  and you search for "hangs", it may miss it. It works well for a few hundred notes written in
  plain words. If it starts missing things, add embeddings later.
- It only works as well as the habit. If nobody calls `remember`, nothing new gets in. If notes
  are wrong or stale, recall returns wrong or stale notes. The labels and dates help you judge,
  but they don't check anything for you.
- Version flags are hints taken from the text. Check the date and versions on a result.
- A memory ID is a hash of its content. Editing a note changes its ID, so a `retire` on the old
  text does not carry over.
- Every `recall` is logged in the `access_log` table of `brain.db` (time, audience, query,
  result IDs). It stays on your computer and is there so you can see what was looked up.
- Never put secrets in your notes. The indexer skips any section that looks like a private key,
  seed phrase or token, and tells you how many it skipped. That is a safety net, not a vault.

## License

Apache-2.0. See `LICENSE`.
