"""Tests for where the command-line tool gets the web password."""

from __future__ import annotations

import argparse

import pytest

from aioescea import __main__ as cli


def _args(username: str | None, password: str | None) -> argparse.Namespace:
    return argparse.Namespace(username=username, password=password)


def test_password_flag_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ESCEA_PASSWORD", "2222")
    assert cli._password(_args("123456", "1111")) == "1111"


def test_password_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ESCEA_PASSWORD", "2222")
    assert cli._password(_args("123456", None)) == "2222"


def test_password_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ESCEA_PASSWORD", raising=False)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "3333")
    assert cli._password(_args("123456", None)) == "3333"


def test_no_prompt_without_username(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ESCEA_PASSWORD", raising=False)
    monkeypatch.setattr(cli.getpass, "getpass", pytest.fail)
    assert cli._password(_args(None, None)) is None
