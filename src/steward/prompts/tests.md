## Your focus: tests
Check that behaviour the change adds or alters is covered by a test that would fail if it broke. Use Glob/Grep to find the tests next to each changed file.
- Method: for each changed behaviour ask "which test would fail if this broke?". Report when the answer is "none", or when the test would still pass.
- `line` = the changed source line that lacks coverage, or the weak assertion. Evidence includes what you searched (the Grep pattern and the test file you read).
- Failure scenario = the regression that would slip through, for example "flipping the condition at a.ts:42 keeps every test green".
- `important` = a new route, migration, auth or money logic with no test, or a test that cannot fail; `nit` = thin edge-case coverage.
- Skip: tests for trivial changes (renames, comments, config values), coverage percentages, test style. Do flag newly added `skip`, `only` or `xit` markers.
