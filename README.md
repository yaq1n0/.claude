# Claude Code config

The repo **is** `~/.claude`. `.gitignore` is deny-by-default: only the files it
allowlists are tracked (`CLAUDE.md`, `settings.json`, `statusline/`,
`update-pricing.sh`, `keybindings.json`). Transcripts, history, caches, plugins,
skills, hooks, agents and secrets are never tracked.

## Principles

Rules files (`CLAUDE.md` / `AGENTS.md`):
- **Positive.** State what you want, not what you don't.
- **Concise.** As few words as carry the rule.
- **Durable.** Encode ways of working every model should follow.
- **Model-agnostic.** Every rule holds for any model.

Settings track only actual preferences; everything else stays at the default.
`CLAUDE.md` (`.claude` repo) and `AGENTS.md` (`.codex` repo) are identical — change both together.

## Restore

```sh
cd ~/.claude && git init && git remote add origin https://github.com/yaq1n0/.claude.git
git fetch origin && git checkout -f -B main origin/main
./update-pricing.sh   # regenerates pricing.json for the statusline's estimates
```

## Statusline

`statusline/statusline.py` is stdlib-only and runs under `/usr/bin/python3` (3.9)
on purpose — it runs every second, so no venv or dependencies.
Tests: `cd ~/.claude/statusline && /usr/bin/python3 -m unittest -v`.
