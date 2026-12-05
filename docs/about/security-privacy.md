# Security and privacy

`envirodata-mcp` runs on your own computer, for one user, and talks to one website. Its design assumes
that:

- **text from the site is untrusted**: layer descriptions, attribute values and user-written names could
  contain markup or instructions aimed at the agent
- **the agent can make mistakes**: it may call the wrong tool or pass bad arguments
- **the site should be treated politely**: it is a public service with modest capacity

## Request controls

| Control | Detail |
|---|---|
| **Origin pinning** | Requests go only to `https://envirodata-nm.unm.edu`. A different origin is allowed only in testing mode, and must be https |
| **Request allowlist** | Only listed (method, path template) pairs can be sent. Paths must already be in canonical form: percent-encoding, dot segments, duplicate slashes, backslashes and control characters are refused before matching |
| **PII deny-list** | A second, independent check blocks site endpoints that expose other users' details |
| **No redirects** | Redirects are never followed; a 3xx answer becomes an error. Downloads and project file links are checked against the allowlist before they are fetched |
| **Rate limit** | About 1 request per second, shared by all local server processes through a timestamp file. The rate can only be lowered |
| **Request budget** | Each tool call estimates its requests before it starts and has a hard counter (default 60, ceiling 120) |
| **Safe retries only** | Only safe (read) requests are retried. A write is sent at most once |

## Untrusted text

- Every string from the site passes through one sanitizer. It converts HTML to text, normalizes Unicode,
  removes control and format characters (including bidi controls and zero-width characters), collapses
  whitespace and caps the length.
- Error messages and hints are written by the server. The site's own error text appears only in
  `server_message`, sanitized and capped at 300 characters.
- User-written names (projects, maps, templates, files) are returned under `untrusted_text`.
- The server instructions and every relevant tool description tell the agent never to follow
  instructions found in data.
- Write previews use fixed templates. User and site text appears only quoted and capped at 80 characters.

## Credentials and identity

- **No credential tools.** No tool accepts credentials, and there is no login tool.
- **Strict credentials file.** `ENVIRODATA_ENV_FILE` must be an absolute path to a regular file, mode
  0600, owned by you. Only the two credential keys are read from it. There is no `./.env` default.
- **Never exposed.** The username, email, password and session cookie are never logged or returned.
  `whoami` never returns the username or email.
- **Identity separation.** Public tools always use an anonymous connection. The account has its own client
  and cookie jar, and logs out on shutdown.
- **Lockout protection.** Logins are spaced at least 60 seconds apart. The account tier turns itself off
  after 3 credential failures or 5 failed attempts in a row.
- **PII scrubbing.** Other people appear as `[user-N]`, you as `you`, and email addresses are redacted.

## Changes to the site

Writes are protected by three gates:

1. **Opt-in registration.** The write tools don't exist unless `ENVIRODATA_ENABLE_WRITES=1` and an account
   is configured.
2. **Preview and token.** Every change needs a preview and a single-use token, valid for 10 minutes and
   bound by HMAC-SHA256 to the tool, the arguments and the exact request.
3. **Elicitation.** When the client supports it, the user is also asked directly before the change.

Plus: no automatic retries (`outcome_unknown` instead), deletes limited to maps this process created
unless you allow more, report-job quotas, and an optional audit log that never records content or
identity. See [Write tools](../guide/write-tools.md).

## Local files

| Control | Detail |
|---|---|
| **One read folder** | File AOIs are read only from `ENVIRODATA_FILES_DIR`, with symlinks resolved. Size caps apply (25 MB per file; archives at most 1,000 entries and 200 MB uncompressed), and archives are read in place, never extracted |
| **One write folder** | Files are written only to `ENVIRODATA_DOWNLOAD_DIR`, created with mode 0700. Its real path is fixed at startup, and saving is refused if it later resolves elsewhere |
| **No overwrites** | Existing files are never replaced; a suffix is added instead |
| **Content checks** | Content type and magic bytes are checked against the expected format |
| **Size caps** | `max_mb`, at most `ENVIRODATA_MAX_DOWNLOAD_MB` (hard ceiling 1,024) |
| **Save quota** | 10 saves per hour, shared by all local server processes |
| **Private caches** | The optional catalog disk cache and the audit log are created with mode 0600 |

## Logging

- Logs go to **stderr only**. Stdout carries the MCP protocol.
- `httpx` and `httpcore` are forced to WARNING, so request lines with AOI coordinates or filter values are
  never logged.
- The startup block shows where settings came from, but never credential values or the audit log's path.

## Reporting a vulnerability

Please report security issues privately to the maintainer, through the repository's GitHub security
advisories, rather than in a public issue.
