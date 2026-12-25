---
name: pr-with-evidence
description: Prepares focused pull requests with Linear traceability and commit-specific proof. Use before opening, updating, reviewing or merging a PR.
---

# Review and publish one change

- Read the target repository's instructions, local skills and PR template. Keep their required sections, checks and stricter rules. Inspect the base, all commits, complete diff and worktree. Separate unrelated changes. State any stack dependency.
- Verify the authenticated account, remote owner, push URL and base. In tyler274 projects, write only to tyler274 repositories. Check for an existing PR on the head branch. Never push directly to a protected branch.
- Reference the focused issue with `Refs` and its link. Explain the observable result, design tradeoffs, impact and recovery steps. Do not include credentials, private records or local profiles.
- Include `## Proof of Functionality` with the full head SHA, exact checks and observed results. Exercise the changed behavior and a failure case where applicable. Identify skipped checks, CI still pending and remaining risks. Repeat proof after head changes.
- Publish only when authorized. Read back the PR URL, base and head SHA. Update the Linear issue using `linear-delivery`. Preserve reviewer notes on updates.
- Merge only with separate authorization. Recheck the tested head, required CI, review decisions and unresolved threads. Do not bypass protections. Verify the resulting merge commit before reporting completion.
