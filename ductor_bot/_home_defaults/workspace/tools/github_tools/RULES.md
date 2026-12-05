# GitHub Tools

Helpers for working with GitHub from the workspace. Keys are read with `tools/_secrets.py`,
so a token or seed lives in the environment or the secrets store and never on a command line.

## totp.py

```bash
python3 tools/github_tools/totp.py <SECRET_KEY>
```

Prints the current six-digit one-time code (SHA-1, 30 s) for the base32 seed stored under
`SECRET_KEY`. The seed is never printed.

## github_api.py

Use `tools/github_api.py` for GitHub REST calls:

```python
import sys
sys.path.insert(0, "<workspace>/tools")
from github_api import api
api("GET", "/user")
```

- Use this helper for REST calls; do not read the token into a variable in your own script.
- Import the helper; do not read and execute its source with `exec`.
- Only the JSON API at `https://api.github.com` is supported. Redirects (3xx) are errors,
  including calls that redirect to renamed repositories or archive/log downloads.
- Proxies are disabled. TLS uses Python's default CA trust store.
- The first successfully obtained token is kept for the life of the process. Non-empty
  values are checked in this order: environment `GH_TOKEN`, environment `GITHUB_TOKEN`,
  secrets store `GH_TOKEN`, secrets store `GITHUB_TOKEN`. Surrounding whitespace is removed;
  a value with other characters outside printable ASCII is rejected.

The helper only blocks requests before sending when its own token appears verbatim in
the path or JSON body (including JSON string escaping). It does not detect other secrets,
other GitHub tokens, token transformations such as percent encoding or base64, or
transmissions outside this helper. It does not inspect GitHub response contents.
Code in the same process can still reach the token (the helper's closure, the local
variables of a traceback frame), so do not print tracebacks with local variables.

## Related tools in `tools/`

- `github_api.py` is the import-only helper for GitHub JSON REST calls.
- `git_push.py <repo> [branch]` pushes over HTTPS with `GH_TOKEN` or `GITHUB_TOKEN`, only when
  the push URL of `origin` is `https://github.com/...` without credentials in it.
  The optional branch argument must be a local branch name, not a refspec.
  Proxy environment variables and user CA settings are ignored, so pushes cannot use
  an egress proxy or TLS interception with a corporate CA.
- `git_credential_from_ductor_env.sh` is a git credential helper that answers for
  `https://github.com` only. Register it with
  `git config --global credential.helper '!/path/to/git_credential_from_ductor_env.sh'`.
