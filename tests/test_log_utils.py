"""Tests for host.log_utils.log_exception."""

from __future__ import annotations

from host.log_utils import log_exception


def test_log_exception_writes_stderr_and_returns_text(capsys) -> None:
    exc = ValueError("boom")
    try:
        raise exc
    except ValueError as caught:
        returned = log_exception("demo.context", caught)

    captured = capsys.readouterr()
    assert captured.err.startswith("[jinghong][demo.context] ValueError: boom")
    assert "Traceback (most recent call last)" in captured.err
    assert returned.startswith("[jinghong][demo.context] ValueError: boom")
    assert "Traceback (most recent call last)" in returned
    assert captured.out == ""


def test_log_exception_captures_active_exception(capsys) -> None:
    try:
        raise RuntimeError("active")
    except RuntimeError:
        returned = log_exception("implicit.exc")

    err = capsys.readouterr().err
    assert err.startswith("[jinghong][implicit.exc] RuntimeError: active")
    assert "RuntimeError: active" in returned


def test_log_exception_redacts_credentials(capsys) -> None:
    secret = "sk-" + "a" * 24
    exc = ConnectionError(
        f"GET https://user:pw123@example.test/x?api_key={secret} failed"
    )

    returned = log_exception("net.call", exc)
    err = capsys.readouterr().err

    assert "pw123" not in err
    assert secret not in err
    assert "pw123" not in returned
    assert secret not in returned


def test_log_exception_truncates_long_message(capsys) -> None:
    exc = ValueError("x" * 500)
    returned = log_exception("long.msg", exc)
    header = returned.splitlines()[0]

    assert header.startswith("[jinghong][long.msg] ValueError: ")
    assert "…" in header
    assert len(header) <= len("[jinghong][long.msg] ValueError: ") + 201
    assert "x" * 201 not in capsys.readouterr().err
