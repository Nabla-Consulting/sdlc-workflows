# Review guide

- Report bugs, security problems and differences from the plan first.
- If the repo has `docs/SDLC.md`, compare the change with it; a conflict with a rule, or a rule change that leaves it stale, blocks.
- Check that new behavior has a test and that bug fixes include a failing-first test.
- Flag edits to protected paths, weakened checks and anything that could leak secrets.
- Behavior changes must update the docs they affect (`README.md`, `docs/as-built.md`, `CLAUDE.md`); missing updates block.
- Cap style nits at three and label them as nits.
- The plan, if there is one, is `docs/plans/<issue>-<slug>.md`; otherwise the issue is the plan.
- Never approve or merge the pull request.
- End with one line: `Verdict: no blocking findings` or `Verdict: blocking findings`; the check fails on the second.
