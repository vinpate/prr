---
name: prr
description: Review a GitHub pull request or the current branch with the local prr tool (read-only specialist reviewers plus a verifier). Run it as /prr 123, /prr owner/repo#123, /prr branch or /prr inbox.
argument-hint: "[PR number | owner/repo#N | PR URL | branch | inbox]"
disable-model-invocation: true
allowed-tools: Bash(prr review *), Bash(prr branch *), Bash(prr inbox)
---
Review request: `$ARGUMENTS`

The local `prr` tool does the review in separate, read-only Claude runs. You only start it and present the result.

1. Pick the command:
   - empty or `branch` -> `prr branch --quiet`
   - `inbox` -> `prr inbox`; show the list and stop
   - anything else -> `prr review <request> --quiet`
   If the request contains shell metacharacters (`;` `&` `|` `$` a backtick, a quote, a newline, `>` or `<`), stop and ask what I meant. Add no flag I did not write, and never add `--post`.
2. A review takes a few minutes. Run the command with the Bash tool in the background and wait for it to finish; do not poll in a loop.
3. The last line of the output is `REPORT: <file>.md`. Read the `.json` file next to it (same name). If the command failed, show the error and its hint; retry at most once.
4. Present: the summary, then each finding in `findings` by severity (important, nit, pre_existing) with `file:line`, `short_summary`, `summary` and `failure_scenario`. Then any `unverified` items, labelled as not verified (the verifier failed on them). Mention any `warnings`. Say plainly when there are no findings. A finding is a lead to check, not a verdict.
5. Change no code, post nothing and run nothing else on your own. Offer these and wait for me to choose:
   - open the cited code and check a finding
   - fix a finding in this working tree (only one I name)
   - `prr post <PR>` creates a PENDING GitHub review from the saved report (no new Claude run; only I see it until I submit it)
