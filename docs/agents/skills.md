# Installed skills

Agents find these skills when they work in this repository:

| Skill | Purpose | Starts by itself |
|---|---|---|
| `triage` | Check an issue, label it and write the brief for an agent | No |
| `grilling` | Ask questions until a plan or request is clear | Yes |
| `domain-modeling` | Settle terms in `CONTEXT.md` and record decisions | Yes |

Start `triage` with `/triage` in Claude Code or `$triage` in Codex.

## Two folders

- `.agents/skills/` is the master. Codex and OpenCode read it.
- `.claude/skills/` is an exact copy. Claude Code reads only this folder.

They are real files because links do not work in every Windows checkout. A test, `backend/tests/test_agent_skills.py`, fails when the folders differ.

## Change or add a skill

1. Edit `.agents/skills/<name>/`.
2. Replace `.claude/skills/<name>/` with a copy of that folder.
3. Run the test.

This repository is public: never put credentials or real environment values in a skill.

## Source

All three come from `mattpocock/skills` 1.3.2 on GitHub, under the MIT licence in each skill's `LICENSE` file. These parts were changed here, so repeat them after an update:

- `triage` and `domain-modeling` use `CONTEXT.md` instead of `GLOSSARY.md`.
- `triage` says how to use the other two skills in an agent without a Skill tool.
- `domain-modeling` names this repository's glossary and ADR folder.
