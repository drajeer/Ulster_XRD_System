"""Ask for a Matador token when Scan Disk finishes, then upload that disk's sessions.

Uses the same send path as Archive -> Send To Matador. The files stay where they are.
"""

from __future__ import annotations

import logging
import traceback
from pathlib import Path

from difra.gui.container_api import get_container_manager
from difra.gui.main_window_ext.technical import disk_index
from difra.gui.qt_compat import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QThread,
    QVBoxLayout,
    pyqtSignal,
)
from difra.gui.session_lifecycle_actions import SessionLifecycleActions

logger = logging.getLogger(__name__)

DEFAULT_URL = "https://portal.matur.co.uk"


def session_paths(config, index_file) -> list[Path]:
    """Archived session containers for samples this disk marked done."""
    index = disk_index.load_index(index_file)
    if not isinstance(index, dict):
        return []
    groups = []
    by_distance = index.get("by_distance_cm")
    if isinstance(by_distance, dict) and by_distance:
        for block in by_distance.values():
            if isinstance(block, dict):
                groups.append(block.get("samples") or {})
    if not groups:
        groups.append(index.get("samples") or {})
    found = []
    seen = set()
    for samples in groups:
        if not isinstance(samples, dict):
            continue
        for record in samples.values():
            if not isinstance(record, dict):
                continue
            if str(record.get("status") or "") != "done":
                continue
            path = disk_index.find_session(config, record)
            if path is None:
                continue
            key = str(Path(path).resolve())
            if key in seen:
                continue
            seen.add(key)
            found.append(Path(path))
    return found


class _UploadWorker(QThread):
    log_line = pyqtSignal(str)
    finished_with_result = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, paths, config, uploader_id):
        super().__init__()
        self.paths = list(paths)
        self.config = dict(config)
        self.uploader_id = uploader_id

    def run(self) -> None:
        try:
            def _progress(event):
                if isinstance(event, dict):
                    message = str(event.get("message") or "").strip()
                    if message:
                        self.log_line.emit(message)

            result = SessionLifecycleActions.reupload_archived_session_containers(
                self.paths,
                container_manager=get_container_manager(self.config),
                uploader_id=self.uploader_id,
                lock_user=self.uploader_id,
                config=self.config,
                progress_callback=_progress,
            )
            self.finished_with_result.emit(result)
        except Exception:
            self.failed.emit(traceback.format_exc())


class _TokenUploadDialog(QDialog):
    def __init__(self, parent, config, paths, operator_id, disk_label):
        super().__init__(parent)
        self.config = dict(config or {})
        self.paths = list(paths)
        self.operator_id = operator_id or "default_operator"
        self.worker = None
        self.setWindowTitle("Upload to Matador")
        self.resize(640, 420)
        layout = QVBoxLayout(self)
        url = str(self.config.get("matador_url") or DEFAULT_URL).strip() or DEFAULT_URL
        self.url = url
        intro = QLabel(
            "Scan Disk finished.\n\n%s\n%d session file(s) ready to send.\nOperator: %s\n%s"
            % (disk_label, len(self.paths), self.operator_id, url)
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        layout.addWidget(QLabel("Matador token"))
        self.token_edit = QLineEdit()
        self.token_edit.setEchoMode(QLineEdit.Password)
        self.token_edit.setPlaceholderText("Paste the token from Matador")
        layout.addWidget(self.token_edit)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        layout.addWidget(self.log_view, 1)
        row = QHBoxLayout()
        self.upload_btn = QPushButton("Upload")
        self.upload_btn.clicked.connect(self._start)
        self.skip_btn = QPushButton("Skip")
        self.skip_btn.clicked.connect(self.reject)
        row.addWidget(self.upload_btn)
        row.addWidget(self.skip_btn)
        layout.addLayout(row)

    def _log(self, message: str) -> None:
        self.log_view.appendPlainText(message)

    def _start(self) -> None:
        if self.worker is not None and self.worker.isRunning():
            return
        token = self.token_edit.text().strip()
        if not token:
            QMessageBox.warning(self, "Upload to Matador", "Enter the Matador token.")
            return
        runtime = dict(self.config)
        runtime["operator_id"] = self.operator_id
        runtime["matador_url"] = self.url
        runtime["matador_token"] = token
        runtime["matador_force_stub"] = False
        runtime.setdefault("matador_upload_max_parallel", 4)
        self.upload_btn.setEnabled(False)
        self.skip_btn.setEnabled(False)
        self.token_edit.setEnabled(False)
        self._log("Starting upload of %d session(s)." % len(self.paths))
        self.worker = _UploadWorker(self.paths, runtime, self.operator_id)
        self.worker.log_line.connect(self._log)
        self.worker.finished_with_result.connect(self._finished)
        self.worker.failed.connect(self._failed)
        self.worker.start()

    def _finished(self, result) -> None:
        self.upload_btn.setEnabled(True)
        self.skip_btn.setEnabled(True)
        self.skip_btn.setText("Close")
        failed = list(getattr(result, "failed", []) or [])
        lines = [
            "Upload finished.",
            "Result: %s success / %s pending / %s failed"
            % (
                getattr(result, "upload_success", 0),
                getattr(result, "upload_pending", 0),
                getattr(result, "upload_failed", 0),
            ),
        ]
        session_id = str(getattr(result, "upload_session_id", "") or "").strip()
        if session_id:
            lines.append("Upload session: %s" % session_id)
        if failed:
            lines.append("Failures:")
            lines.extend(str(item) for item in failed)
        text = "\n".join(lines)
        self._log(text)
        if getattr(result, "upload_failed", 0):
            QMessageBox.warning(self, "Upload to Matador", text)
        elif getattr(result, "upload_pending", 0):
            QMessageBox.information(
                self,
                "Upload to Matador",
                "Files were sent. Matador verification is still pending.",
            )
        else:
            QMessageBox.information(self, "Upload to Matador", text)

    def _failed(self, details: str) -> None:
        self.upload_btn.setEnabled(True)
        self.skip_btn.setEnabled(True)
        self.skip_btn.setText("Close")
        self.token_edit.setEnabled(True)
        self._log(details)
        last = details.strip().splitlines()[-1] if details.strip() else "Upload failed."
        QMessageBox.critical(self, "Upload to Matador", last)


def offer_disk_upload(parent, config, index_file, operator_id) -> None:
    """GUI thread. No dialog when this disk has no finished session."""
    try:
        paths = session_paths(config, index_file)
    except Exception:
        logger.warning("Could not list sessions for Matador upload", exc_info=True)
        return
    if not paths:
        return
    index = disk_index.load_index(index_file) or {}
    disk_label = str(index.get("name") or index.get("disk_id") or Path(str(index_file)).stem)
    operator = str(operator_id or "").strip()
    if not operator:
        operator = str((index.get("session_params") or {}).get("operator_id") or "").strip()
    dialog = _TokenUploadDialog(parent, config, paths, operator, disk_label)
    dialog.exec_()
