import pytest

from steptrace.operations import Operation, OperationRegistry
from tests.conftest import EchoInput, EchoOutput, echo_op


def test_duplicate_names_are_rejected(registry: OperationRegistry) -> None:
    with pytest.raises(ValueError, match="already registered"):
        registry.add(echo_op)


@pytest.mark.parametrize("name", ["Echo", "echo_x", "echo x", ""])
def test_names_must_be_kebab_case(name: str) -> None:
    op = Operation(
        name=name,
        summary="",
        input_model=EchoInput,
        output_model=EchoOutput,
        run=echo_op.run,
    )
    with pytest.raises(ValueError, match="kebab-case"):
        OperationRegistry().add(op)
