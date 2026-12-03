import pytest

from clive.session.ownership import ResourceOwner


def test_owner_closes_dependents_first_and_continues_on_failure():
    owner = ResourceOwner()
    order = []

    class Resource:
        def __init__(self, name, error=None):
            self._name = name
            self._error = error
            owner.add(self)

        def close(self):
            order.append(self._name)
            if self._error is not None:
                raise self._error

    Resource("journal")
    error = OSError("worker could not stop")
    Resource("worker", error)

    with pytest.raises(OSError, match="worker could not stop") as failure:
        owner.close()

    assert failure.value is error
    owner.close()
    assert order == ["worker", "journal"]
