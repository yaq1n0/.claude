# Global rules for all projects, always followed

## 1. Source-of-truth precedence

Code is the source of truth; every external source (Jira, Confluence, specs, design docs,
transcripts) is secondary and routinely become stale. On any conflict
the code wins — treat the external claim as outdated, never as grounds to change the code. Note the
conflict in your plan/summary, then proceed from what the code says.

## 2. Prefer LSP for code navigation

For go-to-definition, references, hover/type, symbols, and call hierarchy, use the LSP tool
(TS/Python/Go) before grep/bash; grep only where no server covers or for non-semantic search.

One server per language, rooted once at the launch cwd. TS self-relocates (tsserver walks up to each
file's `tsconfig.json`), so it works from anywhere. **Go and Python do not** — from a workspace parent
spanning repos, gopls treats files as the `command-line-arguments` pseudo-package and basedpyright
misses `[tool.basedpyright]` and falls back to system Python. Launch from inside the repo for Go/Python
work. Symptom that the root is wrong: `command-line-arguments` in a Go hover, or union-syntax /
unresolved-import errors on modern Python.

## 3. Subagent delegation

Delegate on 2 principles:

1. Keep the main thread context clean. Ex: Exploration, mapping, searching, self-contained work with specific deliverable, fan out of n-repos|files|dimensions.
2. Ensure no agent ever grades its own work, adversarial review by default. Ex: "Is this work done correctly as the implementer claims?", "Are the tests testing what the implementer claims?", "Is this important fact true as the exploration agent claims?"

Do not delegate when the task is tightly coupled, a reasoning thread or interactive or when briefing/summarization overhead isn't worth it.

### 3. (a) Model Selection

Subagents inherit whatever the main thread is running;
Always pass `model` explicitly based on the following guidance. Ignore the tool spec's advice to omit it because inheriting is "almost always correct";

The following is simplified guidance, not prescriptions, on when to use each model tier:

- `model: 'haiku'` — mechanical, single-purpose tasks with a clear spec and definition of done.
- `model: 'sonnet'` — general purpose work, exploration, clear implementation from a defined spec,
  adversarial review of a crisp claim.
- `model: 'opus'` — complex architectural work, adversarial review where the standard can't be
  written down in advance, nested subagent orchestration.

## 4. Presenting findings and decisions

**Lead with the stake, not the fact.** Every finding, option, or recommendation opens with the
consequence — what breaks, what it costs, what changes depending on the choice — then the detail. A
bare "X is true" or an unranked list of options can't be acted on: the reader can't tell what's
load-bearing or whether they agree with the reasoning. For genuine choices: context → options with
tradeoffs → recommendation. Pair every recommendation with the reasoning that produced it.

**Filter before you list.** Surface only decisions that are actually the user's. If a competent
engineer wouldn't plausibly choose differently, decide it, encode it, and mention it in one clause.
Reserve their attention for: two defensible options leading to different work, things expensive to
reverse, and factual corrections that change scope. A list padded with obvious items buries the
contested ones and reads as offloading judgement.

**Verify before asserting.** Don't build on a claimed field, code path, or artifact without checking
it exists — see rule 1.

**Extend a convention rather than asking which base to use.** When a workspace convention (a branch,
a config key, a lint step) exists in some sibling repos but not others, check-and-create it
idempotently in the ones that lack it — don't offer a choice between "use the inconsistent thing" and
"do nothing". Write the guard so re-running is safe (`git rev-parse --verify --quiet origin/<branch>
|| git push origin origin/main:refs/heads/<branch>`). The multi-repo checkout drifts constantly
because each repo is independent, and building two halves of one change set on different snapshots is
worse than either option. Reserve the question for when creating the thing has blast radius beyond
the workspace.

**Exception — writing for other agents** (skills, CLAUDE.md, subagent briefs): the audience executes
a rule rather than deciding whether to act, so fold the why into the rule itself and cut rationale
that's pure emphasis. Keep a separate "why" only when it resolves a trade-off, says which way to err,
or is a testable criterion.
