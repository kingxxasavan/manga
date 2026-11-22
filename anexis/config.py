"""Settings: defaults, then anexis.toml, then .env files, then the real environment.

Secrets only ever come from the environment or a .env file, never from anexis.toml,
so the config file is safe to share.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LOOPBACK = {"127.0.0.1", "localhost", "::1"}

# Model roles: chat (talking and tools), tools (fast tool picking), coder
# (fallback code writing), small (memory extraction and summaries), judge (the
# voice's instant "was that for me?"), embed (meaning search), vision.
#
# The two cloud providers Anexis is allowed to use, in the order they are
# tried: NVIDIA NIM first, Ollama Cloud as the fallback. Cloud model names are
# not written here on purpose: providers retire them (the old defaults here
# answer 404 and 410 today). The model scout (llm/scout.py) finds models that
# really answer on this account and remembers them. Ollama on this computer is
# last: local, free, and only there when it is installed.
OLLAMA_CLOUD_URL = "https://ollama.com/v1"
DEFAULT_PROVIDERS = [
    {
        "name": "nvidia",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "api_key_env": "NVIDIA_API_KEY",
        "embed_input_type": True,
        "models": {},
    },
    {
        "name": "ollama-cloud",
        "base_url": OLLAMA_CLOUD_URL,
        "api_key_env": "OLLAMA_API_KEY",
        "models": {},
    },
    {
        "name": "ollama",
        "base_url": "http://localhost:11434/v1",
        "api_key_env": "",
        "models": {
            "chat": "qwen3:8b",
            "coder": "qwen2.5-coder:7b",
            "small": "qwen3:4b",
            "embed": "nomic-embed-text",
        },
    },
]


@dataclass
class Provider:
    name: str
    base_url: str
    api_key_env: str = ""
    api_key: str = ""
    models: dict[str, str] = field(default_factory=dict)
    # Nvidia embedding models want to know if text is a stored passage or a query.
    embed_input_type: bool = False

    @property
    def active(self) -> bool:
        """A provider that needs a key is only used once the key is present."""
        return bool(self.api_key) or not self.api_key_env


@dataclass
class Settings:
    name: str = "Anexis"
    home: Path = Path("~/.anexis")
    workspace: Path = Path("~/anexis/workspace")
    manifest: Path = REPO_ROOT / "tools" / "manifest.yaml"
    ui_dir: Path = REPO_ROOT / "ui"  # the deck, served as plain files
    ui: bool = True  # False: no deck at all, only the chat API (a server talked to with jarvis)

    host: str = "127.0.0.1"
    port: int = 8765
    token: str = ""

    providers: list[Provider] = field(default_factory=list)
    request_timeout: float = 300.0
    provider_cooldown: float = 60.0
    # Model gateway (llm/router.py). Short trouble is retried this many times,
    # waiting llm_backoff, then twice that, up to llm_backoff_cap seconds.
    llm_retries: int = 2
    llm_backoff: float = 0.5
    llm_backoff_cap: float = 8.0
    quota_cooldown: float = 1800.0      # out of credits or a bad key: rest that provider this long
    missing_model_ttl: float = 21600.0  # a model that answered "gone" is skipped this long
    # Add Ollama Cloud as the fallback when its key is set and the config does not name it.
    auto_fallback: bool = True
    # The model scout (llm/scout.py): checks models really answer, fills empty jobs.
    scout: bool = True
    scout_hours: float = 6.0
    judge_budget_ms: int = 2500  # a voice judge model slower than this is not used

    recall_k: int = 8
    history_messages: int = 24
    history_chars: int = 24000  # about 6000 tokens of past conversation
    learn: bool = True
    seed_owner: bool = True  # load what the owner already said on the very first start
    consolidate_minutes: int = 60

    outside_tools: bool = True  # start the tool servers in tools/manifest.yaml

    max_steps: int = 8
    max_tools: int = 12
    # Every turn is bounded (core/agent.py): tool calls, wall clock, and the
    # characters sent to the model (old tool output is shortened past this).
    max_tool_calls: int = 40
    max_turn_seconds: float = 900.0
    turn_context_chars: int = 120_000
    tool_output_chars: int = 6000
    confirm_timeout: float = 300.0
    # "ask": risky tools wait for a yes. "full": every tool runs without asking.
    # The desktop app sets full, since the point of it is to drive the PC.
    control: str = "ask"
    # Anexis checking in on its own: "off", "ask" (offers tasks, waits for a yes)
    # or "act" (does them and reports after). See core/initiative.py.
    autonomy: str = "ask"
    autonomy_minutes: int = 60
    autonomy_quiet: str = "22:00-07:00"
    autonomy_daily: int = 6
    # tool name -> "allow" or "ask", to loosen or tighten one tool
    permissions: dict[str, str] = field(default_factory=dict)
    # Destructive and privileged commands (security/shell_policy.py) wait for a
    # yes even under full control. Turning this off is a deliberate choice in
    # anexis.toml ([security] confirm_risky = false), never a side effect.
    confirm_risky: bool = True
    # Secret-looking environment variables model-driven programs may still see,
    # e.g. ["GITHUB_TOKEN"]. The Anexis token itself never passes.
    pass_env: tuple = ()

    claude_bin: str = "claude"
    claude_model: str = ""          # empty means Claude Code's own default, its best model
    # When the Claude plan's usage reaches this percent, code tasks move to the
    # model below to stretch what is left. 0 turns the switch off.
    claude_switch_percent: int = 85
    claude_switch_model: str = "opus"
    claude_timeout: float = 1800.0
    claude_backoff_minutes: int = 30
    fallback_rounds: int = 12

    voice_wake: bool = False      # listen in the background ("jarvis")
    # "auto": the Hail Mary JARVIS voice when it is installed, else the simple one.
    voice_engine: str = "auto"
    voice_title: str = "sir"                 # what JARVIS calls the owner
    voice_attention: str = "smart"           # wake, smart or always (see voice/hailmary/attention.py)
    voice_wake_words: tuple = ("jarvis", "j", "jay")
    voice_stt_model: str = "nemo-parakeet-tdt-0.6b-v2"
    voice_stt_quantization: str = "fp32"
    voice_host_api: str = "Windows WASAPI"
    voice_input: str = ""                    # "" = the system's default microphone
    voice_output: str = ""
    wake_word: str = "hey_jarvis"  # an openWakeWord model name
    wake_threshold: float = 0.5
    stt_model: str = "base"
    tts_voice: str = "en_US-lessac-medium"
    piper_bin: str = "piper"

    env: Mapping[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.home = Path(self.home).expanduser()
        self.workspace = Path(self.workspace).expanduser()
        self.manifest = Path(self.manifest).expanduser()
        self.ui_dir = Path(self.ui_dir).expanduser()
        if self.autonomy not in ("off", "ask", "act"):
            raise ValueError(f'autonomy must be "off", "ask" or "act", not {self.autonomy!r}')
        if self.control not in ("ask", "full"):
            raise ValueError(f'control must be "ask" or "full", not {self.control!r}')
        if not self.providers:
            self.providers = [_provider(p, self.env) for p in DEFAULT_PROVIDERS]

    @property
    def db_path(self) -> Path:
        return self.home / "anexis.db"

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        return f"http://{host}:{self.port}"

    def active_providers(self) -> list[Provider]:
        return [p for p in self.providers if p.active]

    def problems(self) -> list[str]:
        """Config mistakes that must stop the server from starting."""
        out = []
        if self.host not in LOOPBACK and not self.token:
            out.append(
                "No token set. Listening beyond localhost needs ANEXIS_TOKEN so strangers "
                "cannot talk to your assistant."
            )
        return out

    def warnings(self) -> list[str]:
        """Things that leave Anexis unable to talk but should not stop the server,
        so `anexis doctor` can still run and explain what is missing."""
        if self.active_providers():
            return []
        waiting = [p.api_key_env for p in self.providers if p.api_key_env]
        hint = f"Add {' or '.join(waiting)} to your .env" if waiting else "Add a provider in anexis.toml"
        return [f"No model is set up yet, so Anexis cannot answer. {hint}, or run bash setup.sh again."]


def _provider(raw: Mapping, env: Mapping[str, str]) -> Provider:
    key_env = raw.get("api_key_env", "")
    return Provider(
        name=raw["name"],
        base_url=raw["base_url"].rstrip("/"),
        api_key_env=key_env,
        api_key=env.get(key_env, "") if key_env else "",
        models=dict(raw.get("models", {})),
        embed_input_type=bool(raw.get("embed_input_type", False)),
    )


def read_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip().removeprefix("export ").strip()] = value
    return out


_UNSET = object()


def find_config(home: Path) -> Path | None:
    for candidate in (Path.cwd() / "anexis.toml", home / "anexis.toml"):
        if candidate.is_file():
            return candidate
    return None


def load_settings(env: Mapping[str, str] | None = None, config_path=_UNSET) -> Settings:
    real = dict(os.environ if env is None else env)
    home = Path(real.get("ANEXIS_HOME", "~/.anexis")).expanduser()

    merged: dict[str, str] = {}
    dotenvs = [home / ".env"] + ([REPO_ROOT / ".env", Path.cwd() / ".env"] if env is None else [])
    for path in dotenvs:
        merged.update(read_dotenv(path))
    merged.update(real)  # the real environment always wins

    if config_path is _UNSET:
        explicit = merged.get("ANEXIS_CONFIG")
        config_path = Path(explicit) if explicit else find_config(home)
    cfg = tomllib.loads(Path(config_path).read_text()) if config_path else {}

    def section(name: str) -> dict:
        return cfg.get(name, {})

    flat: dict = {"home": home, "env": merged}
    for key in ("name", "workspace", "manifest", "ui_dir"):
        if key in cfg:
            flat[key] = cfg[key]
    flat.update({k: v for k, v in section("server").items() if k in ("host", "port", "ui")})
    for name in ("memory", "agent", "coder", "voice", "llm", "tools", "security"):
        flat.update(section(name))
    flat["permissions"] = dict(section("permissions"))
    if "providers" in cfg:
        flat["providers"] = [_provider(p, merged) for p in cfg["providers"]]

    if "ANEXIS_WORKSPACE" in merged:
        flat["workspace"] = merged["ANEXIS_WORKSPACE"]
    if merged.get("ANEXIS_UI", "").lower() in ("0", "false", "no", "off"):
        flat["ui"] = False
    if merged.get("ANEXIS_UI_DIR"):
        flat["ui_dir"] = merged["ANEXIS_UI_DIR"]
    if "ANEXIS_HOST" in merged:
        flat["host"] = merged["ANEXIS_HOST"]
    if "ANEXIS_PORT" in merged:
        flat["port"] = int(merged["ANEXIS_PORT"])
    if merged.get("ANEXIS_OUTSIDE_TOOLS", "").lower() in ("0", "false", "no", "off"):
        flat["outside_tools"] = False
    flat["token"] = merged.get("ANEXIS_TOKEN", "")
    if merged.get("ANEXIS_CONTROL"):
        flat["control"] = merged["ANEXIS_CONTROL"].lower()

    known = Settings.__dataclass_fields__
    unknown = sorted(k for k in flat if k not in known)
    if unknown:
        raise ValueError(f"Unknown settings in config: {', '.join(unknown)}")
    if "providers" in flat and flat.get("auto_fallback", True):
        flat["providers"] = with_fallback(flat["providers"], merged)
    return Settings(**flat)


def with_fallback(providers: list[Provider], env: Mapping[str, str]) -> list[Provider]:
    """NVIDIA NIM is the primary and Ollama Cloud the fallback. A config that
    lists providers by hand but leaves Ollama Cloud out, while its key is set,
    gets it added last, so one NVIDIA outage is never the end of the answer.
    Its models are found by the scout, never guessed here."""
    if any(p.base_url.rstrip("/") == OLLAMA_CLOUD_URL for p in providers):
        return providers
    raw = next(p for p in DEFAULT_PROVIDERS if p["name"] == "ollama-cloud")
    fallback = _provider(raw, env)
    if not fallback.active or any(p.name == fallback.name for p in providers):
        return providers
    return [*providers, fallback]
