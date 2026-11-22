"""How risky a command is, before it runs.

Every shell line and Python script the model wants to run is put in one of
five classes:

    read_only   looks, changes nothing (Get-ChildItem, git status, cat)
    reversible  adds something that can simply be removed again (mkdir, git add)
    modifying   changes existing state (writes, installs, moves, git commit,
                and any program this file cannot see inside, like python x.py)
    destructive deletes or overwrites for good, or sends something out of this
                computer (Remove-Item, rm, format, git push, git reset --hard)
    privileged  changes the system or its security, or hides what it runs
                (sudo, RunAs, registry HKLM, Defender, -EncodedCommand, curl | sh)

`permissions.decide()` makes destructive and privileged commands wait for the
owner's yes even under full control (see SECURITY.md). This is a guard against
a confused or manipulated model, not a sandbox: a program can do anything once
it runs, which is why unknown programs count as modifying and why the audit
log records every command.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

READ_ONLY, REVERSIBLE, MODIFYING, DESTRUCTIVE, PRIVILEGED = (
    "read_only", "reversible", "modifying", "destructive", "privileged")
ORDER = [READ_ONLY, REVERSIBLE, MODIFYING, DESTRUCTIVE, PRIVILEGED]
NEEDS_YES = {DESTRUCTIVE, PRIVILEGED}


@dataclass
class Risk:
    level: str = READ_ONLY
    reasons: list[str] = field(default_factory=list)

    def raise_to(self, level: str, reason: str) -> None:
        if ORDER.index(level) > ORDER.index(self.level):
            self.level = level
        if reason not in self.reasons:
            self.reasons.append(reason)

    @property
    def needs_yes(self) -> bool:
        return self.level in NEEDS_YES

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons[:3])


# Where a command word can start: the line start, after ; & | ( { or a quote,
# or after a wrapper like cmd /c "..." or pwsh -Command "...".
CMD_START = r"(?:^|[;&|({\"']\s*|\s/c\s+[\"']?|\s-c(?:ommand)?\s+[\"']?)"


def _rx(*patterns: str) -> re.Pattern:
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.I)


# Looked for anywhere in the whole line, so nesting (cmd /c "...", pwsh -c "...")
# and pipelines are covered.
PRIVILEGED_RX = [
    (_rx(r"\bsudo\b", CMD_START + r"su\b", r"\brunas\b", r"-verb\s+runas"), "runs with administrator rights"),
    (_rx(r"\b(powershell|pwsh)(\.exe)?\b[^\n]*\s-e(nc(odedcommand)?)?\s+[A-Za-z0-9+/=]{16,}", r"frombase64string"),
     "hides what it runs (encoded command)"),
    (_rx(r"\b(iwr|irm|curl|wget|invoke-webrequest|invoke-restmethod)\b[^\n]*\|\s*(iex|invoke-expression|sh|bash|zsh|pwsh|powershell|python3?)\b",
         r"\biex\b", r"\binvoke-expression\b"), "runs code downloaded or built at run time"),
    (_rx(r"\bset-executionpolicy\b", r"\b(set|add)-mppreference\b", r"\bdisable-(windowsoptionalfeature|netfirewall\w*|computerrestore)\b",
         r"\bnetsh\s+(advfirewall|firewall)\b", r"\bbcdedit\b", r"\bvssadmin\b", r"\bwevtutil\s+cl\b", r"\bclear-eventlog\b"),
     "changes system security settings"),
    (_rx(r"\breg(\.exe)?\s+(add|delete|import|load|restore)\b", r"hklm:", r"hkey_local_machine",
         r"\b(set|new|remove)-itemproperty\b[^\n]*hk(lm|cr|u):"), "changes the registry"),
    (_rx(r"\bsc(\.exe)?\s+(config|create|delete)\b", r"\b(new|set|remove)-service\b", r"\bschtasks(\.exe)?\s+/(create|change|delete)\b",
         r"\b(register|unregister|set)-scheduledtask\b", r"\bcrontab\s+-[er]\b", r"\bsystemctl\s+(enable|disable|mask)\b"),
     "changes services or scheduled tasks"),
    (_rx(r"\bnet\s+(user|localgroup)\b", r"\b(new|set|remove)-localuser\b", r"\b(add|remove)-localgroupmember\b",
         r"\bicacls\b", r"\btakeown\b", r"\bchown\b", r"\bchmod\s+(-r\s+)?[0-7]*7[0-7]*\s+/"), "changes users or permissions"),
    (_rx(r"\bsetx\b[^\n]*\s/m\b", r"\[environment\]::setenvironmentvariable\([^)]*machine"), "changes machine-wide settings"),
]

DESTRUCTIVE_RX = [
    (_rx(r"\bremove-item\b", CMD_START + r"(ri|rm|del|erase|rd|rmdir|rmdir\.exe)\b", r"\bclear-content\b",
         r"\bclear-recyclebin\b", r"\bshred\b", r"\bunlink\b", r"\bfind\b[^\n]*\s-delete\b", r"\bcipher\s+/w",
         r"(\bxargs|\s-exec)\s+(rm|del|unlink|shred)\b"),
     "deletes files"),
    (_rx(r"\bformat(\.com)?\s+[a-z]:", r"\bformat-volume\b", r"\bclear-disk\b", r"\binitialize-disk\b",
         r"\bremove-partition\b", r"\bdiskpart\b", r"\bmkfs\b", r"\bdd\s+[^\n]*of="), "erases a disk"),
    (_rx(r"\bgit\s+push\b", r"\bnpm\s+(publish|unpublish)\b", r"\b(twine|poetry)\s+publish\b", r"\bgh\s+(pr|issue|release)\s+(create|merge|close|delete)\b",
         r"\bsend-mailmessage\b", r"\bgh\s+repo\s+delete\b"), "publishes or sends something outside this computer"),
    (_rx(r"\bgit\s+reset\s+--hard\b", r"\bgit\s+clean\s+-\w*f", r"\bgit\s+checkout\s+(--\s|\.\s*$)", r"\bgit\s+restore\b",
         r"\bgit\s+branch\s+-D\b", r"\bgit\s+stash\s+(drop|clear)\b", r"\bgit\s+rebase\b", r"\bgit\s+filter-(branch|repo)\b"),
     "throws away work in git"),
    (_rx(r"\b(stop|restart)-computer\b", r"\bshutdown(\.exe)?\b", r"\breboot\b", r"\bpoweroff\b", r"\bhalt\b",
         r"\blogoff\b"), "shuts down or restarts the computer"),
    (_rx(r"\bdrop\s+(table|database|schema)\b", r"\btruncate\s+table\b", r"\bdelete\s+from\b"), "deletes database data"),
]

MODIFYING_RX = [
    (_rx(r"\b(pip|pip3|uv|npm|pnpm|yarn|winget|choco|scoop|apt(-get)?|brew|cargo|gem|conda)\s+(install|add|remove|uninstall|update|upgrade|i)\b"),
     "installs or removes software"),
    (_rx(r"\b(set-content|add-content|out-file|new-item|copy-item|move-item|rename-item|set-item|expand-archive|compress-archive)\b",
         CMD_START + r"(cp|mv|copy|move|ren|rename|xcopy|robocopy|touch|tee|sed\s+-i)\b", r"(?<![<>&|0-9])>{1,2}(?!&)\s*[^\s&|]"),
     "writes, moves or overwrites files"),
    (_rx(r"\bgit\s+(commit|merge|cherry-pick|revert|am|apply|pull|fetch|tag|checkout|switch|stash)\b"), "changes the git repository"),
    (_rx(r"\b(stop-process|taskkill|kill|pkill|killall)\b"), "ends running programs"),
    (_rx(r"\bstart-process\b", CMD_START + r"start\b"), "starts programs"),
]

REVERSIBLE_RX = [
    (_rx(CMD_START + r"(mkdir|md)\b", r"\bnew-item\b[^\n]*-itemtype\s+directory", r"\bgit\s+(add|init|branch\s+(?!-D)\S+)\b"),
     "creates something that can be removed again"),
]

# First words of commands that only look. Anything else, and any program run
# by path, is treated as modifying: what it does cannot be seen from here.
READ_ONLY_WORDS = {
    "get-childitem", "gci", "ls", "dir", "get-content", "gc", "cat", "type", "more", "less", "head", "tail",
    "get-item", "gi", "get-itemproperty", "test-path", "resolve-path", "get-location", "pwd", "gl",
    "select-string", "sls", "findstr", "grep", "rg", "find", "where", "where.exe", "which", "get-command", "gcm",
    "echo", "write-output", "write-host", "get-date", "date", "whoami", "hostname", "get-process", "gps", "ps",
    "tasklist", "get-service", "gsv", "get-computerinfo", "systeminfo", "ipconfig", "ping", "test-connection",
    "nslookup", "resolve-dnsname", "get-netipaddress", "get-psdrive", "get-volume", "df", "du", "tree", "wc",
    "sort", "sort-object", "select-object", "select", "where-object", "?", "foreach-object", "%", "measure-object",
    "format-table", "ft", "format-list", "fl", "out-string", "convertto-json", "convertfrom-json", "get-filehash",
    "uname", "env", "printenv", "get-acl", "get-hotfix", "get-module", "get-help",
    "help", "man", "file", "stat", "diff", "compare-object", "fc", "jq", "get-wmiobject", "get-ciminstance",
    "python", "python3", "py", "node", "npm", "git", "uv", "pip", "dotnet", "java", "cargo", "go",  # version/info only; see below
}
# For these, only some sub commands are read only.
LOOKING_SUBCOMMANDS = {
    "git": {"status", "log", "diff", "show", "branch", "remote", "rev-parse", "describe", "blame", "ls-files", "grep",
            "config", "shortlog", "tag", "reflog", "worktree"},
    "npm": {"ls", "list", "view", "outdated", "--version", "-v", "help", "config"},
    "pip": {"list", "show", "freeze", "--version", "check"},
    "uv": {"--version", "pip"},
}
VERSION_FLAGS = {"--version", "-v", "-V", "--help", "-h", "version"}

_SPLIT = re.compile(r"\|\||&&|[;|\n]")


def _segments(command: str) -> list[str]:
    return [s.strip() for s in _SPLIT.split(command) if s.strip()]


def _first_words(segment: str) -> list[str]:
    words = segment.replace("(", " ").split()
    while words and words[0] in ("&", ".", "call", "cmd", "/c", "-c", "-command", "powershell", "pwsh", "sh", "bash"):
        words = words[1:]
    return [w.strip("\"'`").lower() for w in words[:3]]


def classify_shell(command: str) -> Risk:
    risk = Risk()
    text = command or ""
    for table, level in ((PRIVILEGED_RX, PRIVILEGED), (DESTRUCTIVE_RX, DESTRUCTIVE),
                         (MODIFYING_RX, MODIFYING), (REVERSIBLE_RX, REVERSIBLE)):
        for pattern, reason in table:
            if pattern.search(text):
                risk.raise_to(level, reason)
    if risk.level != READ_ONLY:
        return risk
    for segment in _segments(text):
        words = _first_words(segment)
        if not words:
            continue
        head = words[0].rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
        rest = words[1] if len(words) > 1 else ""
        if head in LOOKING_SUBCOMMANDS:
            if rest in LOOKING_SUBCOMMANDS[head] or rest in VERSION_FLAGS:
                continue
            risk.raise_to(MODIFYING, f"{head} {rest}".strip() + " may change things")
        elif head in ("python", "python3", "py", "node", "dotnet", "java", "cargo", "go"):
            if rest in VERSION_FLAGS:
                continue
            risk.raise_to(MODIFYING, f"runs a program ({head}) whose effects cannot be seen from here")
        elif head not in READ_ONLY_WORDS:
            risk.raise_to(MODIFYING, f"runs {head}, whose effects cannot be seen from here")
    return risk


_PY_STRINGS = re.compile(r"(?:[rRbBuUfF]{0,2})(\"\"\"[\s\S]*?\"\"\"|'''[\s\S]*?'''|\"[^\"\n]*\"|'[^'\n]*')")

PYTHON_RX = [
    (_rx(r"\bctypes\b", r"\bwinreg\.(set|delete|create)", r"\bos\.(setuid|setgid|chown)\b", r"\bexec\s*\(", r"\beval\s*\(",
         r"base64\.b64decode\([^)]*\)\s*\)?\s*\)?\s*$"), PRIVILEGED, "runs low level or generated code"),
    (_rx(r"\bshutil\.rmtree\b", r"\bos\.(remove|unlink|rmdir|removedirs)\b", r"\.unlink\s*\(", r"\.rmdir\s*\(",
         r"\bsend2trash\b"), DESTRUCTIVE, "deletes files"),
    (_rx(r"\bsmtplib\b", r"\b(requests|httpx)\.(post|put|delete|patch)\b", r"\burllib\.request\.urlopen\([^)]*data="),
     DESTRUCTIVE, "sends data out of this computer"),
    (_rx(r"\bopen\([^)]*['\"][wax]\+?b?['\"]", r"\.write_(text|bytes)\s*\(", r"\bshutil\.(move|copy\w*)\b", r"\bos\.(rename|replace)\b"),
     MODIFYING, "writes or moves files"),
]


def classify_python(code: str) -> Risk:
    risk = Risk()
    for pattern, level, reason in PYTHON_RX:
        if pattern.search(code or ""):
            risk.raise_to(level, reason)
    if re.search(r"\b(subprocess|os\.system|os\.popen|os\.exec\w*|os\.startfile)\b", code or ""):
        risk.raise_to(MODIFYING, "starts other programs")
        for literal in _PY_STRINGS.findall(code or ""):
            inner = classify_shell(literal.strip("\"'"))
            if inner.level in NEEDS_YES:
                risk.raise_to(inner.level, inner.reason)
    return risk


def assess(tool_name: str, args: dict) -> Risk:
    """The risk of one tool call, for the tools whose arguments say it."""
    if tool_name == "run_shell":
        return classify_shell(str(args.get("command", "")))
    if tool_name == "run_python":
        return classify_python(str(args.get("code", "")))
    return Risk()
