from unittest.mock import Mock

import pytest

from app.services import export_workers


@pytest.mark.parametrize(
    "cores,job_count,daemon,requested_workers",
    [
        (1, 5, False, []),
        (12, 2, False, []),
        (12, 5, False, [4]),
        (2, 5, False, [2]),
        (12, 5, True, []),
    ],
)
def test_page_jobs_fall_back_to_serial(cores, job_count, daemon, requested_workers, monkeypatch):
    pool = Mock()
    pool.submit.side_effect = OSError("cannot start export worker")
    start_pool = Mock(return_value=pool)
    monkeypatch.setattr(export_workers, "_available_cores", lambda: cores)
    monkeypatch.setattr(export_workers, "current_process", lambda: Mock(daemon=daemon))
    monkeypatch.setattr(export_workers, "ProcessPoolExecutor", start_pool)

    jobs = {index: (-index,) for index in range(job_count)}
    with export_workers.page_results(abs, jobs) as result:
        assert [result(index) for index in jobs] == list(jobs)

    assert [call.kwargs["max_workers"] for call in start_pool.call_args_list] == requested_workers
    if requested_workers:
        pool.shutdown.assert_called_once_with(cancel_futures=True)
