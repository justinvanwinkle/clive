from pathlib import Path


def startup_file_paths(path):
    """Record the resolved file and the entry path, not intermediate links."""
    entry = Path(path).expanduser().absolute()
    canonical = entry.resolve()
    result = {"path": str(canonical)}
    if any(part.is_symlink() for part in (entry, *entry.parents)):
        result["symlink_via"] = str(entry)
    return result
