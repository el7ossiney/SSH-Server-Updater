"""Modern modal dialogs package."""

from ssh_updater.ui.dialogs.common import DEFAULT_GROUPS
from ssh_updater.ui.dialogs.docker_dialog import DockerDialog
from ssh_updater.ui.dialogs.file_transfer_dialog import FileTransferDialog
from ssh_updater.ui.dialogs.groups_dialog import ManageGroupsDialog
from ssh_updater.ui.dialogs.import_dialog import ImportSshConfigDialog
from ssh_updater.ui.dialogs.schedule_dialog import ScheduleDialog
from ssh_updater.ui.dialogs.security_audit_dialog import SecurityAuditDialog
from ssh_updater.ui.dialogs.server_dialog import ServerDialog, ServerFormResult
from ssh_updater.ui.dialogs.services_dialog import ServicesDialog
from ssh_updater.ui.dialogs.settings_dialog import SettingsDialog

__all__ = [
    "DEFAULT_GROUPS",
    "DockerDialog",
    "FileTransferDialog",
    "ImportSshConfigDialog",
    "ManageGroupsDialog",
    "ScheduleDialog",
    "SecurityAuditDialog",
    "ServerDialog",
    "ServerFormResult",
    "ServicesDialog",
    "SettingsDialog",
]
