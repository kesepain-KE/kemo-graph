"""Windows pathname compatibility helpers."""
from __future__ import annotations

import ntpath
import os


_RESERVED_CHARS = frozenset(
    {chr(i) for i in range(32)}
    | {'"', '*', ':', '<', '>', '?', '|', '/', '\\'}
)
_RESERVED_NAMES = frozenset(
    {'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$'}
    | {f'COM{c}' for c in '123456789¹²³'}
    | {f'LPT{c}' for c in '123456789¹²³'}
)


def _is_reserved_name(name: str) -> bool:
    if name[-1:] in ('.', ' '):
        return name not in ('.', '..')
    if _RESERVED_CHARS.intersection(name):
        return True
    return name.partition('.')[0].rstrip(' ').upper() in _RESERVED_NAMES


def isreserved(path: str | os.PathLike[str]) -> bool:
    """Return whether *path* is reserved using Python 3.13's ntpath rules."""
    native = getattr(ntpath, 'isreserved', None)
    if native is not None:
        return native(path)
    # 3.10 的 splitdrive 不能正确剥离扩展 UNC 共享名；按 3.13 splitroot 取尾部。
    value = os.fsdecode(path).replace("/", "\\")
    if value.startswith("\\\\"):
        start = 8 if value[:8].upper() == "\\\\?\\UNC\\" else 2
        value = value[start:].partition("\\")[2].partition("\\")[2]
    elif not value.startswith("\\") and value[1:2] == ":":
        value = value[2:]
    return any(_is_reserved_name(name) for name in value.split("\\"))
