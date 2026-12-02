"""The application never reads .env files on its own; configuration comes only from the process environment."""

import importlib.util
import inspect
import os

from flask import cli

import app


def test_python_dotenv_is_not_installed():
    # Flask's CLI and app.run() load .env automatically whenever python-dotenv is importable.
    assert importlib.util.find_spec("dotenv") is None


def test_flask_cli_does_not_load_env_files(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("SCREENING_DOTENV_CANARY=loaded\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SCREENING_DOTENV_CANARY", raising=False)
    assert cli.load_dotenv() is False
    assert "SCREENING_DOTENV_CANARY" not in os.environ


def test_app_factory_does_not_reference_dotenv():
    assert "dotenv" not in inspect.getsource(app)
