"""Tests for Office Hours for Nicotine+.

Run from anywhere, with Nicotine+ installed:

    python3 tests/test_office_hours.py

They use a stand-in for Nicotine+'s core and a pretend clock, so they need no
Soulseek connection and change nothing.
"""

import datetime
import importlib.util
import os
import types
import unittest

PLUGIN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "__init__.py")

spec = importlib.util.spec_from_file_location("office_hours", PLUGIN_FILE)
oh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oh)

OFFLINE, AWAY, ONLINE = 0, 1, 2


class Clock(datetime.datetime):
    current = None

    @classmethod
    def now(cls, tz=None):
        return cls.current


oh.datetime = types.SimpleNamespace(datetime=Clock, timedelta=datetime.timedelta)

scheduled = []
oh.events = types.SimpleNamespace(
    schedule=lambda delay, callback, repeat=False: scheduled.append(callback) or len(scheduled),
    cancel_scheduled=lambda event_id: scheduled.append(("cancelled", event_id)))


def at(day, clock):
    """A time in the week of Monday 14 December 2026: at("mon", "08:00")."""

    days = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    hours, minutes = map(int, clock.split(":"))
    return datetime.datetime(2026, 12, 14 + days.index(day), hours, minutes)


class FakeUsers:

    def __init__(self, status):
        self.login_status = status

    def set_away_mode(self, is_away, save_state=False):
        if self.login_status != OFFLINE:
            self.login_status = AWAY if is_away else ONLINE


class FakeCore:
    """connect() only asks to connect: call logged_in() for the server's answer."""

    def __init__(self, status):
        self.users = FakeUsers(status)
        self.calls = []

    def connect(self):
        self.calls.append("connect")

    def disconnect(self):
        self.calls.append("disconnect")


def make_plugin(status=ONLINE, now=("mon", "07:00"), **settings):
    plugin = oh.Plugin.__new__(oh.Plugin)
    oh.Plugin.__init__(plugin)
    plugin.settings.update(settings)
    plugin.core = FakeCore(status)
    plugin.logs = []
    plugin.output_lines = []
    plugin.log = lambda msg, args=None: plugin.logs.append(msg % args if args is not None else msg)
    plugin.output = plugin.output_lines.append
    Clock.current = at(*now)
    plugin.loaded_notification()
    return plugin


def go_to(plugin, day, clock):
    Clock.current = at(day, clock)
    plugin.check()


def disconnected(plugin, by_you=True):
    """What Nicotine+ does after a disconnect."""

    plugin.core.users.login_status = OFFLINE
    plugin.server_disconnect_notification(by_you)


def logged_in(plugin):
    """What Nicotine+ does when the server accepts the login (Away is turned off)."""

    plugin.core.users.login_status = ONLINE
    plugin.server_connect_notification()


def disconnect_now(plugin):
    """Run Office Hours' own disconnect through, like Nicotine+ would."""

    if plugin.core.calls and plugin.core.calls[-1] == "disconnect":
        disconnected(plugin, by_you=True)


class TimesTest(unittest.TestCase):

    def test_weekdays_8_to_5(self):
        plugin = make_plugin()

        for day, clock, expected in (("mon", "07:59", False), ("mon", "08:00", True), ("wed", "12:00", True),
                                     ("fri", "16:59", True), ("fri", "17:00", False), ("sat", "10:00", False),
                                     ("sun", "10:00", False)):
            self.assertEqual(plugin.is_office_hours(at(day, clock)), expected, (day, clock))

    def test_past_midnight_belongs_to_the_day_it_starts(self):
        days_off = {day: False for day in oh.DAYS}
        plugin = make_plugin(offline_from="22:00", online_at="06:00", **dict(days_off, friday=True))

        self.assertTrue(plugin.is_office_hours(at("fri", "23:00")))
        self.assertTrue(plugin.is_office_hours(at("sat", "05:59")))
        self.assertFalse(plugin.is_office_hours(at("sat", "06:00")))
        self.assertFalse(plugin.is_office_hours(at("fri", "05:00")))     # that's Thursday's night
        self.assertFalse(plugin.is_office_hours(at("sat", "23:00")))

    def test_times_can_be_written_loosely(self):
        self.assertEqual(oh.parse_time("8"), 480)
        self.assertEqual(oh.parse_time("8.30"), 510)
        self.assertEqual(oh.parse_time(" 17:00 "), 1020)
        self.assertIsNone(oh.parse_time("5pm"))
        self.assertIsNone(oh.parse_time("24:00"))

    def test_bad_times_mean_no_office_hours_and_say_so_once(self):
        plugin = make_plugin(offline_from="8am")

        self.assertFalse(plugin.is_office_hours(at("mon", "10:00")))
        go_to(plugin, "mon", "10:01")
        self.assertEqual(sum("isn't a time I understand" in line for line in plugin.logs), 1)
        self.assertEqual(plugin.core.calls, [])

    def test_same_start_and_end(self):
        plugin = make_plugin(online_at="08:00")
        self.assertFalse(plugin.is_office_hours(at("mon", "08:00")))
        self.assertTrue(any("same" in line for line in plugin.logs))

    def test_next_change(self):
        plugin = make_plugin()

        self.assertEqual(plugin.next_change(at("mon", "07:00")), at("mon", "08:00"))
        self.assertEqual(plugin.next_change(at("mon", "09:00")), at("mon", "17:00"))
        self.assertEqual(plugin.next_change(at("fri", "17:00")), at("mon", "08:00") + datetime.timedelta(days=7))
        self.assertEqual(plugin.describe(at("tue", "08:00"), at("mon", "17:00")), "tomorrow at 08:00")
        self.assertEqual(plugin.describe(at("mon", "17:00"), at("mon", "09:00")), "17:00")

    def test_no_days_ticked(self):
        plugin = make_plugin(**{day: False for day in oh.DAYS})
        self.assertIsNone(plugin.next_change(at("mon", "07:00")))
        self.assertEqual(plugin.describe(None), "never")


class OfflineTest(unittest.TestCase):

    def test_goes_offline_at_8_and_back_at_5(self):
        plugin = make_plugin()

        go_to(plugin, "mon", "07:59")
        self.assertEqual(plugin.core.calls, [])

        go_to(plugin, "mon", "08:00")
        self.assertEqual(plugin.core.calls, ["disconnect"])
        self.assertIn("went offline until 17:00", plugin.logs[-1])
        disconnect_now(plugin)

        go_to(plugin, "mon", "12:00")
        self.assertEqual(plugin.core.calls, ["disconnect"])

        go_to(plugin, "mon", "17:00")
        self.assertEqual(plugin.core.calls, ["disconnect", "connect"])
        self.assertIn("Next office hours: tomorrow at 08:00", plugin.logs[-1])

    def test_nothing_happens_on_days_off(self):
        plugin = make_plugin(now=("sat", "07:00"))

        for clock in ("08:00", "12:00", "17:00"):
            go_to(plugin, "sat", clock)

        self.assertEqual(plugin.core.calls, [])

    def test_starting_during_office_hours(self):
        # The container starts at 10:00, before Nicotine+ has logged in
        plugin = make_plugin(status=OFFLINE, now=("mon", "10:00"))
        self.assertEqual(plugin.core.calls, [])

        # AUTO_CONNECT logs in: Office Hours takes it straight back off
        logged_in(plugin)
        self.assertEqual(plugin.core.calls, ["disconnect"])
        disconnect_now(plugin)

        go_to(plugin, "mon", "17:00")
        self.assertEqual(plugin.core.calls, ["disconnect", "connect"])

    def test_starting_outside_office_hours_does_nothing(self):
        plugin = make_plugin(status=OFFLINE, now=("mon", "18:00"))
        logged_in(plugin)
        go_to(plugin, "mon", "19:00")
        self.assertEqual(plugin.core.calls, [])

    def test_coming_back_during_office_hours_stays_online(self):
        plugin = make_plugin()
        go_to(plugin, "mon", "08:00")
        disconnect_now(plugin)

        # You press Connect, or send /online from Telegram
        logged_in(plugin)
        self.assertIn("stays online", plugin.logs[-1])
        self.assertIn("tomorrow at 08:00", plugin.logs[-1])

        go_to(plugin, "mon", "12:00")
        go_to(plugin, "mon", "17:00")
        self.assertEqual(plugin.core.calls, ["disconnect"])

        # Back to normal the next day
        go_to(plugin, "tue", "08:00")
        self.assertEqual(plugin.core.calls, ["disconnect", "disconnect"])

    def test_already_offline_by_you_is_left_alone(self):
        plugin = make_plugin()
        disconnected(plugin, by_you=True)

        go_to(plugin, "mon", "08:00")
        go_to(plugin, "mon", "17:00")
        self.assertEqual(plugin.core.calls, [])

    def test_dropped_connection_goes_offline_when_it_reconnects(self):
        plugin = make_plugin()
        disconnected(plugin, by_you=False)

        go_to(plugin, "mon", "08:00")
        self.assertEqual(plugin.core.calls, [])

        logged_in(plugin)
        self.assertEqual(plugin.core.calls, ["disconnect"])

    def test_disconnecting_yourself_during_office_hours_after_coming_back(self):
        plugin = make_plugin()
        go_to(plugin, "mon", "08:00")
        disconnect_now(plugin)
        logged_in(plugin)

        disconnected(plugin, by_you=True)
        go_to(plugin, "mon", "17:00")
        self.assertEqual(plugin.core.calls, ["disconnect"])

    def test_turning_the_plugin_off(self):
        plugin = make_plugin()
        go_to(plugin, "mon", "08:00")
        disconnect_now(plugin)

        plugin.disable()
        self.assertIsNone(plugin.timer_id)
        self.assertIn("stays as it is", plugin.logs[-1])
        self.assertEqual(plugin.core.calls, ["disconnect"])


class AwayTest(unittest.TestCase):

    def make(self, **kwargs):
        return make_plugin(mode=oh.Plugin.GO_AWAY, **kwargs)

    def test_away_during_office_hours(self):
        plugin = self.make()

        go_to(plugin, "mon", "08:00")
        self.assertEqual(plugin.core.users.login_status, AWAY)
        self.assertEqual(plugin.core.calls, [])
        self.assertIn("Away until 17:00", plugin.logs[-1])

        go_to(plugin, "mon", "17:00")
        self.assertEqual(plugin.core.users.login_status, ONLINE)
        self.assertEqual(plugin.core.calls, [])

    def test_logging_in_during_office_hours_goes_away_again(self):
        plugin = self.make(status=OFFLINE, now=("mon", "10:00"))
        logged_in(plugin)
        self.assertEqual(plugin.core.users.login_status, AWAY)

    def test_turning_away_off_during_office_hours_stays_online(self):
        plugin = self.make()
        go_to(plugin, "mon", "08:00")

        # You turn Away off, or send /online from Telegram
        plugin.core.users.set_away_mode(False)
        go_to(plugin, "mon", "08:01")
        self.assertIn("stays online", plugin.logs[-1])

        go_to(plugin, "mon", "12:00")
        go_to(plugin, "mon", "17:00")
        self.assertEqual(plugin.core.users.login_status, ONLINE)

    def test_already_away_is_left_alone(self):
        plugin = self.make(status=AWAY)
        go_to(plugin, "mon", "08:00")
        go_to(plugin, "mon", "17:00")
        self.assertEqual(plugin.core.users.login_status, AWAY)


class CommandTest(unittest.TestCase):

    def test_outside_office_hours(self):
        plugin = make_plugin()
        plugin.officehours_command("")
        self.assertEqual(plugin.output_lines[-1],
                         "Office Hours (Mon-Fri, 08:00 to 17:00): now outside office hours. Next office hours: 08:00.")

    def test_during_office_hours(self):
        plugin = make_plugin()
        go_to(plugin, "mon", "08:00")
        plugin.officehours_command("")
        self.assertIn("office hours, offline until 17:00", plugin.output_lines[-1])

    def test_after_coming_back(self):
        plugin = make_plugin()
        go_to(plugin, "mon", "08:00")
        disconnect_now(plugin)
        logged_in(plugin)
        plugin.officehours_command("")
        self.assertIn("you came back", plugin.output_lines[-1])

    def test_some_days(self):
        plugin = make_plugin(**dict({day: False for day in oh.DAYS}, monday=True, thursday=True))
        self.assertEqual(plugin.schedule_text(), "Mon, Thu, 08:00 to 17:00")


class SettingsWindowTest(unittest.TestCase):
    """The settings window (one, shared by every plugin) opens bigger for this plugin."""

    def setUp(self):
        class Dialog:
            def __init__(self):
                self.plugin_id = None
                self.default_width, self.default_height = 600, 425

            def update_settings(self, plugin_id, plugin_settings=None):
                self.plugin_id = plugin_id

                if plugin_id == "anti-leecher-for-nicotine":       # Anti-Leecher sizes its own
                    self.default_width, self.default_height = 900, 640

        self.Dialog = Dialog
        oh.sys.modules["pynicotine.gtkgui.dialogs.pluginsettings"] = types.SimpleNamespace(PluginSettings=Dialog)
        self.addCleanup(oh.sys.modules.pop, "pynicotine.gtkgui.dialogs.pluginsettings", None)

    def plugin(self, name="office-hours-for-nicotine"):
        plugin = make_plugin()
        plugin.internal_name = name
        plugin.install_settings_size()
        return plugin

    def size(self, dialog):
        return dialog.default_width, dialog.default_height

    def test_own_settings_open_bigger(self):
        self.plugin()
        dialog = self.Dialog()
        dialog.update_settings("office-hours-for-nicotine", {})
        self.assertEqual(self.size(dialog), (900, 900))

        dialog.update_settings("someone-elses-plugin", {})
        self.assertEqual(self.size(dialog), (600, 425))

        dialog.update_settings("anti-leecher-for-nicotine", {})
        self.assertEqual(self.size(dialog), (900, 640), "Anti-Leecher's own size is left alone")

    def test_plugins_with_the_same_size_dont_undo_each_other(self):
        self.plugin()
        self.plugin("another-of-these-plugins")         # wraps ours
        dialog = self.Dialog()

        for name in ("office-hours-for-nicotine", "another-of-these-plugins", "office-hours-for-nicotine"):
            dialog.update_settings(name, {})
            self.assertEqual(self.size(dialog), (900, 900), name)

    def test_turned_off_in_any_order(self):
        first = self.plugin()
        second = self.plugin("another-of-these-plugins")
        first.remove_settings_size()          # wrapped by the second: stays in, passes through
        dialog = self.Dialog()
        dialog.update_settings("office-hours-for-nicotine", {})
        self.assertEqual(self.size(dialog), (600, 425))
        dialog.update_settings("another-of-these-plugins", {})
        self.assertEqual(self.size(dialog), (900, 900))

        second.remove_settings_size()
        dialog = self.Dialog()
        dialog.update_settings("another-of-these-plugins", {})
        self.assertEqual(self.size(dialog), (600, 425))
        self.assertEqual(self.Dialog.plugin_window_sizes, {})

    def test_installed_once(self):
        plugin = self.plugin()
        hook = plugin.size_hook
        plugin.install_settings_size()
        self.assertIs(plugin.size_hook, hook)


if __name__ == "__main__":
    unittest.main(verbosity=1)
