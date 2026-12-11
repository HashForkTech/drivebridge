"""GTK desktop controls for the Google Drive mount and offline copies."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import time_ns
from typing import TYPE_CHECKING

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk, Pango

from .setup import PERSONAL_SETUP_URL, DesktopCredentials, find_setup_downloads, read_desktop_credentials

if TYPE_CHECKING:
    from .controller import Controller, Entry, Status


APP_ID = "io.github.drivebridge.App"


def label(text: str = "", *, style: str | None = None) -> Gtk.Label:
    widget = Gtk.Label(label=text, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
    if style:
        widget.add_css_class(style)
    return widget


def action(text: str, handler, *, style: str | None = None) -> Gtk.Button:
    button = Gtk.Button(label=text)
    button.connect("clicked", handler)
    if style:
        button.add_css_class(style)
    return button


def content_box() -> Gtk.Box:
    return Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL,
        spacing=12,
        margin_top=18,
        margin_bottom=18,
        margin_start=18,
        margin_end=18,
    )


class Tasks:
    """Run blocking controller operations away from GTK's main loop."""

    def __init__(self) -> None:
        self.executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="drivebridge")

    def submit(self, operation, success, failure) -> None:
        def complete(future) -> None:
            try:
                result = future.result()
            except Exception as error:
                GLib.idle_add(failure, str(error) or type(error).__name__)
            else:
                GLib.idle_add(success, result)

        self.executor.submit(operation).add_done_callback(complete)

    def shutdown(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)


class DriveWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, controller: Controller, tasks: Tasks) -> None:
        super().__init__(application=app, title="Drive Bridge", default_width=520)
        self.controller = controller
        self.tasks = tasks
        self.status: Status | None = None
        self.selection: SelectionWindow | None = None
        self.closed = False
        self.refreshing = False
        self.busy = False
        self.status_generation = 0
        self.choosing_credentials = False
        self.credentials: DesktopCredentials | None = None
        self.setup_started_ns: int | None = None
        self.checking_downloads = False
        self.multiple_downloads = False
        downloads = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
        self.downloads = Path(downloads) if downloads and Path(downloads) != Path.home() else Path.home() / "Downloads"
        self.set_titlebar(Gtk.HeaderBar())
        self.connect("close-request", self.on_close)

        box = content_box()
        self.set_child(box)

        box.append(label("Google Drive", style="title-2"))
        self.mount_status = label("Checking connection…")
        box.append(self.mount_status)
        self.mount_path = label(str(self.controller.mount_path), style="dim-label")
        box.append(self.mount_path)
        buttons = Gtk.Box(spacing=6)
        self.connection_button = action("Connect", self.toggle_connection, style="suggested-action")
        self.connection_button.set_sensitive(False)
        self.open_drive = action("Open Drive", lambda _button: self.open_folder(self.controller.mount_path))
        self.open_drive.set_sensitive(False)
        self.sign_in_again = action(
            "Sign in again",
            lambda _button: self.perform(self.controller.reauthorize, "Finish Google sign-in in your browser."),
        )
        self.sign_in_again.set_visible(False)
        for button in (self.connection_button, self.open_drive, self.sign_in_again):
            buttons.append(button)
        box.append(buttons)

        setup_buttons = Gtk.Box(spacing=6)
        self.use_credentials = action("Use a credentials file…", self.choose_credentials)
        self.open_api_settings = action("Open Drive API settings", self.open_drive_api)
        self.open_api_settings.set_visible(False)
        setup_buttons.append(self.use_credentials)
        setup_buttons.append(self.open_api_settings)
        setup_buttons.set_visible(False)
        self.setup_buttons = setup_buttons
        box.append(setup_buttons)

        startup = Gtk.Box(spacing=12)
        startup_label = label("Start at login")
        startup_label.set_hexpand(True)
        startup.append(startup_label)
        self.autostart = Gtk.Switch(valign=Gtk.Align.CENTER, sensitive=False)
        self.autostart.update_property([Gtk.AccessibleProperty.LABEL], ["Start at login"])
        self.autostart.connect("state-set", self.change_autostart)
        startup.append(self.autostart)
        box.append(startup)
        box.append(Gtk.Separator())

        box.append(label("Available offline", style="title-2"))
        box.append(label(
            "Downloaded items are editable in the Offline folder. Changes upload when you reconnect. "
            "If a selected file still exists in Drive, deleting its local copy downloads it again."
        ))
        offline_buttons = Gtk.Box(spacing=6)
        self.pick_items = action("Choose files and folders", self.choose_pins)
        self.pick_items.set_sensitive(False)
        self.open_offline = action("Open Offline", lambda _button: self.open_folder(self.controller.offline_path))
        self.open_offline.set_sensitive(self.controller.offline_path.is_dir())
        self.sync_offline = action("Sync now", lambda _button: self.perform(self.controller.sync_offline, "Requesting sync…"))
        self.sync_offline.set_sensitive(False)
        for button in (self.pick_items, self.open_offline, self.sync_offline):
            offline_buttons.append(button)
        box.append(offline_buttons)
        self.offline_status = label(style="dim-label")
        box.append(self.offline_status)
        self.notice = label()
        self.notice.set_selectable(True)
        self.notice.set_visible(False)
        box.append(self.notice)

        self.refresh()
        self.poll_source = GLib.timeout_add_seconds(4, self.refresh)

    def on_close(self, _window: Gtk.Window) -> bool:
        self.closed = True
        GLib.source_remove(self.poll_source)
        return False

    def show_notice(self, message: str | None) -> None:
        self.notice.set_text(message or "")
        self.notice.set_visible(bool(message))

    def refresh(self) -> bool:
        if self.closed:
            return GLib.SOURCE_REMOVE
        self.check_setup_downloads()
        if not self.busy and not self.refreshing:
            self.refreshing = True
            generation = self.status_generation
            self.tasks.submit(
                self.controller.status,
                lambda status: self.apply_status(status, generation),
                lambda error: self.status_failed(error, generation),
            )
        return GLib.SOURCE_CONTINUE

    def status_failed(self, error: str, generation: int) -> None:
        self.refreshing = False
        if generation != self.status_generation:
            self.refresh()
        elif not self.closed:
            self.mount_status.set_text(f"Connection status unavailable. {error}")

    def apply_status(self, status: Status, generation: int) -> None:
        self.refreshing = False
        if self.closed:
            return
        if generation != self.status_generation:
            self.refresh()
            return
        self.status = status
        if status.authorized:
            self.credentials = None
            self.setup_started_ns = None
        self.update_controls()
        if status.connected:
            text = "Connected"
            if status.pending_uploads == 0:
                text += " · No uploads pending"
            elif status.pending_uploads == 1:
                text += " · 1 upload pending"
            elif status.pending_uploads is not None:
                text += f" · {status.pending_uploads} uploads pending"
        elif status.authorized:
            text = "Disconnected"
        else:
            text = self.setup_description()
        if status.message:
            text += f"\n{status.message}"
        self.mount_status.set_text(text)
        self.offline_status.set_text(status.offline_message or str(self.controller.offline_path))

    def update_controls(self) -> None:
        ready = self.status is not None and not self.busy and not self.choosing_credentials
        connected = bool(self.status and self.status.connected)
        authorized = bool(self.status and self.status.authorized)
        connection_label = "Disconnect" if connected else "Connect"
        if not authorized and self.credentials is not None:
            connection_label = "Sign in to Google Drive"
        elif not authorized and self.setup_started_ns is not None:
            connection_label = "Open Google setup again"
        self.connection_button.set_label(connection_label)
        self.connection_button.set_sensitive(ready)
        self.open_drive.set_sensitive(ready and connected)
        self.sign_in_again.set_visible(authorized)
        self.sign_in_again.set_sensitive(ready and authorized)
        self.setup_buttons.set_visible(self.status is not None and not authorized)
        self.use_credentials.set_sensitive(ready and not authorized)
        self.open_api_settings.set_visible(self.credentials is not None)
        self.open_api_settings.set_sensitive(ready)
        self.autostart.set_sensitive(ready and authorized)
        if self.status:
            self.autostart.handler_block_by_func(self.change_autostart)
            self.autostart.set_active(self.status.autostart)
            self.autostart.handler_unblock_by_func(self.change_autostart)
        self.pick_items.set_sensitive(ready and authorized)
        self.open_offline.set_sensitive(self.controller.offline_path.is_dir())
        self.sync_offline.set_sensitive(ready and authorized)

    def perform(self, operation, message: str) -> None:
        self.status_generation += 1
        self.busy = True
        self.update_controls()
        self.show_notice(message)
        self.tasks.submit(operation, lambda _result: self.operation_done(), self.operation_done)

    def operation_done(self, error: str | None = None) -> None:
        if self.closed:
            return
        self.busy = False
        self.show_notice(error)
        self.update_controls()
        self.refresh()

    def toggle_connection(self, _button: Gtk.Button) -> None:
        if not self.status:
            return
        if self.status.connected:
            self.perform(self.controller.disconnect, "Disconnecting…")
        elif self.status.authorized:
            self.perform(self.controller.connect, "Connecting…")
        elif self.credentials is not None:
            credentials = self.credentials
            self.perform(lambda: self.controller.connect(credentials), "Finish Google sign-in in your browser.")
        else:
            if self.setup_started_ns is None:
                self.setup_started_ns = time_ns()
            self.show_notice(None)
            self.update_setup()
            self.open_uri(PERSONAL_SETUP_URL)

    def setup_description(self) -> str:
        if self.credentials is not None:
            return (
                "Credentials are ready. In Drive API settings, choose Enable if shown. "
                "Then sign in with the same Google account."
            )
        if self.multiple_downloads:
            return "Several new credentials files were found. Choose the file for your Drive project."
        if self.setup_started_ns is not None:
            return (
                "On Google’s site, create or choose a Personal project and create a Desktop app client. "
                "Accept Google’s policy and download the JSON to Downloads."
            )
        return "Connect your Google account to open Drive in Ubuntu Files."

    def update_setup(self) -> None:
        self.update_controls()
        if self.status and not self.status.authorized:
            self.mount_status.set_text(self.setup_description())

    def check_setup_downloads(self) -> None:
        started = self.setup_started_ns
        if started is None or self.checking_downloads or self.choosing_credentials or self.busy:
            return
        self.checking_downloads = True
        self.tasks.submit(
            lambda: find_setup_downloads(self.downloads, started),
            lambda matches: self.setup_downloads_found(started, matches),
            self.setup_downloads_failed,
        )

    def setup_downloads_found(self, started: int, matches: list[DesktopCredentials]) -> None:
        self.checking_downloads = False
        if self.closed or self.choosing_credentials or self.setup_started_ns != started:
            return
        if len(matches) == 1:
            self.set_credentials(matches[0])
            self.open_drive_api()
        elif self.multiple_downloads != bool(matches):
            self.multiple_downloads = bool(matches)
            self.update_setup()

    def setup_downloads_failed(self, _error: str) -> None:
        self.checking_downloads = False
        if not self.closed and self.setup_started_ns is not None:
            self.show_notice("Downloads could not be checked. Use the credentials file picker.")

    def open_drive_api(self, _button: Gtk.Button | None = None) -> None:
        if self.credentials is not None:
            self.open_uri(self.credentials.drive_api_url)

    def set_credentials(self, credentials: DesktopCredentials) -> None:
        if self.closed:
            return
        self.choosing_credentials = False
        self.setup_started_ns = None
        self.multiple_downloads = False
        self.credentials = credentials
        self.show_notice(None)
        self.update_setup()

    def choose_credentials(self, _button: Gtk.Button) -> None:
        self.choosing_credentials = True
        self.update_controls()
        dialog = Gtk.FileDialog(title="Choose a Google Cloud desktop OAuth credentials file")
        file_filter = Gtk.FileFilter()
        file_filter.set_name("JSON credentials")
        file_filter.add_pattern("*.json")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(file_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(file_filter)
        if self.downloads.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(self.downloads)))
        dialog.open(self, None, self.credentials_chosen)

    def credentials_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult, _data=None) -> None:
        if self.closed:
            return
        try:
            path = dialog.open_finish(result).get_path()
        except GLib.Error as error:
            if not error.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                self.credentials_failed(error.message)
            else:
                self.credentials_failed(None)
            return
        if path is None:
            self.credentials_failed("Choose a credentials file stored on this computer.")
            return
        self.tasks.submit(lambda: read_desktop_credentials(Path(path)), self.set_credentials, self.credentials_failed)

    def credentials_failed(self, message: str | None) -> None:
        if not self.closed:
            self.choosing_credentials = False
            self.show_notice(message)
            self.update_controls()

    def change_autostart(self, _switch: Gtk.Switch, enabled: bool) -> bool:
        if self.status and not self.busy and enabled != self.status.autostart:
            self.perform(lambda: self.controller.set_autostart(enabled), "Updating startup settings…")
        return True

    def choose_pins(self, _button: Gtk.Button) -> None:
        if not self.selection:
            self.selection = SelectionWindow(self)
        self.selection.present()

    def open_folder(self, path: Path) -> None:
        self.open_uri(path.as_uri())

    def open_uri(self, uri: str) -> None:
        try:
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error as error:
            self.show_notice(error.message)


class SelectionWindow(Gtk.Window):
    def __init__(self, parent: DriveWindow) -> None:
        super().__init__(
            title="Choose items to keep offline",
            transient_for=parent,
            destroy_with_parent=True,
            modal=True,
            default_width=620,
            default_height=500,
        )
        self.drive_window = parent
        self.controller = parent.controller
        self.tasks = parent.tasks
        self.folder = ""
        self.entries: list[Entry] = []
        self.pins: dict[str, bool] = {}
        self.loading = False
        self.reading_pins = True
        self.pins_loaded = False
        self.changing_pin = False
        self.closed = False
        self.connect("close-request", self.on_close)

        self.set_titlebar(Gtk.HeaderBar())
        box = content_box()
        self.set_child(box)
        box.append(label(
            "Downloaded copies stay in the Offline folder if you stop syncing them. "
            "Google Docs, Sheets, and Slides open online."
        ))
        self.stack = Gtk.Stack(vexpand=True)
        box.append(Gtk.StackSwitcher(stack=self.stack, halign=Gtk.Align.CENTER))
        box.append(self.stack)
        self.pin_notice = label()
        self.pin_notice.set_selectable(True)
        self.pin_notice.set_visible(False)
        box.append(self.pin_notice)

        browse_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.stack.add_titled(browse_page, "browse", "Browse Drive")
        navigation = Gtk.Box(spacing=8)
        self.up = action("Up", lambda _button: self.load_folder(self.folder.rpartition("/")[0]))
        self.reload = action("Refresh", lambda _button: self.load_folder(self.folder))
        self.location = label()
        self.location.set_hexpand(True)
        navigation.append(self.up)
        navigation.append(self.location)
        navigation.append(self.reload)
        browse_page.append(navigation)
        self.browse_notice = label(style="dim-label")
        browse_page.append(self.browse_notice)
        self.browser_list = self.make_list(browse_page)

        selected_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.stack.add_titled(selected_page, "selected", "Selected")
        self.selected_list = self.make_list(selected_page)
        self.render_pins()
        self.load_folder("")
        self.tasks.submit(self.controller.get_pins, self.got_pins, self.pins_failed)

    @staticmethod
    def make_list(parent: Gtk.Box) -> Gtk.ListBox:
        scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        rows.add_css_class("boxed-list")
        scroll.set_child(rows)
        parent.append(scroll)
        return rows

    @staticmethod
    def row_box(name: str, is_dir: bool) -> tuple[Gtk.Box, Gtk.Label]:
        box = Gtk.Box(spacing=8, margin_start=8, margin_end=8, margin_top=5, margin_bottom=5)
        box.append(Gtk.Image.new_from_icon_name("folder-symbolic" if is_dir else "text-x-generic-symbolic"))
        name_label = label(name)
        name_label.set_wrap(False)
        name_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        name_label.set_hexpand(True)
        name_label.set_tooltip_text(name)
        box.append(name_label)
        return box, name_label

    def on_close(self, _window: Gtk.Window) -> bool:
        self.closed = True
        self.drive_window.selection = None
        return False

    def load_folder(self, path: str) -> None:
        self.folder = path
        self.loading = True
        self.entries = []
        self.location.set_text(f"My Drive / {path}" if path else "My Drive")
        self.browse_notice.set_text("Loading files…")
        self.browse_notice.set_visible(True)
        self.render_entries()
        self.tasks.submit(lambda: self.controller.browse(path), self.got_entries, self.browse_failed)

    def got_entries(self, entries: list[Entry]) -> None:
        if self.closed:
            return
        self.loading = False
        self.entries = sorted(entries, key=lambda entry: (not entry.is_dir, entry.name.casefold()))
        self.browse_notice.set_text("This folder is empty.")
        self.browse_notice.set_visible(not entries)
        self.render_entries()

    def browse_failed(self, error: str) -> None:
        if self.closed:
            return
        self.loading = False
        self.browse_notice.set_text(error)
        self.browse_notice.set_visible(True)
        self.render_entries()

    def render_entries(self) -> None:
        self.up.set_sensitive(bool(self.folder) and not self.loading)
        self.reload.set_sensitive(not self.loading)
        self.browser_list.remove_all()
        for entry in self.entries:
            row = Gtk.ListBoxRow(activatable=False, selectable=False)
            box, name = self.row_box(entry.name, entry.is_dir)
            row.set_child(box)
            if entry.is_dir:
                box.remove(name)
                button = Gtk.Button(child=name, hexpand=True)
                button.add_css_class("flat")
                button.connect("clicked", lambda _button, path=entry.path: self.load_folder(path))
                box.append(button)
            selected_above = any(is_dir and entry.path.startswith(path + "/") for path, is_dir in self.pins.items())
            selected_here = entry.path in self.pins
            check = Gtk.CheckButton(label="Keep offline", active=selected_here or selected_above)
            check.update_property([Gtk.AccessibleProperty.LABEL], [f"Keep {entry.name} offline"])
            check.set_sensitive(self.pins_loaded and not self.changing_pin and (selected_here or not selected_above))
            if selected_above and not selected_here:
                check.set_tooltip_text("Included with a selected folder")
            check.connect("toggled", lambda button, item=entry: self.change_pin(item.path, item.is_dir, button.get_active()))
            box.append(check)
            self.browser_list.append(row)

    def render_pins(self) -> None:
        self.selected_list.remove_all()
        if not self.pins:
            text = "Loading selections…" if self.reading_pins else "No items selected."
            row, _name = self.row_box(text, False)
            self.selected_list.append(row)
        for path, is_dir in sorted(self.pins.items(), key=lambda pin: pin[0].casefold()):
            row, _name = self.row_box(path, is_dir)
            remove = action("Stop keeping offline", lambda _button, item=path, directory=is_dir: self.change_pin(item, directory, False))
            remove.set_sensitive(not self.changing_pin)
            row.append(remove)
            self.selected_list.append(row)

    def got_pins(self, pins) -> None:
        if self.closed:
            return
        self.reading_pins = False
        self.changing_pin = False
        self.pins_loaded = True
        self.pins = {pin.path: pin.is_dir for pin in pins}
        self.render_entries()
        self.render_pins()
        self.show_pin_notice(None)
        self.drive_window.refresh()

    def pins_failed(self, error: str) -> None:
        if self.closed:
            return
        self.reading_pins = False
        self.changing_pin = False
        self.render_entries()
        self.render_pins()
        self.show_pin_notice(error)

    def show_pin_notice(self, text: str | None) -> None:
        self.pin_notice.set_text(text or "")
        self.pin_notice.set_visible(bool(text))

    def change_pin(self, path: str, is_dir: bool, enabled: bool) -> None:
        if self.changing_pin:
            return
        self.changing_pin = True
        self.render_entries()
        self.render_pins()
        self.show_pin_notice("Updating offline selections…")

        def update():
            self.controller.set_pin(path, is_dir, enabled)
            return self.controller.get_pins()

        self.tasks.submit(update, self.got_pins, self.pins_failed)


def run(controller: Controller) -> int:
    app = Gtk.Application(application_id=APP_ID)
    tasks = Tasks()

    def activate(application: Gtk.Application) -> None:
        window = application.get_active_window()
        if window is None:
            window = DriveWindow(application, controller, tasks)
        window.present()

    app.connect("activate", activate)
    try:
        return app.run([])
    finally:
        tasks.shutdown()
