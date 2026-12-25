---
name: linear-prompt-spec
description: Enforces a reusable AI/LLM Continuation Prompt block on every Linear or IronTomb ticket specifying target repo, boundaries, steps, formal/test gates, and signing/PR rules. Use when creating, refining, or auditing tickets meant for autonomous or multi-session execution.
---

# Linear and IronTomb Continuation Prompt Spec

Every implementation ticket in Linear or IronTomb must carry a self-contained `## AI/LLM Continuation Prompt` section so any fresh session or agent can pick up the task accurately without hidden chat history.

## Required Block Structure

Place the following section verbatim in structure (filled with concrete ticket details, never placeholders):

```markdown
## AI/LLM Continuation Prompt

- **Ticket**: `DAB-NNN` (parent: `DAB-MMM`, blockers: `none` or list)
- **Target repo**: `tyler274/<repo>` (base branch: `main` or `master`, ephemeral clone `/tmp/<task>`)
- **Objective**: One or two sentences stating the exact observable deliverable.
- **Boundaries & non-goals**:
  - Exact files/crates owned by this ticket.
  - Files, repos, disks, or services that must NOT be modified.
  - Dependency or merge-order gates (if any).
- **Concrete steps**:
  1. Ordered, checkable implementation steps.
  2. Data structures, protocols, or invariants to implement or preserve.
  3. Documentation or manifest updates required.
- **Formal & test verification gates**:
  - Formatting, lint, compile, and target checks (for example `fmt`, `clippy -D warnings`, dual-arch `no_std`, `rustdoc -D warnings`).
  - Unit/integration/oracle tests and expected pass conditions.
  - Applicable 4-tool formal gates (Verus registered in `formal/proof-manifest.d/`, Loom DPOR, zero-`kani::assume` Kani, Miri Tree Borrows strict-provenance leak-ON) and repo hygiene guards.
- **Signing, traceability & PR rules**:
  - ED25519 SSH-signed commits + DCO 1.1 `Signed-off-by` trailer.
  - Conventional Commit title prefixed with `[DAB-NNN]`.
  - Bare `Refs DAB-NNN` (no backticks) and no closing keywords on partial work.
  - All 6 canonical PR headings (`Traceability`, `Summary`, `Verification`, `Unverified`, `Impact`, `Safety`) plus unchecked `## Author readiness`.
  - Zero AI attribution, zero secrets, zero Unicode em dashes (`U+2014`), zero unallowlisted stale brand references.
```

## Authoring Rules

1. **Concrete over vague**: name real crate paths, file paths, module names, and CLI commands verified against the current base branch.
2. **Fail-closed stopping conditions**: list explicit `[blocked]` triggers (missing hardware, unavailable credentials, unresolvable upstream spec) so an executor stops instead of guessing.
3. **Preserve scope**: record explicit non-goals and deferred work as follow-up ticket references (`[followup-required: DAB-MMM]`), never silent omissions.
4. **Keep it current**: when scope, base branch, or merge order shifts, update the `## AI/LLM Continuation Prompt` block in place while preserving existing reviewer notes and links.
5. **No secrets**: never embed tokens, private keys, access codes, or vendor secrets in a continuation prompt.
