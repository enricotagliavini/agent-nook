"""Tests for the ``image list`` command output formatting.

Exercises ``_cmd_image_list`` directly (no CLI execution), so no bwrap /
skopeo or installed binary is needed. The logger is configured to write to a
captured stdout so the rendered table can be asserted on.
"""

import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_nook.__main__ import _cmd_image_list
from agent_nook.sandbox.oci import ImageRecord
from agent_nook.utils.logger import main_logger


class _FakeOci:
    """Minimal stand-in exposing only what ``_cmd_image_list`` needs."""

    def __init__(self, records):
        self._records = records

    def list_images(self):
        return self._records


def _records():
    return [
        ImageRecord(
            name="alpine_3_19",
            reference="docker://alpine:3.19",
            digest="sha256:aaa",
            platform="linux/amd64",
            updated_at="2026-12-10T12:00:00Z",
        ),
        ImageRecord(name="ubuntu_24_04", reference=None, digest=None, platform=None, updated_at=None),
    ]


def _run_list(records, monkeypatch, tmp_path, capsys) -> list[str]:
    """Run ``_cmd_image_list`` and return its rendered console lines.

    The logger is configured inside the test body (not a fixture) so its
    stream handler binds to capsys's stdout, which is only the active stream
    during the test body.
    """
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    logger = logging.getLogger("agent_nook")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    logger = main_logger(level="INFO")
    _cmd_image_list(None, _FakeOci(records), logger)
    return [line for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_image_list_hides_digest_and_platform(monkeypatch, tmp_path, capsys):
    """Digest and platform are no longer shown in the output."""
    lines = _run_list(_records(), monkeypatch, tmp_path, capsys)
    text = "\n".join(lines)
    assert "digest" not in text
    assert "platform" not in text
    assert lines[0] == "Cached images (2):"
    assert lines[1].startswith("NAME")


def test_image_list_table_is_aligned(monkeypatch, tmp_path, capsys):
    """The table's columns line up under their headers across all rows."""
    lines = _run_list(_records(), monkeypatch, tmp_path, capsys)

    # Header row names the three visible columns.
    header = next(ln for ln in lines if ln.startswith("NAME"))
    assert "REFERENCE" in header
    assert "UPDATED" in header

    # NAME is padded to a fixed width followed by a 2-space gap, so the
    # REFERENCE column begins at the same index (14) for every row. The first
    # line is the "Cached images (N):" summary, not a table row, so skip it.
    for ln in lines[1:]:
        assert ln[12:14] == "  "
        assert not ln[14].isspace()


def test_image_list_orphan_rows_show_dashes(monkeypatch, tmp_path, capsys):
    """An orphaned folder (no meta) renders dashes for the missing fields."""
    records = [ImageRecord(name="orphan", reference=None, digest=None, platform=None, updated_at=None)]
    lines = _run_list(records, monkeypatch, tmp_path, capsys)

    data = next(ln for ln in lines if ln.startswith("orphan"))
    assert data.split()[1] == "-"  # REFERENCE column
