"""Playback queue: ordering, shuffle and repeat.

Pure Python so the behaviour can be unit-tested without Qt. The queue stores
absolute file paths; the UI and the audio engine only ever see the current and
peeked-next path.
"""
from __future__ import annotations

import random
from typing import Iterable, Optional

REPEAT_MODES = ("off", "all", "one")


class PlaybackQueue:
    def __init__(self, rng: Optional[random.Random] = None) -> None:
        self._items: list[str] = []
        self._order: list[int] = []   # playback order as indexes into _items
        self._pos = -1                # position inside _order
        self.shuffle = False
        self.repeat = "off"
        self._rng = rng or random.Random()
        self._pending: Optional[tuple[Optional[str], bool]] = None

    # -- state -------------------------------------------------------------
    @property
    def items(self) -> tuple[str, ...]:
        return tuple(self._items)

    @property
    def count(self) -> int:
        return len(self._items)

    @property
    def current_path(self) -> Optional[str]:
        if 0 <= self._pos < len(self._order):
            index = self._order[self._pos]
            if 0 <= index < len(self._items):
                return self._items[index]
        return None

    @property
    def current_index(self) -> int:
        if 0 <= self._pos < len(self._order):
            return self._order[self._pos]
        return -1

    def order_paths(self) -> list[str]:
        return [self._items[i] for i in self._order if 0 <= i < len(self._items)]

    # -- construction ------------------------------------------------------
    def set_items(self, paths: Iterable[str], start: int = 0) -> None:
        self._items = [str(path) for path in paths]
        self._pending = None
        if not self._items:
            self._order = []
            self._pos = -1
            return
        start = max(0, min(int(start), len(self._items) - 1))
        self._rebuild_order(start)

    def set_current(self, path: Optional[str]) -> bool:
        if path is None:
            self._pos = -1
            return False
        try:
            index = self._items.index(path)
        except ValueError:
            return False
        self._rebuild_order(index)
        return True

    def _rebuild_order(self, start_index: int) -> None:
        if not self._items:
            self._order = []
            self._pos = -1
            return
        start_index = max(0, min(int(start_index), len(self._items) - 1))
        if self.shuffle:
            rest = [i for i in range(len(self._items)) if i != start_index]
            self._rng.shuffle(rest)
            self._order = [start_index, *rest]
            self._pos = 0
        else:
            self._order = list(range(len(self._items)))
            self._pos = start_index
        self._pending = None

    # -- navigation --------------------------------------------------------
    def _next_choice(self, auto: bool) -> Optional[str]:
        if not self._items:
            return None
        if auto and self.repeat == "one":
            return self.current_path
        if 0 <= self._pos < len(self._order) - 1:
            return self._items[self._order[self._pos + 1]]
        wraps = self.repeat == "all" or (
            not auto and self.repeat == "one" and len(self._items) > 1
        )
        if not wraps:
            return None
        if self.shuffle and len(self._items) > 1:
            current = self.current_index
            choices = [i for i in range(len(self._items)) if i != current]
            return self._items[self._rng.choice(choices)]
        return self._items[self._order[0]]

    def peek_next(self, auto: bool = True) -> Optional[str]:
        choice = self._next_choice(auto)
        self._pending = (choice, auto)
        return choice

    def next(self, auto: bool = True) -> Optional[str]:
        if self._pending is not None and self._pending[1] == auto:
            choice = self._pending[0]
            self._pending = None
        else:
            choice = self._next_choice(auto)
        if choice is None:
            return None
        if auto and self.repeat == "one":
            return self.current_path
        if 0 <= self._pos < len(self._order) - 1:
            self._pos += 1
            return self.current_path
        if self.repeat == "all" or (
            not auto and self.repeat == "one" and len(self._items) > 1
        ):
            if self.shuffle:
                try:
                    index = self._items.index(choice)
                except ValueError:
                    index = 0
                self._rebuild_order(index)
            else:
                self._pos = 0
            return self.current_path
        return None

    def previous(self) -> Optional[str]:
        if not self._items:
            return None
        if self._pos > 0:
            self._pos -= 1
            return self.current_path
        if self.repeat == "all" and len(self._items) > 1:
            if self.shuffle:
                current = self.current_index
                choices = [i for i in range(len(self._items)) if i != current]
                self._rebuild_order(self._rng.choice(choices))
            else:
                self._pos = len(self._order) - 1
        return self.current_path

    # -- editing -----------------------------------------------------------
    def enqueue(self, paths: Iterable[str]) -> int:
        added = 0
        for raw in paths:
            path = str(raw)
            if not path or path in self._items:
                continue
            self._items.append(path)
            self._order.append(len(self._items) - 1)
            added += 1
        if added and self._pos < 0:
            self._pos = 0
        return added

    def enqueue_next(self, paths: Iterable[str]) -> int:
        incoming = [str(path) for path in paths if path]
        if not incoming:
            return 0
        if self.current_path is None:
            return self.enqueue(incoming)
        current_index = self.current_index
        try:
            insert_at = self._order.index(current_index) + 1
        except ValueError:
            insert_at = self._pos + 1
        added = 0
        for path in incoming:
            if path in self._items:
                continue
            self._items.append(path)
            self._order.insert(insert_at + added, len(self._items) - 1)
            added += 1
        return added

    def remove(self, path: str) -> bool:
        if path not in self._items:
            return False
        index = self._items.index(path)
        current_path = self.current_path
        old_pos = self._pos
        del self._items[index]
        self._order = [
            value - 1 if value > index else value
            for value in self._order if value != index
        ]
        if not self._items:
            self._pos = -1
        elif current_path is not None and current_path != path:
            try:
                new_index = self._items.index(current_path)
                self._pos = self._order.index(new_index)
            except ValueError:
                self._pos = min(old_pos, len(self._order) - 1)
        else:
            self._pos = min(old_pos, len(self._order) - 1)
        self._pending = None
        return True

    def move(self, from_index: int, to_index: int) -> bool:
        if not (0 <= from_index < len(self._items) and 0 <= to_index < len(self._items)):
            return False
        if from_index == to_index:
            return False
        current_path = self.current_path
        item = self._items.pop(from_index)
        self._items.insert(to_index, item)
        if current_path is not None:
            self.set_current(current_path)
        return True

    def clear(self) -> None:
        self._items = []
        self._order = []
        self._pos = -1
        self._pending = None

    def set_shuffle(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self.shuffle:
            return
        self.shuffle = enabled
        if self._items:
            current = self.current_index
            self._rebuild_order(current if current >= 0 else 0)

    def set_repeat(self, mode: str) -> None:
        self.repeat = mode if mode in REPEAT_MODES else "off"
        self._pending = None

    # -- persistence -------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "items": list(self._items),
            "current": self.current_path,
            "shuffle": self.shuffle,
            "repeat": self.repeat,
        }

    def restore(self, data: dict) -> None:
        items = [str(path) for path in (data.get("items") or []) if path]
        current = data.get("current")
        self.shuffle = bool(data.get("shuffle", False))
        self.set_repeat(str(data.get("repeat", "off")))
        start = 0
        if current in items:
            start = items.index(current)
        self.set_items(items, start)
