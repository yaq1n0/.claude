# Claude Code config

The repo **is** `~/.claude`. `.gitignore` is deny-by-default: only the files it
allowlists are tracked (`settings.json`, `statusline/`,
`update-pricing.sh`, `keybindings.json`). Transcripts, history, caches, plugins,
skills, hooks, agents and secrets are never tracked.

## Rules

Global instructions live in [`yaq1n0/agent-rules`](https://github.com/yaq1n0/agent-rules);
`~/.claude/CLAUDE.md` is a symlink to its `RULES.md`. Settings here follow its
[`PRINCIPLES.md`](https://github.com/yaq1n0/agent-rules/blob/main/PRINCIPLES.md):
track only actual preferences, leave everything else at the default.

## Restore

```sh
cd ~/.claude && git init && git remote add origin https://github.com/yaq1n0/.claude.git
git fetch origin && git checkout -f -B main origin/main
./update-pricing.sh   # regenerates pricing.json for the statusline's estimates
```

Then set up the rules symlink from [`agent-rules`](https://github.com/yaq1n0/agent-rules#setup).

## Statusline

`statusline/statusline.py` is stdlib-only and runs under `/usr/bin/python3` (3.9)
on purpose — it runs every second, so no venv or dependencies.
Tests: `cd ~/.claude/statusline && /usr/bin/python3 -m unittest -v`.
