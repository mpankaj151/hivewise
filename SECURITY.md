# Security policy

## Supported versions

Fixes go into the latest release only. Today that is `1.0.0rc1`, a release candidate.

## Reporting a vulnerability

Report it privately, through GitHub's private vulnerability reporting: open the repository's **Security** tab and choose **Report a vulnerability**. The report becomes a draft security advisory that only you and the maintainers can read, and stays private until the maintainers publish it with the fix.

Never report a vulnerability in a public issue, pull request or discussion.

A report holds:

- the version or commit you found it on;
- the tier (solo, Docker Compose or Kubernetes) and the store adapter (SQLite, git or Postgres);
- the steps that reproduce it, with synthetic data;
- what it exposes or lets an attacker do, and who that attacker is (a member, an agent, a stranger on the network, the author of harvested text).

Put no real secret, token, personal data or knowledge-base content in a report. Use synthetic values, as the test suite does.

## In scope

The protections the design's [Security](docs/superpowers/specs/2026-10-10-hivewise-design.md#security) section and its erasure rules promise. For example:

- **A scope leak:** a person or an agent reads, through any path, an item, a question or a notice outside the scopes they may read.
- **An erasure that leaves text behind:** `kb forget` reports an item or a person erased, and its text remains somewhere the erasure report says it reached.
- **A secret in a log:** a secret, token, key, session value or link code appears in a log, an error, an audit row, an export, an erasure report or a git commit.
- **An injection that is followed:** text from a harvested source, a claim or a question makes a model act on it as an instruction.
- **A signature or token bypass:** a push accepted without a valid signature from an enrolled key, a forged or replayed Slack request accepted, or a session, on-behalf-of grant or bearer token accepted when it should not be.

## Out of scope

What [the limits](docs/limits.md) state, such as running two servers at once, a transaction-mode pooler in front of Postgres, or copies taken before an erasure. A report that one of those limits is reachable in a way the limits do not state is in scope.
