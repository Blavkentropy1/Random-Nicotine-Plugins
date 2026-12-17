# Better Wishlist for Nicotine+
#
# Makes Nicotine+'s wishlist smarter, using the same wishlist items and the same
# searches the Soulseek server allows:
#
#  - searches new items often, and items that keep finding nothing less often
#  - rules per item: format, how many files, bitrate, words to skip, size
#  - downloads clear matches by itself, from the best source, and tries the next
#    source if one fails or never starts
#  - skips what you already have: in Navidrome, your shares or your downloads folder
#  - a Wishlist+ tab with every item, what it found and its rules
#
# SPDX-License-Identifier: GPL-3.0-or-later

import difflib
import hashlib
import json
import os
import queue
import re
import secrets
import sqlite3
import ssl
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from pynicotine.events import events
from pynicotine.pluginsystem import BasePlugin

LOSSLESS = {"flac", "wav", "ape", "wv", "aiff", "aif", "alac", "dsf", "dff"}
AUDIO = LOSSLESS | {"mp3", "m4a", "aac", "ogg", "opus", "wma", "mpc"}

# Rules: what each item may use. None means "use the default from the settings".
FORMATS = (("any", "Any audio"), ("lossless", "Lossless (FLAC, ALAC, WAV…)"), ("flac", "FLAC only"),
           ("mp3", "MP3 only"))
FORMAT_EXTENSIONS = {"any": AUDIO, "lossless": LOSSLESS, "flac": {"flac"}, "mp3": {"mp3"}}
RULE_NAMES = ("format", "min_files", "min_bitrate", "exclude", "min_size_mb", "max_size_mb", "auto")

# Item states
WANTED, DOWNLOADING, GOT = "wanted", "downloading", "got"

# Nicotine+ download statuses
FINISHED = "Finished"
WORKING = {"Queued", "Getting status", "Transferring", "Paused", "User logged off", "Connection closed",
           "Connection timeout"}


def add(box, widget):
    # GTK 4 / GTK 3
    (box.append if hasattr(box, "append") else box.add)(widget)


def words_of(text):
    """Lower-case words without accents: "Björk - Début (1993)" -> ["bjork", "debut", "1993"]."""

    text = unicodedata.normalize("NFKD", str(text or "").lower())
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.findall(r"[^\W_]+", text)


def parse_wish(wish):
    """(words that must be there, partial words, words that mustn't) of a wishlist item,
    which may use Nicotine+'s search syntax: -word to exclude, *word for part of a word."""

    wanted, partial, excluded = [], [], []

    for token in str(wish).split():
        if token.startswith("-") and len(token) > 1:
            excluded += words_of(token[1:])
        elif token.startswith("*") and len(token) > 1:
            partial += words_of(token[1:])
        else:
            wanted += words_of(token)

    return wanted, partial, excluded


def text_matches(wish, words):
    """Whether a set of words has everything the wish asks for, and nothing it excludes."""

    wanted, partial, excluded = parse_wish(wish)

    if not wanted and not partial:
        return False

    if any(word not in words for word in wanted):
        return False

    if any(not any(word.endswith(part) for word in words) for part in partial):
        return False

    return not any(word in words for word in excluded)


# How much of a wish must be there, allowing small spelling differences, to ask you
CLOSE_ENOUGH = 0.66


def similar(word, other):
    """The same word, or nearly (one or two letters different, in words of 4+ letters)."""
    return word == other or (len(word) > 3 and len(other) > 3
                             and difflib.SequenceMatcher(None, word, other).ratio() >= 0.8)


def closeness(wish, words, expansions=None):
    """("exact", 1.0) when every word of the wish is there and none it excludes; ("close", score)
    when enough of it is, allowing small spelling differences; else (None, score).
    expansions: {word of the wish: set of words close to it}, to avoid comparing every word."""

    if text_matches(wish, words):
        return "exact", 1.0

    wanted, partial, excluded = parse_wish(wish)
    needed = wanted + partial

    if not needed or any(word in words for word in excluded):
        return None, 0.0

    hits = 0

    for word in needed:
        if expansions is not None:
            hits += bool(expansions.get(word, {word}) & words)
        elif word in words or any(similar(word, other) for other in words):
            hits += 1

    score = hits / len(needed)
    return ("close" if len(needed) >= 2 and hits >= 2 and score >= CLOSE_ENOUGH else None), score


def wish_key(wish):
    return hashlib.sha1(str(wish).encode("utf-8")).hexdigest()[:12]


def format_size(size):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return ("%d %s" if unit == "B" else "%.1f %s") % (size, unit)

        size /= 1024

    return ""


def format_ago(seconds):
    if seconds < 90:
        return "just now"

    if seconds < 90 * 60:
        return "%d min ago" % (seconds // 60)

    if seconds < 36 * 3600:
        return "%d h ago" % (seconds // 3600)

    return "%d days ago" % (seconds // 86400)


def plural(count, word):
    return "%d %s%s" % (count, word, "" if count == 1 else "s")


class WishDatabase:
    """One row per wishlist item: when it was searched, what it found, its rules and what
    happened. Items you've got stay as history after they leave the wishlist."""

    SCHEMA = """
        CREATE TABLE IF NOT EXISTS items (
            wish TEXT PRIMARY KEY, added REAL NOT NULL, state TEXT NOT NULL DEFAULT 'wanted',
            last_searched REAL, searches INTEGER NOT NULL DEFAULT 0, misses INTEGER NOT NULL DEFAULT 0,
            last_found REAL, best TEXT, rules TEXT NOT NULL DEFAULT '{}', source TEXT, started REAL,
            alternates TEXT NOT NULL DEFAULT '[]', tried TEXT NOT NULL DEFAULT '[]', note TEXT,
            done REAL, library_checked REAL, bump INTEGER NOT NULL DEFAULT 0, removed INTEGER NOT NULL DEFAULT 0,
            maybe TEXT, not_it TEXT NOT NULL DEFAULT '[]');
    """
    JSON_FIELDS = {"best": None, "rules": {}, "source": None, "alternates": [], "tried": [], "maybe": None,
                   "not_it": []}

    def __init__(self, path):
        self.connection = sqlite3.connect(path, isolation_level=None, timeout=2)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(self.SCHEMA)

    def close(self):
        self.connection.close()

    def decode(self, row):
        if row is None:
            return None

        item = dict(row)

        for name, empty in self.JSON_FIELDS.items():
            try:
                item[name] = json.loads(item[name]) if item[name] else empty
            except ValueError:
                item[name] = empty

        return item

    def get(self, wish):
        return self.decode(self.connection.execute("SELECT * FROM items WHERE wish = ?", (wish,)).fetchone())

    def all(self):
        return [self.decode(row) for row in self.connection.execute("SELECT * FROM items ORDER BY wish COLLATE NOCASE")]

    def add(self, wish, now):
        self.connection.execute("INSERT OR IGNORE INTO items (wish, added) VALUES (?, ?)", (wish, now))

    def update(self, wish, **fields):
        if not fields:
            return

        values = [json.dumps(value) if name in self.JSON_FIELDS and value is not None else value
                  for name, value in fields.items()]
        self.connection.execute(
            "UPDATE items SET %s WHERE wish = ?" % ", ".join("%s = ?" % name for name in fields), values + [wish])

    def delete(self, wish):
        self.connection.execute("DELETE FROM items WHERE wish = ?", (wish,))

    def rename(self, old, new):
        self.connection.execute("UPDATE items SET wish = ? WHERE wish = ?", (new, old))

    def count_started_since(self, since):
        return self.connection.execute(
            "SELECT COUNT(*) FROM items WHERE started >= ? AND source IS NOT NULL", (since,)).fetchone()[0]


class Navidrome:
    """Asks Navidrome (or any Subsonic server) whether an album or song is in your library,
    from a background thread."""

    def __init__(self, report):
        self.report = report            # report(text) from any thread
        self.jobs = queue.Queue()
        self.thread = threading.Thread(target=self.run, name="BetterWishlistNavidrome", daemon=True)
        self.thread.start()

    def stop(self):
        self.jobs.put(None)

    def check(self, settings, wish, callback):
        """callback(wish, found, error) in this thread: found is (kind, description) as find()
        gives it, or None if Navidrome wasn't asked; error says why it couldn't be asked."""
        self.jobs.put(("check", dict(settings), wish, callback))

    def test(self, settings, callback):
        """callback(answer, error) in this thread: whether Navidrome answers with these details."""
        self.jobs.put(("test", dict(settings), None, callback))

    def run(self):
        while True:
            job = self.jobs.get()

            if job is None:
                return

            kind, settings, wish, callback = job

            if kind == "test":
                started = time.monotonic()

                try:
                    answer = self.call(settings, "ping")
                except Exception as error:
                    self.answer(callback, None, self.describe_error(error))
                else:
                    server = answer.get("type") or "Subsonic server"
                    version = answer.get("serverVersion") or answer.get("version") or ""
                    self.answer(callback, "%s%s answered in %.1f s" % (
                        server[:1].upper() + server[1:], " " + version if version else "",
                        time.monotonic() - started), None)
                continue

            try:
                found = self.find(settings, wish)
            except Exception as error:
                self.answer(callback, wish, None, self.describe_error(error))
                self.give_up_waiting_jobs()
            else:
                self.answer(callback, wish, found, None)

            time.sleep(1)

    def give_up_waiting_jobs(self):
        """Navidrome didn't answer: don't ask it again for the items waiting. The plugin asks
        again later, waiting longer after each failure."""

        while True:
            try:
                job = self.jobs.get_nowait()
            except queue.Empty:
                return

            if job is None:
                self.jobs.put(None)
                return

            kind, _settings, wish, callback = job

            if kind == "test":
                # A test asks anyway
                self.jobs.put(job)
                return

            self.answer(callback, wish, None, None)

    def answer(self, callback, *args):
        try:
            callback(*args)
        except Exception as error:
            self.report("Better Wishlist: %s" % error)

    @staticmethod
    def describe_error(error):
        if isinstance(error, urllib.error.HTTPError):
            return "it said %s %s" % (error.code, error.reason)

        if isinstance(error, urllib.error.URLError):
            return "can't reach it: %s" % error.reason

        return str(error) or type(error).__name__

    @staticmethod
    def build_url(settings, method, **params):
        """The address of a Subsonic API call, signed with a salted token (the password
        itself is never sent)."""

        query = dict(params, v="1.16.1", c="nicotine-wishlist", f="json")
        api_key = str(settings.get("navidrome_api_key") or "").strip()

        if api_key:
            # OpenSubsonic API key (in Navidrome, made for a player), instead of a user and password
            query["apiKey"] = api_key
        else:
            salt = secrets.token_hex(6)
            query.update(u=settings["navidrome_user"], s=salt,
                         t=hashlib.md5((settings["navidrome_password"] + salt).encode("utf-8")).hexdigest())

        base = settings["navidrome_url"].strip().rstrip("/")
        return "%s/rest/%s?%s" % (base, method, urllib.parse.urlencode(query))

    def call(self, settings, method, **params):
        context = None

        if not settings["navidrome_check_certificate"]:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE

        request = urllib.request.Request(self.build_url(settings, method, **params))

        timeout = max(1, int(settings.get("navidrome_timeout") or 10))

        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            answer = json.loads(response.read().decode("utf-8")).get("subsonic-response", {})

        if answer.get("status") != "ok":
            error = answer.get("error") or {}
            raise RuntimeError("Navidrome said: %s" % (error.get("message") or "error %s" % error.get("code")))

        return answer

    def find(self, settings, wish):
        """(kind, description): ("exact", "Artist - Album"), ("close", …) or (None, "")."""

        wanted, partial, _excluded = parse_wish(wish)
        words = wanted + partial

        if not words:
            return None, ""

        # All the words first. A misspelt word finds nothing, so then the longest words one by one.
        queries = [" ".join(words)] + sorted({word for word in words if len(word) > 3}, key=len, reverse=True)[:3]
        best = (None, 0.0, "")

        for number, query in enumerate(queries):
            if number and best[0] == "close":
                break

            result = self.call(settings, "search3", query=query, albumCount=30, songCount=30, artistCount=0)

            for description, found_words in self.candidates(result.get("searchResult3") or {}):
                kind, score = closeness(wish, found_words)

                if kind == "exact":
                    return kind, description

                if kind and score > best[1]:
                    best = (kind, score, description)

        return best[0], best[2]

    @staticmethod
    def candidates(found):
        for album in found.get("album") or []:
            artist, name = album.get("artist") or "", album.get("name") or album.get("title") or ""
            yield ("%s - %s" % (artist, name) if artist else name), set(words_of(artist + " " + name))

        for song in found.get("song") or []:
            artist, title, album = song.get("artist") or "", song.get("title") or "", song.get("album") or ""
            yield (("%s - %s" % (artist, title) if artist else title),
                   set(words_of("%s %s %s" % (artist, title, album))))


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

    TICK_SECONDS = 5
    DOWNLOAD_CHECK_SECONDS = 30
    # Wait this long for results after a wishlist search
    COLLECT_SECONDS = 75
    # Search again after this long, doubled after each search that finds nothing
    FIRST_GAP_HOURS = 1
    # Folder contents must arrive within this long, or the source is skipped
    NO_FILES_MINUTES = 15
    LIBRARY_CHECK_HOURS = 12
    LOCAL_CACHE_SECONDS = 600
    ALTERNATES = 4
    MAX_DOWNLOADS_FOLDER_DEPTH = 3

    # The settings window: bigger than Nicotine+'s 600 × 425, which is too small for these settings
    SETTINGS_WIDTH = 900
    SETTINGS_HEIGHT = 900

    HAVE_REMOVE = "Remove it from the wishlist"
    HAVE_KEEP = "Keep it on the wishlist, but stop searching"
    DEFAULT_FORMAT_LABELS = [label for _key, label in FORMATS]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.settings = {
            "smart_order": True,
            "max_gap_days": 7,
            "auto_download": True,
            "tell_finds": True,
            "max_per_day": 10,
            "remove_when_downloaded": True,
            "switch_after_hours": 12,
            "format": "Lossless (FLAC, ALAC, WAV…)",
            "min_files": 1,
            "min_bitrate": 256,
            "exclude": "",
            "check_downloads_folder": True,
            "check_shares": True,
            "already_have": self.HAVE_REMOVE,
            "navidrome_url": "",
            "navidrome_user": "",
            "navidrome_password": "",
            "navidrome_api_key": "",
            "navidrome_check_certificate": True,
            "navidrome_timeout": 10,
            "telegram": True,
            "main_tab": True
        }
        self.metasettings = {
            "smart_order": {
                "description": "Search new items often, and items that keep finding nothing less often "
                               "(off = Nicotine+'s own order, one after the other)",
                "type": "bool"
            },
            "max_gap_days": {
                "description": "Search every item at least every this many days:",
                "type": "int", "minimum": 1, "maximum": 90
            },
            "auto_download": {
                "description": "Download clear matches by themselves (each item can say otherwise in the "
                               "Wishlist+ tab)",
                "type": "bool"
            },
            "tell_finds": {
                "description": "When a clear match isn't downloaded by itself, tell me on Telegram, with a "
                               "Download button",
                "type": "bool"
            },
            "max_per_day": {
                "description": "Download at most this many items by themselves a day:",
                "type": "int", "minimum": 1, "maximum": 500
            },
            "remove_when_downloaded": {
                "description": "Remove an item from the wishlist once it has downloaded",
                "type": "bool"
            },
            "switch_after_hours": {
                "description": "If a download hasn't started after this many hours (the user is offline or "
                               "their queue is long), try the next source:",
                "type": "int", "minimum": 1, "maximum": 336
            },
            "format": {
                "description": "Default format (each item can have its own):",
                "type": "dropdown",
                "options": self.DEFAULT_FORMAT_LABELS
            },
            "min_files": {
                "description": "Default: at least this many audio files in the folder (e.g. 6 for whole "
                               "albums, 1 for single songs):",
                "type": "int", "minimum": 1, "maximum": 200
            },
            "min_bitrate": {
                "description": "Default: lowest bitrate for MP3 and other lossy files, in kbps:",
                "type": "int", "minimum": 0, "maximum": 2000
            },
            "exclude": {
                "description": "Default: skip folders with any of these words, separated by commas "
                               "(e.g. live, karaoke, remix):",
                "type": "string"
            },
            "check_downloads_folder": {
                "description": "Skip items already in my downloads folder",
                "type": "bool"
            },
            "check_shares": {
                "description": "Skip items already in my shares",
                "type": "bool"
            },
            "already_have": {
                "description": "When I already have an item:",
                "type": "dropdown",
                "options": [self.HAVE_REMOVE, self.HAVE_KEEP]
            },
            "navidrome_url": {
                "description": "Navidrome address, to skip items already in your library (empty = don't "
                               "check), e.g. http://192.168.1.200:4533 :",
                "type": "string"
            },
            "navidrome_user": {
                "description": "Navidrome username (not needed with an API key):",
                "type": "string"
            },
            "navidrome_password": {
                "description": "Navidrome password (only a salted hash of it is sent):",
                "type": "string"
            },
            "navidrome_api_key": {
                "description": "Or a Navidrome player API key (Navidrome 0.65 or newer), instead of the username "
                               "and password:",
                "type": "string"
            },
            "navidrome_check_certificate": {
                "description": "Check Navidrome's HTTPS certificate (untick for a self-signed one on your "
                               "own network)",
                "type": "bool"
            },
            "navidrome_timeout": {
                "description": "Give up waiting for Navidrome after this many seconds (if it doesn't answer, "
                               "it's asked again after 1 minute, then 2, 5, 15, 30 and every hour):",
                "type": "int", "minimum": 2, "maximum": 120
            },
            "telegram": {
                "description": "Tell me on Telegram when an item downloads or is already in my library "
                               "(needs the Telegram Notify plugin)",
                "type": "bool"
            },
            "main_tab": {
                "description": "Show the Wishlist+ tab in the main window",
                "type": "bool"
            }
        }
        self.commands = {
            "wl": {
                "aliases": ["wishlist+"],
                "callback": self.wl_command,
                "description": "Better Wishlist: show what's next and downloading, check your library now, "
                               "test Navidrome, or search for an item now (search <item>)",
                "parameters": ["<check|test|search item>"]
            }
        }

        self.database = None
        self.navidrome = None
        self.timer_id = None
        self.original_search = None     # Nicotine+'s do_wishlist_search, while we watch it
        self.searching = {}             # search token -> results being collected for a wish
        self.placed = None              # the item put next in Nicotine+'s wishlist
        self.next_download_check = 0
        self.local_cache = {}           # "shares"/"downloads" -> (time, [word sets])
        self.library_asked = set()
        self.navidrome_down = None      # {"failures", "until" (monotonic), "error"} while it doesn't answer
        self.navidrome_status = ""      # last test or failure, for the tab
        self.main_tab = None
        self.tab_failed = False
        self.changed = True             # something the tab shows has changed
        self.seen_settings = None
        self.check_queue = []           # items to look for in your library, a few each tick
        self.size_hook = None           # (settings window class, its update_settings, ours, state)
        self.started_folders = {}       # (user, folder) -> when it started downloading, for 1 hour

    # Start and stop #

    def loaded_notification(self):
        self.database = WishDatabase(self.get_database_path())
        self.navidrome = Navidrome(self.report_from_thread)
        events.connect("file-search-response", self.on_search_response)
        self.hook_large_folders()
        self.watch_wishlist_searches()
        self.timer_id = events.schedule(delay=self.TICK_SECONDS, callback=self.tick, repeat=True)
        self.sync_items()
        self.update_main_tab()
        self.install_settings_size()

    def disable(self):
        try:
            events.disconnect("file-search-response", self.on_search_response)
        except ValueError:
            pass

        self.unhook_large_folders()

        if self.timer_id is not None:
            events.cancel_scheduled(self.timer_id)
            self.timer_id = None

        self.unwatch_wishlist_searches()
        self.remove_main_tab()
        self.remove_settings_size()

        if self.navidrome is not None:
            self.navidrome.stop()
            self.navidrome = None

        if self.database is not None:
            self.database.close()
            self.database = None

    NAVIDROME_SETTINGS = ("navidrome_url", "navidrome_user", "navidrome_password", "navidrome_api_key",
                          "navidrome_check_certificate")

    def notice_settings(self):
        """Nicotine+ doesn't tell plugins when their settings change, so look each tick."""

        navidrome = tuple(self.settings[name] for name in self.NAVIDROME_SETTINGS)
        local = (self.settings["check_shares"], self.settings["check_downloads_folder"])

        if self.seen_settings is not None and self.seen_settings != (navidrome, local):
            self.changed = True
            self.local_cache.clear()

            if self.seen_settings[0] != navidrome:
                # Ask Navidrome again, with the new details
                self.library_asked.clear()
                self.navidrome_down = None
                self.navidrome_status = ""

                for item in self.database.all():
                    self.database.update(item["wish"], library_checked=None)

        self.seen_settings = (navidrome, local)

    def install_settings_size(self):
        """Open this plugin's settings window bigger. Nicotine+ has no option for that, so
        wrap the method that fills the window in. Other plugins (Telegram Notify, Anti-Leecher)
        may wrap it too, so ours can be switched off in any order."""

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

            if not state["active"]:
                return

            plugin.register_settings_size(dialog_class)
            size_settings_window(dialog)

            if getattr(dialog, "plugin_id", None) == plugin.internal_name:
                plugin.hide_secrets(dialog)

        self.register_settings_size(dialog_class)
        dialog_class.update_settings = update_settings
        self.size_hook = (dialog_class, original, update_settings, state)

    SECRET_SETTINGS = ("navidrome_api_key", "navidrome_password")

    def hide_secrets(self, dialog):
        """Show the API key and password as *** in the settings window."""

        for name in self.SECRET_SETTINGS:
            entry = getattr(dialog, "option_widgets", {}).get(name)

            try:
                entry.set_visibility(False)
                entry.set_invisible_char("*")
            except Exception:
                pass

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

    @staticmethod
    def get_database_path():
        from pynicotine.config import config
        return os.path.join(config.data_folder_path, "better_wishlist.db")

    def report_from_thread(self, text):
        events.invoke_main_thread(self.log, text)

    # Nicotine+'s wishlist #

    def wishlist(self):
        """Nicotine+'s own wishlist (a list it rotates), or None."""
        try:
            from pynicotine.config import config
            return config.sections["server"]["autosearch"]
        except Exception:
            return None

    def watch_wishlist_searches(self):
        """See each wishlist search as Nicotine+ sends it, by wrapping the method its
        wishlist timer calls. Its class is used, since Nicotine+ objects can't take new
        attributes. Turning the plugin off puts the original back."""

        search = getattr(self.core, "search", None)

        if search is None or self.original_search is not None:
            return

        cls = type(search)
        original = cls.__dict__.get("do_wishlist_search")

        if original is None:
            return

        # Left behind by an earlier copy of this plugin that couldn't clean up
        original = getattr(original, "better_wishlist_original", original)
        plugin = self

        def do_wishlist_search(search_self, token, text, *args, **kwargs):
            if plugin.database is not None:
                try:
                    plugin.wishlist_searched(token, text)
                except Exception as error:
                    plugin.log("Better Wishlist: %s", error)

            return original(search_self, token, text, *args, **kwargs)

        do_wishlist_search.better_wishlist_original = original
        cls.do_wishlist_search = do_wishlist_search
        self.original_search = (cls, original)

    def unwatch_wishlist_searches(self):
        if self.original_search is not None:
            cls, original = self.original_search
            cls.do_wishlist_search = original

        self.original_search = None

    def term_of_token(self, token, text):
        search = getattr(getattr(self.core, "search", None), "searches", {}).get(token)
        return getattr(search, "term", None) or text

    def wishlist_searched(self, token, text):
        wish = self.term_of_token(token, text)
        item = self.database.get(wish) if self.database is not None else None

        if item is None:
            return

        now = time.time()
        self.database.update(wish, last_searched=now, searches=item["searches"] + 1, bump=0)
        self.searching[token] = {"wish": wish, "found": {}, "until": time.monotonic() + self.COLLECT_SECONDS}
        self.placed = None
        self.changed = True

    def sync_items(self):
        """Keep a row for every wishlist item. Items removed from the wishlist are forgotten,
        unless you've got them (they stay as history)."""

        wishes = self.wishlist()

        if wishes is None or self.database is None:
            return

        now = time.time()
        current = set(wishes)
        known = {item["wish"]: item for item in self.database.all()}

        for wish in wishes:
            if wish not in known:
                self.database.add(wish, now)
                self.changed = True
                self.queue_check(wish)

            elif known[wish]["state"] == GOT and known[wish]["removed"]:
                # You added it again after it was removed as got: want it again
                self.database.update(wish, state=WANTED, note=None, done=None, source=None, misses=0,
                                     removed=0, library_checked=now)
                self.changed = True

        for wish, item in known.items():
            if wish not in current and item["state"] != GOT:
                self.database.delete(wish)
                self.changed = True

    # Choosing what to search #

    def gap_seconds(self, item):
        gap = self.FIRST_GAP_HOURS * 3600 * 2 ** min(item["misses"], 12)
        return min(gap, int(self.settings["max_gap_days"]) * 86400)

    def pick_next(self, now=None):
        """The item that most needs a search: a bumped one, else a new one, else the most
        overdue for its gap."""

        now = now or time.time()
        best, best_score = None, None

        for item in self.database.all():
            if item["state"] != WANTED:
                continue

            if item["bump"]:
                score = (3, item["bump"])
            elif not item["last_searched"]:
                score = (2, item["added"])
            else:
                score = (1, (now - item["last_searched"]) / self.gap_seconds(item))

            if best_score is None or score > best_score:
                best, best_score = item, score

        return best

    def place_next(self):
        """Put the chosen item at the end of Nicotine+'s wishlist, which is the one its timer
        searches next."""

        wishes = self.wishlist()

        if not self.settings["smart_order"] or not wishes or self.database is None:
            return

        item = self.pick_next()

        if item is None:
            # Only items you've got or that are downloading: search something not kept as done
            skipped = {other["wish"] for other in self.database.all() if other["state"] != WANTED}
            waiting = [wish for wish in wishes if wish not in skipped]

            if not waiting or wishes[-1] in waiting:
                return

            item = {"wish": waiting[0]}

        wish = item["wish"]

        if wish in wishes and wishes[-1] != wish:
            wishes.remove(wish)
            wishes.append(wish)

        if self.placed != wish:
            self.placed = wish
            self.changed = True

    def search_soon(self, wish):
        """Search this one next."""

        item = self.database.get(wish)

        if item is not None:
            self.database.update(wish, bump=int(time.time()), state=WANTED if item["state"] == GOT else item["state"])
            self.place_next()
            self.changed = True

    # Results #

    def on_search_response(self, msg):
        collecting = self.searching.get(msg.token)

        if collecting is None or not msg.list:
            return

        users = getattr(self.core, "users", None)

        if msg.username == getattr(users, "login_username", None):
            return

        for _code, path, size, _ext, attrs in msg.list:
            folder, _sep, name = str(path).rpartition("\\")
            result = collecting["found"].setdefault((msg.username, folder), {
                "user": msg.username, "folder": folder, "files": [],
                "free": bool(msg.freeulslots), "speed": msg.ulspeed or 0, "queue": msg.inqueue or 0})
            extension = os.path.splitext(name)[1].lstrip(".").lower()
            bitrate = (attrs or {}).get(0) or 0
            result["files"].append((name, size or 0, extension, bitrate))

    def rules(self, item):
        """This item's rules, with the defaults from the settings filled in."""

        own = item.get("rules") or {}
        default_format = next((key for key, label in FORMATS if label == self.settings["format"]), "any")
        auto = own.get("auto")

        return {
            "format": own.get("format") or default_format,
            "min_files": int(own["min_files"]) if own.get("min_files") is not None else int(self.settings["min_files"]),
            "min_bitrate": int(own["min_bitrate"]) if own.get("min_bitrate") is not None
            else int(self.settings["min_bitrate"]),
            "exclude": [word for part in str(own["exclude"] if own.get("exclude") is not None
                                             else self.settings["exclude"]).split(",")
                        for word in words_of(part)],
            "min_size_mb": int(own.get("min_size_mb") or 0),
            "max_size_mb": int(own.get("max_size_mb") or 0),
            "auto": bool(self.settings["auto_download"]) if auto in (None, "default") else auto == "on"
        }

    def is_blocked_user(self, user):
        network_filter = getattr(self.core, "network_filter", None)

        if network_filter is None:
            return False

        for check in ("is_user_banned", "is_user_ignored"):
            try:
                if getattr(network_filter, check)(user):
                    return True
            except Exception:
                pass

        return False

    def judge(self, wish, result, rules):
        """(passes, summary) of one folder against the item's rules."""

        extensions = FORMAT_EXTENSIONS.get(rules["format"], AUDIO)
        good = [(name, size, extension, bitrate) for name, size, extension, bitrate in result["files"]
                if extension in extensions
                and (extension in LOSSLESS or not bitrate or bitrate >= rules["min_bitrate"])]
        folder_words = set(words_of(result["folder"].replace("\\", " ")))
        all_words = folder_words.union(*(words_of(os.path.splitext(name)[0]) for name, *_rest in good))
        size = sum(file[1] for file in good)
        formats = sorted({file[2] for file in good})
        bitrates = [file[3] for file in good if file[3] and file[2] not in LOSSLESS]
        summary = "%s, %s, %s" % (
            plural(len(good), "file"),
            "/".join(formats).upper() + (" %d" % max(bitrates) if bitrates else ""),
            format_size(size))

        if not good or len(good) < rules["min_files"]:
            return False, summary

        if not text_matches(wish, all_words):
            return False, summary

        if any(word in folder_words for word in rules["exclude"]):
            return False, summary

        if rules["min_size_mb"] and size < rules["min_size_mb"] * 1024 * 1024:
            return False, summary

        if rules["max_size_mb"] and size > rules["max_size_mb"] * 1024 * 1024:
            return False, summary

        result["good_files"] = len(good)
        result["lossless"] = sum(1 for file in good if file[2] in LOSSLESS)
        result["bitrate"] = max(bitrates) if bitrates else 0
        result["size"] = size
        return True, summary

    @staticmethod
    def rank(result):
        # Free slot first, then lossless, bitrate, more files, faster and shorter queue
        return (result["free"], result["lossless"] > 0, result["bitrate"], result["good_files"], result["speed"],
                -result["queue"])

    def candidates(self, wish, found, item):
        rules = self.rules(item)
        tried = set(item.get("tried") or [])
        own = getattr(getattr(self.core, "users", None), "login_username", None)
        good = []

        for result in found.values():
            if result["user"] == own or self.is_blocked_user(result["user"]):
                continue

            if "%s\n%s" % (result["user"], result["folder"]) in tried:
                continue

            passes, summary = self.judge(wish, result, rules)

            if passes:
                result["summary"] = summary
                good.append(result)

        good.sort(key=self.rank, reverse=True)
        return good

    def finish_search(self, token):
        collecting = self.searching.pop(token)
        wish = collecting["wish"]
        item = self.database.get(wish)

        if item is None:
            return

        good = self.candidates(wish, collecting["found"], item)
        now = time.time()
        self.changed = True

        if not good:
            self.database.update(wish, misses=item["misses"] + 1)
            return

        best = good[0]
        sources = [{"user": result["user"], "folder": result["folder"], "summary": result["summary"]}
                   for result in good[:self.ALTERNATES + 1]]
        old = item["best"] or {}
        # Told you about this folder already: don't tell you again
        told = bool(old.get("told")) and (old.get("user"), old.get("folder")) == (best["user"], best["folder"])
        self.database.update(wish, misses=0, last_found=now, best={
            "user": best["user"], "folder": best["folder"], "summary": best["summary"], "free": best["free"],
            "time": now, "alternates": sources[1:], "told": told})

        if item["state"] != WANTED:
            return

        if item["maybe"]:
            self.log("Better Wishlist: found \"%s\", but waiting for your answer: do you already have it?", wish)
            return

        if not self.rules(item)["auto"]:
            self.offer(wish)
            return

        if self.downloads_today() >= int(self.settings["max_per_day"]):
            self.log("Better Wishlist: found \"%s\", but %d items have already downloaded by themselves today. "
                     "Download it from the Wishlist+ tab, or raise the limit.", (wish, int(self.settings["max_per_day"])))
            self.offer(wish, "%d items have already downloaded by themselves today." % int(self.settings["max_per_day"]))
            return

        if self.check_already_have(wish):
            return

        if self.database.get(wish)["maybe"]:
            # Asked you just now
            return

        self.start_download(wish, sources[0], sources[1:], automatic=True)

    def offer(self, wish, note=None):
        """Tell you on Telegram about a find that isn't downloading by itself, once for each folder."""

        if not self.settings["tell_finds"] or not self.settings["telegram"]:
            return

        def waiting():
            item = self.database.get(wish)
            return item is None or item["state"] != WANTED or item["maybe"] or not item["best"] \
                or item["best"].get("told")

        if waiting() or self.check_already_have(wish) or waiting():
            return

        item = self.database.get(wish)
        best = dict(item["best"], told=True)
        self.database.update(wish, best=best)
        folder_name = best["folder"].rpartition("\\")[2] or best["folder"]
        key = wish_key(wish)
        self.tell("🎵 Wishlist: found %s\n%s from %s (%s%s)%s" % (
            wish, folder_name, best["user"], best.get("summary", ""), ", free slot" if best.get("free") else "",
            "\n" + note if note else ""), buttons=[[
                {"text": "⬇️ Download", "callback_data": "bw:d:" + key},
                {"text": "⏭️ Not this one", "callback_data": "bw:x:" + key}]])

    def downloads_today(self):
        return self.database.count_started_since(time.time() - 86400)

    # Downloading #

    def start_download(self, wish, source, alternates, automatic=False):
        downloads = getattr(self.core, "downloads", None)

        if downloads is None:
            return False

        # Remembered, so Nicotine+'s "Download 100+ files?" window doesn't wait for a click
        self.started_folders[(source["user"], source["folder"])] = time.monotonic()
        downloads.enqueue_folder(source["user"], source["folder"])
        self.database.update(wish, state=DOWNLOADING, source=source, alternates=alternates, started=time.time(),
                             note=None)
        folder_name = source["folder"].rpartition("\\")[2] or source["folder"]
        self.log("Better Wishlist: downloading \"%s\": %s from %s (%s)%s.",
                 (wish, folder_name, source["user"], source.get("summary", ""),
                  ", found by the wishlist" if automatic else ""))

        if automatic:
            self.tell("⬇️ Wishlist: downloading %s\n%s from %s (%s)" % (
                wish, folder_name, source["user"], source.get("summary", "")))

        self.changed = True
        return True

    # Nicotine+ asks "Download 106 files?" in its own window when a folder has more than 100
    # files, and waits for a click there. Folders Better Wishlist starts download anyway: you
    # chose to download them, or set the item to download by itself.

    STARTED_FOLDER_SECONDS = 3600

    def hook_large_folders(self):
        all_callbacks = getattr(events, "_callbacks", None)

        if all_callbacks is not None:
            claim_large_folders(all_callbacks.setdefault(LARGE_FOLDER_EVENT, []),
                                self.is_started_folder, self.on_large_folder)

    def unhook_large_folders(self):
        callbacks = getattr(events, "_callbacks", {}).get(LARGE_FOLDER_EVENT)

        if callbacks is not None:
            release_large_folders(callbacks, self.is_started_folder, self.on_large_folder)

    def is_started_folder(self, username, folder_path):
        return (username, folder_path) in self.started_folders

    def on_large_folder(self, username, folder_path, num_files, download_callback, callback_args):
        if self.started_folders.pop((username, folder_path), None) is None:
            return

        self.log("Better Wishlist: %s from %s has %d files, downloading them all.",
                 (folder_path, username, num_files))
        download_callback(*callback_args)

    def download_best(self, wish):
        """Download the best find of an item now (from the tab)."""

        item = self.database.get(wish)

        if item is None or not item["best"]:
            return False

        best = item["best"]
        return self.start_download(wish, {"user": best["user"], "folder": best["folder"],
                                          "summary": best.get("summary", "")}, list(best.get("alternates") or []))

    def skip_best(self, wish):
        """Not this folder: never pick it again for this item."""

        item = self.database.get(wish)

        if item is None or not item["best"]:
            return False

        best = item["best"]
        self.database.update(wish, best=None,
                             tried=list(item["tried"] or []) + ["%s\n%s" % (best["user"], best["folder"])])
        self.changed = True
        return True

    def folder_transfers(self, user, folder):
        downloads = getattr(self.core, "downloads", None)
        transfers = getattr(downloads, "transfers", None) or {}
        prefix = folder + "\\"
        return [transfer for transfer in list(transfers.values())
                if transfer.username == user and str(transfer.virtual_path).startswith(prefix)
                and "\\" not in str(transfer.virtual_path)[len(prefix):]]

    def check_downloads(self, now=None):
        now = now or time.time()

        for item in self.database.all():
            if item["state"] != DOWNLOADING or not item["source"]:
                continue

            # The tab shows how far it got
            self.changed = True
            source = item["source"]
            transfers = self.folder_transfers(source["user"], source["folder"])
            started = item["started"] or now

            if not transfers:
                if now - started > self.NO_FILES_MINUTES * 60:
                    self.try_next_source(item, "didn't send its files")
                continue

            finished = sum(1 for transfer in transfers if transfer.status == FINISHED)
            working = [transfer for transfer in transfers if transfer.status in WORKING]

            if working:
                moving = finished or any(transfer.status == "Transferring" or (transfer.current_byte_offset or 0) > 0
                                         for transfer in working)

                if not moving and now - started > int(self.settings["switch_after_hours"]) * 3600:
                    downloads = self.core.downloads
                    downloads.abort_downloads(transfers, status="Cancelled")
                    downloads.clear_downloads(downloads=transfers)
                    self.try_next_source(item, "hadn't started after %s" % plural(
                        int(self.settings["switch_after_hours"]), "hour"))
                continue

            if not finished:
                self.try_next_source(item, "failed")
                continue

            self.download_done(item, finished, len(transfers))

    def try_next_source(self, item, reason):
        wish, source = item["wish"], item["source"]
        tried = list(item["tried"] or []) + ["%s\n%s" % (source["user"], source["folder"])]
        alternates = list(item["alternates"] or [])
        self.database.update(wish, tried=tried)
        self.log("Better Wishlist: \"%s\" from %s %s.", (wish, source["user"], reason))
        self.changed = True

        if alternates:
            self.start_download(wish, alternates[0], alternates[1:])
            return

        self.database.update(wish, state=WANTED, source=None, alternates=[], note="Last source %s" % reason)
        self.search_soon(wish)

    def download_done(self, item, finished, total):
        wish, source = item["wish"], item["source"]
        folder_name = source["folder"].rpartition("\\")[2] or source["folder"]
        partly = "" if finished == total else " (%d of %d files, the rest failed)" % (finished, total)
        self.mark_got(wish, "Downloaded %s from %s%s" % (folder_name, source["user"], partly),
                      remove=self.settings["remove_when_downloaded"])
        self.log("Better Wishlist: got \"%s\"%s.", (wish, partly))
        self.tell("✅ Wishlist: got %s%s\n%s from %s" % (wish, partly, folder_name, source["user"]))

    def mark_got(self, wish, note, remove):
        self.database.update(wish, state=GOT, note=note, done=time.time(), alternates=[], maybe=None,
                             removed=int(bool(remove)))
        self.changed = True

        if remove:
            search = getattr(self.core, "search", None)

            if search is not None and wish in (self.wishlist() or []):
                search.remove_wish(wish)

    # Already have #

    def local_folders(self, kind):
        """(word sets of the folders in your shares or downloads folder, every word in them),
        kept for a while."""

        cached = self.local_cache.get(kind)

        if cached is not None and time.monotonic() - cached[0] < self.LOCAL_CACHE_SECONDS:
            return cached[1]

        folders = set()

        try:
            if kind == "shares":
                for path in getattr(getattr(self.core, "shares", None), "file_path_index", None) or []:
                    folders.add(str(path).rpartition("\\")[0])
            else:
                root = self.core.downloads.get_default_download_folder()

                for current, names, _files in os.walk(root):
                    depth = os.path.relpath(current, root).count(os.sep)

                    if depth >= self.MAX_DOWNLOADS_FOLDER_DEPTH - 1:
                        names[:] = []

                    for name in names:
                        folders.add(os.path.relpath(os.path.join(current, name), root))
        except Exception:
            pass

        word_sets = [(folder, set(words_of(folder.replace("\\", " ").replace("/", " ")))) for folder in folders]
        index = {}

        for number, (_folder, words) in enumerate(word_sets):
            for word in words:
                index.setdefault(word, []).append(number)

        library = {"folders": word_sets, "index": index, "vocabulary": list(index), "close": {}}
        self.local_cache[kind] = (time.monotonic(), library)
        return library

    @staticmethod
    def expand(needed, vocabulary, cache=None):
        """{word: it and the words in vocabulary spelt nearly the same}."""

        expansions = {}

        for word in needed:
            if cache is not None and word in cache:
                expansions[word] = cache[word]
                continue

            close = {word} | set(difflib.get_close_matches(word, vocabulary, n=10, cutoff=0.8) if len(word) > 3
                                 else ())
            expansions[word] = close

            if cache is not None:
                cache[word] = close

        return expansions

    def local_have(self, wish):
        """(kind, where) if you already have it in your shares or downloads folder: kind is
        "exact" or "close" (nearly the same name, to ask you about). Else (None, "")."""

        wanted, partial, _excluded = parse_wish(wish)

        if len(wanted) + len(partial) < 2:
            # One word is usually just an artist: having one album isn't having it
            return None, ""

        close = (0.0, "")

        for kind, setting, where in (("shares", "check_shares", "In your shares"),
                                     ("downloads", "check_downloads_folder", "In your downloads folder")):
            if not self.settings[setting]:
                continue

            library = self.local_folders(kind)
            expansions = self.expand(wanted + partial, library["vocabulary"], library["close"])

            # Only folders with at least one of the words (or one spelt nearly the same)
            numbers = {number for close in expansions.values() for word in close
                       for number in library["index"].get(word, ())}

            for number in sorted(numbers):
                folder, words = library["folders"][number]
                match, score = closeness(wish, words, expansions)

                if match == "exact":
                    return "exact", "%s: %s" % (where, folder.replace("\\", "/"))

                if match == "close" and score > close[0]:
                    close = (score, "%s: %s" % (where, folder.replace("\\", "/")))

        return ("close", close[1]) if close[1] else (None, "")

    def navidrome_ready(self):
        has_login = str(self.settings["navidrome_api_key"]).strip() or str(self.settings["navidrome_user"]).strip()
        return bool(str(self.settings["navidrome_url"]).strip() and has_login)

    CHECK_BUDGET = 0.25     # seconds of library checks a tick, so Nicotine+ doesn't freeze

    def queue_check(self, wish):
        if wish not in self.check_queue:
            self.check_queue.append(wish)

    def check_queued(self):
        until = time.monotonic() + self.CHECK_BUDGET

        while self.check_queue and time.monotonic() < until:
            wish = self.check_queue.pop(0)
            item = self.database.get(wish)

            if item is not None and item["state"] == WANTED:
                self.check_already_have(wish)

    def check_already_have(self, wish):
        """Look in your shares and downloads folder now, and ask Navidrome. Returns True if
        you have it (exactly)."""

        kind, where = self.local_have(wish)

        if kind == "exact":
            self.got_already(wish, where)
            return True

        if kind == "close":
            self.maybe_have(wish, where)

        self.ask_library(wish)
        return False

    # Wait this long before asking Navidrome again after it didn't answer, then the next one
    NAVIDROME_RETRY_MINUTES = (1, 2, 5, 15, 30, 60)

    def navidrome_waiting(self):
        """True while waiting to ask Navidrome again after it didn't answer."""
        return self.navidrome_down is not None and time.monotonic() < self.navidrome_down["until"]

    def navidrome_failed(self, error):
        failures = (self.navidrome_down or {}).get("failures", 0) + 1
        minutes = self.NAVIDROME_RETRY_MINUTES[min(failures, len(self.NAVIDROME_RETRY_MINUTES)) - 1]
        self.navidrome_down = {"failures": failures, "until": time.monotonic() + minutes * 60, "error": error}
        self.navidrome_status = "❌ not answering (%s), asking again in %s" % (error, plural(minutes, "minute"))
        self.changed = True
        self.log("Better Wishlist: can't ask Navidrome (%s). Asking again in %s.", (error, plural(minutes, "minute")))

    def navidrome_answers(self, how="answers"):
        if self.navidrome_down is not None:
            self.log("Better Wishlist: Navidrome answers again.")

        self.navidrome_down = None
        self.navidrome_status = "✅ " + how
        self.changed = True

    def test_navidrome(self):
        """Ask Navidrome whether it answers with these details. Returns what's happening; the
        answer goes to the log and the Wishlist+ tab."""

        if not self.navidrome_ready():
            return "Fill in the Navidrome address, and an API key or a username and password, first."

        if self.navidrome is None:
            return "Better Wishlist isn't running."

        self.navidrome_status = "⏳ asking…"
        self.changed = True
        self.navidrome.test(self.settings, self.test_answer_from_thread)
        return "Asking Navidrome. The answer shows in the log and the Wishlist+ tab."

    def test_answer_from_thread(self, answer, error):
        events.invoke_main_thread(self.test_answer, answer, error)

    def test_answer(self, answer, error):
        if error:
            self.navidrome_status = "❌ " + error
            self.changed = True
            self.log("Better Wishlist: Navidrome test failed: %s.", error)
            return

        self.navidrome_answers(answer)
        self.log("Better Wishlist: Navidrome test: %s.", answer)

    def ask_library(self, wish):
        if not self.navidrome_ready() or self.navidrome is None or wish in self.library_asked:
            return

        if self.navidrome_waiting():
            return

        wanted, partial, _excluded = parse_wish(wish)

        if len(wanted) + len(partial) < 2:
            return

        self.library_asked.add(wish)
        self.navidrome.check(self.settings, wish, self.library_answer_from_thread)

    def library_answer_from_thread(self, wish, found, error=None):
        events.invoke_main_thread(self.library_answer, wish, found, error)

    def library_answer(self, wish, found, error=None):
        self.library_asked.discard(wish)
        self.changed = True

        if error:
            self.navidrome_failed(error)

        elif found is not None and (self.navidrome_down is not None or not self.navidrome_status):
            self.navidrome_answers()

        if self.database is None:
            return

        item = self.database.get(wish)

        if item is None or found is None:
            # Gone, or Navidrome couldn't be asked: try again later
            return

        self.database.update(wish, library_checked=time.time())
        kind, description = found

        if item["state"] != WANTED or not kind:
            return

        if kind == "exact":
            self.got_already(wish, "In Navidrome: %s" % description)
        else:
            self.maybe_have(wish, "In Navidrome: %s" % description)

    def check_library_now(self):
        """Ask Navidrome about items not asked about for a while, a few at a time."""

        if not self.navidrome_ready() or self.navidrome_waiting():
            return

        cutoff = time.time() - self.LIBRARY_CHECK_HOURS * 3600

        for item in self.database.all():
            if len(self.library_asked) >= 3:
                return

            if item["state"] == WANTED and (item["library_checked"] or 0) < cutoff:
                self.ask_library(item["wish"])

    def check_everything_now(self, wishes=None):
        """Check these items (or every item you want) against your shares, downloads folder
        and Navidrome now. Returns how many were checked."""

        self.local_cache.clear()
        # You asked: try Navidrome now, even if it didn't answer a moment ago
        self.navidrome_down = None
        items = [item for item in self.database.all() if item["state"] == WANTED
                 and (wishes is None or item["wish"] in wishes)]

        for item in items:
            self.queue_check(item["wish"])

        self.check_queued()

        self.changed = True
        self.log("Better Wishlist: checking %s against your library%s.", (
            plural(len(items), "item"), " and Navidrome" if self.navidrome_ready() else ""))
        return len(items)

    def got_already(self, wish, where):
        remove = self.settings["already_have"] == self.HAVE_REMOVE
        self.mark_got(wish, where, remove=remove)
        self.log("Better Wishlist: you already have \"%s\" (%s)%s.",
                 (wish, where, ", removed it from the wishlist" if remove else ""))
        self.tell("📚 Wishlist: you already have %s\n%s%s" % (
            wish, where, "\nRemoved it from the wishlist." if remove else ""))

    def maybe_have(self, wish, where):
        """Something with nearly the same name: ask you, once for each thing found."""

        item = self.database.get(wish)

        if item is None or item["state"] != WANTED or where in (item["not_it"] or []):
            return

        if (item["maybe"] or {}).get("where") == where:
            return

        self.database.update(wish, maybe={"where": where, "time": time.time()})
        self.changed = True
        self.log("Better Wishlist: you may already have \"%s\" (%s). Answer in the Wishlist+ tab.", (wish, where))
        key = wish_key(wish)
        self.tell("❓ Wishlist: do you already have %s?\nFound something close: %s" % (wish, where), buttons=[[
            {"text": "✅ Yes, I have it", "callback_data": "bw:y:" + key},
            {"text": "❌ No, keep looking", "callback_data": "bw:n:" + key}]])

    def answer_maybe(self, wish, have_it):
        """Your answer to "do you already have it?". Returns what happened."""

        item = self.database.get(wish)

        if item is None or not item["maybe"]:
            return "Already answered."

        where = item["maybe"]["where"]

        if have_it:
            self.database.update(wish, maybe=None)
            self.got_already(wish, where)
            return "✅ Marked \"%s\" as got." % wish

        self.database.update(wish, maybe=None, not_it=list(item["not_it"] or []) + [where])
        self.changed = True
        self.log("Better Wishlist: \"%s\" isn't %s, still looking.", (wish, where))
        return "🔎 Still looking for \"%s\"." % wish

    def answer_telegram_button(self, value):
        """A button from Telegram Notify: "y:<key>" / "n:<key>" answer "do you already have it?",
        "d:<key>" downloads the best find and "x:<key>" skips it. Returns the answer."""

        answer, _sep, key = str(value).partition(":")

        if self.database is None:
            return "Better Wishlist isn't running."

        item = next((item for item in self.database.all() if wish_key(item["wish"]) == key), None)

        if item is None:
            return "That item isn't on the wishlist any more."

        wish = item["wish"]

        if answer in ("d", "x"):
            if item["state"] == DOWNLOADING:
                return "\"%s\" is already downloading." % wish

            if item["state"] != WANTED:
                return "You already have \"%s\"." % wish

            if not item["best"]:
                return "Nothing to download for \"%s\" right now. Still looking." % wish

            best = item["best"]
            folder_name = best["folder"].rpartition("\\")[2] or best["folder"]

            if answer == "x":
                self.skip_best(wish)
                self.log("Better Wishlist: skipped %s from %s for \"%s\" (asked from Telegram).",
                         (folder_name, best["user"], wish))
                return "⏭️ Skipped that one. Still looking for \"%s\"." % wish

            if not self.download_best(wish):
                return "Couldn't start the download."

            return "⬇️ Downloading \"%s\": %s from %s." % (wish, folder_name, best["user"])

        return self.answer_maybe(wish, answer == "y")

    def find_another_copy(self, wish, user, folders):
        """Download Checker turned down an album you downloaded (e.g. fake FLAC): want it
        again, without that copy. Finds the item it came from by who and which folder, else
        adds wish as a new item. Returns what happened, for Telegram."""

        if self.database is None:
            return None

        folders = [folder for folder in folders if folder]

        def came_from(item):
            source = item.get("source") or {}
            folder = source.get("folder") or ""
            return source.get("user") == user and folder and any(
                path == folder or path.startswith(folder + "\\") for path in folders)

        item = next((item for item in self.database.all() if came_from(item)), None) or self.database.get(wish)

        if item is None:
            self.database.add(wish, time.time())
            item = self.database.get(wish)

        wish = item["wish"]

        if item["state"] == DOWNLOADING:
            return "\"%s\" is already downloading again." % wish

        tried = list(item["tried"] or [])
        source = item.get("source") or {}
        copies = ["%s\n%s" % (user, folder) for folder in folders]

        if source.get("user") == user and source.get("folder"):
            copies.append("%s\n%s" % (user, source["folder"]))

        tried += [copy for copy in dict.fromkeys(copies) if copy not in tried]
        self.database.update(wish, tried=tried)
        self.want_again(wish)
        self.changed = True
        self.log("Better Wishlist: looking for another copy of \"%s\", not the one from %s (Download Checker "
                 "turned it down).", (wish, user or "that user"))
        return "🔎 Looking for another copy of \"%s\"%s." % (wish, ", not the one from %s" % user if user else "")

    def want_again(self, wish):
        item = self.database.get(wish)

        if item is None:
            return

        self.database.update(wish, state=WANTED, note=None, done=None, source=None, misses=0, removed=0,
                             library_checked=time.time())
        search = getattr(self.core, "search", None)

        if search is not None and wish not in (self.wishlist() or []):
            search.add_wish(wish)

        self.search_soon(wish)

    def search_now(self, wish, switch_page=True):
        """Search for an item now, as a normal search, without waiting for the wishlist timer.
        It opens in Nicotine+'s Search Files tab, and its results count like a wishlist
        search's (downloaded by themselves or sent to Telegram). Returns what happened."""

        item = self.database.get(wish) if self.database is not None else None
        search = getattr(self.core, "search", None)

        if item is None:
            return "That item isn't on the wishlist any more."

        if search is None:
            return "Nicotine+ can't search right now."

        if getattr(getattr(self.core, "users", None), "login_status", 2) == 0:
            return "Not connected to Soulseek."

        search.do_search(wish, "global", switch_page=switch_page)
        token = search.token
        self.database.update(wish, last_searched=time.time(), searches=item["searches"] + 1, bump=0)
        self.searching[token] = {"wish": wish, "found": {}, "until": time.monotonic() + self.COLLECT_SECONDS}
        self.changed = True
        self.log("Better Wishlist: searching for \"%s\" now.", wish)
        return "Searching for \"%s\" now. Results in about %d seconds." % (wish, self.COLLECT_SECONDS)

    def rename_item(self, old, new):
        """Change what an item searches for. Its rules stay; what it found so far is forgotten,
        and it's searched again soon. Returns (changed, message)."""

        new = " ".join(str(new).split())
        item = self.database.get(old) if self.database is not None else None

        if item is None:
            return False, "That item isn't on the wishlist any more."

        if not new or new == old:
            return False, ""

        if self.database.get(new) is not None or new in (self.wishlist() or []):
            return False, "\"%s\" is already on your wishlist." % new

        self.database.rename(old, new)

        if item["state"] != DOWNLOADING:
            # Something else to look for: start afresh, keeping the rules
            self.database.update(new, state=WANTED, best=None, tried=[], maybe=None, not_it=[], note=None,
                                 done=None, removed=0, misses=0, last_searched=None, library_checked=None,
                                 source=None, alternates=[])

        search = getattr(self.core, "search", None)

        if search is not None:
            if old in (self.wishlist() or []):
                search.remove_wish(old)

            search.add_wish(new)

        for token, collecting in list(self.searching.items()):
            if collecting["wish"] == old:
                # Results for the old words
                del self.searching[token]

        self.library_asked.discard(old)
        self.check_queue = [wish for wish in self.check_queue if wish != old]

        if self.placed == old:
            self.placed = None

        self.log("Better Wishlist: changed \"%s\" to \"%s\".", (old, new))

        if item["state"] != DOWNLOADING:
            self.queue_check(new)
            self.search_soon(new)

        self.changed = True
        return True, "Changed to \"%s\"." % new

    def remove_item(self, wish):
        search = getattr(self.core, "search", None)

        if search is not None and wish in (self.wishlist() or []):
            search.remove_wish(wish)

        self.database.delete(wish)
        self.changed = True

    def set_rules(self, wish, rules):
        clean = {name: value for name, value in rules.items()
                 if name in RULE_NAMES and value not in (None, "", "default")}
        self.database.update(wish, rules=clean)
        self.changed = True

    # Telegram #

    def tell(self, text, buttons=None):
        if not self.settings["telegram"]:
            return

        handler = getattr(self.core, "pluginhandler", None)

        for plugin in list(getattr(handler, "enabled_plugins", {}).values()):
            if plugin is not self and "telegram" in str(getattr(plugin, "internal_name", "")).lower() \
                    and hasattr(plugin, "notify"):
                try:
                    plugin.notify(text, "wishlist", buttons=buttons)
                except Exception as error:
                    self.log("Better Wishlist: couldn't tell Telegram Notify: %s", error)
                return

    # Timer #

    def tick(self):
        if self.database is None:
            return

        self.watch_wishlist_searches()
        self.install_settings_size()
        self.notice_settings()
        self.sync_items()
        self.check_queued()
        self.place_next()
        now = time.monotonic()

        for key, started in list(self.started_folders.items()):
            if now - started > self.STARTED_FOLDER_SECONDS:
                # Nicotine+ never got the folder's contents (or it was small)
                del self.started_folders[key]

        for token, collecting in list(self.searching.items()):
            if now >= collecting["until"]:
                self.finish_search(token)

        if now >= self.next_download_check:
            self.next_download_check = now + self.DOWNLOAD_CHECK_SECONDS
            self.check_downloads()
            self.check_library_now()

        self.update_main_tab()

        if self.main_tab is not None and self.changed:
            self.changed = False

            try:
                self.main_tab.refresh()
            except Exception as error:
                self.log("Better Wishlist: couldn't update the Wishlist+ tab: %s", error)

    # What the tab and command show #

    def describe_item(self, item, now=None):
        """(headline, details) for one item."""

        now = now or time.time()
        state = item["state"]

        if state == GOT:
            return "✅ Got it", item["note"] or ""

        if state == DOWNLOADING and item["source"]:
            source = item["source"]
            transfers = self.folder_transfers(source["user"], source["folder"])
            finished = sum(1 for transfer in transfers if transfer.status == FINISHED)
            progress = "%d of %d files" % (finished, len(transfers)) if transfers else "asking for the files"
            folder_name = source["folder"].rpartition("\\")[2] or source["folder"]
            return "⬇️ Downloading", "%s from %s, %s, started %s" % (
                folder_name, source["user"], progress, format_ago(now - (item["started"] or now)))

        parts = []

        if item["maybe"]:
            parts.append("do you already have it? %s" % item["maybe"]["where"])

        if item["wish"] == self.placed and self.settings["smart_order"]:
            parts.append("searched next")
        elif item["last_searched"]:
            parts.append("searched %s (%s)" % (format_ago(now - item["last_searched"]),
                                               plural(item["searches"], "time")))
        else:
            parts.append("not searched yet")

        if item["best"]:
            best = item["best"]
            folder_name = best["folder"].rpartition("\\")[2] or best["folder"]
            parts.append("best find: %s from %s (%s)" % (folder_name, best["user"], best.get("summary", "")))
        elif item["searches"]:
            parts.append("nothing that fits its rules yet")

        if item["note"]:
            parts.append(item["note"])

        return ("❓ Already have?" if item["maybe"] else "🔎 Wanted"), " · ".join(parts)

    def summary_text(self):
        items = self.database.all() if self.database is not None else []
        counts = {state: sum(1 for item in items if item["state"] == state) for state in (WANTED, DOWNLOADING, GOT)}
        text = "%d wanted · %d downloading · %d got" % (counts[WANTED], counts[DOWNLOADING], counts[GOT])
        interval = getattr(getattr(self.core, "search", None), "wishlist_interval", 0)

        if interval:
            text += " · the server allows one wishlist search every %d min" % max(1, interval // 60)

        if self.placed and self.settings["smart_order"]:
            text += " · next: %s" % self.placed

        if self.navidrome_status and self.navidrome_ready():
            text += " · Navidrome: %s" % self.navidrome_status

        return text

    def wl_command(self, args, **_unused):
        if self.database is None:
            return

        if args.strip().lower() == "check":
            count = self.check_everything_now()
            self.output("Better Wishlist: checking %s against your library. Answers show in the Wishlist+ tab."
                        % plural(count, "item"))
            return

        if args.strip().lower() == "test":
            self.output("Better Wishlist: %s" % self.test_navidrome())
            return

        command, _sep, words = args.strip().partition(" ")

        if command.lower() == "search" and words.strip():
            wish = next((item["wish"] for item in self.database.all()
                         if item["wish"].lower() == " ".join(words.split()).lower()), None)

            if wish is None:
                self.output("Better Wishlist: \"%s\" isn't on the wishlist." % words.strip())
                return

            self.output("Better Wishlist: %s" % self.search_now(wish))
            return

        self.output("Better Wishlist: %s." % self.summary_text())

        for item in self.database.all():
            if item["state"] == DOWNLOADING:
                headline, details = self.describe_item(item)
                self.output("%s %s: %s" % (headline, item["wish"], details))

    # Tab #

    def update_main_tab(self):
        """Add or remove the tab, depending on the setting. Nicotine+ has no official way to
        add one, so everything else keeps working if an update makes this fail."""

        if not self.settings["main_tab"]:
            self.remove_main_tab()
            self.tab_failed = False
            return

        module = sys.modules.get("pynicotine.gtkgui.application")

        if module is None or self.main_tab is not None or self.tab_failed:
            return

        tab = None

        try:
            application = next(
                (owner for callbacks in events._callbacks.values()  # pylint: disable=protected-access
                 for owner in (getattr(callback, "__self__", None) for callback in callbacks)
                 if isinstance(owner, module.Application)), None
            )

            if application is None or application.window is None:
                return

            tab = WishlistTab(self, application)
            tab.install()
            self.main_tab = tab
            self.changed = True
        except Exception as error:
            self.tab_failed = True
            self.log("Better Wishlist: couldn't add the Wishlist+ tab: %s", error)

            if tab is not None:
                self.main_tab = tab
                self.remove_main_tab()

    def remove_main_tab(self):
        tab, self.main_tab = self.main_tab, None

        if tab is None:
            return

        try:
            tab.remove()
        except Exception as error:
            self.log("Better Wishlist: couldn't remove the Wishlist+ tab: %s", error)


class WishlistTab:
    """The Wishlist+ tab: every item with what it found, and its rules. Has the attributes
    Nicotine+ expects from its own tabs."""

    PAGE_ID = "better_wishlist"
    TITLE = "Wishlist+"
    VIEWS = (("wanted", "Wanted"), ("ask", "Already have?"), ("downloading", "Downloading"), ("got", "Got it"),
             ("all", "All"))
    AUTO_CHOICES = (("default", "As in the settings"), ("on", "Yes"), ("off", "No, only show finds"))

    def __init__(self, plugin, application):
        from gi.repository import Gtk

        self.plugin = plugin
        self.application = application
        self.window = application.window
        self.toolbar_default_widget = None
        self.rows = []              # wishes in the list, in order
        self.shown = None           # what the list shows, to only rebuild it when that changes
        self.selected = None        # the item in the editor, when one is selected
        self.chosen = []            # every selected item, in list order
        self.rebuilding = False
        self.loading = False
        self.editor_fitted = False  # the editor got its room once; after that it's where you drag it

        self.page = Gtk.Box(width_request=580, visible=True)
        self.page.id = self.PAGE_ID
        self.container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=True)

        # Nicotine+ moves the title to the header bar, if that is enabled
        self.toolbar = Gtk.Box(visible=False)
        toolbar_content = Gtk.Box(hexpand=True, spacing=6, margin_top=6, margin_bottom=6, margin_start=6,
                                  margin_end=6, visible=True)
        self.toolbar_start_content = Gtk.Box(hexpand=True, visible=True)
        self.toolbar_end_content = Gtk.Box(valign=Gtk.Align.CENTER, visible=True)
        title = Gtk.Label(label=self.TITLE, margin_start=6, visible=True)
        title.get_style_context().add_class("title")

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, vexpand=True, margin_top=12,
                          margin_bottom=12, margin_start=12, margin_end=12, visible=True)

        # Add an item
        add_box = Gtk.Box(spacing=6, visible=True)
        self.add_entry = Gtk.Entry(placeholder_text="Add to the wishlist, e.g. artist album", hexpand=True,
                                   visible=True)
        self.add_entry.connect("activate", self.on_add)
        add_button = Gtk.Button(label="Add and Search", visible=True)
        add_button.connect("clicked", self.on_add)
        add(add_box, self.add_entry)
        add(add_box, add_button)

        summary_box = Gtk.Box(spacing=12, visible=True)
        self.summary = Gtk.Label(xalign=0, wrap=True, hexpand=True, visible=True)
        self.summary.get_style_context().add_class("dim-label")
        check_button = Gtk.Button(label="Check Library Now", visible=True,
                                  tooltip_text="Look for every wanted item in your shares, downloads folder and "
                                               "Navidrome now")
        check_button.connect("clicked", self.on_check_all)
        test_button = Gtk.Button(label="Test Navidrome", visible=True,
                                 tooltip_text="Check that Navidrome answers with the address and login in the "
                                              "plugin's settings")
        test_button.connect("clicked", self.on_test_navidrome)
        add(summary_box, self.summary)
        add(summary_box, test_button)
        add(summary_box, check_button)

        # Which items, and a search box
        filter_box = Gtk.Box(spacing=12, visible=True)
        self.view_combo = Gtk.ComboBoxText(visible=True)

        for view_id, label in self.VIEWS:
            self.view_combo.append(view_id, label)

        self.view_combo.set_active_id("wanted")
        self.view_combo.connect("changed", lambda *_args: self.refresh(force=True))
        self.search_entry = Gtk.SearchEntry(placeholder_text="Find in the wishlist…", hexpand=True, visible=True)
        self.search_entry.connect("search-changed", lambda *_args: self.refresh(force=True))
        add(filter_box, Gtk.Label(label="Show", visible=True))
        add(filter_box, self.view_combo)
        add(filter_box, self.search_entry)

        # Without single click activation, Ctrl and Shift click select several rows, Ctrl+A all of them
        self.list_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.MULTIPLE, activate_on_single_click=False,
                                    visible=True)
        self.list_box.connect("selected-rows-changed", self.on_selection_changed)
        self.create_menu()
        scrolled = Gtk.ScrolledWindow(child=self.list_box, hexpand=True, vexpand=True, min_content_height=80,
                                      hscrollbar_policy=Gtk.PolicyType.NEVER, visible=True)

        self.editor = self.create_editor()

        # Drag the line between the list and the editor to give either more room
        self.paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, wide_handle=True, vexpand=True, visible=True)

        if Gtk.get_major_version() >= 4:
            self.paned.set_start_child(scrolled)
            self.paned.set_end_child(self.editor)
            self.paned.set_resize_start_child(True)
            self.paned.set_resize_end_child(False)
            self.paned.set_shrink_start_child(False)
            self.paned.set_shrink_end_child(True)
        else:
            self.paned.pack1(scrolled, True, False)
            self.paned.pack2(self.editor, False, True)

        for box, widget in (
            (self.toolbar_start_content, title),
            (toolbar_content, self.toolbar_start_content), (toolbar_content, self.toolbar_end_content),
            (self.toolbar, toolbar_content),
            (content, add_box), (content, summary_box), (content, filter_box), (content, self.paned),
            (self.container, self.toolbar), (self.container, content), (self.page, self.container)
        ):
            add(box, widget)

    # Right-click menu of the list #

    MENU = (("search-now", "Search Now"), ("search-next", "Search Next"), ("download", "Download Best Find"),
            ("edit", "Edit…"), ("got", "I Have It"), ("again", "Want It Again"), (None, None), ("remove", "Remove"))

    def create_menu(self):
        from gi.repository import Gio, Gtk

        self.actions = Gio.SimpleActionGroup()
        menu = Gio.Menu()
        section = Gio.Menu()
        menu.append_section(None, section)
        handlers = {"search-now": self.on_search_now, "search-next": self.on_search_next,
                    "download": self.on_download_best, "edit": self.on_edit, "got": self.on_got,
                    "again": self.on_want_again, "remove": self.on_remove}

        for name, label in self.MENU:
            if name is None:
                section = Gio.Menu()
                menu.append_section(None, section)
                continue

            action = Gio.SimpleAction(name=name)
            action.connect("activate", lambda _action, _value, handler=handlers[name]: handler())
            self.actions.add_action(action)
            section.append(label, "wishlist." + name)

        self.list_box.insert_action_group("wishlist", self.actions)

        if Gtk.get_major_version() >= 4:
            self.popover = Gtk.PopoverMenu.new_from_model(menu)
            self.popover.set_parent(self.list_box)
            self.popover.set_has_arrow(False)
            self.right_click = Gtk.GestureClick(button=3)
            self.list_box.add_controller(self.right_click)
        else:
            self.popover = Gtk.Popover.new_from_model(self.list_box, menu)
            # GTK 3 gestures belong to whoever keeps them
            self.right_click = Gtk.GestureMultiPress(widget=self.list_box, button=3)

        self.right_click.connect("pressed", self.on_right_click)

    def on_right_click(self, _gesture, _presses, pos_x, pos_y):
        row = self.list_box.get_row_at_y(int(pos_y))

        if row is None:
            return

        if not row.is_selected():
            # Like file managers: right-clicking outside the selection selects only that row
            self.list_box.unselect_all()
            self.list_box.select_row(row)

        self.show_menu(pos_x, pos_y)

    def show_menu(self, pos_x, pos_y):
        from gi.repository import Gdk

        items = self.target_items()

        if not items:
            return

        wanted = [item for item in items if item["state"] == WANTED]

        for name, enabled in (("search-now", True), ("search-next", bool(wanted)),
                              ("download", any(item["best"] for item in wanted)), ("edit", len(items) == 1),
                              ("got", any(item["state"] != GOT for item in items)),
                              ("again", any(item["state"] == GOT for item in items)), ("remove", True)):
            self.actions.lookup_action(name).set_enabled(enabled)

        rectangle = Gdk.Rectangle()
        rectangle.x, rectangle.y, rectangle.width, rectangle.height = int(pos_x), int(pos_y), 1, 1
        self.popover.set_pointing_to(rectangle)
        self.popover.popup()

    # Editor of the selected item #

    def create_editor(self):
        from gi.repository import Gtk

        frame_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=10, margin_bottom=10,
                            margin_start=10, margin_end=10, visible=True)
        self.editor_title = Gtk.Label(xalign=0, wrap=True, visible=True)
        self.editor_title.get_style_context().add_class("heading")

        # What it searches for, to change it
        name_box = Gtk.Box(spacing=6, visible=True)
        self.name_entry = Gtk.Entry(hexpand=True, visible=True,
                                    tooltip_text="What this item searches for. Change it and press Enter or Change.")
        self.name_entry.connect("activate", self.on_rename)
        rename_button = Gtk.Button(label="Change", visible=True)
        rename_button.connect("clicked", self.on_rename)
        self.rename_message = Gtk.Label(xalign=0, visible=True)
        self.rename_message.get_style_context().add_class("dim-label")

        for widget in (Gtk.Label(label="Search for", visible=True), self.name_entry, rename_button,
                       self.rename_message):
            add(name_box, widget)

        self.name_box = name_box
        self.editor_details = Gtk.Label(xalign=0, wrap=True, selectable=True, visible=True)
        self.editor_details.get_style_context().add_class("dim-label")

        # "Do you already have it?" when something close was found
        self.question = Gtk.Box(spacing=6, visible=False)
        self.question_label = Gtk.Label(xalign=0, wrap=True, hexpand=True, visible=True)
        yes_button = Gtk.Button(label="Yes, I Have It", visible=True)
        yes_button.get_style_context().add_class("suggested-action")
        yes_button.connect("clicked", self.on_answer, True)
        no_button = Gtk.Button(label="No, Keep Looking", visible=True)
        no_button.connect("clicked", self.on_answer, False)

        for widget in (self.question_label, yes_button, no_button):
            add(self.question, widget)

        grid = Gtk.Grid(column_spacing=12, row_spacing=6, visible=True)
        self.format_combo = Gtk.ComboBoxText(visible=True)
        self.format_combo.append("default", "As in the settings")

        for key, label in FORMATS:
            self.format_combo.append(key, label)

        self.auto_combo = Gtk.ComboBoxText(visible=True)

        for key, label in self.AUTO_CHOICES:
            self.auto_combo.append(key, label)

        self.min_files = Gtk.SpinButton(adjustment=Gtk.Adjustment(lower=0, upper=200, step_increment=1),
                                        visible=True)
        self.min_bitrate = Gtk.SpinButton(adjustment=Gtk.Adjustment(lower=0, upper=2000, step_increment=32),
                                          visible=True)
        self.min_size = Gtk.SpinButton(adjustment=Gtk.Adjustment(lower=0, upper=100000, step_increment=50),
                                       visible=True)
        self.max_size = Gtk.SpinButton(adjustment=Gtk.Adjustment(lower=0, upper=100000, step_increment=50),
                                       visible=True)
        self.exclude_entry = Gtk.Entry(placeholder_text="As in the settings", hexpand=True, visible=True)

        for row, (label, widget, note) in enumerate((
                ("Format", self.format_combo, ""),
                ("At least", self.min_files, "audio files (0 = as in the settings)"),
                ("Lowest bitrate", self.min_bitrate, "kbps for MP3 and other lossy files (0 = as in the settings)"),
                ("Skip folders with", self.exclude_entry, "words, separated by commas"),
                ("Size from", self.min_size, "MB (0 = any)"),
                ("Size up to", self.max_size, "MB (0 = any)"),
                ("Download by itself", self.auto_combo, ""))):
            grid.attach(Gtk.Label(label=label, xalign=0, visible=True), 0, row, 1, 1)
            grid.attach(widget, 1, row, 1, 1)
            note_label = Gtk.Label(label=note, xalign=0, wrap=True, visible=True)
            note_label.get_style_context().add_class("dim-label")
            grid.attach(note_label, 2, row, 1, 1)

        # Two rows of buttons, so the tab fits a narrower window
        buttons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, visible=True)
        first_row, second_row = Gtk.Box(spacing=6, visible=True), Gtk.Box(spacing=6, visible=True)
        add(buttons, first_row)
        add(buttons, second_row)
        self.save_button = Gtk.Button(label="Save Rules", visible=True)
        self.save_button.get_style_context().add_class("suggested-action")
        self.save_button.connect("clicked", self.on_save_rules)
        self.search_now_button = Gtk.Button(
            label="Search Now", visible=True,
            tooltip_text="Search now, as a normal search (it opens in Search Files), instead of waiting for "
                         "the wishlist timer")
        self.search_now_button.connect("clicked", self.on_search_now)
        self.search_button = Gtk.Button(label="Search Next", visible=True,
                                        tooltip_text="Search it at the wishlist's next turn")
        self.search_button.connect("clicked", self.on_search_next)
        self.download_button = Gtk.Button(label="Download Best Find", visible=True)
        self.download_button.connect("clicked", self.on_download_best)
        self.check_button = Gtk.Button(label="Check Library", visible=True)
        self.check_button.connect("clicked", self.on_check_one)
        self.got_button = Gtk.Button(label="I Have It", visible=True)
        self.got_button.connect("clicked", self.on_got)
        self.again_button = Gtk.Button(label="Want It Again", visible=True)
        self.again_button.connect("clicked", self.on_want_again)
        self.remove_button = Gtk.Button(label="Remove", visible=True)
        self.remove_button.get_style_context().add_class("destructive-action")
        self.remove_button.connect("clicked", self.on_remove)

        for row, button in ((first_row, self.save_button), (first_row, self.search_now_button),
                            (first_row, self.search_button), (first_row, self.download_button),
                            (second_row, self.check_button), (second_row, self.got_button),
                            (second_row, self.again_button), (second_row, self.remove_button)):
            add(row, button)

        for widget in (self.editor_title, name_box, self.editor_details, self.question, grid, buttons):
            add(frame_box, widget)

        # Scrolls when the line above it is dragged up to make the list bigger
        scrolled = Gtk.ScrolledWindow(child=frame_box, propagate_natural_height=True, min_content_height=60,
                                      visible=True)
        return Gtk.Frame(child=scrolled, visible=False)

    def target_wishes(self):
        """The items the buttons and the menu act on: every selected one."""

        if len(self.chosen) > 1:
            return list(self.chosen)

        return [self.selected] if self.selected else []

    def target_items(self):
        database = self.plugin.database

        if database is None:
            return []

        return [item for item in (database.get(wish) for wish in self.target_wishes()) if item is not None]

    # The list keeps at least this much room when the editor first opens
    LIST_MIN_HEIGHT = 120

    def fit_editor(self):
        """The first time the editor opens, give it the room it needs (once it has a size)."""

        from gi.repository import GLib

        if not self.editor_fitted:
            GLib.idle_add(self.fit_editor_now)

    def fit_editor_now(self):
        from gi.repository import Gtk

        if self.editor_fitted or not self.editor.get_visible():
            return False

        if Gtk.get_major_version() >= 4:
            height, width = self.paned.get_height(), self.paned.get_width()
            natural = self.editor.measure(Gtk.Orientation.VERTICAL, width)[1] if width > 0 else 0
        else:
            height = self.paned.get_allocated_height()
            natural = self.editor.get_preferred_height()[1]

        if height <= 0 or natural <= 0:
            # Not shown yet: when the tab is
            return False

        self.paned.set_position(max(self.LIST_MIN_HEIGHT, height - natural))
        self.editor_fitted = True
        return False

    def load_editor(self):
        items = self.target_items()

        if len(items) > 1:
            self.load_editor_for_several(items)
            self.fit_editor()
            return

        item = items[0] if items else None
        self.editor.set_visible(item is not None)

        if item is None:
            return

        self.fit_editor()

        self.name_box.set_visible(True)
        self.save_button.set_label("Save Rules")
        self.save_button.set_tooltip_text(None)
        self.search_now_button.set_visible(True)

        self.loading = True
        rules = item["rules"] or {}

        if self.name_entry.get_text() != item["wish"]:
            self.name_entry.set_text(item["wish"])
            self.rename_message.set_label("")
        headline, details = self.plugin.describe_item(item)
        self.editor_title.set_label("%s  %s" % (headline, item["wish"]))
        self.editor_details.set_label(details)
        self.format_combo.set_active_id(rules.get("format") or "default")
        self.auto_combo.set_active_id(rules.get("auto") or "default")
        self.min_files.set_value(int(rules.get("min_files") or 0))
        self.min_bitrate.set_value(int(rules.get("min_bitrate") or 0))
        self.min_size.set_value(int(rules.get("min_size_mb") or 0))
        self.max_size.set_value(int(rules.get("max_size_mb") or 0))
        self.exclude_entry.set_text(rules.get("exclude") or "")

        state = item["state"]
        self.update_question(item)
        self.check_button.set_visible(state == WANTED)
        self.search_button.set_visible(state == WANTED)
        self.download_button.set_visible(state == WANTED and bool(item["best"]))
        self.got_button.set_visible(state != GOT)
        self.again_button.set_visible(state == GOT)
        self.loading = False

    def load_editor_for_several(self, items):
        self.editor.set_visible(True)
        self.loading = True
        self.name_box.set_visible(False)
        self.question.set_visible(False)
        self.editor_title.set_label("%d items selected" % len(items))
        names = [item["wish"] for item in items]
        self.editor_details.set_label(", ".join(names[:5]) + (" (+%d more)" % (len(names) - 5) if len(names) > 5 else ""))

        # Rules start empty: applying them gives every selected item the same rules
        self.format_combo.set_active_id("default")
        self.auto_combo.set_active_id("default")

        for spin in (self.min_files, self.min_bitrate, self.min_size, self.max_size):
            spin.set_value(0)

        self.exclude_entry.set_text("")
        self.save_button.set_label("Apply Rules to %d Items" % len(items))
        self.save_button.set_tooltip_text("Give every selected item these rules, in place of its own")

        wanted = [item for item in items if item["state"] == WANTED]
        self.search_now_button.set_visible(True)
        self.check_button.set_visible(bool(wanted))
        self.search_button.set_visible(bool(wanted))
        self.download_button.set_visible(any(item["best"] for item in wanted))
        self.got_button.set_visible(any(item["state"] != GOT for item in items))
        self.again_button.set_visible(any(item["state"] == GOT for item in items))
        self.loading = False

    def update_question(self, item):
        maybe = item["maybe"] if item["state"] == WANTED else None
        self.question.set_visible(bool(maybe))

        if maybe:
            self.question_label.set_label("Do you already have it? Found something close: %s" % maybe["where"])

    def update_details(self):
        if len(self.chosen) > 1:
            return

        item = self.plugin.database.get(self.selected) if self.selected else None

        if item is not None:
            headline, details = self.plugin.describe_item(item)
            self.editor_title.set_label("%s  %s" % (headline, item["wish"]))
            self.editor_details.set_label(details)
            self.update_question(item)

    # List #

    def wanted_items(self):
        view = self.view_combo.get_active_id() or "wanted"
        text = self.search_entry.get_text().strip().lower()
        items = []

        for item in self.plugin.database.all():
            if view == "ask":
                if not (item["state"] == WANTED and item["maybe"]):
                    continue
            elif view != "all" and item["state"] != view:
                continue

            if text and text not in item["wish"].lower():
                continue

            items.append(item)

        return items

    def refresh(self, force=False):
        from gi.repository import Gtk, Pango

        if self.plugin.database is None:
            return

        if not force and not self.container.get_mapped():
            return

        self.summary.set_label(self.plugin.summary_text())
        items = self.wanted_items()
        now = time.time()
        shown = [(item["wish"],) + self.plugin.describe_item(item, now) for item in items]

        if shown != self.shown:
            self.shown = shown

            self.rebuilding = True
            keep = set(self.target_wishes())

            for row in list(self.list_box):
                if isinstance(row, Gtk.ListBoxRow):
                    # (In GTK 4 the right-click menu is a child of the list too)
                    self.list_box.remove(row)

            self.rows = []
            selected_rows = []

            for wish, headline, details in shown:
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=6, margin_bottom=6,
                              margin_start=10, margin_end=10, visible=True)
                top = Gtk.Box(spacing=12, visible=True)
                add(top, Gtk.Label(label=wish, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                                   visible=True))
                add(top, Gtk.Label(label=headline, xalign=1, visible=True))
                details_label = Gtk.Label(label=details, xalign=0, ellipsize=Pango.EllipsizeMode.END, visible=True)
                details_label.get_style_context().add_class("dim-label")
                add(box, top)
                add(box, details_label)
                row = Gtk.ListBoxRow(child=box, visible=True)
                self.list_box.append(row) if hasattr(self.list_box, "append") else self.list_box.add(row)
                self.rows.append(wish)

                if wish in keep:
                    selected_rows.append(row)

            for row in selected_rows:
                self.list_box.select_row(row)

            self.rebuilding = False

        if self.choose([wish for wish in self.target_wishes() if wish in self.rows]):
            self.load_editor()
        else:
            self.update_details()

    def choose(self, wishes):
        """Remember which items are selected. Returns True if that changed."""

        wishes = [wish for wish in self.rows if wish in set(wishes)]
        selected = wishes[0] if len(wishes) == 1 else None

        if wishes == self.chosen and selected == self.selected:
            return False

        self.chosen, self.selected = wishes, selected
        return True

    def on_selection_changed(self, *_args):
        if self.rebuilding:
            return

        rows = self.list_box.get_selected_rows()
        wishes = [self.rows[row.get_index()] for row in rows if 0 <= row.get_index() < len(self.rows)]

        if self.choose(wishes):
            self.load_editor()

    def select_only(self, wish):
        """Select one item in the list (after adding or renaming it)."""

        self.chosen, self.selected = [wish], wish
        self.refresh(force=True)
        self.rebuilding = True
        self.list_box.unselect_all()

        if wish in self.rows:
            self.list_box.select_row(self.list_box.get_row_at_index(self.rows.index(wish)))

        self.rebuilding = False
        self.load_editor()

    # Buttons #

    def on_add(self, *_args):
        wish = " ".join(self.add_entry.get_text().split())
        search = getattr(self.plugin.core, "search", None)

        if not wish or search is None:
            return

        search.add_wish(wish)
        self.plugin.sync_items()
        self.plugin.search_soon(wish)
        self.add_entry.set_text("")
        self.view_combo.set_active_id("wanted")
        self.select_only(wish)

    def on_save_rules(self, *_args):
        if self.loading:
            return

        rules = {
            "format": self.format_combo.get_active_id(),
            "auto": self.auto_combo.get_active_id(),
            "min_files": int(self.min_files.get_value()) or None,
            "min_bitrate": int(self.min_bitrate.get_value()) or None,
            "min_size_mb": int(self.min_size.get_value()) or None,
            "max_size_mb": int(self.max_size.get_value()) or None,
            "exclude": self.exclude_entry.get_text().strip()
        }

        for wish in self.target_wishes():
            self.plugin.set_rules(wish, rules)

        self.refresh(force=True)

    def on_test_navidrome(self, *_args):
        answer = self.plugin.test_navidrome()
        self.plugin.log("Better Wishlist: %s", answer)
        self.refresh(force=True)

    def on_check_all(self, *_args):
        self.plugin.check_everything_now()
        self.refresh(force=True)

    def after_change(self):
        self.refresh(force=True)
        self.load_editor()

    def on_check_one(self, *_args):
        if self.target_wishes():
            self.plugin.check_everything_now(self.target_wishes())
            self.after_change()

    def on_answer(self, _button, have_it):
        if self.selected:
            self.plugin.answer_maybe(self.selected, have_it)
            self.refresh(force=True)
            self.load_editor()

    def on_rename(self, *_args):
        if not self.selected:
            return

        changed, message = self.plugin.rename_item(self.selected, self.name_entry.get_text())

        if changed:
            self.select_only(" ".join(self.name_entry.get_text().split()))

        self.rename_message.set_label(message)

    def on_edit(self, *_args):
        if self.selected:
            self.name_entry.grab_focus()

    # Searching many at once could look like flooding to the server
    SEARCH_NOW_LIMIT = 10

    def on_search_now(self, *_args):
        wishes = self.target_wishes()

        if len(wishes) == 1:
            self.plugin.log("Better Wishlist: %s", self.plugin.search_now(wishes[0]))

        elif wishes:
            for wish in wishes[:self.SEARCH_NOW_LIMIT]:
                # In Search Files, without switching to each one
                self.plugin.search_now(wish, switch_page=False)

            if len(wishes) > self.SEARCH_NOW_LIMIT:
                self.plugin.log("Better Wishlist: searched the first %d of %d items now. Search the rest in a "
                                "minute.", (self.SEARCH_NOW_LIMIT, len(wishes)))

        self.refresh(force=True)

    def on_search_next(self, *_args):
        for item in self.target_items():
            if item["state"] == WANTED:
                self.plugin.search_soon(item["wish"])

        self.refresh(force=True)

    def on_download_best(self, *_args):
        for item in self.target_items():
            if item["state"] == WANTED and item["best"]:
                self.plugin.download_best(item["wish"])

        self.after_change()

    def on_got(self, *_args):
        for item in self.target_items():
            if item["state"] != GOT:
                self.plugin.mark_got(item["wish"], "You said you have it",
                                     remove=self.plugin.settings["already_have"] == self.plugin.HAVE_REMOVE)

        self.after_change()

    def on_want_again(self, *_args):
        for item in self.target_items():
            if item["state"] == GOT:
                self.plugin.want_again(item["wish"])

        self.after_change()

    def on_remove(self, *_args):
        wishes = self.target_wishes()

        if len(wishes) > 1:
            try:
                from pynicotine.gtkgui.widgets.dialogs import OptionDialog
            except ImportError:
                OptionDialog = None

            if OptionDialog is not None and self.window is not None:
                OptionDialog(
                    parent=self.window,
                    title="Remove Items",
                    message="Remove these %d items from the wishlist? Their rules and history are forgotten."
                            % len(wishes),
                    destructive_response_id="ok",
                    callback=self.on_remove_response,
                    callback_data=wishes
                ).present()
                return

        self.remove_wishes(wishes)

    def on_remove_response(self, _dialog, _response_id, wishes):
        # The plugin may have been turned off while the question was open
        if self.plugin.database is not None:
            self.remove_wishes(wishes)

    def remove_wishes(self, wishes):
        for wish in wishes:
            self.plugin.remove_item(wish)

        self.chosen, self.selected = [], None
        self.after_change()

    # Nicotine+ #

    def install(self):
        from pynicotine.config import config

        window, notebook = self.window, self.window.notebook
        order = config.sections["ui"]["modes_order"]
        position = order.index(self.PAGE_ID) if self.PAGE_ID in order else -1

        window.tabs[self.PAGE_ID] = self
        notebook.insert_page(self.page, self.TITLE, focus_callback=self.on_focus, position=position)
        notebook.get_tab_label(self.page).set_start_icon_name("starred-symbolic")
        window.set_tab_expand(self.page)

    def remove(self):
        window, notebook = self.window, self.window.notebook

        if notebook.page_num(self.page) != -1:
            if window.current_page_id == self.PAGE_ID:
                window.show_tab(window.search_page)

            notebook.remove_page(self.page)

        window.tabs.pop(self.PAGE_ID, None)

    def on_focus(self, *_args):
        self.fit_editor()
        self.refresh(force=True)
        self.add_entry.grab_focus()
        return True

    def destroy(self):
        """Called by Nicotine+ when the main window is destroyed."""
        self.plugin.main_tab = None
