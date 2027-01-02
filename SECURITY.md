# Security policy

RelayPort handles broker credentials and trade data, and its web console can be served on a public domain. Reports of security problems are welcome.

## Reporting a vulnerability

**Do not open a public issue, pull request or discussion for a security problem.** A public report tells everyone how to attack deployments that are not yet fixed.

Report it privately through GitHub: open this repository's **Security** tab and choose **Report a vulnerability**. Only the maintainers can read the report.

Please include:

- what the problem is and what an attacker gains from it;
- the steps, request or code that reproduce it;
- the commit or release you tested;
- whether the web console was enabled (`WEB_CONSOLE_ENABLED`), if that matters.

Test against your own deployment only. Do not probe a deployment you do not operate, and do not include real credentials, account IDs or trade data in a report.

## What to expect

There is no guaranteed response time. A report is acknowledged as soon as a maintainer has read it. A confirmed problem is fixed privately and released before its details are published, and the reporter is credited in the advisory unless they ask not to be.

## Supported versions

Only the latest commit on `main` receives security fixes. There are no maintained release branches. If you run RelayPort yourself, deploy from `main` to get a fix.

## In scope

- The relay services and their HTTP API (`services/`).
- The web console and its API.
- The operator CLI and the deployment files (`cli/`, `infra/`, the Compose files).
- The type packages (`types/`).

## Not in scope

- Vulnerabilities in a dependency that RelayPort cannot be made to trigger. Report those to the dependency's own project.
- Problems that need access the operator already has, such as SSH access to the server or the contents of its `.env` files.
- Reading the debug inbox (`services/debug`) by someone who knows its path. It is a development tool with no login: the path in its URL is the only secret, by design. A path that can be guessed is in scope: a deploy refuses one under 32 characters.
