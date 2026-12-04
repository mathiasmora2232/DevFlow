from pathlib import Path
from devflow.detector import detect_stack


def test_detect_fastapi_postgres_docker(tmp_path: Path):
    (tmp_path / "requirements.txt").write_text("fastapi\npsycopg[binary]\n", encoding="utf-8")
    (tmp_path / "Dockerfile").write_text("FROM python:3.12", encoding="utf-8")
    got = detect_stack(tmp_path)
    assert got["backend"] == "fastapi"
    assert got["database"] == "postgresql"
    assert "docker" in got["infra"]

def test_documentation_mentions_do_not_define_runtime_stack(tmp_path: Path):
    (tmp_path / "README.md").write_text(
        "Future ideas: PostgreSQL, k3s, Kubernetes, Grafana, Sentry, k6, FastAPI.",
        encoding="utf-8",
    )
    got = detect_stack(tmp_path)
    assert got["backend"] == "none"
    assert got["database"] == "none"
    assert got["infra"] == []
    assert got["observability"] == []


def test_plain_node_ignores_gitignored_projects(tmp_path: Path):
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("data/\n")
    (tmp_path / "server.js").write_text('const http = require("node:http");\nhttp.createServer(() => {}).listen(1);\n')
    (tmp_path / "Containerfile").write_text("FROM node:22")
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / "index.html").write_text("<html></html>")
    (tmp_path / "public" / "app.js").write_text("1")
    other = tmp_path / "data" / "otro"
    other.mkdir(parents=True)
    (other / "requirements.txt").write_text("fastapi")
    (other / "package.json").write_text('{"dependencies": {"next": "1"}}')
    got = detect_stack(tmp_path)
    assert (got["backend"], got["frontend"], got["infra"]) == ("nodejs", "javascript", ["docker"])


def test_rust_project(tmp_path: Path):
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "x"\n')
    assert detect_stack(tmp_path)["backend"] == "rust"
    (tmp_path / "requirements.txt").write_text("fastapi")
    assert detect_stack(tmp_path)["backend"] == "fastapi"
