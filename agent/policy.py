"""Autonomy policy: how much the watcher may do on its own for each proposed action.

This is the independent variable of the autonomy research, so every 'proposed' record stores
the mode it got and the rule that chose it. The defaults are here; watcher.yaml can change them
(autonomy section, read by config.py), and its rules are logged as "watcher.yaml.<action>",
so the log always says which rule was in force.

Modes:
  notify_only        tell the human, ask nothing, do nothing
  approval_required  ask the human on Telegram and act only on "approve"
  autonomous         act (or deliberately do nothing) without asking
"""

DEFAULT_POLICY = {
    "fix": ("approval_required", "default.fix_needs_human"),
    "retry": ("approval_required", "default.retry_needs_approval"),
    "ignore": ("autonomous", "default.ignore_silently"),
    "escalate": ("notify_only", "default.escalate_notifies"),
}


def current_policy() -> dict:
    """The defaults with any watcher.yaml choices on top."""
    import config  # here, not at the top: tests and tools import this module on its own

    policy = dict(DEFAULT_POLICY)
    for action, mode in config.autonomy_policy().items():
        policy[action] = (mode, f"watcher.yaml.{action}")
    return policy


def decide_mode(action: str, policy: dict | None = None) -> tuple[str, str]:
    """Return (autonomy_mode, policy_rule) for a proposed action."""
    policy = current_policy() if policy is None else policy
    return policy.get(action, ("notify_only", "default.unknown_action"))
