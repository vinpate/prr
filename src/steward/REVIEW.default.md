# Generic review rules (fallback)

Used only when a repository has no `REVIEW.md` of its own. Put your personal, all-repos rules
in `~/.config/steward/REVIEW.md`. A repo's own `REVIEW.md` always wins.

## What is Important (blocking)
- Wrong behaviour on a realistic path, data loss, crashes, broken contracts that other packages rely on.
- Exploitable security problems: missing authn/authz or tenant checks, injection, leaked secrets.
- Migrations that cannot be rolled back, or code that breaks a running deployment during rollout.
- New or changed behaviour in auth, billing or data-deletion paths with no test that would fail if it broke.

## What is a Nit
- Naming, small clarity or documentation gaps, thin edge-case tests. Report at most a few.

## Skip
- Formatting, import order, lint and type errors that CI already reports.
- Generated, vendored, lockfile and snapshot changes.
- Style preferences that are not written in this file or in the repository's own rules.
- Praise, summaries of what the change does, and generic advice.

## Monorepo habits
- Judge a change by its effect on the other packages that use it, not only by the changed file.
- A change to a shared package's exports, config keys, routes or schema needs a note or a version bump when the repo does that.
- Prefer one concrete failing scenario over several vague worries. If you cannot describe the failure, do not report it.
