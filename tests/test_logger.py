"""Tests for the XDG logging setup (SandboxFormatter, set_sandbox_name)."""

import logging
import os
import re
import sys
from pathlib import Path

import pytest


sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_nook.utils.logger import SandboxFormatter
from agent_nook.utils.logger import get_log_directory
from agent_nook.utils.logger import get_log_file_path
from agent_nook.utils.logger import main_logger
from agent_nook.utils.logger import set_sandbox_name


LINE_RE = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"


def _record(
    name: str = "agent_nook", message: str = "hello", level: int = logging.INFO
) -> logging.LogRecord:
    return logging.LogRecord(name, level, __file__, 1, message, None, None)


@pytest.fixture
def isolated_agent_nook_logger(monkeypatch, tmp_path):
    """Point the "agent_nook" logger at a temporary state directory.

    Resets any handlers the logger already has (importing agent_nook
    configures it as a side effect) and leaves it clean afterwards.
    """
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    logger = logging.getLogger("agent_nook")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    yield logger
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def test_formatter_without_sandbox_name_matches_legacy_format():
    """Before a sandbox name is set, output is exactly the legacy format."""
    formatter = SandboxFormatter()
    line = formatter.format(_record())

    assert re.fullmatch(rf"{LINE_RE} - agent_nook - INFO - hello", line)


def test_formatter_with_sandbox_name_tags_logger_name():
    """After a sandbox name is set, the logger name renders as name[sandbox]."""
    formatter = SandboxFormatter(sandbox_name="mybox")
    line = formatter.format(_record())

    assert re.fullmatch(rf"{LINE_RE} - agent_nook\[mybox\] - INFO - hello", line)


def test_formatter_keeps_dotted_child_logger_names():
    """Child loggers keep their dotted names, with the sandbox suffix appended."""
    formatter = SandboxFormatter(sandbox_name="mybox")
    line = formatter.format(_record(name="agent_nook.sandbox.bwrap_sandbox"))

    assert re.fullmatch(rf"{LINE_RE} - agent_nook\.sandbox\.bwrap_sandbox\[mybox\] - INFO - hello", line)


def test_format_is_stable_when_record_formatted_twice():
    """A LogRecord is shared across handlers; reformatting must be idempotent.

    Guards against mutating record.name, which would double-suffix the name
    (agent_nook[box][box]) when a second handler formats the same record.
    """
    formatter = SandboxFormatter(sandbox_name="mybox")
    record = _record()

    first = formatter.format(record)
    second = formatter.format(record)

    assert first == second
    assert re.search(r" - agent_nook\[mybox\] - INFO - hello$", first)


def test_console_formatter_clean_for_info():
    """On the console (full=False), INFO renders as a plain message, no prefix."""
    formatter = SandboxFormatter(full=False)
    assert formatter.format(_record(message="No images cached.")) == "No images cached."


def test_console_formatter_clean_for_debug():
    """On the console, DEBUG also renders as a plain message."""
    formatter = SandboxFormatter(full=False)
    assert formatter.format(_record(level=logging.DEBUG, message="dbg")) == "dbg"


def test_console_formatter_full_for_warning():
    """On the console, WARNING keeps the full prefix (date, name, level)."""
    formatter = SandboxFormatter(full=False)
    line = formatter.format(_record(level=logging.WARNING, message="boom"))
    assert re.fullmatch(rf"{LINE_RE} - agent_nook - WARNING - boom", line)


def test_console_formatter_full_for_error():
    """On the console, ERROR keeps the full prefix too."""
    formatter = SandboxFormatter(full=False)
    line = formatter.format(_record(level=logging.ERROR, message="kaboom"))
    assert re.fullmatch(rf"{LINE_RE} - agent_nook - ERROR - kaboom", line)


def test_file_formatter_always_full_for_info():
    """The file formatter (full=True) keeps the full prefix even for INFO."""
    formatter = SandboxFormatter(full=True)
    line = formatter.format(_record(message="No images cached."))
    assert re.fullmatch(rf"{LINE_RE} - agent_nook - INFO - No images cached.", line)


def test_console_clean_info_full_warning_end_to_end(isolated_agent_nook_logger, capsys):
    """End-to-end: INFO is a plain message, WARNING is full, on the console.

    Reproduces the reported ``agent-nook image list`` output: a bare
    ``No images cached.`` rather than the full dated/level-prefixed line,
    while a warning still carries the date and level.
    """
    logger = main_logger(level="INFO")
    logger.info("No images cached.")
    logger.warning("something went wrong")

    out = capsys.readouterr().out
    assert "No images cached." in out
    assert "something went wrong" in out

    info_line = next(l for l in out.splitlines() if l == "No images cached.")
    warn_line = next(l for l in out.splitlines() if "something went wrong" in l)
    assert not re.match(LINE_RE, info_line)  # clean: no date prefix
    assert re.match(LINE_RE, warn_line)  # full: date prefix


def test_set_sandbox_name_tags_lines_and_keeps_log_file(isolated_agent_nook_logger, tmp_path):
    """Lines after set_sandbox_name are tagged; the log file is not changed."""
    logger = main_logger("agent_nook")

    logger.info("before sandbox")
    set_sandbox_name("mybox")
    logger.info("after sandbox")

    log_file = tmp_path / "agent-nook" / "agent-nook.log"
    assert log_file.exists()
    assert not (tmp_path / "agent-nook" / "nook-mybox.log").exists()

    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert any(re.search(rf"^{LINE_RE} - agent_nook - INFO - before sandbox$", line) for line in lines)
    assert any(re.search(rf"^{LINE_RE} - agent_nook\[mybox\] - INFO - after sandbox$", line) for line in lines)


def test_default_level_records_debug_in_file_while_console_stays_info(
    isolated_agent_nook_logger,
    capsys,
):
    """By default the log file holds DEBUG detail even though the console only
    shows INFO+. Also verifies -v/--verbose surfaces DEBUG on the console.

    Guards against regressing the "agent_nook" logger's own effective level to
    the requested verbosity. Python checks isEnabledFor against the logger's
    level before dispatching to any handler, so if that level were set to INFO
    DEBUG would be dropped everywhere (console AND file), defeating the intent
    to capture everything on disk while keeping the screen clean. The logger
    must stay at DEBUG with per-handler filtering instead.
    """
    logger = main_logger(level="INFO")

    # The logger is a pass-through; verbosity lives on the handlers below it.
    assert logging.getLevelName(logger.level) == "DEBUG"

    # File handler records everything (DEBUG+); console stays at INFO.
    levels = {type(h).__name__: getattr(h, "level", None) for h in logger.handlers}
    file_levels = [v for k, v in levels.items() if k == "RotatingFileHandler"]
    stream_levels = [v for k, v in levels.items() if k == "StreamHandler"]
    assert file_levels and logging.getLevelName(file_levels[0]) == "DEBUG"
    assert stream_levels and logging.getLevelName(stream_levels[0]) == "INFO"

    logger.debug("debug-only-line")
    logger.info("info-only-line")

    lines = Path(get_log_file_path()).read_text(encoding="utf-8").splitlines()
    assert any(re.search(rf"^{LINE_RE} - agent_nook - DEBUG - debug-only-line$", line) for line in lines)
    assert any(re.search(rf"^{LINE_RE} - agent_nook - INFO - info-only-line$", line) for line in lines)

    # Default verbosity keeps DEBUG off the console but not off the file.
    captured = capsys.readouterr()
    assert "debug-only-line" not in captured.out
    assert "info-only-line" in captured.out

    # Verbose (-v/--verbose) drops the stream handler to DEBUG too, so DEBUG
    # now reaches the console as well as the file.
    main_logger(level="DEBUG")
    stream_handler = next(
        h
        for h in logger.handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    )
    assert logging.getLevelName(getattr(stream_handler, "level", 0)) == "DEBUG"
    logger.debug("debug-with-verbose")
    captured = capsys.readouterr()
    assert "debug-with-verbose" in captured.out


def test_logger_falls_back_to_tmp_and_getters_agree(isolated_agent_nook_logger, tmp_path, monkeypatch):
    """When the XDG state dir is not writable, the logger falls back to /tmp,
    and get_log_file_path()/get_log_directory() report that /tmp path — the
    single source of truth — so they agree with where the handler writes.

    Guards against the log_file_handle()/logger and the getters diverging when
    the /tmp fallback is taken.
    """
    if os.geteuid() == 0:
        pytest.skip("cannot make a dir unwritable while running as root")

    # A 0o555 dir refuses writes for non-root, simulating an unwritable XDG
    # state dir and forcing the /tmp fallback.
    unreadable = tmp_path / "unreadable"
    unreadable.mkdir()
    unreadable.chmod(0o555)
    monkeypatch.setenv("XDG_STATE_HOME", str(unreadable))

    logger = main_logger("agent_nook")
    logger.info("fallback-marker")

    log_path = get_log_file_path()
    assert log_path.startswith("/tmp/agent-nook-logs/"), log_path
    assert get_log_directory() == "/tmp/agent-nook-logs", get_log_directory()
    # The handler actually wrote there: the marker is in the /tmp log, not a
    # file under the (unwritable) XDG state dir.
    assert Path(log_path).read_text(encoding="utf-8").find("fallback-marker") != -1
