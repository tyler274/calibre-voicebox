---
name: elysian-book-narration
description: Documents proof-to-speech narration for Elysian Realm books, including cross-LLM judge checking (Qwen4-35B-A3B-Uncensored-A8E4-128K primary plus multi-family judges), OmniVoice CC-BY-NC-4.0 gating, verbatim citation and proof tooltip preservation, and Whispersync alignment checks. Use when generating, auditing, or packaging book narration, EPUB 3 transcripts, or audiobook alignment artifacts.
---

# Elysian Book Narration Workflow

Converts formal-proof-backed technical book chapters into accurate, accessible narrated audio and synchronized EPUB 3 artifacts without dropping or distorting citations, proof statuses, or source anchors.

## 1. Dual EPUB 3 Artifact Separation

Generate two synchronized artifacts from the same chapter source:

1. **Annotated reader EPUB 3 + `tooltips.json`**: retains full inline citations, source permalinks, crate/symbol names, and exact formal-verification status badges (Verus, Kani, Loom, Miri, Lean 4).
2. **Clean narration EPUB 3**: isolates `<figure>`, `<table>`, and raw code or proof listings into standalone spine items while preserving dialogue and quote-splitting invariants so TTS reads continuous prose naturally.

Never strip a citation or proof anchor from the annotated artifact or `tooltips.json` to make narration smoother.

## 2. Proof-to-Speech Rules

- Narrate mathematical and formal-proof statements using explicit spoken equivalents (for example, quantifiers, invariants, bit-vector bounds, and status badges) without altering logical meaning.
- Validate custom pronunciation overrides strictly (1..=64 Unicode letters, spaces, apostrophes, or hyphens; zero digits or brackets), keeping optional phoneme overrides separated from display text.
- Preserve verbatim citation identifiers, crate/symbol names, and proof statuses in the paired `tooltips.json` and StarDict technical Fictionary (`.ifo`/`.idx`/`.dict`).

## 3. Cross-LLM Judge Checking

Before accepting a rewritten narration script for synthesis, run multi-family semantic equivalence checks against the source prose and proof statements:

- **Primary judge**: `Qwen4-35B-A3B-Uncensored-A8E4-128K`.
- **Secondary judges**: at least one distinct model family to catch correlated hallucinations, inverted preconditions, dropped caveats, or softened fail-closed language.
- Reject and revise any narration segment where a judge flags:
  - altered theorem/invariant strength (for example, turning a conditional guarantee into an unconditional claim),
  - dropped citation/proof anchor mapping,
  - fabricated benchmark numbers, hardware results, or verification claims,
  - stale brand names or unverified claims stated as facts.

Record judge verdicts, model identifiers, and input hashes in the build provenance log alongside the script output.

## 4. OmniVoice CC-BY-NC-4.0 Licensing Gate

- Treat `OmniVoice` models and generated weights under **CC-BY-NC-4.0** (non-commercial) terms.
- Require explicit opt-in gating before invoking `OmniVoice` synthesis, and tag every output artifact manifest with its license identifier (`CC-BY-NC-4.0`) and model revision.
- Refuse to mix NC-licensed narration outputs into commercially licensed bundles without explicit human license review and sign-off.
- Keep synthesis inputs free of credentials, private keys, or unpublished third-party copyrighted text.

## 5. Whispersync & Alignment Verification

Before publishing an audiobook/EPUB pair:

1. Verify every narration spine item maps deterministically back to its corresponding annotated EPUB 3 section, preserving chapter and section boundaries.
2. Validate word/sentence timestamp monotonicity (strictly non-decreasing, zero negative durations, zero gaps exceeding chapter silence bounds).
3. Spot-check alignment boundaries at section headings, citation anchors, figure/table callouts, and proof summary blocks.
4. Confirm exact parity between `tooltips.json` anchor IDs, annotated EPUB 3 fragment identifiers, and alignment manifest entries.
5. Report any skipped chapters, judge disagreements, or unverified audio segments explicitly in the PR `## Unverified` section.
