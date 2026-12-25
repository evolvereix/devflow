# Security policy

## Reporting a vulnerability

Please do not disclose a suspected vulnerability in a public issue or pull request.
Use GitHub's private vulnerability reporting for this repository when it is enabled.
If private reporting is unavailable, open a minimal issue asking for a private contact
without including exploit details or sensitive data.

Include the affected version or commit, operating system, Python version, a minimal
reproduction, and the expected and observed behavior. Remove API keys, session text,
personal paths, and other private data before sending a report.

## Scope

The highest-risk areas are the local session cleanup commands, `install.sh`, plugin
installation and update commands, and standalone or skill packaging. Cleanup commands
can permanently delete local data, so reports involving an unexpected deletion should
include the dry-run output when it is safe to do so.

Security fixes are developed on the default branch and announced through a release
when practical. This project does not promise a fixed response time or support for
versions outside the current release line.
