"""Session Management Mixin for DIFRA Main Window.

Integrates SessionManager for HDF5 container-based data storage.
"""

import logging
import json
from pathlib import Path

from difra.gui.qt_compat import (
    QAction,
    QDialog,
    QFileDialog,
    QMessageBox,
)

from difra.gui.container_api import (
    get_container_manager,
    get_schema,
    get_writer,
)
from difra.gui.main_window_ext.new_session_dialog import NewSessionDialog
from difra.gui.main_window_ext import session_flow_actions
from difra.gui.session_manager import SessionManager
from difra.gui.operator_manager import OperatorManager, OperatorSelectionDialog
from difra.gui.main_window_ext.session_container_edit_mixin import (
    SessionContainerEditMixin,
    _verify_container_information_edit_password as _verify_container_information_edit_password,
)
from difra.gui.main_window_ext.session_runtime_state_mixin import (
    SessionRuntimeStateMixin,
)

logger = logging.getLogger(__name__)

from difra.gui.main_window_ext.session_workspace_mixin import SessionWorkspaceMixin
from difra.gui.main_window_ext.session_flow_mixin import SessionFlowMixin


class SessionMixin(
    SessionWorkspaceMixin,
    SessionFlowMixin,
    SessionContainerEditMixin,
    SessionRuntimeStateMixin,
):
    """Mixin for session management functionality."""

    @staticmethod
    def _decode_attr(value):
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return value

    def _append_compact_log(self, category: str, message: str):
        payload = f"[{category}] {message}"
        try:
            if hasattr(self, "_append_measurement_log"):
                self._append_measurement_log(payload)
        except Exception as exc:
            logger.debug(
                "Failed to append compact UI log category=%s message=%s error=%s",
                category,
                message,
                exc,
                exc_info=True,
            )
        try:
            append_runtime = getattr(
                self,
                "_append_runtime_log_to_active_technical_container",
                None,
            )
            if callable(append_runtime):
                append_runtime(
                    payload,
                    channel=str(category or "").strip().upper(),
                    source="session_mixin",
                )
        except Exception as exc:
            logger.debug(
                "Failed to append compact technical-container log category=%s message=%s error=%s",
                category,
                message,
                exc,
                exc_info=True,
            )

    def _append_session_log(self, message: str):
        self._append_compact_log("SESSION", message)

    def _append_technical_log(self, message: str):
        self._append_compact_log("TECH", message)

    def init_session_manager(self):
        """Initialize SessionManager and add UI actions."""
        logger.info("Initializing SessionManager")
        self._append_session_log("Initializing session manager")
        
        # Initialize operator manager first
        self.operator_manager = OperatorManager()
        
        # Show operator selection dialog on startup
        self.show_operator_selection_dialog()
        
        # Create SessionManager instance with config (including operator)
        config = self.config if hasattr(self, 'config') else {}
        
        # Add current operator to config
        if self.operator_manager.get_current_operator_id():
            config['operator_id'] = self.operator_manager.get_current_operator_id()
        
        self.session_manager = SessionManager(config=config)
        
        # Add session menu actions
        self.add_session_menu_actions()
        
        logger.info("SessionManager initialized")
        self._append_session_log("Session manager ready")
    
    def add_session_menu_actions(self):
        """Add session-related actions to File menu."""
        # Get or create File menu
        menu_bar = self.menuBar()
        file_menu = None
        
        for action in menu_bar.actions():
            if action.text() == "File":
                file_menu = action.menu()
                break
        
        if not file_menu:
            file_menu = menu_bar.addMenu("File")
        
        # Add separator
        file_menu.addSeparator()
        
        # New Technical Container action
        new_technical_action = QAction("Create New Technical Container...", self)
        new_technical_action.triggered.connect(self.on_new_technical_container)
        new_technical_action.setStatusTip("Create or reuse the technical container for the current distances")
        file_menu.addAction(new_technical_action)

        # New Session action
        new_session_action = QAction("Create New Session Container...", self)
        new_session_action.triggered.connect(self.on_new_session)
        new_session_action.setStatusTip("Create a new measurement session container")
        file_menu.addAction(new_session_action)

        edit_container_info_action = QAction("Edit Container Information...", self)
        edit_container_info_action.triggered.connect(
            self.on_edit_session_container_information
        )
        edit_container_info_action.setStatusTip(
            "Correct active session Specimen ID, Project, Study/Group, Matador IDs, or Operator"
        )
        file_menu.addAction(edit_container_info_action)
        
        # Close Session action
        close_session_action = QAction("Close && Archive Session", self)
        close_session_action.triggered.connect(self.on_close_session)
        close_session_action.setStatusTip(
            "Close the current session and move it to archive as UNSENT"
        )
        file_menu.addAction(close_session_action)
        
        # Session Info action
        session_info_action = QAction("Session Info", self)
        session_info_action.triggered.connect(self.on_session_info)
        session_info_action.setStatusTip("Show current session information")
        file_menu.addAction(session_info_action)
        
        # Add separator
        file_menu.addSeparator()
        
        # Restore/Open Session action
        restore_session_action = QAction("Open Existing Session...", self)
        restore_session_action.triggered.connect(self.on_restore_session)
        restore_session_action.setStatusTip("Open an existing session container for analysis")
        file_menu.addAction(restore_session_action)

        import_workspace_action = QAction("Import Workspace From Session...", self)
        import_workspace_action.triggered.connect(self.on_import_workspace_from_session)
        import_workspace_action.setStatusTip(
            "Load sample image, zones, and points from another session container into the current workspace"
        )
        file_menu.addAction(import_workspace_action)
        
        logger.debug("Session menu actions added")
    
    def show_operator_selection_dialog(self):
        """Show operator selection dialog on startup."""
        dialog = OperatorSelectionDialog(self.operator_manager, self)
        
        if dialog.exec_() == QDialog.Accepted:
            operator_id = dialog.get_selected_operator_id()
            logger.info(f"Operator selected: {operator_id}")
            self._ensure_daily_report_email_password_after_operator_selection()
        else:
            # User cancelled - use default or show warning
            logger.warning("Operator selection cancelled")
            QMessageBox.warning(
                self,
                "No Operator Selected",
                "No operator selected. Using default operator.\n\n"
                "You can change this later from File → Operator Settings...",
            )

    def _ensure_daily_report_email_password_after_operator_selection(self):
        try:
            from difra.gui.daily_valid_container_reporter import (
                ensure_daily_report_email_password_configured_gui,
            )

            result = ensure_daily_report_email_password_configured_gui(
                parent=self,
                config=self.config if hasattr(self, "config") else None,
            )
        except SystemExit:
            raise
        except Exception as exc:
            logger.warning(
                "Daily report email password setup failed: %s",
                exc,
                exc_info=True,
            )
            return

        if result.get("ok"):
            logger.info("Daily report email password setup: %s", result.get("message"))
            return

        logger.info("Daily report email password setup cancelled: %s", result.get("message"))
        if result.get("required"):
            raise SystemExit(0)

    def on_new_session(self):
        """Handle New Session action."""
        self._append_session_log("New session requested")
        # Check if session already active
        if self.session_manager.is_session_active() and not SessionMixin._can_replace_active_session_for_new_session(
            self
        ):
            QMessageBox.warning(
                self,
                "Session Already Open",
                "A session container is already open.\n\n"
                f"Specimen ID: {self.session_manager.sample_id}\n"
                f"Container: {Path(self.session_manager.session_path).name}\n\n"
                "Close and archive the current session from the Session controls before creating a new one.",
            )
            self._append_session_log("New session blocked: active session is still open")
            return
        if self.session_manager.is_session_active():
            self._append_session_log(
                "Archived locked session is open read-only; allowing new session creation"
            )

        # Show dialog to get session parameters
        dialog = NewSessionDialog(
            self.operator_manager,
            self,
            default_distance=self._default_session_distance_cm(),
        )
        
        if dialog.exec_() == QDialog.Accepted:
            params = dialog.get_parameters()
            
            # Get session folder from config or file dialog
            session_folder = self.get_session_folder()
            if not session_folder:
                return
            
            try:
                # Create session with schema-driven parameters
                # All attributes come from params dict or SessionManager defaults
                session_id, session_path = self.session_manager.create_session(
                    folder=session_folder,
                    distance_cm=params['distance_cm'],
                    technical_container_path=getattr(
                        self, "_active_technical_container_path", None
                    ),
                    sample_id=params['sample_id'],
                    operator_id=params.get('operator_id'),
                    # Any other schema attributes can be passed from params
                    **{k: v for k, v in params.items() if k not in ['sample_id', 'operator_id', 'distance_cm']},
                )

                session_flow_actions.clear_session_workspace(self)

                attached_image_source = None
                try:
                    attached_image_source = session_flow_actions.prompt_and_attach_sample_image(
                        self
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to attach sample image after manual session creation: %s",
                        exc,
                        exc_info=True,
                    )
                    QMessageBox.warning(
                        self,
                        "Sample Image Not Loaded",
                        "Session was created, but the selected sample image could not be loaded.\n\n"
                        f"{exc}",
                    )
                
                QMessageBox.information(
                    self,
                    "Session Created",
                    f"Session created successfully!\n\n"
                    f"Specimen ID: {params['sample_id']}\n"
                    f"Study: {params.get('study_name', 'UNSPECIFIED')}\n"
                    f"Container: {session_path.name}\n"
                    f"Workspace source: "
                    f"{attached_image_source if attached_image_source else 'not loaded'}",
                )
                
                logger.info(
                    f"Created new session: {session_id} for sample {params['sample_id']}"
                )
                self._append_session_log(
                    f"Created session {session_path.name} for sample {params['sample_id']}"
                )
                
                # Update UI
                self.update_session_status()
                
            except Exception as e:
                QMessageBox.critical(
                    self,
                    "Session Creation Failed",
                    f"Failed to create session:\n\n{str(e)}",
                )
                logger.error(f"Failed to create session: {e}", exc_info=True)
                self._append_session_log(f"Session creation failed: {type(e).__name__}")

    def on_new_technical_container(self):
        """Handle Create New Technical Container action."""
        self._append_technical_log("New technical container requested")

        if not hasattr(self, "_create_new_active_technical_container"):
            QMessageBox.warning(
                self,
                "Technical Container",
                "Technical container workflow is not available in this build.",
            )
            return

        try:
            technical_path = self._create_new_active_technical_container(clear_table=True)
            if technical_path is None:
                return

            QMessageBox.information(
                self,
                "Technical Container Ready",
                f"Technical container ready:\n{Path(technical_path).name}\n\n"
                "The next dialogs collect Dark, Empty, Background, and AgBh.",
            )
            try:
                from difra.gui.main_window_ext.technical.technical_collection_wizard import (
                    run_technical_collection_wizard,
                )

                run_technical_collection_wizard(self)
            except Exception as wizard_exc:
                logger.error(
                    "Technical container was created but guided collection failed: %s",
                    wizard_exc,
                    exc_info=True,
                )
                QMessageBox.warning(
                    self,
                    "Technical measurements",
                    "The container was created, but the measurement dialogs could not start:\n\n"
                    f"{wizard_exc}",
                )
        except Exception as exc:
            logger.error(
                "Failed to create technical container from session action: %s",
                exc,
                exc_info=True,
            )
            QMessageBox.critical(
                self,
                "Technical Container Failed",
                f"Failed to prepare technical container:\n\n{exc}",
            )
            self._append_technical_log(
                f"Technical container preparation failed: {type(exc).__name__}"
            )
    
    def on_close_session(self):
        """Handle Close Session action."""
        if not self.session_manager.is_session_active():
            QMessageBox.information(
                self,
                "No Active Session",
                "No session is currently active.",
            )
            return

        container_path = Path(self.session_manager.session_path)
        reply = QMessageBox.question(
            self,
            "Close And Archive Session?",
            (
                f"Close and archive session '{self.session_manager.sample_id}'?\n\n"
                "Complete containers will be archived as UNSENT.\n"
                "Incomplete containers will be archived as NOT_COMPLETE and blocked from Matador send."
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )

        if reply != QMessageBox.Yes:
            return

        archive_handler = getattr(self, "_archive_sessions", None)
        if callable(archive_handler):
            archive_handler([container_path])
            return

        closed_sample = self.session_manager.sample_id
        self.session_manager.close_session()
        QMessageBox.information(
            self,
            "Session Closed",
            "Session closed successfully.",
        )
        logger.info("Session closed by user")
        self._append_session_log(f"Closed session for sample {closed_sample}")

        # Update UI
        self.update_session_status()
    
    def on_session_info(self):
        """Handle Session Info action."""
        info = self.session_manager.get_session_info()
        
        if not info['active']:
            QMessageBox.information(
                self,
                "No Active Session",
                "No session is currently active.\n\n"
                "Create a new session from File → New Session...",
            )
            return
        
        # Build info message
        msg = f"Specimen ID: {info['sample_id']}\n"
        msg += f"Study: {info.get('study_name', 'UNSPECIFIED')}\n"
        msg += f"Project: {info.get('project_id', info.get('study_name', 'UNSPECIFIED'))}\n"
        msg += f"Session ID: {info['session_id']}\n"
        msg += f"Operator: {info['operator_id']}\n"
        msg += f"Machine: {info['machine_name']}\n"
        msg += f"Beam Energy: {info['beam_energy_kev']} keV\n\n"
        msg += f"Container: {Path(info['session_path']).name}\n\n"
        msg += f"Transfer Status: {str(info.get('transfer_status', 'unsent')).upper()}\n\n"
        msg += f"Session State: {str(info.get('session_state', 'draft'))}\n\n"
        msg += "Attenuation Status:\n"
        msg += f"  I₀ recorded: {'✓' if info['i0_recorded'] else '✗'}\n"
        msg += f"  I recorded: {'✓' if info['i_recorded'] else '✗'}\n"
        msg += f"  Complete: {'✓' if info['attenuation_complete'] else '✗'}\n"
        
        QMessageBox.information(
            self,
            "Session Information",
            msg,
        )
    
    def get_session_folder(self) -> Path:
        """Get session (measurements) folder from config.
        
        Reads measurements_folder from global.json config.
        The Zone Measurements panel may override this before a session starts.
        Once a session container exists, the measurements path is locked to that container's folder.
        
        Returns:
            Path to measurements folder from config
        """
        # Get measurements folder from config
        if hasattr(self, 'config') and self.config:
            # Try measurements_folder first (preferred)
            folder = self.config.get('measurements_folder')
            if folder:
                folder_path = Path(folder)
                folder_path.mkdir(parents=True, exist_ok=True)
                logger.info(f"Using measurements folder from config: {folder_path}")
                return folder_path
            
            # Fallback to session_folder for backward compatibility
            folder = self.config.get('session_folder')
            if folder:
                folder_path = Path(folder)
                folder_path.mkdir(parents=True, exist_ok=True)
                logger.info(f"Using session folder from config: {folder_path}")
                return folder_path
        
        # No config - use default under difra_base_folder
        if hasattr(self, 'config') and self.config:
            base = self.config.get('difra_base_folder')
            if base:
                folder_path = Path(base) / 'measurements'
                folder_path.mkdir(parents=True, exist_ok=True)
                logger.info(f"Using default measurements folder: {folder_path}")
                return folder_path
        
        # Last resort: use home directory
        folder_path = Path.home() / 'difra_measurements'
        folder_path.mkdir(parents=True, exist_ok=True)
        logger.warning(f"No config found, using fallback: {folder_path}")
        return folder_path
    
    def update_session_status(self):
        """Update UI to reflect current session status."""
        info = self.session_manager.get_session_info()
        self._refresh_measurement_output_folder_lock()
        
        # Update window title
        if info['active']:
            self.setWindowTitle(f"DIFRA - {info['sample_id']}")
        else:
            self.setWindowTitle("DIFRA")
        
        # Update status bar if present
        if hasattr(self, 'statusBar'):
            if info['active']:
                status_msg = f"Session: {info['sample_id']} [{str(info.get('transfer_status', 'unsent')).upper()}]"
                if info['attenuation_complete']:
                    status_msg += " | Attenuation: Complete"
                elif info['i0_recorded']:
                    status_msg += " | Attenuation: I₀ recorded"
                self.statusBar().showMessage(status_msg)
            else:
                self.statusBar().showMessage("No active session")
        
        # Update Zone Measurements panel Sample ID if present
        if hasattr(self, 'fileNameLineEdit'):
            if info['active']:
                self.fileNameLineEdit.setText(info['sample_id'])
                # Update lock indicator
                if hasattr(self, 'sampleIdLockLabel'):
                    is_locked = info.get('is_locked', False)
                    if is_locked:
                        self.sampleIdLockLabel.setText("🔒 Locked")
                        self.sampleIdLockLabel.setStyleSheet("color: #d32f2f; font-size: 9px;")
                    else:
                        self.sampleIdLockLabel.setText("")
            else:
                self.fileNameLineEdit.setText("")
                if hasattr(self, 'sampleIdLockLabel'):
                    self.sampleIdLockLabel.setText("")
        
        # Update Session tab if present
        if hasattr(self, '_update_session_tab_info'):
            self._update_session_tab_info()

    def on_technical_container_loaded(self, technical_path: str, is_locked: bool = False):
        """Optionally update embedded technical data in active unlocked session."""
        if not hasattr(self, "session_manager"):
            return
        if not self.session_manager.is_session_active():
            return

        if self.session_manager.is_locked():
            QMessageBox.information(
                self,
                "Session Locked",
                "Active session is locked. Technical data cannot be updated.",
            )
            self._append_technical_log("Technical update skipped: active session is locked")
            return

        reply = QMessageBox.question(
            self,
            "Update Session Technical Data?",
            f"Technical container loaded:\n{Path(technical_path).name}\n\n"
            "Do you want to replace embedded technical data in the active session?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            self._append_technical_log("Technical update cancelled by user")
            return

        try:
            self.session_manager.replace_technical_container(Path(technical_path))
            status = "locked" if is_locked else "unlocked"
            QMessageBox.information(
                self,
                "Technical Updated",
                f"Session technical data updated from {status} container:\n"
                f"{Path(technical_path).name}",
            )
            logger.info(
                "Updated session technical data from loaded container: "
                f"session={self.session_manager.session_path} technical={technical_path}"
            )
            self._append_technical_log(
                f"Session updated from technical container: {Path(technical_path).name} ({status})"
            )
        except Exception as e:
            QMessageBox.critical(
                self,
                "Technical Update Failed",
                f"Failed to update session technical data:\n\n{e}",
            )
            logger.error(
                f"Failed technical update from loaded container: {e}",
                exc_info=True,
            )
            self._append_technical_log(
                f"Technical update failed: {type(e).__name__}"
            )
