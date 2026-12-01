"""Builds the operating-DB PDF in a separate worker process.

The report scans the operating database and lays out the PDF in pure Python. Run inside the web process it holds the
GIL for minutes on a busy host and every console request stalls ("콘솔을 불러오는 중…"). The console therefore sends
the work to a small process pool; the worker lowers its own CPU priority and only this module and the report code
are imported there.
"""
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from threading import Lock

_pool = None
_pool_lock = Lock()


def _lower_priority():
    try:
        os.nice(10)
    except (AttributeError, OSError):  # Windows has no nice(); priority stays as is
        pass


def build_pdf(request_fields):
    """Runs in the worker: ReportRequest fields in, PDF bytes out."""
    from backend import monitoring_local
    from backend.monitoring_pdf import render_pdf
    request = monitoring_local.ReportRequest(**request_fields)
    return render_pdf(monitoring_local.build_report(*monitoring_local.default_paths(), request))


def pool(workers):
    """One shared pool; workers stay alive so the slow imports and font loading happen once."""
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context('spawn'),
                                        initializer=_lower_priority)
        return _pool


def reset():
    """Drop a pool whose worker died, so the next report starts a fresh one."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.shutdown(wait=False, cancel_futures=True)
        _pool = None
