from clive.constants import CODEX_SERVICE_TIERS


def split_codex_model(model):
    """Return the base model ID and the optional wire service tier."""
    base, _separator, suffix = model.rpartition("@")
    if base and suffix in CODEX_SERVICE_TIERS:
        return base, CODEX_SERVICE_TIERS[suffix]
    return model, None
