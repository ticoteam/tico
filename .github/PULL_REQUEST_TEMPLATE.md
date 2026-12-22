## What changed and why

<!-- The behavior change, in a few lines. Link the issue it closes: "Closes #123". -->

## Spec

<!-- The spec or design this change follows: a link to it (a docs/ file, a page, the issue). "None" for a small fix. -->

## Demo steps

<!-- How a reviewer sees the change work, one step per line, in the Acme Lights demo company. "None" for an internal change with nothing to see. -->

## Risk

<!-- Start with the level (high, medium or low), then what could go wrong and how you would notice. High risk is listed first in the release notes and gets a second look before it ships. -->

## How you checked it

<!-- The tests you ran (`python -m pytest -q`, `(cd web && npx vitest run)`) and anything you tried by hand. -->

- [ ] Outside contributors: every commit is signed off (`git commit -s`): see [CONTRIBUTING.md](../CONTRIBUTING.md#developer-certificate-of-origin). Team members and company bots skip this.
- [ ] Tests pass locally; new tests only guard a security or privacy boundary, data safety or a core contract
- [ ] If touching `web/src/shell` or `web/src/kit`, consider running `cd web && npm run e2e` locally (otherwise verified on the next 4×/day PT cut)
- [ ] No credentials, real company names, people or domains (examples use Acme, `acme.example`)
