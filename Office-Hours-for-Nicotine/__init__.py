# Office Hours for Nicotine+
#
# Takes Nicotine+ off Soulseek during the hours you choose, e.g. weekdays from 8:00
# to 17:00, and brings it back when they end. Connect during office hours (in
# Nicotine+, or with /online from Telegram Notify) and it stays online until they end.
#
# SPDX-License-Identifier: GPL-3.0-or-later

import datetime
import sys

from pynicotine.events import events
from pynicotine.pluginsystem import BasePlugin

OFFLINE, AWAY, ONLINE = 0, 1, 2     # Nicotine+'s UserStatus values

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def parse_time(value):
    """Minutes after midnight for "8:00", "08:00", "8.30" or "17", else None."""

    value = str(value or "").strip().replace(".", ":")
    hours, _sep, minutes = value.partition(":")

    try:
        hours, minutes = int(hours), int(minutes or 0)
    except ValueError:
        return None

    return hours * 60 + minutes if 0 <= hours < 24 and 0 <= minutes < 60 else None


# Settings window size #
#
# Nicotine+ shows every plugin's settings in one window, 600 x 425. BlavkEntropy1's plugins
# open theirs bigger: each puts its size in PluginSettings.plugin_window_sizes and wraps the
# method that fills the window in, and every wrapper sets the size the same way. So it doesn't
# matter which plugin wraps which, or which is turned off first.

NICOTINE_SETTINGS_SIZE = (600, 425)


def settings_window_sizes(dialog_class):
    sizes = dialog_class.__dict__.get("plugin_window_sizes")

    if sizes is None:
        sizes = {}
        dialog_class.plugin_window_sizes = sizes

    return sizes


def size_settings_window(dialog):
    """Size the settings window for the plugin it's opening, once it's filled in."""

    sizes = getattr(type(dialog), "plugin_window_sizes", None) or {}
    size = sizes.get(getattr(dialog, "plugin_id", None))
    current = (getattr(dialog, "default_width", None), getattr(dialog, "default_height", None))

    if size:
        dialog.default_width, dialog.default_height = size
        dialog.plugin_window_size = tuple(size)

    elif current == getattr(dialog, "plugin_window_size", None):
        # A plugin that chose no size: back to Nicotine+'s (a size Anti-Leecher set is left alone)
        dialog.default_width, dialog.default_height = NICOTINE_SETTINGS_SIZE
        dialog.plugin_window_size = None


class Plugin(BasePlugin):

    CHECK_SECONDS = 20
    SETTINGS_WIDTH = 900
    SETTINGS_HEIGHT = 900
    GO_OFFLINE = "Go offline (disconnect from Soulseek)"
    GO_AWAY = "Stay online, but show me as Away"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.size_hook = None
        self.settings = {
            "offline_from": "08:00",
            "online_at": "17:00",
            "monday": True,
            "tuesday": True,
            "wednesday": True,
            "thursday": True,
            "friday": True,
            "saturday": False,
            "sunday": False,
            "mode": self.GO_OFFLINE
        }
        self.metasettings = {
            "offline_from": {
                "description": "Go offline at (24-hour time, e.g. 08:00):",
                "type": "string"
            },
            "online_at": {
                "description": "Come back online at (e.g. 17:00). If it's earlier than the time above, "
                               "office hours go past midnight:",
                "type": "string"
            },
            "monday": {"description": "Monday", "type": "bool"},
            "tuesday": {"description": "Tuesday", "type": "bool"},
            "wednesday": {"description": "Wednesday", "type": "bool"},
            "thursday": {"description": "Thursday", "type": "bool"},
            "friday": {"description": "Friday", "type": "bool"},
            "saturday": {"description": "Saturday", "type": "bool"},
            "sunday": {"description": "Sunday", "type": "bool"},
            "mode": {
                "description": "During office hours:\nGoing offline stops all downloads and uploads. "
                               "Away keeps them going, and only changes what other users see.",
                "type": "dropdown",
                "options": [self.GO_OFFLINE, self.GO_AWAY]
            }
        }
        self.commands = {
            "officehours": {
                "aliases": ["oh"],
                "callback": self.officehours_command,
                "description": "Office Hours: show when Nicotine+ goes offline and comes back",
                "parameters": []
            }
        }

        self.timer_id = None
        self.in_hours = None            # whether it was office hours at the last check
        self.took_offline = False       # this plugin took Nicotine+ offline (or Away) and owes a comeback
        self.kick_next_connect = False  # Nicotine+ wasn't connected when office hours began: go offline once it is
        self.kept_online = False        # you came back during office hours: leave it until they end
        self.you_disconnected = False   # you pressed Disconnect (not Office Hours, not a dropped connection)
        self.warned_times = None

    # Start and stop #

    def loaded_notification(self):
        self.timer_id = events.schedule(delay=self.CHECK_SECONDS, callback=self.check, repeat=True)
        self.check()

    def disable(self):
        if self.timer_id is not None:
            events.cancel_scheduled(self.timer_id)
            self.timer_id = None

        self.remove_settings_size()

        if self.took_offline and self.login_status() != ONLINE:
            self.log("Office Hours: turned off. Nicotine+ stays as it is, use Connect (or turn off Away) to "
                     "come back now.")

    # Settings window #

    def install_settings_size(self):
        """Open this plugin's settings window bigger (see size_settings_window)."""

        if self.size_hook is not None:
            return

        module = sys.modules.get("pynicotine.gtkgui.dialogs.pluginsettings")

        if module is None and "pynicotine.gtkgui.application" in sys.modules:
            # The window is running but Preferences hasn't been opened yet: load the settings
            # window now, so it's the right size the first time
            try:
                import importlib
                module = importlib.import_module("pynicotine.gtkgui.dialogs.pluginsettings")
            except Exception:
                module = None

        dialog_class = getattr(module, "PluginSettings", None)
        original = getattr(dialog_class, "update_settings", None)

        if original is None:
            return

        plugin = self
        state = {"active": True}

        def update_settings(dialog, *args, **kwargs):
            original(dialog, *args, **kwargs)

            if state["active"]:
                plugin.register_settings_size(dialog_class)
                size_settings_window(dialog)

        self.register_settings_size(dialog_class)
        dialog_class.update_settings = update_settings
        self.size_hook = (dialog_class, original, update_settings, state)

    def register_settings_size(self, dialog_class):
        if self.internal_name:
            settings_window_sizes(dialog_class)[self.internal_name] = (self.SETTINGS_WIDTH, self.SETTINGS_HEIGHT)

    def remove_settings_size(self):
        if self.size_hook is None:
            return

        dialog_class, original, ours, state = self.size_hook
        state["active"] = False         # if another plugin wrapped ours, it now just passes through
        settings_window_sizes(dialog_class).pop(self.internal_name, None)

        if dialog_class.__dict__.get("update_settings") is ours:
            dialog_class.update_settings = original

        self.size_hook = None

    # Times #

    def times(self):
        """(start, end) in minutes after midnight, or None if they can't be used."""

        start, end = parse_time(self.settings["offline_from"]), parse_time(self.settings["online_at"])
        problem = None

        if start is None or end is None:
            problem = ("Office Hours: \"%s\" to \"%s\" isn't a time I understand. Use 24-hour times like "
                       "08:00 and 17:00." % (self.settings["offline_from"], self.settings["online_at"]))
        elif start == end:
            problem = "Office Hours: the start and end times are the same, so there are no office hours."

        if problem and problem != self.warned_times:
            self.log(problem)

        self.warned_times = problem
        return None if problem else (start, end)

    def is_day_on(self, date):
        return bool(self.settings[DAYS[date.weekday()]])

    def is_office_hours(self, now=None):
        times = self.times()

        if times is None:
            return False

        start, end = times
        now = now or datetime.datetime.now()
        minute = now.hour * 60 + now.minute

        if start < end:
            return self.is_day_on(now) and start <= minute < end

        # Past midnight: they belong to the day they start on
        yesterday = now - datetime.timedelta(days=1)
        return (self.is_day_on(now) and minute >= start) or (self.is_day_on(yesterday) and minute < end)

    def next_change(self, now=None):
        """When office hours next start or end, or None if they never do."""

        now = (now or datetime.datetime.now()).replace(second=0, microsecond=0)
        current = self.is_office_hours(now)

        for minutes in range(1, 8 * 24 * 60 + 1):
            moment = now + datetime.timedelta(minutes=minutes)

            if self.is_office_hours(moment) != current:
                return moment

        return None

    @staticmethod
    def describe(moment, now=None):
        if moment is None:
            return "never"

        now = now or datetime.datetime.now()
        clock = moment.strftime("%H:%M")

        if moment.date() == now.date():
            return clock

        if moment.date() == (now + datetime.timedelta(days=1)).date():
            return "tomorrow at " + clock

        return moment.strftime("%A at ") + clock

    def away_mode(self):
        return self.settings["mode"] == self.GO_AWAY

    # Nicotine+ #

    def login_status(self):
        return getattr(getattr(self.core, "users", None), "login_status", OFFLINE)

    def set_away(self, is_away):
        self.core.users.set_away_mode(is_away)

    def check(self):
        self.install_settings_size()        # the settings window only exists once it's needed
        now = datetime.datetime.now()
        in_hours = self.is_office_hours(now)

        if in_hours and not self.in_hours:
            self.in_hours = True
            self.start_office_hours(now)

        elif not in_hours and self.in_hours:
            self.in_hours = False
            self.end_office_hours(now)

        elif in_hours and self.took_offline and self.away_mode() and self.login_status() == ONLINE:
            # Someone turned off Away during office hours
            self.keep_online(now)

        self.in_hours = in_hours

    def start_office_hours(self, now):
        self.kept_online = False
        self.kick_next_connect = False
        back = self.describe(self.next_change(now), now)
        status = self.login_status()

        if self.away_mode():
            if status == AWAY:
                # Already Away (you chose it): leave it, and leave it after office hours too
                return

            self.took_offline = True

            if status == ONLINE:
                self.set_away(True)
                self.log("Office Hours: set to Away until %s.", back)
            return

        self.took_offline = True

        if status == OFFLINE:
            if self.you_disconnected:
                # You're already offline: leave it, and leave it after office hours too
                self.took_offline = False
                return

            # Starting up, or the connection dropped: go offline once Nicotine+ connects
            self.kick_next_connect = True
            return

        self.core.disconnect()
        self.log("Office Hours: went offline until %s.", back)

    def end_office_hours(self, now):
        self.kick_next_connect = False
        self.kept_online = False

        if not self.took_offline:
            return

        self.took_offline = False
        status = self.login_status()
        until = self.describe(self.next_change(now), now)

        if self.away_mode():
            if status == AWAY:
                self.set_away(False)
                self.log("Office Hours: back from Away. Next office hours: %s.", until)
            return

        if status == OFFLINE:
            self.core.connect()
            self.log("Office Hours: coming back online. Next office hours: %s.", until)

    def keep_online(self, now):
        self.took_offline = False
        self.kick_next_connect = False
        self.kept_online = True
        self.log("Office Hours: you came back during office hours, so Nicotine+ stays online. "
                 "Office hours start again %s.", self.describe(self.next_change(self.next_change(now)), now))

    def server_disconnect_notification(self, userchoice):
        if not userchoice:
            self.you_disconnected = False

        elif not (self.in_hours and self.took_offline):
            # Not Office Hours' own disconnect
            self.you_disconnected = True

    def server_connect_notification(self):
        self.you_disconnected = False

        if not self.in_hours or self.kept_online:
            return

        now = datetime.datetime.now()

        if self.away_mode():
            if self.took_offline:
                # Logging in turns Away off again
                self.set_away(True)
                self.log("Office Hours: connected, set to Away until %s.", self.describe(self.next_change(now), now))
            return

        if self.kick_next_connect:
            self.kick_next_connect = False
            self.core.disconnect()
            self.log("Office Hours: Nicotine+ connected during office hours, went offline until %s.",
                     self.describe(self.next_change(now), now))
            return

        if self.took_offline:
            # Office Hours disconnected it, so you connected (in Nicotine+ or from Telegram)
            self.keep_online(now)

    # Command #

    def schedule_text(self):
        times = self.times()
        days = [day for day in DAYS if self.settings[day]]

        if times is None or not days:
            return "no office hours set"

        names = [day[:3].title() for day in days]

        if days == list(DAYS[:5]):
            when = "Mon-Fri"
        elif days == list(DAYS):
            when = "every day"
        else:
            when = ", ".join(names)

        start, end = times
        return "%s, %02d:%02d to %02d:%02d" % (when, start // 60, start % 60, end // 60, end % 60)

    def officehours_command(self, _args, **_unused):
        now = datetime.datetime.now()
        change = self.describe(self.next_change(now), now)
        what = "Away" if self.away_mode() else "offline"

        if not self.is_office_hours(now):
            state = "outside office hours. Next office hours: %s" % change
        elif self.kept_online:
            state = "office hours, but you came back, so it stays online until %s" % change
        elif self.took_offline:
            state = "office hours, %s until %s" % (what, change)
        else:
            state = "office hours until %s (you were already %s, so it's left alone)" % (change, what)

        self.output("Office Hours (%s): now %s." % (self.schedule_text(), state))
