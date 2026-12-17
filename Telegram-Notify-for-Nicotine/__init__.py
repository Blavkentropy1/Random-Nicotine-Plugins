# Telegram Notify for Nicotine+
#
# Sends a Telegram message when downloads finish or fail, and when a wishlist search
# finds something new, with buttons to download those finds from your phone.
# Works in a private chat or a group, including groups with topics.
#
# SPDX-License-Identifier: GPL-3.0-or-later

import datetime
import hashlib
import http.client
import json
import operator
import re
import os
import queue
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request

from collections import Counter

from pynicotine.events import events
from pynicotine.pluginsystem import BasePlugin


def describe_error(error):
    """A short reason, never including the request address (it contains the token)."""

    if isinstance(error, urllib.error.HTTPError):
        try:
            description = json.loads(error.read().decode("utf-8")).get("description", "")
        except Exception:
            description = ""
        finally:
            error.close()

        return "Telegram said %s %s" % (error.code, description or error.reason)

    if isinstance(error, urllib.error.URLError):
        if isinstance(error.reason, TimeoutError):
            return "Telegram didn't answer in time"

        return "can't reach Telegram (%s)" % error.reason

    if isinstance(error, TimeoutError):
        return "Telegram didn't answer in time"

    if isinstance(error, (OSError, http.client.HTTPException)):
        # e.g. the connection was cut while reading the answer
        return "can't reach Telegram (%s)" % (str(error) or type(error).__name__)

    return type(error).__name__


def is_network_error(error):
    """A dropped connection, a timeout or Telegram's own servers having a moment: worth
    trying again. Not a wrong token, a deleted chat or another program reading the bot."""

    if isinstance(error, urllib.error.HTTPError):
        return error.code >= 500

    return isinstance(error, (urllib.error.URLError, OSError, http.client.HTTPException))


class TelegramApi:

    API_URL = "https://api.telegram.org/bot%s/%s"

    def call(self, token, method, params, timeout=20):
        if "_photo" in params:
            data, content_type = self.form(params)
            timeout = max(timeout, 120)
        else:
            data, content_type = json.dumps(params).encode("utf-8"), "application/json"

        request = urllib.request.Request(self.API_URL % (token, method), data=data,
                                         headers={"Content-Type": content_type})

        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8")).get("result")


    @staticmethod
    def form(params):
        """params as multipart/form-data, with the picture at params["_photo"] uploaded as
        "photo" (Telegram can't fetch it from here)."""

        boundary = "----TelegramNotify" + secrets.token_hex(12)
        parts = []

        for name, value in params.items():
            if name == "_photo":
                continue

            if not isinstance(value, str):
                value = json.dumps(value)

            parts.append(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (
                boundary, name, value)).encode("utf-8"))

        with open(params["_photo"], "rb") as handle:
            picture = handle.read()

        name = os.path.basename(params["_photo"]).replace('"', "")
        parts.append(('--%s\r\nContent-Disposition: form-data; name="photo"; filename="%s"\r\n'
                      'Content-Type: image/png\r\n\r\n' % (boundary, name)).encode("utf-8") + picture + b"\r\n")
        parts.append(("--%s--\r\n" % boundary).encode("utf-8"))
        return b"".join(parts), "multipart/form-data; boundary=" + boundary


class TelegramSender(TelegramApi):
    """Sends from a background thread, so a slow connection never freezes Nicotine+.
    Messages go out in order, at most about one a second."""

    GAP = 1.1
    MAX_TRIES = 3
    # Waits before sending again after the connection dropped: about 2 minutes in all
    NETWORK_WAITS = (2, 5, 15, 30, 60)

    def __init__(self, report):
        self.report = report            # report(text): log a problem, from any thread
        self.jobs = queue.Queue()
        self.thread = threading.Thread(target=self.run, name="TelegramNotifySend", daemon=True)
        self.thread.start()

    def stop(self):
        self.jobs.put(None)

    def send(self, token, method, params, callback=None):
        """callback(result) is called from this thread when Telegram accepts it."""
        self.jobs.put((token, method, params, callback))

    def run(self):
        while True:
            job = self.jobs.get()

            if job is None:
                return

            token, method, params, callback = job

            try:
                result = self.call_with_retries(token, method, params)

                if callback is not None:
                    callback(result)

            except Exception as error:
                self.report("Telegram: couldn't %s (%s)." % (
                    {"sendMessage": "send a message", "sendPhoto": "send a picture"}.get(method, "do " + method),
                    describe_error(error)))

            if method in ("sendMessage", "sendPhoto"):
                time.sleep(self.GAP)

    def call_with_retries(self, token, method, params):
        slow_downs = 0
        network_waits = list(self.NETWORK_WAITS)

        while True:
            try:
                return self.call(token, method, params)

            except urllib.error.HTTPError as error:
                if error.code != 429:
                    if is_network_error(error) and network_waits:
                        error.close()
                        time.sleep(network_waits.pop(0))
                        continue

                    raise

                slow_downs += 1

                if slow_downs >= self.MAX_TRIES:
                    raise

                # Too many messages, Telegram says how long to wait
                try:
                    wait = json.loads(error.read().decode("utf-8"))["parameters"]["retry_after"]
                except Exception:
                    wait = 5
                finally:
                    error.close()

                time.sleep(min(int(wait), 60) + 1)

            except Exception as error:
                if not is_network_error(error) or not network_waits:
                    raise

                # The connection dropped (it happens, e.g. through a VPN): try again shortly
                time.sleep(network_waits.pop(0))


class TelegramPoller(TelegramApi):
    """Reads what you send to the bot (setup commands, download buttons and replies)
    from a background thread, and hands each update to the main thread."""

    WAIT = 25           # seconds Telegram holds the request open when there's nothing new
    RETRY_AFTER = 30
    # After a dropped connection: try again after these waits, then every RETRY_AFTER seconds
    NETWORK_WAITS = (2, 5, 15)
    # Only say so in the log if Telegram can't be reached for this long
    QUIET_SECONDS = 120

    def __init__(self, get_token, handle_update, report):
        self.get_token = get_token
        self.handle_update = handle_update
        self.report = report
        self.offset = None
        self.stopped = threading.Event()
        self.last_problem = None
        self.network_failures = 0
        self.down_since = None          # monotonic time of the first dropped connection in a row
        self.said_down = False
        self.thread = threading.Thread(target=self.run, name="TelegramNotifyPoll", daemon=True)
        self.thread.start()

    def stop(self):
        self.stopped.set()

    def run(self):
        token = None

        while not self.stopped.is_set():
            new_token = self.get_token()

            if new_token != token:
                token, self.offset = new_token, None

            if not token:
                self.stopped.wait(5)
                continue

            params = {"timeout": self.WAIT, "allowed_updates": ["message", "callback_query"]}

            if self.offset is not None:
                params["offset"] = self.offset

            try:
                updates = self.call(token, "getUpdates", params, timeout=self.WAIT + 15) or []
                self.last_problem = None
                self.reachable()

            except Exception as error:
                if is_network_error(error):
                    self.stopped.wait(self.network_trouble(error))
                    continue

                problem = describe_error(error)

                if problem != self.last_problem:
                    self.last_problem = problem

                    if "409" in problem:
                        problem = ("another program is reading this bot's messages. Use a bot of its "
                                   "own for Nicotine+, or the download buttons won't work")

                    self.report("Telegram: %s." % problem)

                self.stopped.wait(self.RETRY_AFTER)
                continue

            for update in updates:
                self.offset = update["update_id"] + 1

                if not self.stopped.is_set():
                    self.handle_update(update)


    def network_trouble(self, error):
        """A dropped connection or timeout. Says so in the log only if it goes on, since a
        connection held open for minutes is sometimes cut. Returns how long to wait."""

        now = time.monotonic()

        if self.down_since is None:
            self.down_since = now

        wait = self.NETWORK_WAITS[self.network_failures] if self.network_failures < len(self.NETWORK_WAITS) \
            else self.RETRY_AFTER
        self.network_failures += 1

        if not self.said_down and now - self.down_since >= self.QUIET_SECONDS:
            self.said_down = True
            self.report("Telegram: %s for %d minutes. Commands and buttons wait until it's back; trying "
                        "again every %d seconds." % (describe_error(error), (now - self.down_since) // 60,
                                                     self.RETRY_AFTER))

        return wait

    def reachable(self):
        if self.said_down:
            self.report("Telegram: reachable again.")

        self.network_failures = 0
        self.down_since = None
        self.said_down = False


class NotifyDatabase:
    """What wishlist searches found: which results you've been told about, and the
    ones offered for download from Telegram."""

    SCHEMA = """
        CREATE TABLE IF NOT EXISTS seen (
            wish TEXT NOT NULL, user TEXT NOT NULL, folder TEXT NOT NULL, time REAL NOT NULL,
            PRIMARY KEY (wish, user, folder));
        CREATE TABLE IF NOT EXISTS offers (
            id TEXT PRIMARY KEY, wish TEXT NOT NULL, user TEXT NOT NULL, folder TEXT NOT NULL,
            number INTEGER NOT NULL, details TEXT NOT NULL, time REAL NOT NULL,
            chat_id TEXT, message_id INTEGER, downloaded_at REAL);
        CREATE INDEX IF NOT EXISTS offers_message ON offers (chat_id, message_id);
        CREATE TABLE IF NOT EXISTS retries (
            id TEXT PRIMARY KEY, user TEXT NOT NULL, paths TEXT NOT NULL, time REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS offer_files (
            offer_id TEXT NOT NULL, number INTEGER NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL,
            attrs TEXT NOT NULL, downloaded_at REAL, PRIMARY KEY (offer_id, number));
        CREATE TABLE IF NOT EXISTS held (
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, params TEXT NOT NULL,
            offer_ids TEXT NOT NULL, time REAL NOT NULL);
    """

    def __init__(self, path):
        self.connection = sqlite3.connect(path, isolation_level=None, timeout=2)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(self.SCHEMA)

    def close(self):
        self.connection.close()

    def is_seen(self, wish, user, folder):
        return self.connection.execute(
            "SELECT 1 FROM seen WHERE wish = ? AND user = ? AND folder = ?", (wish, user, folder)).fetchone() is not None

    def mark_seen(self, wish, keys, now):
        self.connection.executemany(
            "INSERT OR REPLACE INTO seen VALUES (?, ?, ?, ?)", [(wish, user, folder, now) for user, folder in keys])

    def trim_seen(self, wish, keep):
        self.connection.execute(
            "DELETE FROM seen WHERE wish = ? AND rowid NOT IN "
            "(SELECT rowid FROM seen WHERE wish = ? ORDER BY time DESC, rowid DESC LIMIT ?)", (wish, wish, keep))

    def forget_wishes_except(self, wishes):
        known = {row[0] for row in self.connection.execute("SELECT DISTINCT wish FROM seen")}

        for wish in known - set(wishes):
            self.connection.execute("DELETE FROM seen WHERE wish = ?", (wish,))

    def count_seen(self, wish=None):
        if wish is None:
            return self.connection.execute("SELECT COUNT(*) FROM seen").fetchone()[0]

        return self.connection.execute("SELECT COUNT(*) FROM seen WHERE wish = ?", (wish,)).fetchone()[0]

    def add_offer(self, wish, user, folder, number, details, now):
        offer_id = secrets.token_hex(6)
        self.connection.execute(
            "INSERT INTO offers (id, wish, user, folder, number, details, time) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (offer_id, wish, user, folder, number, details, now))
        return offer_id

    def set_offer_message(self, offer_ids, chat_id, message_id):
        self.connection.executemany(
            "UPDATE offers SET chat_id = ?, message_id = ? WHERE id = ?",
            [(str(chat_id), message_id, offer_id) for offer_id in offer_ids])

    def get_offer(self, offer_id):
        return self.connection.execute("SELECT * FROM offers WHERE id = ?", (offer_id,)).fetchone()

    def get_offer_by_number(self, chat_id, message_id, number):
        return self.connection.execute(
            "SELECT * FROM offers WHERE chat_id = ? AND message_id = ? AND number = ?",
            (str(chat_id), message_id, number)).fetchone()

    def mark_downloaded(self, offer_id, now):
        self.connection.execute("UPDATE offers SET downloaded_at = ? WHERE id = ?", (now, offer_id))

    def get_message_offers(self, chat_id, message_id):
        return self.connection.execute(
            "SELECT * FROM offers WHERE chat_id = ? AND message_id = ? ORDER BY number",
            (str(chat_id), message_id)).fetchall()

    def get_recent_offers(self, limit, shown):
        """The newest finds, from the ones each message showed first (not those behind Next)."""

        return self.connection.execute(
            "SELECT * FROM offers WHERE number <= ? ORDER BY time DESC, message_id DESC, number LIMIT ?",
            (shown, limit)).fetchall()

    def delete_old_offers(self, before):
        self.connection.execute("DELETE FROM retries WHERE time < ?", (before,))
        deleted = self.connection.execute("DELETE FROM offers WHERE time < ?", (before,)).rowcount
        self.connection.execute("DELETE FROM offer_files WHERE offer_id NOT IN (SELECT id FROM offers)")
        return deleted

    def add_offer_files(self, offer_id, files):
        """files: [(name, size, attributes)], numbered from 1."""

        self.connection.executemany(
            "INSERT OR REPLACE INTO offer_files (offer_id, number, name, size, attrs) VALUES (?, ?, ?, ?, ?)",
            [(offer_id, number, name, int(size or 0), json.dumps({str(key): value for key, value in (attrs or {}).items()}))
             for number, (name, size, attrs) in enumerate(files, start=1)])

    def get_offer_files(self, offer_id):
        return self.connection.execute(
            "SELECT * FROM offer_files WHERE offer_id = ? ORDER BY number", (offer_id,)).fetchall()

    def listed_offers(self, offer_ids):
        """Which of these finds have a file list (the 📂 button)."""

        offer_ids = list(offer_ids)

        if not offer_ids:
            return set()

        return {row[0] for row in self.connection.execute(
            "SELECT DISTINCT offer_id FROM offer_files WHERE offer_id IN (%s)" % ",".join("?" * len(offer_ids)),
            offer_ids)}

    def mark_file_downloaded(self, offer_id, number, now):
        self.connection.execute("UPDATE offer_files SET downloaded_at = ? WHERE offer_id = ? AND number = ?",
                                (now, offer_id, number))

    def add_retry(self, user, paths, now):
        retry_id = secrets.token_hex(6)
        self.connection.execute("INSERT INTO retries VALUES (?, ?, ?, ?)", (retry_id, user, json.dumps(paths), now))
        return retry_id

    def get_retry(self, retry_id):
        row = self.connection.execute("SELECT * FROM retries WHERE id = ?", (retry_id,)).fetchone()
        return None if row is None else (row["user"], json.loads(row["paths"]))

    def hold(self, kind, params, offer_ids, now):
        self.connection.execute("INSERT INTO held (kind, params, offer_ids, time) VALUES (?, ?, ?, ?)",
                                (kind, json.dumps(params), json.dumps(offer_ids or []), now))

    def take_held(self):
        rows = self.connection.execute("SELECT * FROM held ORDER BY id").fetchall()
        self.connection.execute("DELETE FROM held")
        return [(row["kind"], json.loads(row["params"]), json.loads(row["offer_ids"])) for row in rows]

    def count_held(self):
        return self.connection.execute("SELECT COUNT(*) FROM held").fetchone()[0]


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


# Nicotine+'s "Download 100+ files?" window #
#
# Nicotine+ asks in its own window before downloading a folder of over 100 files, and waits
# for a click there. BlavkEntropy1's plugins answer it themselves for the folders they start.
# They share one wrapper around Nicotine+'s own handler: each plugin adds a check ("is this
# folder mine?"), and the window is skipped for folders a plugin claims. The wrapper goes
# when the last check is removed, whichever plugin was turned on first.

LARGE_FOLDER_EVENT = "download-large-folder"


def large_folder_wrapper(original, is_mine):
    def wrapper(username, folder_path, *args, **kwargs):
        for check in list(wrapper.large_folder_checks):
            try:
                if check(username, folder_path):
                    return
            except Exception:
                pass

        original(username, folder_path, *args, **kwargs)

    wrapper.large_folder_checks = [is_mine]
    wrapper.large_folder_original = original
    return wrapper


def claim_large_folders(callbacks, is_mine, handler):
    """Skip Nicotine+'s window for folders is_mine(user, folder) claims; handler gets them."""

    for index, function in enumerate(list(callbacks)):
        checks = getattr(function, "large_folder_checks", None)

        if checks is not None:
            if is_mine not in checks:
                checks.append(is_mine)
            continue

        if str(getattr(function, "__module__", "")).startswith("pynicotine"):
            callbacks[index] = large_folder_wrapper(function, is_mine)

    if handler not in callbacks:
        callbacks.append(handler)


def release_large_folders(callbacks, is_mine, handler):
    for index, function in enumerate(list(callbacks)):
        checks = getattr(function, "large_folder_checks", None)

        if checks is None:
            continue

        while is_mine in checks:
            checks.remove(is_mine)

        if not checks:
            callbacks[index] = function.large_folder_original

    while handler in callbacks:
        callbacks.remove(handler)


class Plugin(BasePlugin):

    # How long to wait for more results after a wishlist search answers
    WISHLIST_COLLECT_SECONDS = 60
    # How often to check whether a folder has finished
    FOLDER_CHECK_SECONDS = 5
    FOLDER_BUSY_CHECK_SECONDS = 30
    # Report a folder anyway if files are still waiting after this long
    FOLDER_MAX_WAIT = 6 * 3600
    MAX_SEEN_PER_WISH = 1000
    # Download buttons work for this long
    OFFER_DAYS = 14

    # Files kept for each find's 📂 list, and shown on each page of it
    MAX_LISTED_FILES = 500
    FILES_PAGE = 10

    LOSSLESS = {"flac", "wav", "ape", "wv", "aiff", "aif", "alac", "dsf", "dff"}
    AUDIO = LOSSLESS | {"mp3", "m4a", "aac", "ogg", "opus", "wma", "mpc"}

    # Nicotine+ tries these again by itself
    RETRIED_STATUSES = {"User logged off", "Connection closed", "Connection timeout", "Pending shutdown."}
    # Not failures: paused or limited by you, or waiting in the other user's queue
    IGNORED_STATUSES = {"Paused", "Queued", "Filtered", "Finished", "Complete", "Getting status", "Transferring"}

    SETUP_COMMANDS = {"/start", "/here", "/setdownloads", "/setwishlist"}
    # Shown in Telegram's command menu
    # Shown in this order in Telegram's menu and /help: everyday ones first, setup last
    EVERYDAY_COMMANDS = (
        ("status", "Soulseek connection and what's happening now"),
        ("online", "Connect to Soulseek (also during office hours)"),
        ("offline", "Disconnect from Soulseek"),
        ("downloads", "What's downloading now"),
        ("uploads", "Who's downloading from you"),
        ("stats", "Download and upload statistics"),
        ("search", "Search Soulseek: /search artist album"),
        ("wishlist", "Latest finds, add or remove wishlist items"),
        ("help", "List the commands"))
    SETUP_COMMAND_LIST = (
        ("here", "Send all messages to this chat or topic"),
        ("setdownloads", "Send download messages to this topic"),
        ("setwishlist", "Send wishlist finds to this topic"),
        ("ping", "Check Nicotine+ can read this chat"))
    BOT_COMMANDS = EVERYDAY_COMMANDS + SETUP_COMMAND_LIST
    WISHLIST_PAGE = 8
    # Bigger than Nicotine+'s 600 × 425, which is too small for these settings
    SETTINGS_WIDTH = 900
    SETTINGS_HEIGHT = 900
    MAX_LISTED = 12
    # Results kept for each search or wishlist message, for its Next button
    MAX_RESULTS = 30
    RECENT_FINDS = 5
    # Searches from Telegram: wait this long for results, and at least this long between them
    SEARCH_COLLECT_SECONDS = 45
    SEARCH_GAP = 20
    TEST_TEXT = ("👋 Test message from Nicotine+.\nTap the button below, or send /ping, to check Nicotine+ "
                 "can also read this chat.")
    TEST_BUTTONS = [[{"text": "Tap to check replies", "callback_data": "test"}]]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.settings = {
            "bot_token": "",
            "chat_id": "",
            "downloads_topic": "",
            "wishlist_topic": "",
            "notify_finished": True,
            "notify_failed": True,
            "notify_retried": False,
            "notify_wishlist": True,
            "wishlist_matches": 3,
            "use_search_filters": True,
            "remote_downloads": True,
            "confirm_files": 50,
            "file_buttons": True,
            "ask_remove_wish": True,
            "remote_connect": True,
            "connection_alert_minutes": 5,
            "quiet_from": "",
            "quiet_until": ""
        }
        self.metasettings = {
            "bot_token": {
                "description": "Bot token, from @BotFather in Telegram (looks like 123456789:ABC-DEF...). "
                               "Use a bot just for Nicotine+:",
                "type": "string"
            },
            "chat_id": {
                "description": "Chat ID. Leave it empty and send /here to your bot, in a private chat or in "
                               "a group (in the topic you want). It's filled in by itself:",
                "type": "string"
            },
            "downloads_topic": {
                "description": "Topic for download messages, in a group with topics (empty = the main "
                               "chat). Send /setdownloads in that topic to fill it in:",
                "type": "string"
            },
            "wishlist_topic": {
                "description": "Topic for wishlist finds (empty = the main chat). Send /setwishlist in that "
                               "topic to fill it in:",
                "type": "string"
            },
            "notify_finished": {
                "description": "Tell me when downloads finish (one message per folder)",
                "type": "bool"
            },
            "notify_failed": {
                "description": "Tell me when downloads fail and won't be tried again (e.g. file not "
                               "shared, you're banned, or a disk problem)",
                "type": "bool"
            },
            "notify_retried": {
                "description": "Also tell me about failures Nicotine+ tries again by itself (the user "
                               "went offline or the connection dropped)",
                "type": "bool"
            },
            "notify_wishlist": {
                "description": "Tell me when a wishlist search finds something new (each result only once)",
                "type": "bool"
            },
            "wishlist_matches": {
                "description": "Results to show in each search and wishlist message (Next ▶ shows the "
                               "next ones):",
                "type": "int", "minimum": 1, "maximum": 8
            },
            "use_search_filters": {
                "description": "Only tell me about results that pass my default search filters in Nicotine+ "
                               "(Preferences → Searches, e.g. file type flac). Others are skipped quietly.",
                "type": "bool"
            },
            "remote_downloads": {
                "description": "Download buttons under wishlist finds (or reply with a number) to download "
                               "them from Telegram. Only your chat can use them.",
                "type": "bool"
            },
            "confirm_files": {
                "description": "Ask \"Download all … files?\" first when a find has this many files or more, "
                               "so one tap can't start a whole discography by mistake (0 = never ask):",
                "type": "int", "minimum": 0, "maximum": 100000
            },
            "file_buttons": {
                "description": "For finds that aren't music (e.g. books or PDFs), add 📂 buttons that show the "
                               "files in each folder, to download single files instead of the whole folder",
                "type": "bool"
            },
            "ask_remove_wish": {
                "description": "After downloading a wishlist find from Telegram, ask whether to remove it "
                               "from the wishlist",
                "type": "bool"
            },
            "remote_connect": {
                "description": "Let /online and /offline connect Nicotine+ to Soulseek and disconnect it "
                               "from Telegram (only your chat can use them)",
                "type": "bool"
            },
            "connection_alert_minutes": {
                "description": "Tell me when Nicotine+ has been disconnected from Soulseek for this many "
                               "minutes, and when it's back (0 = off):",
                "type": "int", "minimum": 0, "maximum": 1440
            },
            "quiet_from": {
                "description": "Quiet hours start, e.g. 23:00 (empty = no quiet hours). Messages are kept "
                               "and sent in the morning, with one summary that makes a sound:",
                "type": "string"
            },
            "quiet_until": {
                "description": "Quiet hours end, e.g. 07:00:",
                "type": "string"
            }
        }
        self.commands = {
            "tg": {
                "aliases": ["telegram"],
                "callback": self.tg_command,
                "description": "Telegram Notify: send a test message, or show the status",
                "parameters": ["<test|status>"]
            }
        }

        self.sender = None
        self.poller = None
        self.database = None
        self.folders = {}           # (user, folder path) -> what finished and failed there
        self.wishes = {}            # wish -> results being collected
        self.timer_id = None
        self.commands_token = None  # token the command menu was registered for
        self.remote_searches = {}   # search token -> a search started from Telegram
        self.last_remote_search = 0
        self.settings_hook = None   # (dialog class, its _add_options, ours, state)
        self.disconnected_at = None # when Soulseek dropped (not by you)
        self.disconnect_alerted = False
        self.online_asked = None    # (chat, topic, when) of an /online still waiting to connect
        self.telegram_folders = {}  # (user, folder) -> a folder download started from Telegram

    # Start and stop #

    def loaded_notification(self):
        self.database = NotifyDatabase(self.get_database_path())
        self.database.delete_old_offers(time.time() - self.OFFER_DAYS * 86400)

        self.sender = TelegramSender(self.report_from_thread)
        self.poller = TelegramPoller(self.token, self.update_from_thread, self.report_from_thread)

        events.connect("abort-download", self.on_download_aborted)
        events.connect("file-search-response", self.on_search_response)
        self.hook_large_folders()
        self.timer_id = events.schedule(delay=self.FOLDER_CHECK_SECONDS, callback=self.tick, repeat=True)
        self.install_settings_button()

        if not self.token():
            self.log("Telegram Notify: paste your bot token in this plugin's settings to start.")

        elif not self.chat_id():
            self.log("Telegram Notify: send /here to your bot in Telegram (in a private chat, or in a "
                     "group topic) to choose where messages go.")

    def disable(self):
        for event_name, callback in (("abort-download", self.on_download_aborted),
                                     ("file-search-response", self.on_search_response)):
            try:
                events.disconnect(event_name, callback)
            except ValueError:
                pass

        self.unhook_large_folders()

        if self.timer_id is not None:
            events.cancel_scheduled(self.timer_id)
            self.timer_id = None

        self.remove_settings_button()

        for worker in (self.sender, self.poller):
            if worker is not None:
                worker.stop()

        self.sender = self.poller = None

        if self.database is not None:
            self.database.close()
            self.database = None

    @staticmethod
    def get_database_path():
        from pynicotine.config import config
        return os.path.join(config.data_folder_path, "telegram_notify.db")

    # Settings #

    def token(self):
        return str(self.settings.get("bot_token") or "").strip()

    def chat_id(self):
        return str(self.settings.get("chat_id") or "").strip()

    def topic(self, kind):
        value = str(self.settings.get(kind + "_topic") or "").strip()
        return int(value) if value.lstrip("-").isdigit() else None

    def report_from_thread(self, text):
        events.invoke_main_thread(self.log, text)

    def update_from_thread(self, update):
        events.invoke_main_thread(self.handle_update, update)

    def notify(self, text, kind="downloads", buttons=None, offer_ids=None, can_wait=True):
        """Send a message to your chat (and topic), if Telegram is set up. During quiet
        hours it waits for the morning, unless can_wait is False."""

        token, chat_id = self.token(), self.chat_id()

        if not token or not chat_id or self.sender is None:
            return False

        params = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
        topic = self.topic(kind)

        if topic:
            params["message_thread_id"] = topic

        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}

        if can_wait and self.is_quiet() and self.database is not None:
            self.database.hold(kind, params, offer_ids, time.time())
            return True

        self.send_message(params, offer_ids)
        return True

    def send_photo(self, path, caption="", kind="downloads", buttons=None, can_wait=True):
        """Send a picture (a PNG or JPEG file) with a caption to your chat (and topic), for
        other plugins. During quiet hours it waits for the morning, like notify(). Keep the
        file until then."""

        token, chat_id = self.token(), self.chat_id()

        if not token or not chat_id or self.sender is None or not os.path.isfile(path):
            return False

        params = {"chat_id": chat_id, "caption": caption[:1024], "_photo": path}
        topic = self.topic(kind)

        if topic:
            params["message_thread_id"] = topic

        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}

        if can_wait and self.is_quiet() and self.database is not None:
            self.database.hold(kind, params, None, time.time())
            return True

        self.sender.send(token, "sendPhoto", params)
        return True

    def send_message(self, params, offer_ids=None):
        callback = None

        if offer_ids:
            chat_id = params["chat_id"]

            def callback(result):
                if result and "message_id" in result:
                    events.invoke_main_thread(self.offers_sent, offer_ids, chat_id, result["message_id"])

        self.sender.send(self.token(), "sendMessage", params, callback)

    @staticmethod
    def parse_time(value):
        value = str(value or "").strip().replace(".", ":")

        if not value:
            return None

        hours, _sep, minutes = value.partition(":")

        try:
            hours, minutes = int(hours), int(minutes or 0)
        except ValueError:
            return None

        return hours * 60 + minutes if 0 <= hours < 24 and 0 <= minutes < 60 else None

    def is_quiet(self, now=None):
        start, end = self.parse_time(self.settings["quiet_from"]), self.parse_time(self.settings["quiet_until"])

        if start is None or end is None or start == end:
            return False

        now = now or datetime.datetime.now()
        minute = now.hour * 60 + now.minute
        return start <= minute < end if start < end else minute >= start or minute < end

    def send_held(self):
        """After quiet hours: one summary that makes a sound, then everything kept, silently."""

        if self.database is None or self.sender is None or not self.database.count_held():
            return

        held = self.database.take_held()
        counts = Counter()

        for _kind, params, _offer_ids in held:
            text = params.get("text", params.get("caption", ""))
            counts["wishlist find" if text.startswith("🔎") else
                   "connection alert" if text.startswith(("🔴", "🟢")) else "download message"] += 1

        summary = ", ".join(self.plural(counts[name], name)
                            for name in ("download message", "wishlist find", "connection alert") if counts[name])
        self.notify("🌅 Quiet hours are over. While it was quiet: %s." % summary, can_wait=False)

        for _kind, params, offer_ids in held:
            params["disable_notification"] = True

            if "_photo" in params:
                if os.path.isfile(params["_photo"]):
                    self.sender.send(self.token(), "sendPhoto", params)
            else:
                self.send_message(params, offer_ids)

    def reply(self, chat_id, topic, text, reply_to=None):
        if self.sender is None:
            return

        params = {"chat_id": chat_id, "text": text}

        if topic:
            params["message_thread_id"] = topic

        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}

        self.sender.send(self.token(), "sendMessage", params)

    # Messages from Telegram #

    def handle_update(self, update):
        if self.database is None:
            return

        if "callback_query" in update:
            self.handle_button(update["callback_query"])
            return

        message = update.get("message")

        if not message:
            return

        chat = message.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        text = (message.get("text") or "").strip()
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else None
        topic = message.get("message_thread_id") if message.get("is_topic_message") else None

        if command in self.SETUP_COMMANDS or (not self.chat_id() and chat.get("type") == "private"):
            self.set_up_chat(chat, chat_id, topic, command or "/here", message.get("message_id"))
            return

        if chat_id != self.chat_id():
            # Not your chat
            return

        args = text.split(None, 1)[1].strip() if command and len(text.split(None, 1)) > 1 else ""

        if command == "/search":
            self.reply(chat_id, topic, self.start_remote_search(args, chat_id, topic), message.get("message_id"))
            return

        if command == "/wishlist" and args:
            answer = self.change_wishlist(args, chat_id, topic)

            if answer:
                self.reply(chat_id, topic, answer, message.get("message_id"))
            return

        if command in ("/online", "/offline"):
            answer = self.go_online(chat_id, topic) if command == "/online" else self.go_offline()
            self.reply(chat_id, topic, answer, message.get("message_id"))
            return

        if command in self.STATUS_COMMANDS:
            text, buttons = getattr(self, self.STATUS_COMMANDS[command])()
            params = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}

            if topic:
                params["message_thread_id"] = topic

            if buttons:
                params["reply_markup"] = {"inline_keyboard": buttons}

            if self.sender is not None:
                self.sender.send(self.token(), "sendMessage", params)
            return

        if command == "/ping":
            where = "topic %s" % topic if topic else "the main chat"
            self.reply(chat_id, topic, "🏓 Nicotine+ is listening, in %s of %s." % (
                where, chat.get("title") or "this chat"), message.get("message_id"))
            self.log("Telegram Notify: got /ping from Telegram.")
            return

        replied_to = (message.get("reply_to_message") or {}).get("message_id")

        if replied_to and text.isdigit():
            offer = self.database.get_offer_by_number(chat_id, replied_to, int(text))

            if offer is None:
                self.reply(chat_id, topic, "There's no result %s in that message." % text, message.get("message_id"))
                return

            answer = self.download_offer(offer, chat_id, topic)

            if answer:
                self.reply(chat_id, topic, answer, message.get("message_id"))

    STATUS_COMMANDS = {"/status": "status_text", "/downloads": "downloads_text", "/uploads": "uploads_text",
                       "/stats": "stats_text", "/statistics": "stats_text",
                       "/wishlist": "wishlist_text", "/help": "help_text"}

    def register_bot_commands(self):
        token = self.token()

        if not token or token == self.commands_token or self.sender is None:
            return

        self.commands_token = token
        self.sender.send(token, "setMyCommands", {
            "commands": [{"command": name, "description": description} for name, description in self.BOT_COMMANDS]})

    def help_text(self):
        lines = ["📋 Commands"]
        lines += ["/%s - %s" % item for item in self.EVERYDAY_COMMANDS if item[0] != "help"]
        lines += ["", "🔎 Wishlist",
                  "/wishlist - latest finds, with download buttons",
                  "/wishlist add <item> - add it and search for it now",
                  "/wishlist remove - pick an item to remove (asks first)",
                  "/wishlist remove <words> - find items to remove",
                  "", "🔎 Search filters",
                  "/search bible __pdf - only PDF files, instead of your default filter",
                  "/search bible __pdf __epub - PDF or EPUB",
                  "/search bible __all - no filters",
                  "", "🔧 Setup"]
        lines += ["/%s - %s" % item for item in self.SETUP_COMMAND_LIST]
        lines.append("/help - this list")
        return "\n".join(lines), None

    def stats_text(self):
        """Nicotine+'s transfer statistics, as in its Transfer Statistics window."""

        statistics = getattr(self.core, "statistics", None)
        session = getattr(statistics, "session_stats", None) or {}

        try:
            from pynicotine.config import config
            total = config.sections["statistics"]
        except Exception:
            total = {}

        if not session and not total:
            return "Nicotine+ isn't keeping statistics right now.", None

        def block(stats):
            return [
                "⬇️ Downloads: %d started, %d finished, %s" % (
                    stats.get("started_downloads", 0), stats.get("completed_downloads", 0),
                    self.format_size(stats.get("downloaded_size", 0))),
                "⬆️ Uploads: %d started, %d finished, %s" % (
                    stats.get("started_uploads", 0), stats.get("completed_uploads", 0),
                    self.format_size(stats.get("uploaded_size", 0)))]

        lines = ["📊 Statistics", "", "Since Nicotine+ started:"] + block(session)
        since = total.get("since_timestamp") or 0
        heading = "Since %s:" % time.strftime("%d %b %Y", time.localtime(since)) if since else "In total:"
        lines += ["", heading] + block(total)
        return "\n".join(lines), None

    def start_remote_search(self, term, chat_id, topic, wish=None):
        """Search Soulseek like the search box in Nicotine+, and send the best results
        back to this chat with download buttons."""

        file_types = []

        if wish is None:
            # /search bible __pdf: words starting with __ choose the file types
            term, file_types = self.split_file_types(term)

        term = " ".join(term.split())

        if not term:
            return "What should I search for? For example: /search artist album"

        search = getattr(self.core, "search", None)
        users = getattr(self.core, "users", None)

        if search is None or not getattr(users, "login_username", None):
            return "Nicotine+ isn't connected to Soulseek right now, so it can't search."

        wait = self.SEARCH_GAP - (time.monotonic() - self.last_remote_search)

        if wait > 0:
            # Soulseek disconnects people who search too often
            return "Please wait %d seconds between searches." % (wait + 1)

        self.last_remote_search = time.monotonic()
        search.do_search(term, "global", switch_page=False)
        self.set_search_tab_file_types(search.token, file_types)
        self.remote_searches[search.token] = {
            "term": term, "wish": wish, "chat_id": chat_id, "topic": topic, "found": {},
            "file_types": file_types, "send_at": time.monotonic() + self.SEARCH_COLLECT_SECONDS}
        self.log("Telegram Notify: searching for \"%s\" (asked from Telegram).", term)
        return "🔎 Searching for \"%s\"%s. Results in about %d seconds." % (
            term, self.describe_file_types(file_types), self.SEARCH_COLLECT_SECONDS)

    NO_FILTER_WORDS = ("all", "any")

    def split_file_types(self, term):
        """("bible __pdf") -> ("bible", ["pdf"]). __pdf __epub (or __pdf|epub) = either,
        __!mp3 = anything but MP3, __all = no filters at all."""

        words, file_types = [], []

        for word in term.split():
            if word.startswith("__") and len(word) > 2:
                file_types += [part for part in self.SPLIT_TEXT.split(word[2:].lower()) if part]
            else:
                words.append(word)

        return " ".join(words), file_types

    def describe_file_types(self, file_types):
        if not file_types:
            return ""

        if any(part in self.NO_FILTER_WORDS for part in file_types):
            return " (no filters)"

        return " (%s only)" % ", ".join(file_types)

    def set_search_tab_file_types(self, token, file_types):
        """The search's tab in Nicotine+ starts with your default filters: with __pdf, show
        the same file types there as in Telegram (and no bitrate filter, as in Telegram)."""

        if not file_types:
            return

        try:
            searches = next((owner for owner in (getattr(callback, "__self__", None)
                                                 for callback in getattr(events, "_callbacks", {}).get("add-search", []))
                             if type(owner).__name__ == "Searches" and hasattr(owner, "pages")), None)
            page = searches.pages.get(token) if searches is not None else None

            if page is None:
                return

            if any(part in self.NO_FILTER_WORDS for part in file_types):
                page.set_filters(page.FILTERS_EMPTY)
                return

            page.populating_filters = True
            page.filter_file_type_combobox.set_text(" ".join(file_types))
            page.filter_bitrate_combobox.set_text("")
            page.populating_filters = False
            page.on_refilter()

        except Exception as error:
            # Only the tab in Nicotine+: Telegram's results are filtered anyway
            self.log("Telegram Notify: couldn't set the search tab's filters: %s", error)

    def remote_search_filters(self, file_types):
        """Filters for a /search: your default ones, or with __pdf that file type instead of
        your default type (bitrate goes too, as other files have none)."""

        if not file_types:
            return self.get_search_filters()

        if any(part in self.NO_FILTER_WORDS for part in file_types):
            return None

        filters = dict(self.get_search_filters() or {})
        filters.pop("bitrate", None)
        filters["type"] = file_types
        return filters

    def change_wishlist(self, args, chat_id, topic):
        action, _sep, item = args.partition(" ")
        action, item = action.lower(), " ".join(item.split())
        search = getattr(self.core, "search", None)
        wishes = self.current_wishes()

        if action in ("remove", "rm", "delete", "list"):
            return self.show_wish_list(item, chat_id, topic)

        if action != "add" or not item:
            return "Use /wishlist add <item> or /wishlist remove, or just /wishlist to see the latest finds."

        if search is None or wishes is None:
            return "Nicotine+ isn't ready yet, try again in a moment."

        existing = next((wish for wish in wishes if wish.lower() == item.lower()), None)

        if action == "add":
            if existing is not None:
                return "\"%s\" is already on your wishlist." % existing

            search.add_wish(item)
            self.log("Telegram Notify: added \"%s\" to the wishlist (asked from Telegram).", item)
            searching = self.start_remote_search(item, chat_id, topic, wish=item)

            if searching.startswith("🔎"):
                return "✅ Added \"%s\" to your wishlist, and searching for it now. Results in about %d seconds." % (
                    item, self.SEARCH_COLLECT_SECONDS)

            return "✅ Added \"%s\" to your wishlist. It's searched in turn." % item

        return None

    @staticmethod
    def wish_key(wish):
        return hashlib.sha1(wish.encode("utf-8")).hexdigest()[:12]

    def find_wish(self, key):
        return next((wish for wish in self.current_wishes() or [] if self.wish_key(wish) == key), None)

    def wish_list_page(self, words, page):
        """(text, buttons) for one page of wishlist items matching words, to pick one to remove."""

        wishes = sorted(self.current_wishes() or [], key=str.lower)
        words = words.lower().split()

        if words:
            wishes = [wish for wish in wishes if all(word in wish.lower() for word in words)]

        if not wishes:
            text = "Nothing on your wishlist matches \"%s\"." % " ".join(words) if words else "Your wishlist is empty."
            return text, None

        pages = (len(wishes) - 1) // self.WISHLIST_PAGE + 1
        page = max(0, min(page, pages - 1))
        shown = wishes[page * self.WISHLIST_PAGE:(page + 1) * self.WISHLIST_PAGE]
        heading = "🗑 Which one should I remove?" + (" (matching \"%s\")" % " ".join(words) if words else "")
        lines = [heading]

        if pages > 1:
            lines.append("Page %d of %d, %s" % (page + 1, pages, self.plural(len(wishes), "item")))

        rows, row = [], []

        for number, wish in enumerate(shown, start=1):
            lines.append("%d. %s" % (number, wish))
            row.append({"text": "🗑 %d" % number, "callback_data": "wlr:" + self.wish_key(wish)})

            if len(row) == 4:
                rows.append(row)
                row = []

        if row:
            rows.append(row)

        # The words go in the button too, cut to fit Telegram's 64 bytes
        query = " ".join(words).encode("utf-8")[:40].decode("utf-8", "ignore")
        navigation = []

        if page > 0:
            navigation.append({"text": "◀ Previous", "callback_data": "wlp:%d:%s" % (page - 1, query)})

        if page < pages - 1:
            navigation.append({"text": "Next ▶", "callback_data": "wlp:%d:%s" % (page + 1, query)})

        if navigation:
            rows.append(navigation)

        return "\n".join(lines), rows

    def show_wish_list(self, words, chat_id, topic):
        wishes = self.current_wishes() or []
        exact = next((wish for wish in wishes if wish.lower() == words.lower()), None) if words else None

        if exact is not None:
            text, rows = self.confirm_remove_wish(exact)
        else:
            text, rows = self.wish_list_page(words, 0)

        params = {"chat_id": chat_id, "text": text[:4000]}

        if topic:
            params["message_thread_id"] = topic

        if rows:
            params["reply_markup"] = {"inline_keyboard": rows}

        self.send_message(params)
        return None

    def confirm_remove_wish(self, wish):
        key = self.wish_key(wish)
        return "Remove \"%s\" from your wishlist?" % wish, [[
            {"text": "🗑 Remove", "callback_data": "wly:" + key},
            {"text": "Keep", "callback_data": "wln:" + key}]]

    def handle_wish_button(self, kind, value, chat_id, message_id):
        """Buttons of the wishlist remove list. Returns the pop-up text."""

        def edit(text, rows=None):
            params = {"chat_id": chat_id, "message_id": message_id, "text": text[:4000]}

            if rows:
                params["reply_markup"] = {"inline_keyboard": rows}

            if self.sender is not None and message_id:
                self.sender.send(self.token(), "editMessageText", params)

        if kind == "wlp":
            page, _sep, words = value.partition(":")
            edit(*self.wish_list_page(words, int(page) if page.isdigit() else 0))
            return ""

        wish = self.find_wish(value)

        if wish is None:
            edit("That item isn't on your wishlist any more.")
            return "Not on your wishlist any more."

        if kind == "wlr":
            edit(*self.confirm_remove_wish(wish))
            return ""

        if kind == "wln":
            edit("👍 Kept \"%s\" on your wishlist." % wish)
            return "Kept."

        search = getattr(self.core, "search", None)

        if search is None:
            return "Nicotine+ isn't ready yet, try again in a moment."

        search.remove_wish(wish)
        self.log("Telegram Notify: removed \"%s\" from the wishlist (asked from Telegram).", wish)
        edit("🗑 Removed \"%s\" from your wishlist." % wish)
        return "Removed."

    @staticmethod
    def plural(count, word):
        return "%d %s%s" % (count, word, "" if count == 1 else "s")

    def format_speed(self, speed):
        return "%s/s" % self.format_size(speed or 0)

    def transfer_summary(self, transfers):
        """(active transfers, queued, failed) of Nicotine+'s downloads or uploads."""

        if transfers is None:
            return [], 0, 0

        active = [transfer for users in transfers.active_users.values() for transfer in users.values()]
        queued = sum(len(users) for users in transfers.queued_users.values())
        failed = sum(len(users) for users in transfers.failed_users.values())
        return active, queued, failed

    def status_text(self):
        users = getattr(self.core, "users", None)
        login = getattr(users, "login_status", 0)
        name = getattr(users, "login_username", None)
        state = {0: "🔴 Not connected to Soulseek", 1: "🟡 Connected (away)", 2: "🟢 Connected"}.get(login, "Unknown")

        lines = [state + (" as %s" % name if name and login else "")]

        if not login and self.settings["remote_connect"]:
            lines[0] += ". Send /online to connect."

        for label, transfers in (("Downloads", getattr(self.core, "downloads", None)),
                                 ("Uploads", getattr(self.core, "uploads", None))):
            active, queued, failed = self.transfer_summary(transfers)
            speed = sum(transfer.speed or 0 for transfer in active)
            line = "%s: %d active (%s), %d queued" % (label, len(active), self.format_speed(speed), queued)

            if failed and label == "Downloads":
                line += ", %d failed" % failed

            lines.append(line)

        wishes = self.current_wishes()

        if wishes is not None:
            lines.append("Wishlist: %s" % self.plural(len(wishes), "item"))

        return "\n".join(lines), None

    def group_by_folder(self, transfers):
        """{(user, folder): [transfers]} in the order they were found."""

        groups = {}

        for transfer in transfers:
            folder = transfer.folder_path or transfer.virtual_path.rpartition("\\")[0]
            groups.setdefault((transfer.username, folder), []).append(transfer)

        return groups

    def downloads_text(self):
        downloads = getattr(self.core, "downloads", None)
        active, queued, failed = self.transfer_summary(downloads)

        if not active and not queued and not failed:
            return "Nothing is downloading.", None

        lines = []

        if active:
            lines.append("⬇️ Downloading %s at %s:" % (
                self.plural(len(active), "file"), self.format_speed(sum(t.speed or 0 for t in active))))
            groups = list(self.group_by_folder(active).items())

            for (user, folder), transfers in groups[:self.MAX_LISTED]:
                size = sum(transfer.size or 0 for transfer in transfers)
                done = sum(min(transfer.current_byte_offset or 0, transfer.size or 0) for transfer in transfers)
                percent = " %d%%" % (100 * done // size) if size else ""
                name = os.path.basename(folder.replace("\\", "/")) or folder
                lines.append("• %s: %s%s · %s · from %s" % (
                    name, self.plural(len(transfers), "file"), percent,
                    self.format_speed(sum(t.speed or 0 for t in transfers)), user))

            if len(groups) > self.MAX_LISTED:
                lines.append("…and %d more folders" % (len(groups) - self.MAX_LISTED))

        if queued:
            users = sum(1 for files in downloads.queued_users.values() if files)
            lines.append("⏳ Waiting: %s from %s" % (self.plural(queued, "file"), self.plural(users, "user")))

        if failed:
            lines.append("❌ Failed: %s (retry them in Nicotine+)" % self.plural(failed, "file"))

        return "\n".join(lines), None

    def uploads_text(self):
        uploads = getattr(self.core, "uploads", None)
        active, queued, _failed = self.transfer_summary(uploads)

        if not active and not queued:
            return "Nobody is downloading from you.", None

        lines = []

        if active:
            lines.append("⬆️ Uploading %s at %s:" % (
                self.plural(len(active), "file"), self.format_speed(sum(t.speed or 0 for t in active))))
            by_user = {}

            for transfer in active:
                by_user.setdefault(transfer.username, []).append(transfer)

            for user, transfers in list(by_user.items())[:self.MAX_LISTED]:
                lines.append("• %s: %s · %s" % (
                    user, self.plural(len(transfers), "file"), self.format_speed(sum(t.speed or 0 for t in transfers))))

            if len(by_user) > self.MAX_LISTED:
                lines.append("…and %d more users" % (len(by_user) - self.MAX_LISTED))

        if queued:
            users = sum(1 for files in uploads.queued_users.values() if files)
            lines.append("⏳ Queued: %s for %s" % (self.plural(queued, "file"), self.plural(users, "user")))

        return "\n".join(lines), None

    def wishlist_text(self):
        wishes = self.current_wishes()
        lines = ["🔎 Wishlist: %s" % self.plural(len(wishes), "item") if wishes is not None else "🔎 Wishlist"]
        offers = self.database.get_recent_offers(self.RECENT_FINDS, self.page_size()) \
            if self.database is not None else []

        if not offers:
            lines.append("No finds in the last %d days." % self.OFFER_DAYS)
            return "\n".join(lines), None

        lines.append("Latest finds:")
        buttons = []

        for number, offer in enumerate(offers, start=1):
            folder_name = offer["folder"].rpartition("\\")[2] or offer["folder"]
            done = " · ⬇️ downloading" if offer["downloaded_at"] else ""
            lines.append("%d. %s: %s from %s (%s)%s" % (
                number, offer["wish"], folder_name, offer["user"], offer["details"], done))

            if not offer["downloaded_at"]:
                buttons.append({"text": "⬇️ %d" % number, "callback_data": "dl:" + offer["id"]})

        if buttons and self.settings["remote_downloads"]:
            lines.append("Tap a number to download that folder.")
            return "\n".join(lines), [buttons]

        return "\n".join(lines), None

    def set_up_chat(self, chat, chat_id, topic, command, message_id):
        current = self.chat_id()

        if current and current != chat_id:
            # Only the chat in the settings can change things. To move, empty the Chat ID first.
            return

        name = chat.get("title") or chat.get("first_name") or chat.get("username") or "your chat"
        self.settings["chat_id"] = chat_id

        if command in ("/start", "/here"):
            self.settings["downloads_topic"] = self.settings["wishlist_topic"] = str(topic or "")
            what = "Download messages and wishlist finds"
        elif command == "/setdownloads":
            self.settings["downloads_topic"] = str(topic or "")
            what = "Download messages"
        else:
            self.settings["wishlist_topic"] = str(topic or "")
            what = "Wishlist finds"

        where = "this topic" if topic else "this chat"
        self.log("Telegram Notify: %s will go to %s in %s.", (what, where, name))
        self.reply(chat_id, topic, "✅ Nicotine+ connected. %s will come to %s." % (what, where), message_id)

    def handle_button(self, query):
        message = query.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id", ""))
        data = str(query.get("data") or "")

        topic = message.get("message_thread_id") if message.get("is_topic_message") else None
        kind, _sep, value = data.partition(":")

        if chat_id != self.chat_id() or kind not in ("dl", "dly", "dln", "of", "ofp", "ofd", "test", "retry", "unwish", "keepwish",
                                                      "wlp", "wlr", "wly", "wln", "bw", "dc", "rp"):
            text = "This button isn't for this chat."
        elif kind == "rp":
            text = self.turn_results_page(value, message)
        elif kind in self.FORWARDED_BUTTONS:
            text = self.forward_button(value, message, *self.FORWARDED_BUTTONS[kind])
        elif kind in ("wlp", "wlr", "wly", "wln"):
            text = self.handle_wish_button(kind, value, chat_id, message.get("message_id"))
        elif kind == "retry":
            text = self.retry_downloads(value)
        elif kind in ("unwish", "keepwish"):
            text = self.answer_remove_wish(kind, value, chat_id, message.get("message_id"))
        elif kind in ("of", "ofp", "ofd"):
            text = self.handle_files_button(kind, value, chat_id, topic, message.get("message_id"))
        elif kind in ("dly", "dln"):
            text = self.answer_big_download(kind, value, chat_id, topic, message.get("message_id"))
        elif data == "test":
            text = "✅ Nicotine+ can read this chat."
            topic = message.get("message_thread_id") if message.get("is_topic_message") else None
            self.reply(chat_id, topic, "✅ Got your tap. Download buttons and replies will work here.")
            self.log("Telegram Notify: got your test tap from Telegram, replies work.")
        else:
            offer = self.database.get_offer(value)
            text = "That find is too old. Search for it again in Nicotine+." if offer is None \
                else self.download_offer(offer, chat_id, topic)

        if self.sender is not None:
            answer = {"callback_query_id": query.get("id")}

            if text:
                answer["text"] = text[:190]

            self.sender.send(self.token(), "answerCallbackQuery", answer)

    # Buttons on other plugins' messages: kind -> (method that answers them, plugin name)
    FORWARDED_BUTTONS = {
        "bw": ("answer_telegram_button", "Better Wishlist"),
        "dc": ("answer_download_checker_button", "Download Checker"),
    }

    def forward_button(self, value, message, method="answer_telegram_button", name="Better Wishlist"):
        """A button from another plugin's message (Better Wishlist's "do you already have it?",
        Download Checker's "find another copy"): it answers, and the buttons are replaced by
        its answer."""

        handler = getattr(self.core, "pluginhandler", None)
        plugin = next((plugin for plugin in list(getattr(handler, "enabled_plugins", {}).values())
                       if plugin is not self and hasattr(plugin, method)), None)

        if plugin is None:
            return "%s isn't turned on in Nicotine+." % name

        try:
            answer = getattr(plugin, method)(value)
        except Exception as error:
            self.log("Telegram Notify: %s couldn't answer: %s", (name, error))
            return "Something went wrong, check the Nicotine+ log."

        # An answer can come with new buttons: (text, rows). Without, the buttons go away.
        rows = None

        if isinstance(answer, (tuple, list)):
            answer, rows = answer

        message_id = message.get("message_id")

        if self.sender is not None and message_id:
            params = {"chat_id": str((message.get("chat") or {}).get("id", "")), "message_id": message_id}

            if rows:
                params["reply_markup"] = {"inline_keyboard": rows}

            if "photo" in message or "caption" in message:
                # A picture: its caption gets the answer (the first line of the caption stays)
                caption = (message.get("caption") or "").split("\n\n")[0]
                params["caption"] = ("%s\n\n%s" % (caption, answer))[:1024]
                self.sender.send(self.token(), "editMessageCaption", params)
            else:
                params["text"] = ("%s\n\n%s" % (message.get("text") or "", answer))[:4000]
                self.sender.send(self.token(), "editMessageText", params)

        return answer

    def answer_remove_wish(self, kind, offer_id, chat_id, message_id):
        offer = self.database.get_offer(offer_id)

        if offer is None:
            return "That's too old. Change your wishlist in Nicotine+."

        wish = offer["wish"]
        search = getattr(self.core, "search", None)
        wishes = self.current_wishes() or []

        if kind == "unwish":
            if wish in wishes and search is not None:
                search.remove_wish(wish)
                self.log("Telegram Notify: removed \"%s\" from the wishlist (asked from Telegram).", wish)

            text = "🗑 Removed \"%s\" from your wishlist." % wish
        else:
            text = "👍 Kept \"%s\" on your wishlist." % wish

        if self.sender is not None and message_id:
            # Replace the question, so its buttons go away
            self.sender.send(self.token(), "editMessageText",
                             {"chat_id": chat_id, "message_id": message_id, "text": text})

        return text

    def ask_remove_wish(self, offer, chat_id, topic):
        wishes = self.current_wishes()

        if not self.settings["ask_remove_wish"] or wishes is None or offer["wish"] not in wishes:
            return

        params = {"chat_id": chat_id, "text": "Remove \"%s\" from your wishlist?" % offer["wish"],
                  "reply_markup": {"inline_keyboard": [[
                      {"text": "🗑 Remove", "callback_data": "unwish:" + offer["id"]},
                      {"text": "Keep", "callback_data": "keepwish:" + offer["id"]}]]}}

        if topic:
            params["message_thread_id"] = topic

        self.send_message(params)

    # 📂 Files in a find (not music) #

    def handle_files_button(self, kind, value, chat_id, topic, message_id):
        """of:<find>:<page> sends a find's file list, ofp turns its page,
        ofd:<find>:<file>:<page> downloads one file."""

        parts = value.split(":")
        offer = self.database.get_offer(parts[0])
        files = self.database.get_offer_files(parts[0]) if offer is not None else []

        if not files:
            return "That find is too old. Search for it again in Nicotine+."

        try:
            page = int(parts[-1])
        except ValueError:
            page = 0

        answer = None

        if kind == "ofd":
            try:
                number = int(parts[1])
            except (IndexError, ValueError):
                number = 0

            answer = self.download_offer_file(offer, next((file for file in files if file["number"] == number), None))
            files = self.database.get_offer_files(offer["id"])

        text, rows = self.files_page(offer, files, page)
        params = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True,
                  "reply_markup": {"inline_keyboard": rows}}

        if self.sender is not None:
            if kind == "of":
                if topic:
                    params["message_thread_id"] = topic

                self.sender.send(self.token(), "sendMessage", params)
            elif message_id:
                params["message_id"] = message_id
                self.sender.send(self.token(), "editMessageText", params)

        return answer

    def files_page(self, offer, files, page):
        size = self.FILES_PAGE
        pages = (len(files) - 1) // size + 1
        page = max(0, min(page, pages - 1))
        shown = files[page * size:(page + 1) * size]
        folder_name = offer["folder"].rpartition("\\")[2] or offer["folder"]
        lines = ["📂 %s: %s" % (offer["user"], folder_name), offer["details"]]

        if pages > 1:
            lines.append("Files %d to %d of %d:" % (shown[0]["number"], shown[-1]["number"], len(files)))

        for file in shown:
            name = file["name"] if len(file["name"]) <= 90 else file["name"][:87] + "…"
            done = " · ⬇️" if file["downloaded_at"] else ""
            lines.append("%d. %s · %s%s" % (file["number"], name, self.format_size(file["size"]), done))

        lines.append("Tap a number to download that file.")
        buttons = [{"text": "⬇️ %d" % file["number"],
                    "callback_data": "ofd:%s:%d:%d" % (offer["id"], file["number"], page)} for file in shown]
        rows = [buttons[index:index + 5] for index in range(0, len(buttons), 5)]
        navigation = []

        if page > 0:
            navigation.append({"text": "◀ Previous", "callback_data": "ofp:%s:%d" % (offer["id"], page - 1)})

        if page < pages - 1:
            navigation.append({"text": "Next ▶", "callback_data": "ofp:%s:%d" % (offer["id"], page + 1)})

        if navigation:
            rows.append(navigation)

        if not offer["downloaded_at"]:
            rows.append([{"text": "⬇️ All (the whole folder)", "callback_data": "dl:" + offer["id"]}])

        return "\n".join(lines), rows

    def download_offer_file(self, offer, file):
        if not self.settings["remote_downloads"]:
            return "Downloading from Telegram is turned off in the plugin's settings."

        if file is None:
            return "That file isn't in this find."

        if file["downloaded_at"] or offer["downloaded_at"]:
            return "Already downloading %s from %s." % (file["name"], offer["user"])

        downloads = getattr(self.core, "downloads", None)

        if downloads is None:
            return "Nicotine+ isn't ready yet, try again in a moment."

        try:
            attrs = {int(key): value for key, value in json.loads(file["attrs"] or "{}").items()}
        except (ValueError, AttributeError):
            attrs = {}

        # Like Download on a search result: into your download folder
        downloads.enqueue_download(offer["user"], offer["folder"] + "\\" + file["name"], size=file["size"],
                                   file_attributes=attrs)
        self.database.mark_file_downloaded(offer["id"], file["number"], time.time())
        self.log("Telegram Notify: downloading %s from %s (asked from Telegram).",
                 (offer["folder"] + "\\" + file["name"], offer["user"]))
        return "⬇️ Downloading %s from %s." % (file["name"], offer["user"])

    @staticmethod
    def offer_files(offer):
        """How many files a find has, from its details ("106 files, FLAC, 3.2 GB, …")."""

        match = re.match(r"(\d+) files?\b", offer["details"] or "")
        return int(match.group(1)) if match else 0

    def ask_big_download(self, offer, files, chat_id, topic):
        """Big folders: ask first, with Download all and Cancel buttons."""

        folder_name = offer["folder"].rpartition("\\")[2] or offer["folder"]
        shown = self.offer_files(offer)
        details = offer["details"] if files == shown else \
            "the find showed %d of them, the folder has more, e.g. covers or scans" % shown
        params = {"chat_id": chat_id,
                  "text": "⚠️ Download all %d files of %s from %s?\n(%s)" % (
                      files, folder_name, offer["user"], details),
                  "reply_markup": {"inline_keyboard": [[
                      {"text": "⬇️ Download all %d" % files, "callback_data": "dly:" + offer["id"]},
                      {"text": "✖️ Cancel", "callback_data": "dln:" + offer["id"]}]]}}

        if topic:
            params["message_thread_id"] = topic

        self.send_message(params)

    def answer_big_download(self, kind, offer_id, chat_id, topic, message_id):
        offer = self.database.get_offer(offer_id)

        if offer is None:
            text = "That find is too old. Search for it again in Nicotine+."
        elif kind == "dly":
            text = self.download_offer(offer, chat_id, topic, confirmed=True)
        else:
            folder_name = offer["folder"].rpartition("\\")[2] or offer["folder"]
            text = "✖️ Not downloading %s from %s." % (folder_name, offer["user"])

        if self.sender is not None and message_id and text:
            # Replace the question, so its buttons go away
            self.sender.send(self.token(), "editMessageText",
                             {"chat_id": chat_id, "message_id": message_id, "text": text})

        return text

    def download_offer(self, offer, chat_id=None, topic=None, confirmed=False):
        """Download a find. Returns what to tell you, or None when it asked first."""

        if not self.settings["remote_downloads"]:
            return "Downloading from Telegram is turned off in the plugin's settings."

        folder_name = offer["folder"].rpartition("\\")[2] or offer["folder"]

        if offer["downloaded_at"]:
            return "Already downloading %s from %s." % (folder_name, offer["user"])

        downloads = getattr(self.core, "downloads", None)

        if downloads is None:
            return "Nicotine+ isn't ready yet, try again in a moment."

        files = self.offer_files(offer)
        limit = int(self.settings["confirm_files"] or 0)

        if not confirmed and chat_id and limit and files >= limit:
            self.ask_big_download(offer, files, chat_id, topic)
            return None

        # Like Download Folder in search results: the whole folder, saved as a folder.
        # Remembered, so Nicotine+'s "Download 100+ files?" window is answered here (or asked
        # in Telegram) and doesn't wait for a click in Nicotine+.
        self.telegram_folders[(offer["user"], offer["folder"])] = {
            "offer_id": offer["id"], "chat_id": chat_id, "topic": topic, "confirmed": confirmed,
            "time": time.monotonic()}
        downloads.enqueue_folder(offer["user"], offer["folder"])
        self.database.mark_downloaded(offer["id"], time.time())
        self.log("Telegram Notify: downloading %s from %s (asked from Telegram).", (offer["folder"], offer["user"]))

        if chat_id:
            self.ask_remove_wish(offer, chat_id, topic)

        return "⬇️ Downloading %s from %s." % (folder_name, offer["user"])

    # Big folders started from Telegram #
    #
    # Nicotine+ asks "Download 106 files?" in its own window when a folder has more than 100
    # files, and waits for a click there. For folders started from Telegram, the plugin answers
    # instead: it downloads when you already said yes in Telegram (or it's under your limit),
    # else it asks in Telegram. Folders you download in Nicotine+ itself still get its window.

    TELEGRAM_FOLDER_SECONDS = 3600

    def hook_large_folders(self):
        all_callbacks = getattr(events, "_callbacks", None)

        if all_callbacks is not None:
            claim_large_folders(all_callbacks.setdefault(LARGE_FOLDER_EVENT, []),
                                self.is_telegram_folder, self.on_large_folder)

    def unhook_large_folders(self):
        callbacks = getattr(events, "_callbacks", {}).get(LARGE_FOLDER_EVENT)

        if callbacks is not None:
            release_large_folders(callbacks, self.is_telegram_folder, self.on_large_folder)

    def is_telegram_folder(self, username, folder_path):
        return (username, folder_path) in self.telegram_folders

    def on_large_folder(self, username, folder_path, num_files, download_callback, callback_args):
        started = self.telegram_folders.pop((username, folder_path), None)

        if started is None:
            return

        limit = int(self.settings["confirm_files"] or 0)

        if started["confirmed"] or not limit or num_files < limit:
            download_callback(*callback_args)
            return

        # Bigger than the find showed (e.g. only its FLAC files were counted): ask in Telegram
        offer = self.database.get_offer(started["offer_id"]) if self.database is not None else None

        if offer is None or not started["chat_id"]:
            download_callback(*callback_args)
            return

        self.database.mark_downloaded(offer["id"], None)
        self.ask_big_download(offer, num_files, started["chat_id"], started["topic"])
        self.log("Telegram Notify: %s from %s has %d files, asking in Telegram first.",
                 (folder_path, username, num_files))

    # Online and offline #

    ONLINE_WAIT = 120

    def go_online(self, chat_id, topic):
        if not self.settings["remote_connect"]:
            return "Connecting from Telegram is turned off in the plugin's settings."

        users = getattr(self.core, "users", None)
        login = getattr(users, "login_status", 0)

        if login == 2:
            return "🟢 Already connected to Soulseek."

        if login == 1:
            users.set_away_mode(False)
            self.log("Telegram Notify: turned Away off (asked from Telegram).")
            return "🟢 Away is off, you're online on Soulseek."

        self.online_asked = (chat_id, topic, time.monotonic())
        self.core.connect()
        self.log("Telegram Notify: connecting to Soulseek (asked from Telegram).")
        return "🟡 Connecting to Soulseek…"

    def go_offline(self):
        if not self.settings["remote_connect"]:
            return "Disconnecting from Telegram is turned off in the plugin's settings."

        if not getattr(getattr(self.core, "users", None), "login_status", 0):
            return "🔴 Already offline. Send /online to connect."

        self.online_asked = None
        self.core.disconnect()
        self.log("Telegram Notify: disconnected from Soulseek (asked from Telegram).")
        return ("🔴 Disconnected from Soulseek. Downloads and uploads stop until you send /online "
                "(or connect in Nicotine+). Telegram commands keep working.")

    def answer_online(self, connected):
        if self.online_asked is None:
            return

        chat_id, topic, _asked_at = self.online_asked
        self.online_asked = None

        if connected:
            name = getattr(getattr(self.core, "users", None), "login_username", None)
            self.reply(chat_id, topic, "🟢 Connected to Soulseek" + (" as %s." % name if name else "."))
        else:
            self.reply(chat_id, topic, "⚠️ Still not connected after %d minutes. Check the Nicotine+ log (is "
                                       "the VPN up?)." % (self.ONLINE_WAIT // 60))

    def check_online_asked(self):
        if self.online_asked is not None and time.monotonic() - self.online_asked[2] >= self.ONLINE_WAIT:
            self.answer_online(connected=False)

    # Timer #

    def server_disconnect_notification(self, userchoice):
        if userchoice:
            # You disconnected
            self.disconnected_at = None
            return

        if self.disconnected_at is None:
            self.disconnected_at = time.monotonic()
            self.disconnect_alerted = False

    def server_connect_notification(self):
        self.answer_online(connected=True)

        if self.disconnected_at is not None and self.disconnect_alerted:
            minutes = max(1, int((time.monotonic() - self.disconnected_at) // 60))
            self.notify("🟢 Nicotine+ is back on Soulseek, after %s offline." % self.plural(minutes, "minute"))

        self.disconnected_at = None
        self.disconnect_alerted = False

    def check_connection(self):
        minutes = int(self.settings["connection_alert_minutes"] or 0)

        if self.disconnected_at is None or self.disconnect_alerted or minutes <= 0:
            return

        if time.monotonic() - self.disconnected_at >= minutes * 60:
            self.disconnect_alerted = True
            self.notify("🔴 Nicotine+ lost its Soulseek connection %s ago. It keeps trying to reconnect."
                        % self.plural(minutes, "minute"))

    def tick(self):
        # The settings dialog only exists once Preferences has been opened
        self.install_settings_button()
        self.register_bot_commands()
        self.check_connection()
        self.check_online_asked()

        if not self.is_quiet():
            self.send_held()

        now = time.monotonic()

        for key, started in list(self.telegram_folders.items()):
            if now - started["time"] > self.TELEGRAM_FOLDER_SECONDS:
                # Nicotine+ never got the folder's contents (or it was small)
                del self.telegram_folders[key]

        for key, folder in list(self.folders.items()):
            if now >= folder["check_at"]:
                self.check_folder(key)

        for wish, results in list(self.wishes.items()):
            if now >= results["send_at"]:
                del self.wishes[wish]
                self.report_wish(wish, results["found"])

        for token, remote in list(self.remote_searches.items()):
            if now >= remote["send_at"]:
                del self.remote_searches[token]
                self.report_search(remote)

    # Downloads #

    def download_finished_notification(self, user, virtual_path, real_path):
        try:
            size = os.path.getsize(real_path)
        except OSError:
            size = 0

        folder = self.get_folder(user, os.path.dirname(real_path))
        folder["files"] += 1
        folder["size"] += size

    def on_download_aborted(self, transfer, status, *_args):
        if not status or status in self.IGNORED_STATUSES:
            return

        if status in self.RETRIED_STATUSES and not self.settings["notify_retried"]:
            return

        folder = self.get_folder(transfer.username, transfer.folder_path or "")
        folder["failed"][str(status).rstrip(".")] += 1

        if transfer.virtual_path not in folder["failed_paths"]:
            folder["failed_paths"].append(transfer.virtual_path)

    def get_folder(self, user, folder_path):
        key = (user, os.path.normpath(folder_path) if folder_path else "")
        folder = self.folders.get(key)

        if folder is None:
            folder = self.folders[key] = {"files": 0, "size": 0, "failed": Counter(), "failed_paths": [],
                                          "started": time.monotonic(), "check_at": 0}

        folder["check_at"] = time.monotonic() + self.FOLDER_CHECK_SECONDS
        return folder

    def is_folder_busy(self, user, folder_path):
        """Whether files from this folder are still waiting or downloading."""

        downloads = getattr(self.core, "downloads", None)

        if downloads is None:
            return False

        for transfers in (downloads.queued_users.get(user, {}), downloads.active_users.get(user, {})):
            for transfer in transfers.values():
                if os.path.normpath(transfer.folder_path or "") == folder_path:
                    return True

        return False

    def check_folder(self, key):
        user, folder_path = key
        folder = self.folders[key]

        if (self.is_folder_busy(user, folder_path)
                and time.monotonic() - folder["started"] < self.FOLDER_MAX_WAIT):
            folder["check_at"] = time.monotonic() + self.FOLDER_BUSY_CHECK_SECONDS
            return

        del self.folders[key]
        text = self.format_folder(user, folder_path, folder)

        if not text:
            return

        buttons = None

        if folder["failed_paths"] and self.settings["notify_failed"] and self.database is not None:
            retry_id = self.database.add_retry(user, folder["failed_paths"], time.time())
            buttons = [[{"text": "🔄 Retry failed files", "callback_data": "retry:" + retry_id}]]

        self.notify(text, "downloads", buttons=buttons)

    def retry_downloads(self, retry_id):
        record = self.database.get_retry(retry_id)

        if record is None:
            return "That's too old to retry from here. Retry it in Nicotine+."

        user, paths = record
        downloads = getattr(self.core, "downloads", None)

        if downloads is None:
            return "Nicotine+ isn't ready yet, try again in a moment."

        retried = 0

        for path in paths:
            transfer = downloads.transfers.get(user + path)

            if transfer is not None and transfer.status != "Finished":
                downloads.retry_download(transfer)
                retried += 1

        if not retried:
            return "Nothing to retry: those downloads were finished or removed in Nicotine+."

        self.log("Telegram Notify: retrying %d failed file%s from %s (asked from Telegram).",
                 (retried, "" if retried == 1 else "s", user))
        return "🔄 Retrying %s from %s." % (self.plural(retried, "file"), user)

    def is_default_folder(self, user, folder_path):
        downloads = getattr(self.core, "downloads", None)

        if downloads is None or not folder_path:
            return not folder_path

        try:
            return os.path.normpath(downloads.get_default_download_folder(user)) == folder_path
        except Exception:
            return False

    def format_folder(self, user, folder_path, folder):
        files, failed = folder["files"], sum(folder["failed"].values())
        report_files = files and self.settings["notify_finished"]
        report_failed = failed and self.settings["notify_failed"]

        if not report_files and not report_failed:
            return None

        if self.is_default_folder(user, folder_path):
            name = "%d file%s" % (files + failed, "" if files + failed == 1 else "s")
        else:
            name = os.path.basename(folder_path) or folder_path

        reasons = ", ".join("%s%s" % (reason, " (%d)" % count if count > 1 else "")
                            for reason, count in folder["failed"].most_common())
        size = self.format_size(folder["size"])

        if not failed:
            return "✅ Downloaded: %s\n%d file%s · %s · from %s" % (
                name, files, "" if files == 1 else "s", size, user)

        if not files or not report_files:
            return "❌ Download failed: %s\n%d file%s from %s: %s" % (
                name, failed, "" if failed == 1 else "s", user, reasons)

        return "⚠️ Partly downloaded: %s\n%d of %d files · %s · from %s\nFailed: %s" % (
            name, files, files + failed, size, user, reasons)

    @staticmethod
    def format_size(size):
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024 or unit == "TB":
                return ("%d %s" if unit == "B" else "%.1f %s") % (size, unit)

            size /= 1024

        return ""

    # Wishlist #

    def on_search_response(self, msg):
        if msg.token is None or not msg.list:
            # Nicotine+ already rejected it (ignored user, filtered…)
            return

        users = getattr(self.core, "users", None)

        if msg.username == getattr(users, "login_username", None):
            return

        if msg.token in self.remote_searches:
            remote = self.remote_searches[msg.token]
            self.add_results(remote["found"], msg, self.remote_search_filters(remote.get("file_types")))
            return

        if not self.settings["notify_wishlist"]:
            return

        search = getattr(getattr(self.core, "search", None), "searches", {}).get(msg.token)

        if search is None or getattr(search, "mode", None) != "wishlist":
            return

        results = self.wishes.setdefault(search.term, {
            "found": {}, "send_at": time.monotonic() + self.WISHLIST_COLLECT_SECONDS})
        self.add_results(results["found"], msg, self.get_search_filters())

    SPLIT_DIGITS = re.compile(r"(?:[|&\s])+(?<![<>!=]\s)")
    SPLIT_TEXT = re.compile(r"(?:[|&,;\s])+(?<!!\s)")
    OPERATORS = (("<=", operator.le), (">=", operator.ge), ("==", operator.eq), ("!=", operator.ne),
                 ("<", operator.lt), (">", operator.gt), ("=", operator.eq), ("!", operator.ne))

    def get_search_filters(self):
        """Nicotine+'s default search filters (Preferences → Searches), as far as they
        apply to search results: words, file type, bitrate and free slot."""

        if not self.settings["use_search_filters"]:
            return None

        try:
            from pynicotine.config import config
            searches = config.sections["searches"]

            if not searches["enablefilters"]:
                return None

            values = list(searches["defilter"]) + [""] * 8
        except Exception:
            return None

        filters = {}

        for name, index in (("include", 0), ("exclude", 1)):
            text = str(values[index] or "").strip()

            if text:
                try:
                    filters[name] = re.compile(text, flags=re.IGNORECASE)
                except re.error:
                    filters[name] = re.compile(re.escape(text), flags=re.IGNORECASE)

        bitrate = str(values[3] or "").strip()
        file_type = str(values[6] or "").strip().lower()

        if bitrate:
            filters["bitrate"] = [part for part in self.SPLIT_DIGITS.split(bitrate) if part]

        if file_type:
            filters["type"] = [part for part in self.SPLIT_TEXT.split(file_type) if part]

        if values[4]:
            filters["free_slot"] = True

        return filters or None

    @staticmethod
    def check_file_type(conditions, path):
        allowed = found_inclusive = False

        for ext in conditions:
            if ext.startswith("!"):
                excluded = ext[1:] if ext[1:].startswith(".") else "." + ext[1:]

                if path.endswith(excluded):
                    return False
                continue

            found_inclusive = True

            if path.endswith(ext if ext.startswith(".") else "." + ext):
                allowed = True

        return allowed or not found_inclusive

    def check_bitrate(self, conditions, value):
        allowed = blocked = False

        for condition in conditions:
            for symbol, compare in self.OPERATORS:
                if condition.startswith(symbol):
                    number = condition[len(symbol):]
                    break
            else:
                symbol, compare, number = "", operator.ge, condition

            try:
                number = int(number)
            except ValueError:
                continue

            if value == number and compare is operator.eq:
                return True

            if value == number and compare is operator.ne:
                return False

            if value and compare(value, number) and not blocked:
                allowed = True
                continue

            blocked = True

        return False if blocked else allowed

    def passes_filters(self, filters, path, attrs, free_slot):
        if not filters:
            return True

        if filters.get("free_slot") and not free_slot:
            return False

        if "include" in filters and not filters["include"].search(path):
            return False

        if "exclude" in filters and filters["exclude"].search(path):
            return False

        if "type" in filters and not self.check_file_type(filters["type"], path.lower()):
            return False

        if "bitrate" in filters and not self.check_bitrate(filters["bitrate"], (attrs or {}).get(0) or 0):
            return False

        return True

    def add_results(self, found, msg, filters):
        """Add a search response to found: {(user, folder): what's in it}, skipping files
        the filters (your default search filters, unless a /search chose others) would hide."""

        for _code, path, size, _ext, attrs in msg.list:
            if not self.passes_filters(filters, str(path), attrs, bool(msg.freeulslots)):
                continue

            folder, _sep, name = str(path).rpartition("\\")
            result = found.setdefault((msg.username, folder), {
                "files": 0, "size": 0, "formats": Counter(), "bitrates": [],
                "free": bool(msg.freeulslots), "speed": msg.ulspeed or 0, "queue": msg.inqueue or 0})
            result["files"] += 1
            result["size"] += size or 0
            extension = os.path.splitext(name)[1].lstrip(".").lower()

            if len(result.setdefault("names", [])) < self.MAX_LISTED_FILES:
                result["names"].append((name, size or 0, dict(attrs or {})))

            if extension in self.AUDIO:
                result["formats"][extension] += 1
                bitrate = (attrs or {}).get(0)

                if bitrate and extension not in self.LOSSLESS:
                    result["bitrates"].append(bitrate)

    def current_wishes(self):
        try:
            from pynicotine.config import config
            return list(config.sections["server"]["autosearch"])
        except Exception:
            return None

    def report_wish(self, wish, found):
        if self.database is None:
            return

        new = {key: result for key, result in found.items() if not self.database.is_seen(wish, *key)}
        now = time.time()

        # Each result is told about once, even poor ones
        self.database.mark_seen(wish, found, now)
        self.database.trim_seen(wish, self.MAX_SEEN_PER_WISH)
        wishes = self.current_wishes()

        if wishes is not None:
            self.database.forget_wishes_except(wishes + [wish])

        if not new:
            return

        self.send_results("🔎 Wishlist find: %s" % wish, "new result", wish, new, None, None)
        self.log("Telegram Notify: wishlist item \"%s\" found %d new result%s.",
                 (wish, len(new), "" if len(new) == 1 else "s"))

    def report_search(self, remote):
        found, term = remote["found"], remote["term"]

        if remote["wish"] and self.database is not None:
            # The wishlist won't send these again
            self.database.mark_seen(remote["wish"], found, time.time())

        if not found:
            self.reply(remote["chat_id"], remote["topic"], "🔎 No results for \"%s\"%s." % (
                term, self.describe_file_types(remote.get("file_types"))))
            return

        heading = "🔎 Added to wishlist and searched: %s" % term if remote["wish"] else \
            "🔎 Search: %s%s" % (term, self.describe_file_types(remote.get("file_types")))
        self.send_results(heading, "result", term, found, remote["chat_id"], remote["topic"])

    def send_results(self, heading, what, wish, found, chat_id, topic):
        """Send the best results, numbered, with download buttons: to the wishlist topic
        (waiting for quiet hours to end) when chat_id is None, else straight to that chat."""

        if self.database is None or self.sender is None or not (chat_id or self.chat_id()):
            return

        now = time.time()
        ranked = sorted(found.items(), key=lambda item: self.rank(item[1]), reverse=True)[:self.MAX_RESULTS]
        offers = []

        for number, ((user, folder), result) in enumerate(ranked, start=1):
            details = self.describe(result)
            offer_id = self.database.add_offer(wish, user, folder, number, details, now)
            # Not music (e.g. books): keep the file names, for the 📂 button
            listed = bool(self.settings["file_buttons"] and not result["formats"] and result.get("names"))

            if listed:
                self.database.add_offer_files(offer_id, sorted(result["names"], key=lambda item: item[0].lower()))

            offers.append({"id": offer_id, "user": user, "folder": folder, "number": number, "details": details,
                           "downloaded_at": None, "listed": listed})

        users = {user for user, _folder in found}
        summary = "%s from %s." % (self.plural(len(found), what), self.plural(len(users), "user"))
        text, markup = self.results_page(heading, summary, offers, 0)
        offer_ids = [offer["id"] for offer in offers]

        if chat_id is None:
            self.notify(text, "wishlist", buttons=markup, offer_ids=offer_ids)
            return

        params = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}

        if topic:
            params["message_thread_id"] = topic

        if markup:
            params["reply_markup"] = {"inline_keyboard": markup}

        self.send_message(params, offer_ids)

    def offers_sent(self, offer_ids, chat_id, message_id):
        if self.database is not None:
            self.database.set_offer_message(offer_ids, chat_id, message_id)

    def describe_quality(self, result):
        formats = result["formats"]

        if not formats:
            return None

        main = formats.most_common(1)[0][0]

        if main in self.LOSSLESS or not result["bitrates"]:
            return main.upper()

        bitrates = sorted(result["bitrates"])
        return "%s %d" % (main.upper(), bitrates[len(bitrates) // 2])

    def describe(self, result):
        details = ["%d file%s" % (result["files"], "" if result["files"] == 1 else "s")]
        quality = self.describe_quality(result)

        if quality:
            details.append(quality)

        details.append(self.format_size(result["size"]))
        details.append("free slot" if result["free"] else "%d in queue" % result["queue"])
        return ", ".join(details)

    def rank(self, result):
        formats = result["formats"]
        lossless = sum(count for extension, count in formats.items() if extension in self.LOSSLESS)
        bitrate = max(result["bitrates"]) if result["bitrates"] else 0
        return (result["free"], lossless > 0, bitrate, result["files"], result["speed"], -result["queue"])

    def page_size(self):
        return max(1, int(self.settings["wishlist_matches"]))

    def results_page(self, heading, summary, offers, page):
        """(text, buttons) for one page of a search or wishlist message. The numbers go on
        from page to page, so replying with any of them works."""

        size = self.page_size()
        pages = (len(offers) - 1) // size + 1
        page = max(0, min(page, pages - 1))
        shown = offers[page * size:(page + 1) * size]
        where = "Best:" if page == 0 else "Best %d to %d of %d:" % (shown[0]["number"], shown[-1]["number"], len(offers))
        lines = [heading, "%s %s" % (summary, where)]
        downloads, navigation = [], []

        for offer in shown:
            folder_name = offer["folder"].rpartition("\\")[2] or offer["folder"]
            done = " · ⬇️ downloading" if offer["downloaded_at"] else ""
            lines.append("%d. %s: %s (%s)%s" % (offer["number"], offer["user"], folder_name, offer["details"], done))
            downloads.append({"text": "⬇️ %d" % offer["number"], "callback_data": "dl:" + offer["id"]})

        files = [{"text": "📂 %d" % offer["number"], "callback_data": "of:%s:0" % offer["id"]}
                 for offer in shown if self.settings["remote_downloads"] and self.settings["file_buttons"]
                 and self.is_listed(offer)]

        if self.settings["remote_downloads"]:
            lines.append("Tap a number below, or reply with it, to download that folder.")

        if files:
            lines.append("📂 shows the files in a folder, to download single ones.")

        if page > 0:
            navigation.append({"text": "◀ Previous", "callback_data": "rp:%d" % (page - 1)})

        if page < pages - 1:
            following = min(size, len(offers) - (page + 1) * size)
            navigation.append({"text": "Next %d ▶" % following, "callback_data": "rp:%d" % (page + 1)})

        rows = ([downloads] if self.settings["remote_downloads"] else []) + ([files] if files else []) \
            + ([navigation] if navigation else [])
        return "\n".join(lines), rows or None

    def is_listed(self, offer):
        try:
            return bool(offer["listed"])
        except (KeyError, IndexError):
            return False

    def turn_results_page(self, value, message):
        """Next and Previous under a search or wishlist message: show other results in it."""

        chat_id = str((message.get("chat") or {}).get("id", ""))
        message_id = message.get("message_id")
        offers = self.database.get_message_offers(chat_id, message_id) if message_id else []

        if not offers:
            return "Those results are too old. Search again."

        listed = self.database.listed_offers(offer["id"] for offer in offers)
        offers = [dict(offer, listed=offer["id"] in listed) for offer in offers]

        try:
            page = int(value)
        except ValueError:
            page = 0

        # The heading and the count stay as they were sent
        lines = (message.get("text") or "").split("\n")
        heading = lines[0] or "🔎 Results"
        summary = lines[1].split(". ")[0] + "." if len(lines) > 1 else ""
        text, rows = self.results_page(heading, summary, offers, page)
        params = {"chat_id": chat_id, "message_id": message_id, "text": text[:4000],
                  "disable_web_page_preview": True}

        if rows:
            params["reply_markup"] = {"inline_keyboard": rows}

        if self.sender is not None:
            self.sender.send(self.token(), "editMessageText", params)

        return None

    # Test button in the plugin's settings #

    def install_settings_button(self):
        """Add a Send Test Message button to this plugin's settings. Other plugins (like
        Anti-Leecher) may hook the same dialog, so ours can be switched off in any order."""

        if self.settings_hook is not None:
            return

        module = sys.modules.get("pynicotine.gtkgui.dialogs.pluginsettings")

        if module is None and "pynicotine.gtkgui.application" in sys.modules:
            # The Nicotine+ window is running but Preferences hasn't been opened yet. Load the
            # settings window now, so it's already the right size the first time it opens.
            try:
                import importlib
                module = importlib.import_module("pynicotine.gtkgui.dialogs.pluginsettings")
            except Exception:
                module = None

        dialog_class = getattr(module, "PluginSettings", None)
        original = getattr(dialog_class, "_add_options", None)

        if original is None:
            return

        plugin = self
        state = {"active": True}
        original_update = getattr(dialog_class, "update_settings", None)

        def update_settings(dialog, *args, **kwargs):
            original_update(dialog, *args, **kwargs)

            if not state["active"]:
                return

            # After every plugin's changes, so the size set is the one used
            if plugin.internal_name:
                settings_window_sizes(dialog_class)[plugin.internal_name] = (plugin.SETTINGS_WIDTH, plugin.SETTINGS_HEIGHT)

            size_settings_window(dialog)

        def add_options(dialog, *args, **kwargs):
            original(dialog, *args, **kwargs)

            if state["active"] and getattr(dialog, "plugin_id", None) == plugin.internal_name:
                try:
                    plugin.hide_token(dialog)
                    plugin.add_test_button(dialog)
                except Exception as error:
                    plugin.log("Telegram Notify: couldn't add the test button (%s).", error)

        dialog_class._add_options = add_options
        hooks = [("_add_options", original, add_options)]

        if original_update is not None:
            if self.internal_name:
                settings_window_sizes(dialog_class)[self.internal_name] = (self.SETTINGS_WIDTH, self.SETTINGS_HEIGHT)

            dialog_class.update_settings = update_settings
            hooks.append(("update_settings", original_update, update_settings))

        self.settings_hook = (dialog_class, hooks, state)

    def remove_settings_button(self):
        if self.settings_hook is None:
            return

        dialog_class, hooks, state = self.settings_hook
        state["active"] = False         # if another plugin wrapped ours, it now just passes through
        settings_window_sizes(dialog_class).pop(self.internal_name, None)

        for name, original, ours in hooks:
            if dialog_class.__dict__.get(name) is ours:
                setattr(dialog_class, name, original)

        self.settings_hook = None

    @staticmethod
    def hide_token(dialog):
        """Show the token as dots, with an eye icon to see it."""

        from gi.repository import Gtk

        entry = dialog.option_widgets.get("bot_token")

        if entry is None:
            return

        entry.set_visibility(False)
        entry.set_icon_from_icon_name(Gtk.EntryIconPosition.SECONDARY, "view-reveal-symbolic")
        entry.set_icon_tooltip_text(Gtk.EntryIconPosition.SECONDARY, "Show or hide the token")

        def on_icon(entry, *_args):
            visible = not entry.get_visibility()
            entry.set_visibility(visible)
            entry.set_icon_from_icon_name(Gtk.EntryIconPosition.SECONDARY,
                                          "view-conceal-symbolic" if visible else "view-reveal-symbolic")

        entry.connect("icon-press", on_icon)

    def add_test_button(self, dialog):
        from gi.repository import Gtk

        row = Gtk.Box(spacing=12, margin_top=12, visible=True)
        button = Gtk.Button(label="Send Test Message", visible=True)
        status = Gtk.Label(xalign=0, wrap=True, hexpand=True, visible=True,
                           label="Uses what's typed above, so you can test before pressing OK.")
        status.get_style_context().add_class("dim-label")

        for widget in (button, status):
            if hasattr(row, "append"):
                row.append(widget)
            else:
                row.add(widget)

        def get_text(name):
            widget = dialog.option_widgets.get(name)
            return widget.get_text().strip() if widget is not None else str(self.settings.get(name) or "")

        def show(text, done=True):
            status.set_label(text)
            button.set_sensitive(done)

        def on_clicked(*_args):
            problem = self.send_test(
                get_text("bot_token"), get_text("chat_id"), get_text("downloads_topic"), get_text("wishlist_topic"),
                lambda text: events.invoke_main_thread(show, text))

            show(problem or "Sending…", done=bool(problem))

        button.connect("clicked", on_clicked)

        if hasattr(dialog.primary_container, "append"):
            dialog.primary_container.append(row)
        else:
            dialog.primary_container.add(row)

    def send_test(self, token, chat_id, downloads_topic, wishlist_topic, done):
        """Send a test message with these settings from a background thread. Returns a
        problem to show straight away, or None and later calls done(result text)."""

        if not token:
            return "Paste your bot token first."

        if not chat_id:
            return ("Press OK to save the token, send /here to your bot in Telegram, then open these "
                    "settings again and try.")

        topics = []

        for value in (downloads_topic, wishlist_topic):
            topic = int(value) if value.lstrip("-").isdigit() else None

            if topic not in topics:
                topics.append(topic)

        def run():
            try:
                for number, topic in enumerate(topics):
                    params = {"chat_id": chat_id, "text": "👋 Test message from Nicotine+."}

                    if number == 0:
                        params.update(text=self.TEST_TEXT, reply_markup={"inline_keyboard": self.TEST_BUTTONS})

                    if topic:
                        params["message_thread_id"] = topic

                    TelegramApi().call(token, "sendMessage", params)

            except Exception as error:
                done("❌ Not sent: %s." % describe_error(error))
                return

            done("✅ Sent%s. In Telegram, tap the button on it to check replies work too." % (
                " to both topics" if len(topics) > 1 else ""))

        threading.Thread(target=run, name="TelegramNotifyTest", daemon=True).start()
        return None

    # /tg command #

    def tg_command(self, args, **_unused):
        action = args.strip().lower()

        if action == "test":
            if not self.token():
                self.output("Telegram Notify: paste your bot token in this plugin's settings first.")
            elif not self.chat_id():
                self.output("Telegram Notify: send /here to your bot first, so it knows where to send messages.")
            else:
                self.notify(self.TEST_TEXT, "downloads", buttons=self.TEST_BUTTONS, can_wait=False)

                if self.topic("wishlist") != self.topic("downloads"):
                    self.notify("👋 Test message from Nicotine+ (wishlist finds).", "wishlist", can_wait=False)

                self.output("Telegram Notify: test message sent. If it doesn't arrive, check the log.")
            return

        state = ("no bot token set" if not self.token()
                 else "waiting for /here in Telegram" if not self.chat_id() else "connected")
        seen = self.database.count_seen() if self.database is not None else 0
        self.output("Telegram Notify: %s. Folders downloading: %d. Wishlist searches collecting: %d. "
                    "Wishlist results remembered: %d." % (state, len(self.folders), len(self.wishes), seen))
