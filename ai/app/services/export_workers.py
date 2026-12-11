"""Run independent image work in a bounded pool while consuming results in page order."""

import os
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import ExitStack, contextmanager
from multiprocessing import current_process, get_context
from typing import Any, TypeVar

_MAX_WORKERS = 4
_MIN_JOBS = 3
_Result = TypeVar("_Result")


def _available_cores() -> int:
    if hasattr(os, "process_cpu_count"):
        return os.process_cpu_count() or 1
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


@contextmanager
def page_results(
    render: Callable[..., _Result], jobs: Mapping[int, tuple[Any, ...]]
) -> Iterator[Callable[[int], _Result]]:
    """Submit pure image work and let the caller consume each result at its page."""
    workers = min(len(jobs), _MAX_WORKERS, _available_cores())
    if len(jobs) >= _MIN_JOBS and workers > 1 and not current_process().daemon:
        with ExitStack() as cleanup:
            try:
                # Exports run on the generation worker thread. Spawn starts with clean locks.
                pool = ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn"))
                cleanup.callback(pool.shutdown, cancel_futures=True)
                futures = {index: pool.submit(render, *args) for index, args in jobs.items()}
            except (OSError, RuntimeError):
                # This also covers failures during submit, when processes actually start.
                pass
            else:

                def result(index: int) -> _Result:
                    try:
                        return futures[index].result()
                    except BrokenProcessPool:
                        # A child can exit before startup completes. Re-run the pure job locally.
                        return render(*jobs[index])

                yield result
                return

    yield lambda index: render(*jobs[index])
