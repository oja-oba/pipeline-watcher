"""Settings from watcher.yaml (Stage 7).

watcher.yaml holds everything that is not a secret: which repos to watch, timings, timezone,
model, storage paths and the autonomy policy. Secrets (API key, webhook secrets, Telegram bot
token and chat ID, CI tokens) stay in .env and .env.ci and are refused here.

Order of precedence, highest first:
  1. environment variables, including those loaded from .env (so the AWS server, whose settings
     come from SSM as environment variables, keeps working unchanged);
  2. watcher.yaml (or the file named by WATCHER_CONFIG);
  3. the defaults in the code.

A missing watcher.yaml is fine: the watcher then runs on .env and defaults, as before Stage 7.
A watcher.yaml with a mistake stops the watcher at start with a message that names the mistake.
"""

import os
from pathlib import Path

import yaml

# watcher.yaml key path -> environment variable the rest of the code already reads.
SETTINGS = {
    ("repos", "github"): "ALLOWED_REPOS",
    ("repos", "gitlab"): "ALLOWED_GITLAB_PROJECTS",
    ("gitlab_url",): "GITLAB_URL",
    ("model",): "CLAUDE_MODEL",
    ("timezone",): "WATCHER_TIMEZONE",
    ("daily_summary_at",): "DAILY_SUMMARY_AT",
    ("timings", "scheduler_seconds"): "SCHEDULER_SECONDS",
    ("timings", "outcome_check_minutes"): "OUTCOME_CHECK_MINUTES",
    ("timings", "outcome_give_up_hours"): "OUTCOME_GIVE_UP_HOURS",
    ("timings", "no_response_hours"): "DECISION_NO_RESPONSE_HOURS",
    ("timings", "telegram_poll_seconds"): "TELEGRAM_POLL_SECONDS",
    ("memory", "enabled"): "MEMORY_ENABLED",
    ("memory", "dir"): "MEMORY_DIR",
    ("storage", "db_path"): "DB_PATH",
    ("storage", "decision_log_dir"): "DECISION_LOG_DIR",
    ("ci_proxy", "url"): "CI_PROXY_URL",
    ("ci_proxy", "port"): "CI_PROXY_PORT",
}
NUMBERS = {"SCHEDULER_SECONDS", "OUTCOME_CHECK_MINUTES", "OUTCOME_GIVE_UP_HOURS",
           "DECISION_NO_RESPONSE_HOURS", "TELEGRAM_POLL_SECONDS", "CI_PROXY_PORT"}
LISTS = {"ALLOWED_REPOS", "ALLOWED_GITLAB_PROJECTS"}

# What each proposed action may be set to. Only what the watcher actually does is allowed:
# it never re-runs or changes anything without approval, and every failure still sends a message.
AUTONOMY_CHOICES = {
    "fix": {"approval_required", "notify_only"},
    "retry": {"approval_required", "notify_only"},
    "ignore": {"autonomous", "notify_only"},
    "escalate": {"notify_only"},
}
SECRET_WORDS = ("token", "secret", "api_key", "password", "chat_id")
TOP_LEVEL = {path[0] for path in SETTINGS} | {"autonomy"}

_policy: dict[str, str] = {}


class ConfigError(Exception):
    pass


def config_path() -> Path:
    return Path(os.getenv("WATCHER_CONFIG", "watcher.yaml"))


def _walk(data: dict, prefix: tuple = ()):
    for key, value in data.items():
        if isinstance(value, dict):
            yield from _walk(value, prefix + (str(key),))
        else:
            yield prefix + (str(key),), value


def _as_env(name: str, value, where: str) -> str:
    if name in LISTS:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            raise ConfigError(f"{where}: give a list of repo paths, for example [acme/shop-ci]")
        return ",".join(v.strip() for v in value)
    if name in NUMBERS:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError(f"{where}: must be a number above 0, got {value!r}")
        return str(value)
    if name == "MEMORY_ENABLED":
        if not isinstance(value, bool):
            raise ConfigError(f"{where}: must be true or false, got {value!r}")
        return "true" if value else "false"
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: must be text, got {value!r}")
    return value.strip()


def parse(text: str, source: str = "watcher.yaml") -> tuple[dict[str, str], dict[str, str]]:
    """Return (environment settings, autonomy policy) from the file's text, or raise ConfigError."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{source} is not valid YAML: {exc}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{source} must be a set of 'key: value' lines")

    env, problems = {}, []
    for path, value in _walk(data):
        where = f"{source}: {'.'.join(path)}"
        if any(word in path[-1].lower() for word in SECRET_WORDS):
            problems.append(f"{where}: secrets do not belong in {source}; put them in .env or .env.ci")
        elif path[0] not in TOP_LEVEL:
            problems.append(f"{where}: unknown setting")
        elif path[0] == "autonomy":
            continue
        elif path not in SETTINGS:
            problems.append(f"{where}: unknown setting")
        else:
            try:
                env[SETTINGS[path]] = _as_env(SETTINGS[path], value, where)
            except ConfigError as exc:
                problems.append(str(exc))

    policy = {}
    autonomy = data.get("autonomy") or {}
    if not isinstance(autonomy, dict):
        problems.append(f"{source}: autonomy must list actions, for example 'retry: approval_required'")
        autonomy = {}
    for action, mode in autonomy.items():
        choices = AUTONOMY_CHOICES.get(action)
        if choices is None:
            problems.append(f"{source}: autonomy.{action}: unknown action (known: {', '.join(AUTONOMY_CHOICES)})")
        elif mode not in choices:
            problems.append(f"{source}: autonomy.{action}: {mode!r} is not allowed (choose from: "
                            f"{', '.join(sorted(choices))})")
        else:
            policy[action] = mode

    if problems:
        raise ConfigError("\n".join(problems))
    return env, policy


def load() -> dict[str, str]:
    """Apply watcher.yaml under the environment and return the autonomy policy it sets.

    Call once at start, after load_dotenv(). Raises ConfigError with every mistake listed.
    """
    if os.getenv("WATCHER_CONFIG", "").lower() == "none":  # tests, or to switch the file off
        _policy.clear()
        return {}
    path = config_path()
    if not path.is_file():
        if "WATCHER_CONFIG" in os.environ:
            raise ConfigError(f"WATCHER_CONFIG points to {path}, which does not exist")
        _policy.clear()
        return {}
    env, policy = parse(path.read_text(), source=path.name)
    for name, value in env.items():
        if not os.environ.get(name):  # unset or empty: an empty line in .env must not hide the file
            os.environ[name] = value
    _policy.clear()
    _policy.update(policy)
    return policy


def autonomy_policy() -> dict[str, str]:
    """The autonomy modes set in watcher.yaml at the last load(); empty when none."""
    return dict(_policy)


def load_or_exit() -> None:
    """For the processes' entry points: load, or print the mistakes and stop."""
    try:
        load()
    except ConfigError as exc:
        raise SystemExit(f"watcher.yaml has a problem, so the watcher will not start:\n{exc}") from None
