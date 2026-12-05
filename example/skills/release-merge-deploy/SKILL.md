---
name: release-merge-deploy
description: "Perform a final pull request readiness review, merge approved changes safely, run or monitor deployment, and verify release health."
---

# Release Merge & Deploy

Use this skill when taking a pull request through final merge-readiness review, merging, and deployment.

## Workflow

1. **Review merge readiness**
   - Confirm the PR scope, diff summary, and target branch match the intended release.
   - Verify required approvals are present, blocking comments are resolved, and all required CI checks pass.
   - Check for merge conflicts, database migrations, config/secret prerequisites, and rollback notes.
2. **Merge safely**
   - Stop and report blockers if any check is failing, pending, or unapproved.
   - Confirm target branch and merge strategy (squash, merge commit, or rebase) before executing the merge.
   - Record the merged commit SHA and PR number.
3. **Deploy & verify**
   - Trigger or monitor the deployment workflow for the target environment.
   - Run post-deploy health and smoke checks against the deployed revision.
   - Confirm the running version matches the merged commit SHA.
4. **Handle failures**
   - If deployment or health checks fail, halt further promotion immediately and report the exact failure with rollback steps.

## Output Format

- **Verdict:** `DEPLOYED`, `MERGED`, or `BLOCKED`.
- **PR & CI Checks:** PR reference, approval state, and CI check results.
- **Merge:** Target branch, merge method, and resulting commit SHA.
- **Deployment & Verification:** Target environment, rollout status, and observed smoke/health check results.
- **Next Steps / Rollback:** Any follow-up actions or rollback instructions if blocked or degraded.
