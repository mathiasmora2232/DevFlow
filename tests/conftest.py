import pytest


@pytest.fixture(autouse=True)
def task_log_file(tmp_path_factory, monkeypatch):
    """Never write to the real ~/.local/state log from tests."""
    path = tmp_path_factory.mktemp("state") / "devflow" / "tareas.jsonl"
    monkeypatch.setenv("DEVFLOW_TASK_LOG", str(path))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    return path
