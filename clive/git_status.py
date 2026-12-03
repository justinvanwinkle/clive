import subprocess


def modified_file_count(root, timeout):
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
        )
    except OSError, subprocess.TimeoutExpired:
        return 0
    if result.returncode:
        return 0
    return _porcelain_entry_count(result.stdout)


def _porcelain_entry_count(output):
    fields = output.split(b"\0")
    count = 0
    index = 0
    while index < len(fields) and fields[index]:
        entry = fields[index]
        count += 1
        index += 1
        if len(entry) >= 2 and (entry[0] in b"RC" or entry[1] in b"RC"):
            index += 1
    return count
