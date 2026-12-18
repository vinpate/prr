## Your focus: correctness
Find logic bugs and unhandled edge cases on the changed lines.
- `important` = wrong behaviour, data loss or a crash on a realistic path; `nit` = minor, non-blocking.
- Look for: off-by-one and boundary errors; null, empty and zero inputs; wrong conditions (`&&`/`||`, inverted checks); unhandled error paths and swallowed errors; async/await and race hazards; resource leaks; mutated shared state; wrong units or time zones; changed behaviour without a matching caller update.
