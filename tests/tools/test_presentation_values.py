import copy

import pytest

from clive.tools.tool import Invocation
from clive.tools.tool import ResultPresentation


@pytest.mark.parametrize(
    ("value_type", "arguments", "expected_repr"),
    [
        (
            Invocation,
            ("task", ("echo",)),
            (
                "Invocation(key='task', command=('echo',), arguments=(), "
                "resources=(), background=False)"
            ),
        ),
        (
            ResultPresentation,
            ("empty",),
            (
                "ResultPresentation(kind='empty', payload='', key='', "
                "raw_paths=())"
            ),
        ),
    ],
)
def test_presentation_value_semantics(value_type, arguments, expected_repr):
    value = value_type(*arguments)
    assert value == value_type(*arguments)
    assert hash(value) == hash(value_type(*arguments))
    assert repr(value) == expected_repr
    assert value != arguments
    assert arguments != value
    assert copy.copy(value) == value
    assert copy.deepcopy(value) == value
    assert value_type("different", *arguments[1:]) != value


@pytest.mark.parametrize(
    "value", [Invocation("task", ("echo",)), ResultPresentation("empty")]
)
def test_presentation_fields_cannot_be_rebound_or_deleted(value):
    for name in (*value.__match_args__, "extra"):
        with pytest.raises(AttributeError):
            setattr(value, name, "changed")
        with pytest.raises(AttributeError):
            delattr(value, name)


def test_invocation_positional_fields_and_shallow_immutability():
    nested = []
    arguments = (("items", nested),)
    fields = ("task", ("echo",), arguments, (), True)
    invocation = Invocation(*fields)
    assert invocation.arguments is arguments
    assert invocation.background is True
    nested.append("value")
    assert invocation.arguments == (("items", ["value"]),)
    with pytest.raises(TypeError):
        hash(invocation)


def test_presentation_classes_compare_by_exact_type():
    class OtherInvocation(Invocation):
        pass

    assert Invocation("task", ("echo",)) != OtherInvocation("task", ("echo",))
