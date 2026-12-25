# sdlc-workflows

Shared pull request review for GitHub Actions: one review guide, one verdict rule.

- `review/`: reviews a pull request against `REVIEW.md` and fails unless the last line passes it.
- `fix/`: answers an `@claude` comment, up to three rounds.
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

## Releases

Callers follow `stable`. It changes only by a pull request from `main` whose tests pass.
Roll back with a pull request that reverts the release on `stable`.
