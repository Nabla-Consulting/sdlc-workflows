# sdlc-workflows

Shared pull request checks for GitHub Actions: one test runner, one review guide, one verdict rule.

- `test/`: checks out, sets up `python`, `node`, `dotnet` or `gradle`, and runs the repo's test command.
- `review/`: reviews a pull request against `REVIEW.md` and fails unless the last line passes it.
- `fix/`: answers an `@claude` comment, up to three rounds, with the `hooks/` checks before edits and shell commands.
- `hooks/`: Claude Code lifecycle hooks; they act only in a repo that has `.pm/config.yaml`. `fix/` wires only the check before a tool call, so it runs no lint command from the pull request branch.
- `REVIEW.md`: the shared guide. A repo adds its own points in `REVIEW.local.md`, read from the base branch.

These are composite actions, so the calling job keeps its own name as the check name.

## Use

```yaml
jobs:
  review:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
      issues: read
    steps:
      - uses: Nabla-Consulting/sdlc-workflows/review@stable
        with:
          claude_code_oauth_token: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
```

```yaml
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: Nabla-Consulting/sdlc-workflows/test@stable
        with:
          runtime: python
          version: "3.12"
          command: python -m unittest
```

A job that needs services or secrets writes its own steps instead.

## Releases

Callers follow `stable`. It changes only by a pull request from `main` whose tests pass.
Roll back with a pull request that reverts the release on `stable`.
