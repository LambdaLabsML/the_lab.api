"""The normal pytest command must select synthetic application state."""
import os
from pathlib import Path


def test_application_defaults_are_outside_the_checkout():
    from the_lab import private_app

    source = Path(__file__).resolve().parents[1]
    project = Path(os.environ["THE_LAB_REPO"])
    assert project.is_dir()
    assert not project.is_relative_to(source)
    assert private_app.REPO_DIR == project
    assert Path(os.environ["THE_LAB_STATE_DIR"]).parent == project.parent
    assert Path.home() == project.parent / "home"
    assert Path(os.environ["XDG_CONFIG_HOME"]) == project.parent / "config"
    assert Path(os.environ["CODEX_HOME"]).is_relative_to(Path.home())
    assert Path(os.environ["CLAUDE_CONFIG_DIR"]).is_relative_to(Path.home())
    assert not os.environ.get("THE_LAB_USER")
    assert not os.environ.get("THE_LAB_PASSWORD")
