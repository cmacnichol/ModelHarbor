"""llama-swap's model commands (docs/host-agent.md, step 10): the alias a model's `cmd`
makes ready with `modelharbor-agent ready <alias> ... -- <command>`, and the commands in
llama-swap's own config file.

An engine started through a wrapper (no `-m`) has no model path the agent could read, but
its `cmd` names the alias `ready` asked for; the service ties that alias to its artifact.
Pure parsing, no I/O except reading the config file the agent was told about.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

import yaml

# `modelharbor-agent`'s grammar (agent/cli.py, `build_parser`): options before the
# subcommand, then `ready`'s own options and its one positional, the alias, then `--` and
# the engine command. tests/test_llama_swap_ready.py checks these sets against the parser.
GLOBAL_VALUE_OPTIONS = frozenset({"--config"})
GLOBAL_FLAGS = frozenset({"-v", "--verbose", "-h", "--help", "--version"})
READY_VALUE_OPTIONS = frozenset({"--port", "--host", "--health-path", "--timeout", "--poll",
                                 "--daemon"})
VALUE_OPTIONS = GLOBAL_VALUE_OPTIONS | READY_VALUE_OPTIONS
READY_FLAGS = frozenset({"-h", "--help", "--hold"})
LONG_OPTIONS = VALUE_OPTIONS | {o for o in GLOBAL_FLAGS | READY_FLAGS if o.startswith("--")}
COMMAND = "modelharbor-agent"
MODULE = "modelharbor.agent.cli"     # `python -m modelharbor.agent.cli ready ...`


def _is_agent(token: str) -> bool:
    """The `modelharbor-agent` executable, by its last path part (any separator, with or
    without `.exe`, any case)."""
    name = re.split(r"[\\/]", token)[-1].lower()
    return name in (COMMAND, COMMAND + ".exe")


def _takes_value(option: str) -> bool:
    """An option that consumes the next token: a value option, or an unambiguous prefix of
    one (argparse accepts abbreviations). `--port=8080` carries its value."""
    if "=" in option:
        return False
    if option in VALUE_OPTIONS:
        return True
    if not option.startswith("--"):
        return False
    hits = [o for o in LONG_OPTIONS if o.startswith(option)]
    return bool(hits) and all(o in VALUE_OPTIONS for o in hits)


def _alias_after(args: list[str]) -> str | None:
    """`ready`'s alias in the arguments that follow the executable, or None when they are
    not a `ready` command (another subcommand, or no alias before `--`)."""
    i, in_ready = 0, False
    while i < len(args):
        t = args[i]
        if t == "--":
            return None   # the engine's command starts here
        if t.startswith("-") and len(t) > 1:
            i += 2 if _takes_value(t) else 1
            continue
        if not in_ready:
            if t != "ready":
                return None   # run, check, init-tier: not a start command
            in_ready = True
        else:
            return t or None
        i += 1
    return None


def _alias_in(tokens: list[str]) -> str | None:
    for i, t in enumerate(tokens):
        if _is_agent(t):
            return _alias_after(tokens[i + 1:])
        if t == MODULE and i > 0 and tokens[i - 1] == "-m":
            return _alias_after(tokens[i + 1:])
    return None


def _unquote(word: str) -> str:
    return word[1:-1] if len(word) >= 2 and word[0] == word[-1] and word[0] in "'\"" else word


def _splits(cmd: str) -> list[list[str]]:
    """POSIX shell words first (llama-swap's own splitting); then words split without
    escapes, quotes stripped, for an unquoted Windows path whose backslashes POSIX rules
    would eat. A line ending in a backslash continues on the next."""
    text = cmd.replace("\\\r\n", " ").replace("\\\n", " ")
    out = []
    for posix in (True, False):
        try:
            words = shlex.split(text, posix=posix)
        except ValueError:
            continue   # an unclosed quote
        out.append(words if posix else [_unquote(w) for w in words])
    return out


def ready_alias(cmd: Any) -> str | None:
    """The alias in a llama-swap `cmd` that starts through `modelharbor-agent ready`, or
    None. `cmd` is a string (one command line, possibly over several lines) or a list."""
    if isinstance(cmd, list):
        return _alias_in([str(a) for a in cmd])
    if not isinstance(cmd, str):
        return None
    for tokens in _splits(cmd):
        alias = _alias_in(tokens)
        if alias is not None:
            return alias
    return None


class SwapConfigError(Exception):
    """llama-swap's config file named in agent.yml cannot be read."""


def config_commands(path: str | Path) -> dict[str, Any]:
    """Read model commands, recognizing a literal agent executable in a launcher macro."""
    p = Path(path)
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except OSError as e:
        raise SwapConfigError(f"cannot read {p}: {e.strerror or e}") from e
    except yaml.YAMLError as e:
        raise SwapConfigError(f"{p} is not YAML: {e}") from e
    models = (data or {}).get("models") if isinstance(data, dict) else None
    if models is None:
        return {}
    if not isinstance(models, dict):
        raise SwapConfigError(f"{p}: `models` is not a mapping")
    macros = data.get("macros")

    def command(model: Any) -> Any:
        cmd = model.get("cmd") if isinstance(model, dict) else None
        # An idle model has no expanded /running command. Recognize only the launcher,
        # never resolve environment variables or substitute secrets into reported aliases.
        if isinstance(cmd, str) and isinstance(macros, dict):
            match = re.match(r"""\s*(['"]?)\$\{([^{}]+)\}\1(?=\s)""", cmd)
            if match:
                path = macros.get(match[2])
                if isinstance(path, str) and _is_agent(_unquote(path.strip())):
                    return COMMAND + cmd[match.end():]
        return cmd

    return {str(k): command(v) for k, v in models.items()}
