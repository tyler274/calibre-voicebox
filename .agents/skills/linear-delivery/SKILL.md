---
name: linear-delivery
description: Tracks work from a Linear issue through branch, commits, review and merge. Use when planning, implementing or handing off a ticket in a Linear-backed repository.
---

# Track a change in Linear

1. Read the repository instructions and the issue, comments, dependencies and linked PRs. Search the team and project before creating an issue. Do not guess an identifier. Only change remote state within the user's request.
2. Describe the intended behavior, non-goals and a check for each acceptance criterion. Give each independently reviewable change a focused issue. Record blockers as relations. Do not close a broad parent with a partial change.
3. Verify the team workflow and ownership. Move the active issue to In Progress when starting. Start a clean branch from the intended base, such as `feat/dab-123-playback`. Preserve unrelated work.
4. Review the staged diff. Use the repository's commit style and place the issue ID alone on the final line, separated by a blank line. Use one line per applicable ID. Avoid closing keywords.
5. Follow `pr-with-evidence`. Link the actual PR back to the issue and move it to In Review after opening it. Refresh state before updating. Retain other contributors' notes and links.
6. After verified merge and acceptance, record the merge SHA, checks, gaps and any follow-up issues. Mark Done only when the issue's criteria are met. Report deployment separately. If access is missing, state which updates remain unverified.
