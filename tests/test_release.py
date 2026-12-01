from __future__ import annotations

from pathlib import Path

import pytest

from devflow import __version__
from devflow.release import check_release_ready, latest_release, parse_version, release_notes, version_status

ROOT = Path(__file__).resolve().parents[1]


def test_release_notes_extracts_only_that_section():
    log = "# C\n\n## [Unreleased]\n\n## [1.2.0] - 2026-01-01\n\n### Added\n\n- a\n\n## [1.1.0]\n\n- b\n"
    assert release_notes(log, "v1.2.0") == "### Added\n\n- a"
    assert release_notes(log, "1.1.0") == "- b"
    with pytest.raises(ValueError):
        release_notes(log, "9.9.9")
    with pytest.raises(ValueError):
        release_notes(log, "Unreleased")


def test_current_version_is_release_ready():
    assert check_release_ready(ROOT, f"v{__version__}") == []
    assert check_release_ready(ROOT, "v0.0.1")


def test_parse_version_orders():
    assert parse_version("v0.10.0") > parse_version("0.9.9") and parse_version("1.0") == (1, 0, 0)


def test_latest_release_and_status():
    payload = {"tag_name": "v99.0.0", "html_url": "u", "published_at": "2026-12-01T00:00:00Z",
               "assets": [{"name": "devflow_core-99.0.0-py3-none-any.whl", "browser_download_url": "w"}, {"name": "SHA256SUMS", "browser_download_url": "s"}]}
    rel = latest_release(lambda url: payload)
    assert rel == {"tag": "v99.0.0", "version": "99.0.0", "url": "u", "published_at": "2026-12-01T00:00:00Z", "wheel_url": "w"}
    st = version_status(lambda url: payload)
    assert st["update_available"] is True and "install.sh" in st["install"]["sh"]


def test_version_status_offline():
    def boom(url):
        raise OSError("offline")
    st = version_status(boom)
    assert st["latest"] is None and "error" in st


def test_skills_source_prefers_repo_checkout():
    from devflow.skills_install import skills_source
    assert skills_source() == ROOT / "skills"
