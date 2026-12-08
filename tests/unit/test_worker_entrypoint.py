import runpy

import app.worker


def test_python_m_app_worker_sets_up_the_module_rq_imports(monkeypatch):
    """RQ runs jobs as `app.worker.ingest_document_job`; `python -m app.worker` must set the
    context in that module, not in a separate `__main__` copy."""
    calls = []
    monkeypatch.setattr(app.worker, "main", lambda: calls.append("main"))
    runpy.run_module("app.worker", run_name="__main__")
    assert calls == ["main"]
