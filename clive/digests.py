import hashlib

from clive.constants import DIGEST_LENGTH


def content_digest(data):
    """Identify bytes sent to the model compactly enough to read.

    A transcript that names only a path stops describing what was sent
    the moment that file changes, so instruction entries carry this
    instead of relying on the path alone.
    """
    return hashlib.sha256(data).hexdigest()[:DIGEST_LENGTH]
