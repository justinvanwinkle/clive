import re

from clive.constants import CODEX_PROVIDER
from clive.providers.codex_model import split_codex_model

_ALIAS_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*\Z")


def resolve_aliases(aliases, providers):
    """Resolve the merged alias map without modifying its definitions."""
    for name, target in aliases.items():
        if not isinstance(name, str) or _ALIAS_NAME.fullmatch(name) is None:
            message = f"model_aliases has invalid name: {name!r}"
            raise ValueError(message)
        if not isinstance(target, str):
            message = f"model_aliases.{name} must be a string"
            raise TypeError(message)
        if "/" not in target:
            continue
        provider, _, model = target.partition("/")
        if not provider or not model.strip():
            message = f"model_aliases.{name} must use PROVIDER/MODEL"
            raise ValueError(message)
        if provider not in providers:
            message = (
                f"model_aliases.{name} has unsupported provider: {provider}"
            )
            raise ValueError(message)

    resolved = {}
    for name in aliases:
        chain = []
        positions = set()
        current = name
        while current not in resolved:
            if current in positions:
                path = " -> ".join((*chain, current))
                message = f"model_aliases.{name} has an alias cycle: {path}"
                raise ValueError(message)
            if current not in aliases:
                path = " -> ".join((*chain, current))
                message = (
                    f"model_aliases.{name} references unknown alias "
                    f"{current!r}: {path}"
                )
                raise ValueError(message)
            chain.append(current)
            positions.add(current)
            target = aliases[current]
            if "/" in target:
                resolved[current] = target
                break
            current, _ = split_codex_model(target)
        target = resolved[current]
        for alias in reversed(chain):
            reference = aliases[alias]
            if "/" not in reference and "@" in reference:
                provider, _, model = target.partition("/")
                if provider == CODEX_PROVIDER:
                    base, _ = split_codex_model(model)
                    suffix = reference.rpartition("@")[2]
                    target = f"{provider}/{base}@{suffix}"
            resolved[alias] = target
    return resolved
