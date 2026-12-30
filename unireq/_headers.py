"""大小写不敏感、可保留多值的 Header 容器。

与 ``dict`` / ``requests.structures.CaseInsensitiveDict`` 的区别：
- ``add(name, value)`` 保留同名多值（典型场景：多个 ``Set-Cookie``）；
- ``multi_items()`` 返回全部 (name, value) 对，供跨后端传输/测试使用；
- ``get()`` 返回最后一个值（与常见 HTTP 客户端语义一致）；
- ``to_dict()`` 把同名多值用 ``", "`` 连接，供只接受 dict 的底层库发送请求头。
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from typing import Any


class Headers:
    __slots__ = ("_store",)

    def __init__(self, initial: Headers | Mapping[str, str] | Iterable[tuple[str, str]] | None = None):
        # lower_name -> (display_name, [values...])
        self._store: dict[str, tuple[str, list[str]]] = {}
        if initial is None:
            return
        if isinstance(initial, Headers):
            for name, value in initial.multi_items():
                self.add(name, value)
        elif isinstance(initial, Mapping):
            for name, value in initial.items():
                self[name] = value
        else:
            for name, value in initial:
                self.add(name, value)

    # ── 写入 ──────────────────────────────────────────────

    def add(self, name: str, value: Any) -> None:
        """追加一个值，保留同名多值。"""
        key = name.lower()
        text = str(value)
        entry = self._store.get(key)
        if entry is None:
            self._store[key] = (str(name), [text])
        else:
            entry[1].append(text)

    def __setitem__(self, name: str, value: Any) -> None:
        key = name.lower()
        self._store[key] = (str(name), [str(value)])

    def setdefault(self, name: str, default: str) -> str:
        if name not in self:
            self[name] = default
            return str(default)
        return self.get(name, default)

    def update(self, other: Headers | Mapping[str, str] | Iterable[tuple[str, str]]) -> None:
        """按 key 覆盖式合并（同名 key 的全部值以 other 为准）。"""
        if isinstance(other, Headers):
            for key, (display_name, values) in other._store.items():
                self._store[key] = (display_name, list(values))
        elif isinstance(other, Mapping):
            for name, value in other.items():
                self[name] = value
        else:
            for name, value in other:
                self[name] = value

    # ── 读取 ──────────────────────────────────────────────

    def get(self, name: str, default: Any = None) -> Any:
        entry = self._store.get(name.lower())
        if entry is None:
            return default
        return entry[1][-1]

    def get_all(self, name: str) -> list[str]:
        entry = self._store.get(name.lower())
        if entry is None:
            return []
        return list(entry[1])

    # 与 curl_cffi 习惯同名，便于适配
    get_list = get_all

    def __getitem__(self, name: str) -> str:
        entry = self._store.get(name.lower())
        if entry is None:
            raise KeyError(name)
        return entry[1][-1]

    def __delitem__(self, name: str) -> None:
        del self._store[name.lower()]

    def pop(self, name: str, default: Any = None) -> Any:
        entry = self._store.pop(name.lower(), None)
        if entry is None:
            return default
        return entry[1][-1]

    def __contains__(self, name: object) -> bool:
        if not isinstance(name, str):
            return False
        return name.lower() in self._store

    def __iter__(self) -> Iterator[str]:
        return (entry[0] for entry in self._store.values())

    def __len__(self) -> int:
        return len(self._store)

    def keys(self) -> list[str]:
        return list(iter(self))

    def values(self) -> list[str]:
        return [entry[1][-1] for entry in self._store.values()]

    def items(self) -> list[tuple[str, str]]:
        """返回 (name, 最后一个值) 列表。"""
        return [(entry[0], entry[1][-1]) for entry in self._store.values()]

    def multi_items(self) -> list[tuple[str, str]]:
        """返回全部 (name, value) 对（含同名多值）。"""
        out: list[tuple[str, str]] = []
        for display_name, values in self._store.values():
            for value in values:
                out.append((display_name, value))
        return out

    raw_items = multi_items

    def copy(self) -> Headers:
        return Headers(self)

    def to_dict(self, join_separator: str = ", ") -> dict[str, str]:
        """转成普通 dict，同名多值用分隔符连接。"""
        out: dict[str, str] = {}
        for display_name, values in self._store.values():
            out[display_name] = join_separator.join(values)
        return out

    def __repr__(self) -> str:
        return f"Headers({self.multi_items()!r})"
