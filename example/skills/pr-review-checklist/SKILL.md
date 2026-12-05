---
name: pr-review-checklist
description: "Review diffs, branches, and pull requests for correctness, regressions, security boundaries, and test coverage with file and line evidence."
---

# PR Review Checklist

Use this skill when reviewing a pull request, commit, or local diff.

## Workflow

1. **Understand scope**
   - Read the diff and surrounding callers before commenting.
   - Identify affected entry points, state transitions, and external contracts.
2. **Inspect high-signal areas**
   - **Correctness:** Off-by-one errors, null/empty handling, race conditions, and partial failures.
   - **Compatibility:** Breaking API, schema, or configuration changes.
   - **Security:** Input validation, authorization checks, secret handling, and unsafe shell/SQL usage.
   - **Tests:** Missing coverage for new behavior, edge cases, or bug regressions.
3. **Report findings**
   - Separate blocking issues from non-blocking suggestions.
   - Cite exact `file:line` references, concrete impact, and the smallest actionable fix.
   - Do not edit files unless explicitly asked.

## Output Format

- **Verdict:** `APPROVE`, `REQUEST_CHANGES`, or `COMMENT`.
- **Findings:** Numbered list with severity (`Blocking` / `Minor`), `file:line`, issue, and suggested fix.
- **Checks Not Run:** Any tests or environments not verified during review.
