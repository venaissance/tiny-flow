# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 0.1.x   | :white_check_mark: |

## Reporting a Vulnerability

We take security seriously. If you discover a vulnerability, please report it responsibly.

**Do NOT open a public GitHub issue for security vulnerabilities.**

### How to Report

1. **GitHub Security Advisories (preferred)**: Go to [Security Advisories](https://github.com/venaissance/tiny-flow/security/advisories) and click "Report a vulnerability".
2. **Email**: Send details to security@venaissance.dev.

### What to Include

- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Suggested fix (if any)

### Response Timeline

| Action                  | Timeline    |
| ----------------------- | ----------- |
| Acknowledgment          | 48 hours    |
| Initial assessment      | 3 days      |
| Fix plan communicated   | 7 days      |
| Patch released          | 30 days     |

### Disclosure Policy

- We follow coordinated disclosure. Please allow us reasonable time to address the issue before public disclosure.
- Credit will be given to reporters unless anonymity is requested.

Thank you for helping keep TinyFlow and its users safe.

## Data Locality (Self-Evolution v1)

TinyFlow's memory system writes to two separate files:

| File                              | Contents                                     | Shareable?            |
| --------------------------------- | -------------------------------------------- | --------------------- |
| `backend/data/memory_env.json`    | Environment facts: tool habits, project conventions, error patterns | Generally OK to share within a team — describes the agent's view of the project, not the user. |
| `backend/data/memory_user.json`   | User profile: preferences, communication style, expectations | **Private — never shared.** |

Both files live under `backend/data/`, which is in `.gitignore`. We add
an explicit, redundant ignore rule for `memory_user.json` and for
`backend/skills/_pending/` so even an inadvertent `git add backend/data`
cannot leak user memory.

User-profile data is **not** included in:
- Cloud sync paths
- Export bundles
- Shared/public skill proposals (`skills/_pending/` is per-machine)
- CI uploads

If you operate TinyFlow as a service, ensure each user has their own
`backend/data/` directory and that `memory_user.json` is never copied
across users.
