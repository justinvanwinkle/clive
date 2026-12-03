import re
import secrets

from clive.constants import ID_ALPHABET
from clive.constants import ID_LENGTH

_SESSION_DIRECTORY = re.compile(
    rf"\d{{8}}T\d{{4}}Z_([{ID_ALPHABET}]{{{ID_LENGTH}}})_session\Z",
    re.IGNORECASE,
)


def random_id():
    return "".join(secrets.choice(ID_ALPHABET) for _ in range(ID_LENGTH))


def session_id(directory_name):
    match = _SESSION_DIRECTORY.fullmatch(directory_name)
    return None if match is None else match.group(1).lower()
