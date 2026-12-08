"""Phase 16 tests: Multi-instance cooperative lockfiles, mtime checks, and replace retries."""

from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QThreadPool, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.file_lock import (
    DocumentLockManager,
    capture_file_fingerprint,
    has_external_modification,
    lock_path_for,
)
from csv_editor.engine.types import CsvExportConfig, CsvImportConfig
from csv_editor.ui.main_window import MainWindow


def test_lock_acquire_conflict_and_release_between_two_instances(tmp_path: Path) -> None:
    """Instance 1 holds lock; Instance 2 sees conflict with user/PID; release frees lock."""
    csv_file = tmp_path / "shared.csv"
    csv_file.write_text("a;b\n1;2\n", encoding="utf-8")

    mgr1 = DocumentLockManager()
    mgr2 = DocumentLockManager()
    try:
        res1 = mgr1.acquire(csv_file)
        assert res1.acquired is True
        assert res1.conflict is None
        assert lock_path_for(csv_file).exists()

        # Instance 2 tries to acquire same file -> sees active lock held by mgr1
        res2 = mgr2.acquire(csv_file)
        assert res2.acquired is False
        assert res2.conflict is not None
        assert res2.conflict.pid == os.getpid()
        assert res2.conflict.hostname == socket.gethostname()
        assert res2.conflict.owner_user != ""

        # Instance 2 calling release() must NOT delete Instance 1's lockfile
        mgr2.release()
        assert lock_path_for(csv_file).exists()

        # Instance 1 releases -> Instance 2 can now acquire cleanly
        mgr1.release()
        assert not lock_path_for(csv_file).exists()

        res2_after = mgr2.acquire(csv_file)
        assert res2_after.acquired is True
        assert lock_path_for(csv_file).exists()
    finally:
        mgr1.release()
        mgr2.release()
    assert not lock_path_for(csv_file).exists()


def test_stale_pid_and_expired_heartbeat_locks_are_taken_over(tmp_path: Path) -> None:
    """Orphaned lockfiles from dead local PIDs or expired network heartbeats are auto-cleaned."""
    csv_file = tmp_path / "orphan.csv"
    csv_file.write_text("a;b\n1;2\n", encoding="utf-8")
    lpath = lock_path_for(csv_file)

    # 1. Dead local PID on same hostname
    lpath.write_text(
        json.dumps(
            {
                "owner_user": "crashed_user",
                "hostname": socket.gethostname(),
                "pid": 999_999_999,
                "acquired_at": "2026-01-01T10:00:00",
                "heartbeat_at": time.time(),
                "token": "dead_token",
            }
        ),
        encoding="utf-8",
    )

    mgr = DocumentLockManager()
    try:
        res = mgr.acquire(csv_file)
        assert res.acquired is True
        assert res.conflict is None
    finally:
        mgr.release()

    # 2. Remote hostname with expired heartbeat (> stale_heartbeat_seconds)
    lpath.write_text(
        json.dumps(
            {
                "owner_user": "remote_user",
                "hostname": "other-workstation-99",
                "pid": 1234,
                "acquired_at": "2026-01-01T10:00:00",
                "heartbeat_at": time.time() - 900.0,
                "token": "stale_remote",
            }
        ),
        encoding="utf-8",
    )
    mgr2 = DocumentLockManager()
    try:
        res2 = mgr2.acquire(csv_file, stale_heartbeat_seconds=60.0)
        assert res2.acquired is True
    finally:
        mgr2.release()


def test_parallel_engines_have_isolated_temp_stores_and_part_files(tmp_path: Path) -> None:
    """Two CsvEngine instances reading & exporting concurrently never collide."""
    src = tmp_path / "data.csv"
    src.write_text("id;val\n" + "".join(f"{i};v{i}\n" for i in range(500)), encoding="utf-8")
    out1 = tmp_path / "out1.csv"
    out2 = tmp_path / "out2.csv"

    with (
        CsvEngine(temp_root=tmp_path / "temp") as eng1,
        CsvEngine(temp_root=tmp_path / "temp") as eng2,
    ):
        assert eng1._temp_store.session_dir != eng2._temp_store.session_dir
        s1 = eng1.load_csv(CsvImportConfig(path=src, delimiter=";", all_as_text=True))
        s2 = eng2.load_csv(CsvImportConfig(path=src, delimiter=";", all_as_text=True))
        assert s1.total_rows == 500
        assert s2.total_rows == 500

        eng1.set_cells([(0, s1.columns[1].col_id, "ENG1")])
        eng2.set_cells([(0, s2.columns[1].col_id, "ENG2")])

        eng1.export_csv(CsvExportConfig(path=out1, delimiter=";", line_terminator="\n"))
        eng2.export_csv(CsvExportConfig(path=out2, delimiter=";", line_terminator="\n"))

    assert out1.read_text(encoding="utf-8").splitlines()[1] == "0;ENG1"
    assert out2.read_text(encoding="utf-8").splitlines()[1] == "0;ENG2"
    assert list(tmp_path.glob("*.part")) == []


def test_external_modification_fingerprint_detection(tmp_path: Path) -> None:
    """Detect external file edits via `(st_mtime_ns, st_size)` fingerprint."""
    csv_file = tmp_path / "watched.csv"
    csv_file.write_text("a;b\n1;2\n", encoding="utf-8")

    fp = capture_file_fingerprint(csv_file)
    assert fp is not None
    assert has_external_modification(csv_file, fp) is False

    # External script modifies file content
    csv_file.write_text("a;b\n1;2\n3;4\n", encoding="utf-8")
    assert has_external_modification(csv_file, fp) is True


def test_exporter_permission_error_retries_and_cleans_part_file(
    monkeypatch, tmp_path: Path
) -> None:
    """Transient PermissionError retries & succeeds; permanent error cleans .part & keeps orig."""
    src = tmp_path / "locked_target.csv"
    orig_bytes = b"id;name\n1;Anna\n"
    src.write_bytes(orig_bytes)

    real_replace = os.replace
    monkeypatch.setattr("csv_editor.engine.exporter.time.sleep", lambda _s: None)

    with CsvEngine(temp_root=tmp_path / "temp") as engine:
        snap = engine.load_csv(CsvImportConfig(path=src, delimiter=";", all_as_text=True))
        engine.set_cells([(0, snap.columns[1].col_id, "Berta")])

        # 1. Permanent PermissionError -> 5 retries, raises German PermissionError, no .part left
        attempts_perm = 0

        def _always_locked(_src: Path, _dst: Path) -> None:
            nonlocal attempts_perm
            attempts_perm += 1
            raise PermissionError("[WinError 32] file in use")

        monkeypatch.setattr("csv_editor.engine.exporter.os.replace", _always_locked)
        with pytest.raises(PermissionError, match="konnte nicht überschrieben werden"):
            engine.export_csv(CsvExportConfig(path=src, delimiter=";", line_terminator="\n"))

        assert attempts_perm == 5
        assert src.read_bytes() == orig_bytes
        assert list(tmp_path.glob("*.part")) == []

        # 2. Transient PermissionError (fails twice, succeeds on 3rd attempt)
        attempts_transient = 0

        def _flaky_replace(s: Path, d: Path) -> None:
            nonlocal attempts_transient
            attempts_transient += 1
            if attempts_transient < 3:
                raise PermissionError("temporary AV lock")
            real_replace(s, d)

        monkeypatch.setattr("csv_editor.engine.exporter.os.replace", _flaky_replace)
        engine.export_csv(CsvExportConfig(path=src, delimiter=";", line_terminator="\n"))
        assert attempts_transient == 3
        assert src.read_text(encoding="utf-8") == "id;name\n1;Berta\n"
        assert list(tmp_path.glob("*.part")) == []


def test_main_window_locked_file_read_only_and_working_copy(qtbot, tmp_path: Path) -> None:
    """Second MainWindow sees lock conflict -> Read-Only redirects Ctrl+S; Working Copy unbinds."""
    csv_file = tmp_path / "team_sheet.csv"
    csv_file.write_text("id;city\n1;Berlin\n", encoding="utf-8")

    win1 = MainWindow(confirm_unsaved_on_close=False)
    win2 = MainWindow(confirm_unsaved_on_close=False)
    qtbot.addWidget(win1)
    qtbot.addWidget(win2)

    try:
        # Window 1 opens normally and acquires the lockfile
        assert win1.load_csv_config(
            CsvImportConfig(path=csv_file, delimiter=";", all_as_text=True)
        )
        qtbot.waitUntil(
            lambda: win1.table_model.snapshot is not None and win1.table_model.data_row_count == 1,
            timeout=5000,
        )
        assert win1.doc_open_mode == "normal"
        assert lock_path_for(csv_file).exists()

        # Window 2 opens same file -> click "Schreibgeschützt öffnen"
        def _click_button(label_substr: str) -> None:
            modal = QApplication.activeModalWidget()
            if isinstance(modal, QMessageBox):
                for btn in modal.buttons():
                    if label_substr in btn.text():
                        btn.click()
                        return

        QTimer.singleShot(50, lambda: _click_button("Schreibgeschützt"))
        assert win2.load_csv_config(
            CsvImportConfig(path=csv_file, delimiter=";", all_as_text=True)
        )
        qtbot.waitUntil(
            lambda: win2.table_model.snapshot is not None and win2.table_model.rowCount() == 1,
            timeout=5000,
        )
        assert win2.is_read_only is True
        assert "[Schreibgeschützt]" in win2.windowTitle()

        # Ctrl+S in read-only mode must redirect to export_file_dialog, NOT overwrite directly
        redirected = []
        win2.export_file_dialog = lambda **_kw: redirected.append(True) or False  # type: ignore[method-assign]
        assert win2.save_current_file() is False
        assert redirected == [True]

        # Open as "Arbeitskopie öffnen" -> _current_file is None, title shows Arbeitskopie
        QTimer.singleShot(50, lambda: _click_button("Arbeitskopie"))
        assert win2.load_csv_config(
            CsvImportConfig(path=csv_file, delimiter=";", all_as_text=True)
        )
        qtbot.waitUntil(
            lambda: "Arbeitskopie (team_sheet.csv)" in win2.windowTitle(),
            timeout=5000,
        )
        assert win2.doc_open_mode == "working_copy"
        assert win2._current_file is None
    finally:
        win2.close()
        win1.close()
        QThreadPool.globalInstance().waitForDone(2000)

    # Closing Window 1 must have released the lockfile on disk
    assert not lock_path_for(csv_file).exists()
