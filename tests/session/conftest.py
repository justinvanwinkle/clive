from contextlib import closing

import pytest

from clive.session.conversation import ConversationHistory
from clive.session.journal import HistoryStore
from clive.session.ownership import ResourceOwner
from clive.worker_thread import Shutdown


@pytest.fixture
def session_owner():
    with closing(ResourceOwner()) as owner:
        yield owner


@pytest.fixture
def session_shutdown():
    with Shutdown() as shutdown:
        yield shutdown


@pytest.fixture
def make_history(request):
    def make(path):
        store = HistoryStore(path)
        request.addfinalizer(store.close)
        return ConversationHistory(store)

    return make


@pytest.fixture
def history(tmp_path, make_history):
    return make_history(tmp_path / "conversation.jsonl")
