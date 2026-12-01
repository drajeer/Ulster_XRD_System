import json
import os
from pathlib import Path

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QIcon, QPixmap
from PyQt5.QtWidgets import (
    QAction,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QMainWindow,
    QMessageBox,
    QCheckBox,
    QPlainTextEdit,
    QLabel,
    QSizePolicy,
    QToolBar,
    QVBoxLayout,
)

from difra.hardware.camera_capture_dialog import CameraCaptureDialog
from difra.gui.main_window_ext import session_flow_actions
from difra.scripts.sync_archive_to_onedrive import (
    resolve_sync_roots_from_config,
    start_archive_zip_sync_process,
)
from difra.utils.logger import get_module_logger

logger = get_module_logger(__name__)


class MainWindowBasic(QMainWindow):
    def __init__(self, parent=None):
        super().__init__(parent)
        base_title = "EosDX Scanning Software"
        try:
            from difra.gui.main_window_ext.technical.operator_mode import operator_mode
            if operator_mode():
                base_title = "EosDX Scanning Software — Operator"
        except Exception:
            pass
        self.setWindowTitle(base_title)
        try:
            from difra.gui.main_window_ext.technical.operator_mode import operator_mode
            if operator_mode():
                from difra.gui.main_window_ext.technical.operator_style import apply_operator_chrome
                apply_operator_chrome(self)
        except Exception:
            pass

        # Window icon - use platform-specific formats for best display
        import sys
        logo_dir = Path(__file__).resolve().parent.parent.parent / "resources/images"
        if sys.platform == 'win32':
            # Windows: use .ico format
            logo_path = logo_dir / "rick_final.ico"
            if not logo_path.exists():
                logo_path = logo_dir / "rick_final.png"  # Fallback to PNG
        elif sys.platform == 'darwin':
            # macOS: use .icns format for proper dock icon display
            logo_path = logo_dir / "rick_final.icns"
            if not logo_path.exists():
                logo_path = logo_dir / "rick_final.png"  # Fallback to PNG
        else:
            # Linux: use .png format
            logo_path = logo_dir / "rick_final.png"
        
        if logo_path.exists():
            self.setWindowIcon(QIcon(str(logo_path)))
            logger.debug("Loaded window icon", path=str(logo_path))
        else:
            logger.warning("Logo file not found", path=str(logo_path), checked_dir=str(logo_dir))

        self.resize(800, 600)

        # Load config (global + selected setup) and remember base paths
        self._config_dir = (
            Path(__file__).resolve().parent.parent.parent / "resources/config"
        )
        self._global_path = self._config_dir / "global.json"
        self._setups_dir = self._config_dir / "setups"
        # Start_Diffra_Demo regenerates setups from a template; restore kept copies first.
        self._restore_setups_from_overrides()
        main_name = "main_win.json" if os.name == "nt" else "main.json"
        legacy_candidate = self._config_dir / main_name
        self._legacy_main_path = (
            legacy_candidate
            if legacy_candidate.exists()
            else self._config_dir / "main.json"
        )
        self.config = self.load_config()
        try:
            from difra.gui.main_window_ext.technical.map_stage import set_beamstop_port

            set_beamstop_port((self.config or {}).get("beamstop_port"))
        except Exception:
            pass
        self._dev_banner_active = False
        self._dev_banner_lit = True
        self._dev_banner_timer = QTimer(self)
        self._dev_banner_timer.setInterval(650)
        self._dev_banner_timer.timeout.connect(self._blink_dev_mode_banner)

        # Central image view
        # self.image_view = ImageView(self)
        # self.setCentralWidget(self.image_view)

        # Actions, menus, toolbar
        self.create_actions()
        self.create_menus()
        self.create_tool_bar()

        # Reflect DEV mode visually
        self.update_dev_visuals()

        # Keep OneDrive archive mirror warm in the background.
        self._archive_mirror_sync_process = None
        self._archive_mirror_sync_running = False
        self._archive_mirror_sync_timer = None

    def load_config(self):
        """Load global config and merge with a selected setup config.
        Fallback to legacy main.json if split configs are missing.
        """
        path_override_keys = (
            "difra_base_folder",
            "technical_folder",
            "technical_archive_folder",
            "measurements_folder",
            "measurements_archive_folder",
            "old_format_export_folder",
            "technical_archive_mirror_folder",
            "measurements_archive_mirror_folder",
            "session_archive_mirror_folder",
        )

        def _read_json(p: Path):
            try:
                return json.loads(p.read_text()) if p.exists() else {}
            except Exception as e:
                logger.error("Error reading JSON", error=str(e), path=str(p))
                return {}

        # Legacy fallback
        if not self._global_path.exists() or not self._setups_dir.exists():
            cfg = _read_json(self._legacy_main_path)
            if not cfg:
                logger.error("No configuration found.")
            # Remember legacy path for the in-app editor
            self._active_config_path = self._legacy_main_path
            return cfg

        global_cfg = _read_json(self._global_path)
        # Determine setup: CLI arg --setup, QSettings last selection, or default from global
        setup_name = None
        try:
            import argparse

            parser = argparse.ArgumentParser(add_help=False)
            parser.add_argument("--setup", dest="setup", default=None)
            args, _unknown = parser.parse_known_args()
            setup_name = args.setup
        except Exception:
            setup_name = None

        from PyQt5.QtCore import QSettings

        settings = QSettings("EOSDx", "DiFRA")
        if not setup_name:
            setup_name = settings.value("lastSetup", type=str)
        if not setup_name:
            setup_name = global_cfg.get("default_setup")

        # If still not chosen or file missing, prompt user
        setup_path = None
        if setup_name:
            candidate = (self._setups_dir / f"{setup_name}.json").resolve()
            if candidate.exists():
                setup_path = candidate
        if setup_path is None:
            setup_name, setup_path = self._prompt_for_setup()

        setup_cfg = _read_json(setup_path) if setup_path else {}

        # Persist chosen setup
        if setup_name:
            settings.setValue("lastSetup", setup_name)

        # Merge: setup overrides global where keys overlap
        merged = dict(global_cfg)
        merged.update(setup_cfg)

        # On Windows, prefer folder paths from main_win.json when available.
        if os.name == "nt":
            legacy_cfg = _read_json(self._legacy_main_path)
            for key in path_override_keys:
                value = legacy_cfg.get(key)
                if value:
                    merged[key] = value

        # Remember active config path for editor
        self._active_config_path = setup_path if setup_path else self._legacy_main_path
        return merged

    def create_actions(self):
        # File open
        self.open_act = QAction("Open Image", self, triggered=self.open_image)
        # Camera
        self.capture_camera_act = QAction(
            "Capture from Camera", self, triggered=self.capture_from_camera
        )
        # Edit config dialog
        self.edit_config_act = QAction("Edit Setup Config…", self, triggered=self.edit_config)
        # Edit global settings
        self.edit_global_act = QAction("Edit Global Settings…", self, triggered=self.edit_global_settings)
        self.gap_roundness_act = QAction(
            "Find gap and roundness…", self, triggered=self.find_gap_and_roundness
        )
        self.select_roi_act = QAction("Select ROI…", self, triggered=self.select_roi)
        # Toggle DEV/demo mode
        self.toggle_dev_act = QAction("", self, triggered=self.toggle_dev_mode)
        # Help - README
        self.readme_act = QAction("Documentation (README)", self, triggered=self.open_readme)

    def create_menus(self):
        settings_menu = self.menuBar().addMenu("Settings")
        settings_menu.addAction(self.edit_config_act)
        settings_menu.addAction(self.edit_global_act)
        settings_menu.addAction(self.gap_roundness_act)
        settings_menu.addAction(self.select_roi_act)
        settings_menu.addSeparator()
        settings_menu.addAction(self.readme_act)

    def find_gap_and_roundness(self):
        """17 cm, AgBh, 30 s frames, then the ring-gap fit. Each step waits for OK."""
        from difra.gui.main_window_ext.technical.gap_roundness import start_gap_roundness

        start_gap_roundness(self)

    def select_roi(self):
        """Pick 2 cm or 17 cm, then drag the ROI on a 1 s frame."""
        from difra.gui.main_window_ext.technical.select_roi import start_select_roi

        start_select_roi(self)

    def create_tool_bar(self):
        self.toolbar = QToolBar("Tools", self)
        self.toolbar.setObjectName("MainToolsToolbar")
        self.addToolBar(self.toolbar)

    def _archive_mirror_sync_interval_ms(self) -> int:
        raw_value = None
        if isinstance(self.config, dict):
            raw_value = self.config.get("archive_mirror_sync_interval_ms")
        try:
            interval = int(raw_value)
        except Exception:
            interval = 5 * 60 * 1000
        return max(interval, 60_000)

    @staticmethod
    def _format_archive_sync_bytes(num_bytes: int) -> str:
        value = max(int(num_bytes or 0), 0)
        units = ["B", "KB", "MB", "GB", "TB"]
        amount = float(value)
        unit = units[0]
        for candidate in units[1:]:
            if amount < 1024.0:
                break
            amount /= 1024.0
            unit = candidate
        if unit == "B":
            return f"{int(amount)} {unit}"
        return f"{amount:.1f} {unit}"

    def _run_archive_mirror_sync(self) -> None:
        existing = getattr(self, "_archive_mirror_sync_process", None)
        append_session_log = getattr(self, "_append_session_log", None)
        if existing is not None:
            return_code = existing.poll()
            if return_code is None:
                return
            self._archive_mirror_sync_process = None
            if int(return_code) == 0:
                if callable(append_session_log):
                    append_session_log("Archive zip sync completed successfully.")
            else:
                logger.warning(
                    "Archive zip sync process failed",
                    return_code=int(return_code),
                )
                if callable(append_session_log):
                    append_session_log(
                        f"Archive zip sync failed: process exit code {int(return_code)}"
                    )
        self._archive_mirror_sync_running = True
        try:
            source_root, mirror_root = resolve_sync_roots_from_config(self.config)
        except Exception as exc:
            logger.debug("Archive mirror sync disabled or unresolved: %s", exc)
            if callable(append_session_log):
                append_session_log(f"Archive sync skipped: {exc}")
            self._archive_mirror_sync_running = False
            return

        try:
            destination_root = Path(mirror_root) / "Archive"
            if callable(append_session_log):
                append_session_log(
                    f"Archive zip sync started: from {source_root} to {destination_root}"
                )
            process = start_archive_zip_sync_process(
                source_root=source_root,
                mirror_root=mirror_root,
                dry_run=False,
            )
            self._archive_mirror_sync_process = process
            logger.info(
                "Archive zip sync process started",
                source_root=str(source_root),
                destination_root=str(destination_root),
                pid=getattr(process, "pid", None),
            )
            if callable(append_session_log):
                append_session_log(
                    f"Archive zip sync process started: pid={getattr(process, 'pid', 'unknown')}"
                )
        except Exception as exc:
            logger.warning("Archive mirror sync failed: %s", exc, exc_info=True)
            append_session_log = getattr(self, "_append_session_log", None)
            if callable(append_session_log):
                append_session_log(f"Archive sync failed: {exc}")
        finally:
            self._archive_mirror_sync_running = False

    def setup_archive_mirror_sync(self) -> None:
        try:
            resolve_sync_roots_from_config(self.config)
        except Exception as exc:
            logger.debug("Archive mirror sync not configured: %s", exc)
            append_session_log = getattr(self, "_append_session_log", None)
            if callable(append_session_log):
                append_session_log(f"Archive sync disabled: {exc}")
            return

        timer = QTimer(self)
        timer.setInterval(self._archive_mirror_sync_interval_ms())
        timer.timeout.connect(self._run_archive_mirror_sync)
        timer.start()
        self._archive_mirror_sync_timer = timer
        QTimer.singleShot(0, self._run_archive_mirror_sync)

    def _can_load_or_capture_sample_image(self) -> bool:
        session_manager = getattr(self, "session_manager", None)
        is_active = getattr(session_manager, "is_session_active", None)
        if not callable(is_active) or not bool(is_active()):
            QMessageBox.information(
                self,
                "Create Session First",
                "Create the session container manually before loading or capturing a sample photo.",
            )
            return False
        return True

    def open_image(self):
        if not self._can_load_or_capture_sample_image():
            return
        default_folder = self.config.get("default_image_folder", "")
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open Image",
            default_folder,
            "Image Files (*.png *.jpg *.jpeg);;All Files (*)",
        )
        if path:
            session_flow_actions.clear_session_workspace(self)
            pixmap = QPixmap(path)
            self.image_view.set_image(pixmap, image_path=path)
            if hasattr(self, '_handle_new_sample_image'):
                self._handle_new_sample_image(path)

    def capture_from_camera(self):
        if not self._can_load_or_capture_sample_image():
            return
        default_folder = self.config.get("default_folder", "")
        dialog = CameraCaptureDialog(self, default_folder=default_folder)
        if dialog.exec_() == QDialog.Accepted:
            image_path = getattr(dialog, "selected_image_path", None)
            if image_path and os.path.exists(image_path):
                session_flow_actions.clear_session_workspace(self)
                pixmap = QPixmap(image_path)
                self.image_view.set_image(pixmap, image_path=image_path)
                if hasattr(self, '_handle_new_sample_image'):
                    self._handle_new_sample_image(image_path)
            else:
                QMessageBox.warning(
                    self,
                    "Load Error",
                    "Image was not saved or cannot be found. "
                    "Please check the folder and try again.",
                )

    def check_dev_mode(self):
        if self.config.get("DEV", False):
            default_image = self.config.get("default_image", "")
            if default_image and os.path.exists(default_image):
                pixmap = QPixmap(default_image)
                self.image_view.set_image(pixmap, image_path=default_image)
            else:
                logger.warning(
                    "Default image file not found in DEV mode", path=default_image
                )

    @staticmethod
    def _augment_setup_config_for_editor(parsed: dict, merged_config: dict | None) -> dict:
        if not isinstance(parsed, dict):
            return parsed
        payload = dict(parsed)
        effective_config = merged_config if isinstance(merged_config, dict) else {}
        visible_keys = (
            "measurements_archive_mirror_folder",
            "technical_archive_mirror_folder",
            "session_archive_mirror_folder",
            "archive_mirror_sync_interval_ms",
        )
        for key in visible_keys:
            if key not in payload and key in effective_config:
                payload[key] = effective_config.get(key)
        # Always show this Find-sides option in the editor (default off).
        if "find_sides_use_stage_limit_edge" not in payload:
            payload["find_sides_use_stage_limit_edge"] = bool(
                effective_config.get("find_sides_use_stage_limit_edge", False)
            )
        # Technical container: AgBh only, no Dark / Background / Empty (default on).
        if "AgBh_only" not in payload:
            from difra.gui.main_window_ext.technical.distance_settings import agbh_only

            payload["AgBh_only"] = agbh_only(effective_config)
        if "beamstop_in_deg" not in payload:
            try:
                payload["beamstop_in_deg"] = int(
                    round(float(effective_config.get("beamstop_in_deg", 105)))
                )
            except (TypeError, ValueError):
                payload["beamstop_in_deg"] = 105
        # Rotation: only + direction when the motor cannot do − (default on).
        motor = payload.get("degree_motor")
        if not isinstance(motor, dict):
            motor = {}
            payload["degree_motor"] = motor
        motor.pop("negative_only", None)  # replaced by positive_only
        if "positive_only" not in motor:
            eff_motor = effective_config.get("degree_motor")
            if not isinstance(eff_motor, dict):
                eff_motor = {}
            raw = eff_motor.get("positive_only", True)
            if isinstance(raw, str):
                motor["positive_only"] = raw.strip().lower() in ("1", "true", "yes", "on")
            else:
                motor["positive_only"] = bool(raw) if raw is not None else True
        return payload

    def edit_config(self):
        """
        Open a JSON editor for the currently active setup config file (setup or legacy), save and reload config.
        """
        target_path = getattr(self, "_active_config_path", self._legacy_main_path)
        try:
            text = target_path.read_text()
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Cannot open config:\n{e}")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle(f"Edit Setup Config - {target_path.name}")
        layout = QVBoxLayout(dlg)

        mask_box = QCheckBox("Mask bad pixels", dlg)
        mask_box.setToolTip(
            "Hide the known bad detector pixels and leave them out of I(q). "
            "Turn this off to use every pixel."
        )
        layout.addWidget(mask_box)

        agbh_box = QCheckBox("AgBh only (technical container: skip Dark, Background, Empty)", dlg)
        agbh_box.setToolTip(
            "Scan Disk and the guided technical measurements take only AgBh. With both distances, "
            "Find sides runs on AgBh at 2 cm and 17 cm reuses that centre. "
            "The container locks without Dark, Background and Empty."
        )
        layout.addWidget(agbh_box)

        editor = QPlainTextEdit(dlg)
        try:
            parsed_text = json.loads(text)
        except Exception:
            editor.setPlainText(text)
        else:
            if isinstance(parsed_text, dict):
                parsed_text = self._augment_setup_config_for_editor(parsed_text, self.config)
                parsed_text["bad_pixel_mask"] = bool(parsed_text.get("bad_pixel_mask", True))
                text = json.dumps(parsed_text, indent=4)
            editor.setPlainText(text)
        try:
            opened = json.loads(editor.toPlainText())
        except Exception:
            opened = None
        if not isinstance(opened, dict):
            opened = {}
        # Each checkbox mirrors one true/false key in the JSON text below it.
        toggles = ((mask_box, "bad_pixel_mask"), (agbh_box, "AgBh_only"))
        for box, key in toggles:
            box.setChecked(bool(opened.get(key, True)))

            def on_toggled(checked, _key=key):
                try:
                    current = json.loads(editor.toPlainText())
                except Exception:
                    return
                if not isinstance(current, dict):
                    return
                current[_key] = bool(checked)
                editor.setPlainText(json.dumps(current, indent=4))

            box.toggled.connect(on_toggled)
        layout.addWidget(editor)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel, dlg)
        layout.addWidget(buttons)

        def on_save():
            new_text = editor.toPlainText()
            try:
                parsed = json.loads(new_text)
            except Exception as parse_e:
                QMessageBox.warning(dlg, "JSON Error", f"Invalid JSON:\n{parse_e}")
                return
            if isinstance(parsed, dict):
                for box, key in toggles:
                    parsed[key] = bool(box.isChecked())
            try:
                text_out = json.dumps(parsed, indent=4)
                target_path.write_text(text_out)
                # Keep a copy outside app/ so Start_Diffra_Demo's git reset + configure
                # does not wipe setup edits on the next launch.
                if target_path.parent.name == "setups":
                    self._mirror_setup_to_overrides(target_path, text_out)
            except Exception as write_e:
                QMessageBox.critical(self, "Error", f"Cannot write config:\n{write_e}")
                return
            # Recompute full config if we edited a setup file; else simple assign
            if (
                target_path.name.endswith(".json")
                and target_path.parent.name == "setups"
            ):
                # Reload merged config (global + setup)
                self.config = self.load_config()
            else:
                self.config = parsed
            self.update_dev_visuals()
            map_win = getattr(self, "transmission_map_window", None)
            refresh = getattr(map_win, "_refresh_rotation_direction_ui", None)
            if callable(refresh):
                refresh()
            QMessageBox.information(self, "Config Saved", "Configuration reloaded.")
            dlg.accept()

        buttons.accepted.connect(on_save)
        buttons.rejected.connect(dlg.reject)

        dlg.resize(600, 400)
        dlg.exec_()

    def _install_root(self):
        # .../app/src/difra/gui/views -> Ulster_Copper_2 is parents[5]
        return Path(__file__).resolve().parents[5]

    def _setup_overrides_dir(self):
        return self._install_root() / "local_overrides" / "config" / "setups"

    def _restore_setups_from_overrides(self):
        """Copy kept setups over the ones regenerated by Start_Diffra_Demo."""
        src_dir = self._setup_overrides_dir()
        if not src_dir.is_dir() or not self._setups_dir.is_dir():
            return
        for path in src_dir.glob("*.json"):
            try:
                dest = self._setups_dir / path.name
                dest.write_text(path.read_text())
                logger.info("Restored setup %s from local_overrides", path.name)
            except Exception:
                logger.warning("Could not restore setup %s", path.name, exc_info=True)

    def _mirror_setup_to_overrides(self, setup_path, text):
        """Write setups/<name>.json under local_overrides (survives Update_Diffra)."""
        try:
            dest_dir = self._setup_overrides_dir()
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / setup_path.name).write_text(text)
            logger.info("Mirrored setup to %s", dest_dir / setup_path.name)
        except Exception:
            logger.warning("Could not mirror setup to local_overrides", exc_info=True)

    def edit_global_settings(self):
        """
        Open a JSON editor for the global.json file, save and reload config.
        """
        target_path = self._global_path
        try:
            text = target_path.read_text()
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Cannot open global settings:\n{e}")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("Edit Global Settings - global.json")
        layout = QVBoxLayout(dlg)

        editor = QPlainTextEdit(dlg)
        editor.setPlainText(text)
        layout.addWidget(editor)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel, dlg)
        layout.addWidget(buttons)

        def on_save():
            new_text = editor.toPlainText()
            try:
                parsed = json.loads(new_text)
            except Exception as parse_e:
                QMessageBox.warning(dlg, "JSON Error", f"Invalid JSON:\n{parse_e}")
                return
            try:
                target_path.write_text(json.dumps(parsed, indent=4))
            except Exception as write_e:
                QMessageBox.critical(self, "Error", f"Cannot write global settings:\n{write_e}")
                return
            # Reload merged config (global + current setup)
            self.config = self.load_config()
            self.update_dev_visuals()
            QMessageBox.information(self, "Settings Saved", "Global settings reloaded.")
            dlg.accept()

        buttons.accepted.connect(on_save)
        buttons.rejected.connect(dlg.reject)

        dlg.resize(600, 400)
        dlg.exec_()

    def open_readme(self):
        """Open README.md file with system default application."""
        readme_path = (
            Path(__file__).resolve().parent.parent.parent / "README.md"
        )
        if not readme_path.exists():
            QMessageBox.warning(
                self,
                "README Not Found",
                f"README file not found at:\n{readme_path}"
            )
            return
        
        try:
            import subprocess
            import sys
            
            if sys.platform == 'darwin':  # macOS
                subprocess.Popen(['open', str(readme_path)])
            elif sys.platform == 'win32':  # Windows
                subprocess.Popen(['start', str(readme_path)], shell=True)
            else:  # Linux
                subprocess.Popen(['xdg-open', str(readme_path)])
            logger.info("Opened README", path=str(readme_path))
        except Exception as e:
            QMessageBox.warning(
                self,
                "Error Opening README",
                f"Could not open README file:\n{e}\n\nPath: {readme_path}"
            )
            logger.error("Failed to open README", error=str(e), path=str(readme_path))

    def _prompt_for_setup(self):
        """Prompt user to choose a setup JSON from the setups directory.
        Returns (setup_name, setup_path).
        """
        try:
            from PyQt5.QtWidgets import (
                QDialog,
                QLabel,
                QListWidget,
                QPushButton,
                QVBoxLayout,
            )
        except Exception:
            return None, None

        dlg = QDialog(self)
        dlg.setWindowTitle("Select Experimental Setup")
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel("Choose an experimental setup:"))
        lst = QListWidget(dlg)
        setup_files = sorted([p for p in self._setups_dir.glob("*.json")])
        for p in setup_files:
            lst.addItem(p.stem)
        if not setup_files:
            layout.addWidget(QLabel("No setups found under resources/config/setups/"))
        layout.addWidget(lst)
        ok = QPushButton("OK", dlg)
        ok.clicked.connect(dlg.accept)
        layout.addWidget(ok)
        dlg.resize(380, 300)
        if dlg.exec_() == QDialog.Accepted and lst.currentItem():
            name = lst.currentItem().text()
            path = (self._setups_dir / f"{name}.json").resolve()
            return name, path if path.exists() else (name, None)
        return None, None

    @staticmethod
    def _dev_banner_style(lit: bool) -> str:
        background = "#d50000" if lit else "#6e0000"
        border = "#fff176" if lit else "#b71c1c"
        color = "#ffffff" if lit else "#ffb3b3"
        return f"""
            QLabel#DevModeWarningBanner {{
                background-color: {background};
                color: {color};
                border: 3px solid {border};
                font-size: 20px;
                font-weight: 900;
                padding: 8px 10px;
            }}
        """

    def _ensure_dev_mode_banner(self):
        if hasattr(self, "dev_mode_banner"):
            return self.dev_mode_banner

        layout = getattr(self, "main_layout", None)
        if layout is None:
            return None

        banner = QLabel("!! DEVELOPMENT !!", self)
        banner.setObjectName("DevModeWarningBanner")
        banner.setAlignment(Qt.AlignCenter)
        banner.setMinimumHeight(42)
        banner.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        banner.setToolTip("Development mode is enabled.")
        banner.setVisible(False)
        banner.setStyleSheet(self._dev_banner_style(True))
        layout.insertWidget(0, banner)
        self.dev_mode_banner = banner
        return banner

    def _blink_dev_mode_banner(self):
        if not self._dev_banner_active:
            return
        banner = getattr(self, "dev_mode_banner", None)
        if banner is None:
            return
        self._dev_banner_lit = not self._dev_banner_lit
        banner.setStyleSheet(self._dev_banner_style(self._dev_banner_lit))

    def _set_dev_mode_banner_active(self, is_dev: bool):
        banner = self._ensure_dev_mode_banner()
        self._dev_banner_active = bool(is_dev)
        if banner is None:
            return

        banner.setVisible(bool(is_dev))
        if is_dev:
            self._dev_banner_lit = True
            banner.setStyleSheet(self._dev_banner_style(True))
            if not self._dev_banner_timer.isActive():
                self._dev_banner_timer.start()
        else:
            if self._dev_banner_timer.isActive():
                self._dev_banner_timer.stop()

    def update_dev_visuals(self):
        """
        Gray background + "[DEMO]" and a blinking DEV banner when DEV=True.
        """
        base_title = "EosDX Scanning Software"
        is_dev = self.config.get("DEV", False)
        try:
            from difra.gui.main_window_ext.technical.operator_mode import operator_mode
            operator = operator_mode()
        except Exception:
            operator = False
        if operator:
            base_title = "EosDX Scanning Software — Operator"
            self.setWindowTitle(f"{base_title} [DEMO]" if is_dev else base_title)
            if hasattr(self, "toggle_dev_act"):
                self.toggle_dev_act.setText(
                    "Switch to Production" if is_dev else "Switch to Demo"
                )
            try:
                from difra.gui.main_window_ext.technical.operator_style import apply_operator_chrome
                apply_operator_chrome(self)
            except Exception:
                pass
            self._set_dev_mode_banner_active(is_dev)
            return
        if is_dev:
            self.setStyleSheet("background-color: lightgray;")
            self.setWindowTitle(f"{base_title} [DEMO]")
            if hasattr(self, "toggle_dev_act"):
                self.toggle_dev_act.setText("Switch to Production")
        else:
            self.setStyleSheet("")
            self.setWindowTitle(base_title)
            if hasattr(self, "toggle_dev_act"):
                self.toggle_dev_act.setText("Switch to Demo")
        self._set_dev_mode_banner_active(is_dev)

    def toggle_dev_mode(self):
        """
        Flip DEV flag in the global config if present (fallback to active file).
        """
        new_dev = not self.config.get("DEV", False)
        self.config["DEV"] = new_dev
        target = (
            self._global_path
            if self._global_path.exists()
            else getattr(self, "_active_config_path", self._legacy_main_path)
        )
        try:
            data = json.loads(target.read_text()) if target.exists() else {}
            data["DEV"] = new_dev
            target.write_text(json.dumps(data, indent=4))
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Cannot write config file:\n{e}")
            return
        self.update_dev_visuals()
        if hasattr(self, "on_config_mode_changed"):
            try:
                self.on_config_mode_changed(new_dev)
            except Exception as exc:
                logger.warning("Failed to apply mode switch updates", error=str(exc))
