import pytest

from steptrace.reconstruct import WRITES


@pytest.mark.parametrize(
    ("command", "writes"),
    [
        ('grep -n "bristol_core" src/content.py', False),
        ("sed -n 436,446p src/content.py", False),
        ("cat src/content.py | head", False),
        ("git diff src/content.py | grep -c '^@@'", False),
        ("grep x src/content.py 2>/dev/null", False),
        ("ls src/content.py > /dev/null 2>&1", False),
        ("sed -i '' 's/a/b/' src/content.py", True),
        ('p="src/content.py"; s=open(p).read(); open(p, "w").write(s)', True),
        ("Path('src/content.py').write_text(x)", True),
        ("echo x > src/content.py", True),
        ("echo x >> src/content.py", True),
        ("ruff format src/content.py", True),
    ],
)
def test_write_detection(command: str, writes: bool) -> None:
    assert bool(WRITES.search(command)) is writes
