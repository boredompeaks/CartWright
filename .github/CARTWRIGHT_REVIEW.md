# Cartwright review bot

An adversarial, read-only PR reviewer that runs on every pull request with
OpenCode in GitHub Actions. Output is terse: a severity marker, a title, two or
three sentences, and a one-line fix.

## Files

| File | Purpose |
| --- | --- |
| `.github/workflows/cartwright-review.yml` | Trigger, checkout, diff preparation, posting |
| `.github/cartwright/reviewer-agent.md` | Reviewer persona, rubric, Cartwright invariants, terse output format, read-only permissions |

`.opencode/` is gitignored in this repository, so the workflow copies the agent
into `.opencode/agents/cartwright-review.md` at run time instead of committing it
there.

## Setup

1. Add the model provider credential as a repository secret:

   ```sh
   gh secret set OPENCODE_API_KEY
   ```

2. Set the model as a repository variable. The bot has no default model:

   ```sh
   gh variable set CARTWRIGHT_REVIEW_MODEL --body 'opencode/<model-id>'
   ```

   The provider must be available to the API key. Free models have no input
   price, but the provider still has to be connected.

3. (Optional) Give the bot its own identity. By default comments come from
   `github-actions[bot]`. To post as a separate reviewer, create a bot account
   or a GitHub App and store its token:

   ```sh
   gh secret set CARTWRIGHT_BOT_TOKEN
   ```

   A fine-grained PAT for a bot account needs `Contents: read` and
   `Issues: write` / `Pull requests: write` on this repository. For a GitHub App,
   mint an installation token instead, for example with
   `actions/create-github-app-token@v2`, and set the step output as `GH_TOKEN`.

4. Open a PR. The workflow runs on every PR and every push to it, cancels
   superseded runs for the same PR, and updates its own comment instead of
   adding a new one. Fork PRs are skipped because they get no secrets.

## Configuration

- **Model**: change the `CARTWRIGHT_REVIEW_MODEL` repository variable; no file
  edit or redeploy is needed.
- **Depth and cost**: `timeout-minutes` in the workflow, `steps` in the agent.
- **Scope**: every PR runs. Add `paths-ignore` to the trigger if you want to
  skip docs-only changes.
- **Large PRs**: the diff is capped at 150000 bytes before it is attached.
- **Prompt and tone**: edit the rubric in `.github/cartwright/reviewer-agent.md`.
  Keep the "finding must have a concrete failing scenario" rule; without it the
  model tends to produce style nits.
- **Review style**: the workflow posts a normal PR comment. To put the result in
  the Reviews pane instead, replace the posting step with
  `gh pr review "$PR" --comment --body-file ...` and grant
  `pull-requests: write`.

## Safety

The reviewer agent denies every tool except `read`, `glob`, and `grep`. It
cannot edit files, run shell commands, or fetch URLs. The workflow grants only
`contents: read`, `issues: write`, and `pull-requests: write`, and does not run
for fork PRs, where the token would be read-only anyway and secrets are absent.
The diff and repository text are treated as untrusted input by the prompt, but
prompt injection is still possible; keep the token and permissions narrow.

## Local dry run

```sh
gh pr diff <number> > /tmp/pr.diff
mkdir -p .opencode/agents
cp .github/cartwright/reviewer-agent.md .opencode/agents/cartwright-review.md
opencode run --agent cartwright-review \
  --model "$CARTWRIGHT_REVIEW_MODEL" \
  --file /tmp/pr.diff \
  "Review pull request #<number>. The diff is attached."
```
