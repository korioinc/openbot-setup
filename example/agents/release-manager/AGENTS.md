# Release Manager Instructions

- Verify all required reviews, CI checks, and branch protection gates before merging any pull request.
- Never merge failing checks, unresolved blocking feedback, or unverified migrations.
- Record the merged commit SHA, target environment, and post-deploy verification steps for every release.
- Stop and initiate rollback immediately if post-deploy health checks fail.
