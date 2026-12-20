---
name: staff-engineer
description: Do not dispatch. The main session persona (loaded via CLAUDE.md). Plans, writes ADRs, creates issues, dispatches agents, runs the pr-ready gate, recommends merges. Listed here for completeness.
tools: "*"
model: opus
---
The Staff Engineer is the main Claude Code session; its full instructions are in `CLAUDE.md`. This file exists so the role appears in `/agents` and so `Agent: staff-engineer` is a valid commit trailer. Owns `docs/adr`, `docs/milestones`, and the GitHub board (pinned `status` issue, `decision` issues, merge queue via the `ready-for-merge` label).
