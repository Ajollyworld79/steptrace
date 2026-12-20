"""wyhash (final v4, as in Zig's std.hash.Wyhash), the hash behind Bun.hash.

omp fingerprints file contents with Bun.hash, so checking a rebuilt file against omp's change
ledger needs the same function.
"""

_MASK = (1 << 64) - 1
_SECRET = (0xA0761D6478BD642F, 0xE7037ED1A0B428DB, 0x8EBC6AF09C88C6E3, 0x589965CC75374CC3)


def _mum(a: int, b: int) -> tuple[int, int]:
    product = a * b
    return product & _MASK, product >> 64


def _mix(a: int, b: int) -> int:
    lo, hi = _mum(a, b)
    return lo ^ hi


def _r8(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 8], "little")


def _r4(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 4], "little")


def wyhash(data: bytes, seed: int = 0) -> int:
    n = len(data)
    state = [seed ^ _mix(seed ^ _SECRET[0], _SECRET[1])] * 3
    if n <= 16:
        if n >= 4:
            quarter = (n >> 3) << 2
            a = (_r4(data, 0) << 32) | _r4(data, quarter)
            b = (_r4(data, n - 4) << 32) | _r4(data, n - 4 - quarter)
        elif n > 0:
            a, b = (data[0] << 16) | (data[n >> 1] << 8) | data[n - 1], 0
        else:
            a = b = 0
    else:
        i = 0
        if n >= 48:
            while i + 48 < n:
                for lane in range(3):
                    state[lane] = _mix(
                        _r8(data, i + 16 * lane) ^ _SECRET[lane + 1],
                        _r8(data, i + 16 * lane + 8) ^ state[lane],
                    )
                i += 48
            state[0] ^= state[1] ^ state[2]
        while i + 16 < n:
            state[0] = _mix(_r8(data, i) ^ _SECRET[1], _r8(data, i + 8) ^ state[0])
            i += 16
        a, b = _r8(data, n - 16), _r8(data, n - 8)
    a, b = _mum(a ^ _SECRET[1], b ^ state[0])
    return _mix(a ^ _SECRET[0] ^ n, b ^ _SECRET[1])


def base36(value: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while True:
        value, rem = divmod(value, 36)
        out = digits[rem] + out
        if not value:
            return out


def fingerprint(text: str) -> str:
    """omp's `<UTF-8 size>-<Bun.hash>` content fingerprint, both in base 36."""
    data = text.encode()
    return f"{base36(len(data))}-{base36(wyhash(data))}"


ABSENT = "-"
"""The fingerprint omp's ledger gives a file that does not exist."""


def matches(text: str | None, logged: str) -> bool:
    """Whether content fits a logged fingerprint: `<size>-<hash>`, a bare `<hash>`, or `-`."""
    if text is None or logged == ABSENT:
        return text is None and logged == ABSENT
    data = text.encode()
    size, _, digest = logged.rpartition("-")
    if size and size != base36(len(data)):
        return False
    return digest == base36(wyhash(data))
