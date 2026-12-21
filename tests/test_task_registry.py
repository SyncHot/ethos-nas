#!/usr/bin/env python3
"""Task registry tests — services/task_registry.py (TODO.md P1-06).

Pytest-shaped (issue #36) and still runnable standalone:

    .venv/bin/python -m pytest tests/test_task_registry.py
    .venv/bin/python tests/test_task_registry.py
"""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services import task_registry  # noqa: E402


def test_spawn_outside_a_loop_returns_none():
    assert task_registry.spawn(asyncio.sleep(0)) is None


async def test_spawn_lifecycle_and_shutdown():
    done: list[str] = []

    async def quick() -> None:
        done.append("quick")

    async def boom() -> None:
        raise RuntimeError("expected test failure")

    async def forever() -> None:
        await asyncio.sleep(3600)

    t1 = task_registry.spawn(quick(), name="quick")
    t2 = task_registry.spawn(boom(), name="boom")
    t3 = task_registry.spawn(forever(), name="forever")
    assert t1 is not None and t2 is not None and t3 is not None, "spawn returns a task"
    assert task_registry.pending() >= 2, str(task_registry.pending())

    await asyncio.sleep(0.05)
    assert done == ["quick"], str(done)
    assert t2.done(), "failing task finished"
    assert task_registry.pending() == 1, str(task_registry.pending())

    cancelled = await task_registry.shutdown(timeout=2)
    assert cancelled == 1, str(cancelled)
    assert t3.done() and t3.cancelled(), "cancelled task is done"
    assert task_registry.pending() == 0, "registry is empty after shutdown"

    # A second shutdown on an empty registry is a no-op.
    assert await task_registry.shutdown(timeout=1) == 0


if __name__ == "__main__":
    import conftest  # noqa: E402  — sibling module; resolves when run as a script

    sys.exit(conftest.run_tests_standalone(sys.modules[__name__]))
