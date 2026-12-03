"""Tests for the pure-Python playback queue."""
from __future__ import annotations

import random

from music_queue import PlaybackQueue


def build(paths, start=0, seed=7):
    queue = PlaybackQueue(rng=random.Random(seed))
    queue.set_items(paths, start)
    return queue


def test_initial_state_and_current():
    queue = PlaybackQueue()
    assert queue.count == 0
    assert queue.current_path is None
    assert queue.next() is None
    queue.set_items(["a", "b", "c"], 1)
    assert queue.current_path == "b"
    assert queue.items == ("a", "b", "c")


def test_next_and_previous_linear_no_wrap():
    queue = build(["a", "b", "c"])
    assert queue.next() == "b"
    assert queue.next() == "c"
    assert queue.next(auto=False) is None
    assert queue.current_path == "c"
    assert queue.previous() == "b"
    assert queue.previous() == "a"
    assert queue.previous() == "a"


def test_repeat_all_wraps_both_directions():
    queue = build(["a", "b"])
    queue.set_repeat("all")
    queue.set_current("b")
    assert queue.next() == "a"
    assert queue.previous() == "b"


def test_repeat_one_auto_repeats_but_manual_advances():
    queue = build(["a", "b", "c"])
    queue.set_repeat("one")
    queue.set_current("b")
    assert queue.peek_next(auto=True) == "b"
    assert queue.next(auto=True) == "b"
    assert queue.current_path == "b"
    assert queue.next(auto=False) == "c"


def test_peek_matches_next_in_shuffle():
    paths = [f"track{i}" for i in range(6)]
    queue = build(paths)
    queue.set_shuffle(True)
    first = queue.current_path
    assert first == "track0"
    seen = {first}
    while True:
        peeked = queue.peek_next()
        if peeked is None:
            break
        assert queue.next() == peeked
        seen.add(peeked)
    assert seen == set(paths)
    assert queue.current_path == "track0" or queue.current_path in paths


def test_shuffle_repeat_all_peek_consistency():
    paths = [f"track{i}" for i in range(5)]
    queue = build(paths)
    queue.set_shuffle(True)
    queue.set_repeat("all")
    queue.set_current("track3")
    for _ in range(12):
        peeked = queue.peek_next(auto=True)
        assert peeked is not None
        assert queue.next(auto=True) == peeked
        assert queue.current_path == peeked


def test_shuffle_toggle_keeps_current_first():
    queue = build(["a", "b", "c", "d"])
    queue.set_current("c")
    queue.set_shuffle(True)
    assert queue.current_path == "c"
    assert queue.order_paths()[0] == "c"
    queue.set_shuffle(False)
    assert queue.current_path == "c"
    assert queue.order_paths() == ["a", "b", "c", "d"]


def test_enqueue_dedupes_and_keeps_current():
    queue = build(["a"])
    assert queue.enqueue(["b", "a", "c", "b"]) == 2
    assert queue.items == ("a", "b", "c")
    assert queue.current_path == "a"


def test_enqueue_next_inserts_in_order():
    queue = build(["a", "b", "c"])
    assert queue.enqueue_next(["x", "y", "b"]) == 2
    assert queue.order_paths() == ["a", "x", "y", "b", "c"]
    assert queue.next() == "x"
    assert queue.next() == "y"
    assert queue.next() == "b"


def test_remove_before_current_keeps_current():
    queue = build(["a", "b", "c"])
    queue.set_current("c")
    assert queue.remove("a")
    assert queue.current_path == "c"
    assert queue.items == ("b", "c")


def test_remove_current_advances_to_next_slot():
    queue = build(["a", "b", "c"])
    queue.set_current("b")
    assert queue.remove("b")
    assert queue.current_path == "c"
    assert queue.remove("missing") is False


def test_move_reorders_and_keeps_current():
    queue = build(["a", "b", "c", "d"])
    queue.set_current("b")
    assert queue.move(0, 2)
    assert queue.items == ("b", "c", "a", "d")
    assert queue.current_path == "b"
    assert queue.next() == "c"
    assert queue.next() == "a"


def test_clear_and_restore():
    queue = build(["a", "b"])
    queue.set_shuffle(True)
    queue.set_repeat("all")
    data = queue.to_dict()
    assert data["current"] == "a"
    clone = PlaybackQueue(rng=random.Random(7))
    clone.restore(data)
    assert clone.items == ("a", "b")
    assert clone.shuffle is True
    assert clone.repeat == "all"
    assert clone.current_path == "a"
    clone.clear()
    assert clone.current_path is None
    assert clone.count == 0
