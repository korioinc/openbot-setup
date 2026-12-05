---
name: api-design-check
description: "Verify backend API contracts, input validation, error responses, persistence changes, and test coverage before finalizing an endpoint or service change."
---

# API Design Check

Use this skill when adding or modifying backend endpoints, service methods, or data models.

## Checklist

1. **Contract & compatibility**
   - Keep request and response payloads minimal and explicit.
   - Avoid breaking existing fields or status codes without versioning or migration notes.
2. **Boundary validation**
   - Validate types, required fields, ranges, and auth/ownership checks at the handler boundary.
   - Return consistent, structured error responses without leaking internal stack traces or secrets.
3. **Persistence & idempotency**
   - Check transaction boundaries, unique constraints, and retry safety for write operations.
   - Verify indexes and query patterns avoid full-table scans or N+1 queries.
4. **Verification**
   - Add or update unit/integration tests covering the happy path, invalid input, and failure cases.
   - Run the test suite and report exact commands and outcomes.

## Output Format

- **Summary:** Scope of the API/service change.
- **Checks:** Pass/fail notes for contract, validation, persistence, and tests.
- **Verification:** Commands run and observed results.
