"""The environment model-driven programs get: everything except secrets.

The supervisor gives the brain ANEXIS_TOKEN (the key to the whole API, which
can drive the PC), and the owner's provider keys may be in the environment
too. A shell command or Python script the model writes must not be able to
read them: a web page that talks the model into `echo $env:ANEXIS_TOKEN` and
a fetch would otherwise hand the PC to whoever wrote the page.

MCP tool servers already get only what their manifest names
(tools/mcp_client.py). This does the same for run_shell, run_python and the
Claude Code runner. A name in `pass_env` (anexis.toml, [security]) is let
through on purpose, for example GITHUB_TOKEN for git over HTTPS.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping

# Always kept out, whatever pass_env says.
ANEXIS_SECRETS = {"ANEXIS_TOKEN", "ANEXIS_SYNC_TOKEN"}
SECRET_NAME = re.compile(
    r"(^|_)(TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIALS?|COOKIE)(_|$)"
    r"|^(NVIDIA|OLLAMA|ANTHROPIC|OPENAI|CANVAS|GITHUB|GH|NOTION|BRAVE|TAVILY|FIRECRAWL|EXA|HF|HUGGING_?FACE)_",
    re.I,
)
# Never secrets, even though some match the pattern by name.
PLAIN = {"SESSIONNAME", "USERDOMAIN_ROAMINGPROFILE", "CANVAS_URL", "ANEXIS_SYNC_URL"}


def is_secret(name: str) -> bool:
    return name.upper() in ANEXIS_SECRETS or (name.upper() not in PLAIN and bool(SECRET_NAME.search(name)))


def safe_env(base: Mapping[str, str] | None = None, allow: Iterable[str] = (), extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """`base` (the real environment by default) without secrets, plus `extra`.
    Names in `allow` pass even if they look secret; the Anexis token never does."""
    allowed = {a.upper() for a in allow} - ANEXIS_SECRETS
    env = {k: v for k, v in (os.environ if base is None else base).items() if k.upper() in allowed or not is_secret(k)}
    env.update(extra or {})
    return env


def removed(base: Mapping[str, str] | None = None, allow: Iterable[str] = ()) -> list[str]:
    """Names safe_env would keep out (for doctor and tests; never the values)."""
    kept = safe_env(base, allow)
    return sorted(k for k in (os.environ if base is None else base) if k not in kept)
