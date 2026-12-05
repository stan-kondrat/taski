---
type: task
status: review
priority: normal
created: 2026-11-29
tags: ui, format
milestone: 1.0
epic: Planning
started: 2026-11-29
---

# Epics and sub-projects

A milestone says *when* (a delivery checkpoint with an optional date); an epic says *what*
(a theme or feature, done when all its tasks are); a sub-project says *where* (a project of its
own, with its own workflow, grouped under a parent). A task has at most one milestone and one epic.

Each project lists its epics in its README frontmatter: `epics: Format, Planning`. A task joins one
with `epic: Planning`. A project becomes a sub-project with `parent: <folder>`.

- [x] `epics` in the project README, `epic` in tasks, `epic` in the MCP tools
- [x] Epic field, chips, filter and progress on the project page
- [x] `parent` in the project README; sub-projects nested in the sidebar instead of milestones
- [x] Sub-project cards on the parent project page
- [x] Sub-projects use their parents' milestones and epics; parent progress rolls them up
- [ ] Group the board by epic or milestone
