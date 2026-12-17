"""Tests for Better Wishlist for Nicotine+.

Run from anywhere, with Nicotine+ installed:

    python3 tests/test_better_wishlist.py

They use a stand-in for Nicotine+'s core and Navidrome, so they need no Soulseek
connection, ask no server and change nothing on disk (apart from a temporary
folder they delete). The tab is built too when a display is available, e.g. with
xvfb-run python3 tests/test_better_wishlist.py
"""

import hashlib
import importlib.util
import os
import shutil
import tempfile
import time
import types
import unittest
import urllib.error
import urllib.parse
import warnings

warnings.simplefilter("ignore", ResourceWarning)

PLUGIN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "__init__.py")

spec = importlib.util.spec_from_file_location("better_wishlist", PLUGIN_FILE)
bw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bw)

MB = 1024 ** 2

bw.events = types.SimpleNamespace(
    invoke_main_thread=lambda callback, *args, **kwargs: callback(*args, **kwargs),
    schedule=lambda **kwargs: 1, cancel_scheduled=lambda event_id: None,
    connect=lambda *args: None, disconnect=lambda *args: None, _callbacks={})


class FakeSearch:

    def __init__(self, wishes):
        self.wishes = wishes
        self.searches = {}
        self.sent = []
        self.wishlist_interval = 720
        self.token = 0
        self.searched = []

        for wish in list(wishes):
            self.make_search(wish)

    def make_search(self, wish):
        self.token += 1
        self.searches[self.token] = types.SimpleNamespace(term=wish, mode="wishlist")
        return self.token

    def do_wishlist_search(self, token, text):
        self.sent.append(text)

    def timer(self):
        """What Nicotine+'s wishlist timer does: rotate the list and search the item it took."""

        term = self.wishes.pop()
        self.wishes.insert(0, term)
        token = next(token for token, search in self.searches.items() if search.term == term)
        self.do_wishlist_search(token, term)
        return token

    def add_wish(self, wish):
        if wish not in self.wishes:
            self.wishes.append(wish)
            self.make_search(wish)

    def remove_wish(self, wish):
        if wish in self.wishes:
            self.wishes.remove(wish)

    def do_search(self, term, mode, room=None, users=None, switch_page=True):
        """A normal search, as from the Search Files tab."""
        self.searched.append((term, mode, switch_page))
        return self.make_search_mode(term, mode)

    def make_search_mode(self, term, mode):
        self.token += 1
        self.searches[self.token] = types.SimpleNamespace(term=term, mode=mode)
        return self.token


class FakeDownloads:

    def __init__(self, folder):
        self.transfers = {}
        self.enqueued = []
        self.aborted = []
        self.cleared = []
        self.folder = folder

    def enqueue_folder(self, user, folder):
        self.enqueued.append((user, folder))

    def add_files(self, user, folder, count, status="Queued"):
        for number in range(count):
            path = "%s\\%02d.flac" % (folder, number)
            self.transfers[user + path] = types.SimpleNamespace(
                username=user, virtual_path=path, status=status, current_byte_offset=0)

    def set_status(self, user, folder, status, count=None):
        for transfer in self.files(user, folder)[:count]:
            transfer.status = status

    def files(self, user, folder):
        return [transfer for transfer in self.transfers.values()
                if transfer.username == user and transfer.virtual_path.startswith(folder + "\\")]

    def abort_downloads(self, transfers, status="Paused"):
        self.aborted += transfers

    def clear_downloads(self, downloads=None):
        for transfer in downloads:
            self.transfers.pop(transfer.username + transfer.virtual_path, None)
            self.cleared.append(transfer)

    def get_default_download_folder(self, user=None):
        return self.folder


class FakeNavidrome:

    def __init__(self):
        self.asked = []

    def check(self, settings, wish, callback):
        self.asked.append(wish)

    def test(self, settings, callback):
        self.asked.append("(test)")

    def stop(self):
        pass


class FakeTelegram:
    internal_name = "telegram-notify-for-nicotine"

    def __init__(self):
        self.sent = []

    def notify(self, text, kind="downloads", buttons=None):
        self.sent.append((text, kind, buttons))


class Plugins(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp)

    def make(self, wishes=("artist album",), **settings):
        plugin = bw.Plugin.__new__(bw.Plugin)
        bw.Plugin.__init__(plugin)
        plugin.settings.update(settings)
        self.wishes = list(wishes)
        self.telegram = FakeTelegram()
        self.banned = set()
        plugin.core = types.SimpleNamespace(
            search=FakeSearch(self.wishes),
            downloads=FakeDownloads(os.path.join(self.temp, "downloads")),
            users=types.SimpleNamespace(login_username="me"),
            shares=types.SimpleNamespace(file_path_index=[]),
            network_filter=types.SimpleNamespace(is_user_banned=lambda user: user in self.banned,
                                                 is_user_ignored=lambda user: False),
            pluginhandler=types.SimpleNamespace(enabled_plugins={"telegram": self.telegram}))
        os.makedirs(plugin.core.downloads.folder, exist_ok=True)
        plugin.logs = []
        plugin.output_lines = []
        plugin.log = lambda msg, args=None: plugin.logs.append(msg % args if args is not None else msg)
        plugin.output = plugin.output_lines.append
        plugin.wishlist = lambda: self.wishes
        plugin.get_database_path = lambda: ":memory:"
        navidrome, real = FakeNavidrome(), bw.Navidrome
        bw.Navidrome = lambda report: navidrome     # never ask a real server

        try:
            plugin.loaded_notification()
        finally:
            bw.Navidrome = real

        # Put the search class back as it was for the next test
        self.addCleanup(plugin.unwatch_wishlist_searches)
        self.addCleanup(plugin.unhook_large_folders)
        return plugin

    def item(self, plugin, wish="artist album"):
        return plugin.database.get(wish)

    def results(self, plugin, token, user, folder, files, free=True, speed=1000000, queue=0):
        """A search response: files are (name, size, bitrate)."""

        msg = types.SimpleNamespace(
            token=token, username=user, freeulslots=free, ulspeed=speed, inqueue=queue,
            list=[(1, "%s\\%s" % (folder, name), size, "", {0: bitrate} if bitrate else {})
                  for name, size, bitrate in files])
        plugin.on_search_response(msg)

    def search_and_collect(self, plugin, responses):
        """Let Nicotine+'s timer search the next item, feed it responses, and finish."""

        plugin.place_next()
        token = plugin.core.search.timer()

        for response in responses:
            self.results(plugin, token, *response)

        plugin.searching[token]["until"] = 0
        plugin.tick()
        return token


FLAC_ALBUM = [("%02d - Song.flac" % number, 30 * MB, 0) for number in range(1, 11)]
MP3_ALBUM = [("%02d - Song.mp3" % number, 8 * MB, 320) for number in range(1, 11)]
LOW_MP3_ALBUM = [("%02d - Song.mp3" % number, 3 * MB, 128) for number in range(1, 11)]


class WordsTest(unittest.TestCase):

    def test_words_without_accents_and_punctuation(self):
        self.assertEqual(bw.words_of("Björk - Début (1993) [FLAC_24]"), ["bjork", "debut", "1993", "flac", "24"])

    def test_wish_syntax(self):
        self.assertEqual(bw.parse_wish("Artist Album -live *mix"), (["artist", "album"], ["mix"], ["live"]))

    def test_matches(self):
        words = set(bw.words_of("Music\\The Artist\\2001 - The Album (Remixes)"))
        self.assertTrue(bw.text_matches("artist album", words))
        self.assertTrue(bw.text_matches("artist *mixes", words))
        self.assertFalse(bw.text_matches("artist album -remixes", words))
        self.assertFalse(bw.text_matches("artist other", words))

    def test_close_spelling_is_close_not_exact(self):
        words = set(bw.words_of("The Beatles - Abbey Road"))
        self.assertEqual(bw.closeness("beatles abbey road", words), ("exact", 1.0))
        self.assertEqual(bw.closeness("beatels abbey road", words)[0], "close")
        self.assertEqual(bw.closeness("beatles abbey road 1969", words)[0], "close")

    def test_not_close(self):
        words = set(bw.words_of("The Beatles - Abbey Road"))
        self.assertIsNone(bw.closeness("beatles revolver", words)[0])
        self.assertIsNone(bw.closeness("abbey road -beatles", words)[0])


class SyncTest(Plugins):

    def test_every_wishlist_item_gets_a_row(self):
        plugin = self.make(["a b", "c d"])
        self.assertEqual(sorted(item["wish"] for item in plugin.database.all()), ["a b", "c d"])

    def test_items_removed_from_the_wishlist_are_forgotten_unless_got(self):
        plugin = self.make(["a b", "c d"])
        plugin.mark_got("c d", "test", remove=True)
        self.wishes.remove("a b")
        plugin.sync_items()
        self.assertIsNone(plugin.database.get("a b"))
        self.assertEqual(plugin.database.get("c d")["state"], bw.GOT)

    def test_adding_a_got_item_again_wants_it_again(self):
        plugin = self.make(["a b"])
        plugin.mark_got("a b", "test", remove=True)
        self.assertEqual(self.wishes, [])

        self.wishes.append("a b")
        plugin.sync_items()
        self.assertEqual(plugin.database.get("a b")["state"], bw.WANTED)

    def test_got_items_kept_on_the_wishlist_stay_got(self):
        plugin = self.make(["a b"], already_have=bw.Plugin.HAVE_KEEP)
        plugin.mark_got("a b", "test", remove=False)
        plugin.sync_items()
        self.assertEqual(plugin.database.get("a b")["state"], bw.GOT)


class OrderTest(Plugins):

    def test_new_items_first_then_the_most_overdue(self):
        plugin = self.make(["old one", "older one", "new one"])
        now = time.time()
        plugin.database.update("old one", last_searched=now - 3 * 3600, misses=0)          # 3 × its 1 h gap
        plugin.database.update("older one", last_searched=now - 10 * 3600, misses=4)       # 10 h of 16 h
        plugin.database.update("new one", added=now)
        self.assertEqual(plugin.pick_next(now)["wish"], "new one")

        plugin.database.update("new one", last_searched=now, searches=1)
        self.assertEqual(plugin.pick_next(now)["wish"], "old one")

    def test_search_next_comes_first(self):
        plugin = self.make(["a b", "c d"])
        plugin.search_soon("a b")
        self.assertEqual(plugin.pick_next()["wish"], "a b")

    def test_gap_doubles_up_to_the_maximum(self):
        plugin = self.make()
        self.assertEqual(plugin.gap_seconds({"misses": 0}), 3600)
        self.assertEqual(plugin.gap_seconds({"misses": 3}), 8 * 3600)
        self.assertEqual(plugin.gap_seconds({"misses": 12}), 7 * 86400)

    def test_the_chosen_item_is_searched_next_by_nicotine(self):
        plugin = self.make(["a b", "c d", "e f"])
        plugin.search_soon("a b")
        plugin.core.search.timer()
        self.assertEqual(plugin.core.search.sent, ["a b"])

        item = plugin.database.get("a b")
        self.assertEqual(item["searches"], 1)
        self.assertTrue(item["last_searched"])
        self.assertEqual(item["bump"], 0)

    def test_got_and_downloading_items_are_not_searched(self):
        plugin = self.make(["a b", "c d"], already_have=bw.Plugin.HAVE_KEEP)
        plugin.mark_got("a b", "test", remove=False)
        plugin.database.update("a b", bump=int(time.time()))
        self.assertEqual(plugin.pick_next()["wish"], "c d")

    def test_off_leaves_nicotines_order(self):
        plugin = self.make(["a b", "c d"], smart_order=False)
        plugin.search_soon("a b")
        self.assertEqual(self.wishes, ["a b", "c d"])

    def test_nicotine_is_unchanged_after_turning_off(self):
        original = FakeSearch.do_wishlist_search
        plugin = self.make()
        self.assertIsNot(FakeSearch.do_wishlist_search, original)
        plugin.disable()
        self.assertIs(FakeSearch.do_wishlist_search, original)

    def test_works_with_nicotines_own_search(self):
        """Nicotine+'s objects can't take new attributes, so the class is wrapped."""

        from pynicotine.search import Search

        original = Search.do_wishlist_search
        plugin = self.make()
        sent = []
        search = Search.__new__(Search)
        search.searches = {7: types.SimpleNamespace(term="artist album", mode="wishlist")}
        plugin.core.search = search
        plugin.original_search = None

        import pynicotine.search as nicotine_search

        stubs = {"process_search_term": lambda self, text, mode: (text, None, None),
                 "add_allowed_token": lambda self, token: None}
        saved = {name: Search.__dict__[name] for name in stubs}
        real_core = nicotine_search.core

        try:
            for name, stub in stubs.items():
                setattr(Search, name, stub)

            nicotine_search.core = types.SimpleNamespace(send_message_to_server=sent.append)
            plugin.watch_wishlist_searches()
            search.do_wishlist_search(7, "artist album")

            self.assertEqual(self.item(plugin)["searches"], 1)
            self.assertEqual([message.searchterm for message in sent], ["artist album"])
        finally:
            plugin.disable()
            nicotine_search.core = real_core

            for name, method in saved.items():
                setattr(Search, name, method)

        self.assertIs(Search.do_wishlist_search, original)


class ResultsTest(Plugins):

    def test_best_clear_match_downloads_by_itself(self):
        plugin = self.make()
        self.search_and_collect(plugin, [
            ("slow", "Music\\Artist\\Album", FLAC_ALBUM, False),
            ("fast", "Music\\Artist - Album [FLAC]", FLAC_ALBUM, True),
            ("other", "Music\\Artist\\Album", FLAC_ALBUM, True, 500)])

        self.assertEqual(plugin.core.downloads.enqueued, [("fast", "Music\\Artist - Album [FLAC]")])
        item = self.item(plugin)
        self.assertEqual(item["state"], bw.DOWNLOADING)
        self.assertEqual([source["user"] for source in item["alternates"]], ["other", "slow"])
        self.assertTrue(self.telegram.sent[-1][0].startswith("⬇️ Wishlist: downloading artist album"))

    def test_lossless_only_by_default(self):
        plugin = self.make()
        self.search_and_collect(plugin, [("mp3user", "Artist\\Album", MP3_ALBUM)])
        self.assertEqual(plugin.core.downloads.enqueued, [])
        self.assertEqual(self.item(plugin)["misses"], 1)

    def test_rules_per_item(self):
        plugin = self.make()
        plugin.set_rules("artist album", {"format": "mp3", "min_bitrate": 256, "min_files": 8,
                                          "exclude": "live, karaoke"})
        self.search_and_collect(plugin, [
            ("low", "Artist\\Album", LOW_MP3_ALBUM),
            ("few", "Artist\\Album", MP3_ALBUM[:3]),
            ("live", "Artist\\Album (Live)", MP3_ALBUM),
            ("good", "Artist\\Album", MP3_ALBUM)])
        self.assertEqual(plugin.core.downloads.enqueued, [("good", "Artist\\Album")])

    def test_words_must_all_be_there(self):
        plugin = self.make()
        self.search_and_collect(plugin, [("user", "Artist\\Other Thing", FLAC_ALBUM)])
        self.assertEqual(plugin.core.downloads.enqueued, [])

    def test_banned_users_are_skipped(self):
        plugin = self.make()
        self.banned.add("leech")
        self.search_and_collect(plugin, [("leech", "Artist\\Album", FLAC_ALBUM)])
        self.assertEqual(plugin.core.downloads.enqueued, [])

    def test_only_showing_finds(self):
        plugin = self.make()
        plugin.set_rules("artist album", {"auto": "off"})
        self.search_and_collect(plugin, [("user", "Artist\\Album", FLAC_ALBUM)])
        self.assertEqual(plugin.core.downloads.enqueued, [])
        item = self.item(plugin)
        self.assertEqual(item["best"]["user"], "user")
        self.assertEqual(item["best"]["summary"], "10 files, FLAC, 300.0 MB")

        plugin.download_best("artist album")
        self.assertEqual(plugin.core.downloads.enqueued, [("user", "Artist\\Album")])

    def test_auto_download_off_in_settings_but_on_for_one_item(self):
        plugin = self.make(auto_download=False)
        plugin.set_rules("artist album", {"auto": "on"})
        self.search_and_collect(plugin, [("user", "Artist\\Album", FLAC_ALBUM)])
        self.assertEqual(len(plugin.core.downloads.enqueued), 1)

    def test_daily_limit(self):
        plugin = self.make(["a b", "artist album"], max_per_day=1)
        plugin.database.update("a b", state=bw.DOWNLOADING, started=time.time(), source={"user": "x", "folder": "y"})
        self.search_and_collect(plugin, [("user", "Artist\\Album", FLAC_ALBUM)])
        self.assertEqual(plugin.core.downloads.enqueued, [])
        self.assertIn("already downloaded by themselves today", plugin.logs[-1])

    def test_not_downloading_by_itself_tells_you_once(self):
        plugin = self.make(auto_download=False)
        self.search_and_collect(plugin, [
            ("user", "Music\\Artist - Album", FLAC_ALBUM, True),
            ("other", "Music\\Artist\\Album", FLAC_ALBUM, False)])
        self.assertEqual(plugin.core.downloads.enqueued, [])
        text, kind, buttons = self.telegram.sent[-1]
        self.assertEqual(text, "🎵 Wishlist: found artist album\nArtist - Album from user "
                               "(10 files, FLAC, 300.0 MB, free slot)")
        self.assertEqual(kind, "wishlist")
        key = bw.wish_key("artist album")
        self.assertEqual([button["callback_data"] for button in buttons[0]], ["bw:d:" + key, "bw:x:" + key])

        # The same folder again: not again
        self.search_and_collect(plugin, [("user", "Music\\Artist - Album", FLAC_ALBUM, True)])
        self.assertEqual(len(self.telegram.sent), 1)

        # A better folder: yes
        self.search_and_collect(plugin, [("new", "Artist\\Album", FLAC_ALBUM + FLAC_ALBUM[:2], True)])
        self.assertEqual(len(self.telegram.sent), 2)
        self.assertIn("from new", self.telegram.sent[-1][0])

    def test_download_button(self):
        plugin = self.make(auto_download=False)
        self.search_and_collect(plugin, [
            ("user", "Artist\\Album", FLAC_ALBUM, True), ("other", "Artist\\Album", FLAC_ALBUM, False)])
        key = bw.wish_key("artist album")
        self.assertEqual(plugin.answer_telegram_button("d:" + key),
                         "⬇️ Downloading \"artist album\": Album from user.")
        self.assertEqual(plugin.core.downloads.enqueued, [("user", "Artist\\Album")])
        item = self.item(plugin)
        self.assertEqual(item["state"], bw.DOWNLOADING)
        self.assertEqual([source["user"] for source in item["alternates"]], ["other"])
        self.assertEqual(plugin.answer_telegram_button("d:" + key), "\"artist album\" is already downloading.")

    def test_not_this_one_button(self):
        plugin = self.make(auto_download=False)
        self.search_and_collect(plugin, [("user", "Artist\\Album", FLAC_ALBUM, True)])
        key = bw.wish_key("artist album")
        self.assertEqual(plugin.answer_telegram_button("x:" + key),
                         "⏭️ Skipped that one. Still looking for \"artist album\".")
        self.assertIsNone(self.item(plugin)["best"])

        # Never picked again
        self.search_and_collect(plugin, [("user", "Artist\\Album", FLAC_ALBUM, True)])
        self.assertIsNone(self.item(plugin)["best"])
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertEqual(plugin.answer_telegram_button("d:" + key),
                         "Nothing to download for \"artist album\" right now. Still looking.")

    def test_telling_finds_can_be_turned_off(self):
        plugin = self.make(auto_download=False, tell_finds=False)
        self.search_and_collect(plugin, [("user", "Artist\\Album", FLAC_ALBUM)])
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.item(plugin)["best"]["user"], "user")

    def test_daily_limit_tells_you(self):
        plugin = self.make(["a b", "artist album"], max_per_day=1)
        plugin.database.update("a b", state=bw.DOWNLOADING, started=time.time(), source={"user": "x", "folder": "y"})
        self.search_and_collect(plugin, [("user", "Artist\\Album", FLAC_ALBUM)])
        self.assertTrue(self.telegram.sent[-1][0].endswith("\n1 items have already downloaded by themselves today."))

    def test_finds_you_already_have_are_not_told(self):
        plugin = self.make([], auto_download=False)
        plugin.core.search.add_wish("artist album")
        plugin.tick()
        os.makedirs(os.path.join(plugin.core.downloads.folder, "Artist - Album"))
        plugin.local_cache.clear()
        self.search_and_collect(plugin, [("user", "Artist\\Album", FLAC_ALBUM)])
        self.assertTrue(self.telegram.sent[-1][0].startswith("📚 Wishlist: you already have artist album"))
        self.assertFalse(any(text.startswith("🎵") for text, *_rest in self.telegram.sent))

    def test_other_searches_are_ignored(self):
        plugin = self.make()
        self.results(plugin, 999, "user", "Artist\\Album", FLAC_ALBUM)
        self.assertEqual(plugin.searching, {})


class DownloadTest(Plugins):

    def start(self, plugin):
        self.search_and_collect(plugin, [
            ("first", "Artist\\Album", FLAC_ALBUM, True, 2000),
            ("second", "Artist\\Album", FLAC_ALBUM, True, 1000)])
        return plugin.core.downloads

    def test_finished_is_got_and_leaves_the_wishlist(self):
        plugin = self.make()
        downloads = self.start(plugin)
        downloads.add_files("first", "Artist\\Album", 3)
        plugin.check_downloads()
        self.assertEqual(self.item(plugin)["state"], bw.DOWNLOADING)

        downloads.set_status("first", "Artist\\Album", "Finished")
        plugin.check_downloads()
        item = self.item(plugin)
        self.assertEqual(item["state"], bw.GOT)
        self.assertEqual(item["note"], "Downloaded Album from first")
        self.assertEqual(self.wishes, [])
        self.assertTrue(self.telegram.sent[-1][0].startswith("✅ Wishlist: got artist album"))

    def test_download_checker_rejects_it(self):
        plugin = self.make()
        downloads = self.start(plugin)
        downloads.add_files("first", "Artist\\Album", 3)
        downloads.set_status("first", "Artist\\Album", "Finished")
        plugin.check_downloads()
        self.assertEqual(self.item(plugin)["state"], bw.GOT)

        answer = plugin.find_another_copy("Artist Album", "first", ["Artist\\Album\\CD1"])
        self.assertEqual(answer, "🔎 Looking for another copy of \"artist album\", not the one from first.")
        item = self.item(plugin)
        self.assertEqual(item["state"], bw.WANTED)
        self.assertIn("first\nArtist\\Album", item["tried"])
        self.assertEqual(self.wishes, ["artist album"])

    def test_download_checker_rejects_something_not_on_the_list(self):
        plugin = self.make(wishes=())
        answer = plugin.find_another_copy("Burzum Filosofem", "someone", ["Music\\Filosofem"])
        self.assertIn("Burzum Filosofem", answer)
        item = self.item(plugin, "Burzum Filosofem")
        self.assertEqual(item["state"], bw.WANTED)
        self.assertEqual(item["tried"], ["someone\nMusic\\Filosofem"])
        self.assertEqual(self.wishes, ["Burzum Filosofem"])

    def test_partly_finished(self):
        plugin = self.make()
        downloads = self.start(plugin)
        downloads.add_files("first", "Artist\\Album", 4, status="Finished")
        downloads.set_status("first", "Artist\\Album", "Local file error", count=1)
        plugin.check_downloads()
        self.assertIn("3 of 4 files", self.item(plugin)["note"])

    def test_failed_tries_the_next_source(self):
        plugin = self.make()
        downloads = self.start(plugin)
        downloads.add_files("first", "Artist\\Album", 3, status="Cancelled")
        plugin.check_downloads()
        self.assertEqual(downloads.enqueued[-1], ("second", "Artist\\Album"))
        self.assertEqual(self.item(plugin)["tried"], ["first\nArtist\\Album"])

    def test_no_files_tries_the_next_source(self):
        plugin = self.make()
        self.start(plugin)
        plugin.check_downloads(now=time.time() + 20 * 60)
        self.assertEqual(plugin.core.downloads.enqueued[-1], ("second", "Artist\\Album"))

    def test_stuck_in_a_queue_tries_the_next_source(self):
        plugin = self.make(switch_after_hours=12)
        downloads = self.start(plugin)
        downloads.add_files("first", "Artist\\Album", 3)

        plugin.check_downloads(now=time.time() + 11 * 3600)
        self.assertEqual(len(downloads.enqueued), 1)

        plugin.check_downloads(now=time.time() + 13 * 3600)
        self.assertEqual(downloads.enqueued[-1], ("second", "Artist\\Album"))
        self.assertEqual(len(downloads.cleared), 3)
        self.assertIn("hadn't started after 12 hours", plugin.logs[-2])

    def test_out_of_sources_wants_it_again_and_searches_soon(self):
        plugin = self.make()
        downloads = self.start(plugin)

        for user in ("first", "second"):
            downloads.add_files(user, "Artist\\Album", 2, status="Cancelled")
            plugin.check_downloads()

        item = self.item(plugin)
        self.assertEqual(item["state"], bw.WANTED)
        self.assertTrue(item["bump"])
        self.assertEqual(len(item["tried"]), 2)

        # Those two aren't used again
        self.search_and_collect(plugin, [("first", "Artist\\Album", FLAC_ALBUM)])
        self.assertEqual(len(downloads.enqueued), 2)


class LargeFolderTest(Plugins):
    """Nicotine+'s own "Download 106 files?" window, for folders Better Wishlist starts."""

    def setUp(self):
        super().setUp()
        self.shown = []
        self.downloaded = []

        def window(*args):
            self.shown.append(args[:3])

        window.__module__ = "pynicotine.gtkgui.downloads"      # Nicotine+'s own
        self.window = window
        self.old_events = bw.events
        bw.events = types.SimpleNamespace(**vars(self.old_events))
        bw.events._callbacks = {"download-large-folder": [window]}
        self.addCleanup(setattr, bw, "events", self.old_events)

    def nicotine_asks(self, user, folder, files):
        for callback in list(bw.events._callbacks["download-large-folder"]):
            callback(user, folder, files, lambda *args: self.downloaded.append(args), ("msg", False))

    def test_started_folders_download_without_the_window(self):
        plugin = self.make()
        self.search_and_collect(plugin, [("first", "Artist\\Album", FLAC_ALBUM, True, 2000)])
        self.assertEqual(plugin.core.downloads.enqueued, [("first", "Artist\\Album")])

        self.nicotine_asks("first", "Artist\\Album", 140)
        self.assertEqual(self.downloaded, [("msg", False)])
        self.assertEqual(self.shown, [])
        self.assertIn("Better Wishlist: Artist\\Album from first has 140 files, downloading them all.", plugin.logs)

    def test_other_folders_still_get_the_window(self):
        self.make()
        self.nicotine_asks("bob", "Share\\Other", 300)
        self.assertEqual(self.shown, [("bob", "Share\\Other", 300)])
        self.assertEqual(self.downloaded, [])

    def test_turning_off_puts_the_window_back(self):
        plugin = self.make()
        plugin.hook_large_folders()             # twice does nothing
        self.assertEqual(len(bw.events._callbacks["download-large-folder"]), 2)
        plugin.disable()
        self.assertEqual(bw.events._callbacks["download-large-folder"], [self.window])

    def test_forgotten_after_an_hour(self):
        plugin = self.make()
        self.search_and_collect(plugin, [("first", "Artist\\Album", FLAC_ALBUM, True, 2000)])
        for key in plugin.started_folders:
            plugin.started_folders[key] -= 3601
        plugin.tick()
        self.assertEqual(plugin.started_folders, {})

    @unittest.skipUnless(os.path.exists(os.path.join(os.path.dirname(PLUGIN_FILE), os.pardir,
                                                     "Telegram-Notify-for-Nicotine", "__init__.py")),
                         "Telegram Notify isn't next to this plugin")
    def test_with_telegram_notify_in_either_order(self):
        path = os.path.join(os.path.dirname(PLUGIN_FILE), os.pardir, "Telegram-Notify-for-Nicotine", "__init__.py")
        spec = importlib.util.spec_from_file_location("telegram_notify_for_test", path)
        tn = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tn)
        tn.events = bw.events                   # the same Nicotine+ events

        for order in ("bw first", "tn first"):
            self.shown.clear()
            self.downloaded.clear()
            notify = tn.Plugin.__new__(tn.Plugin)
            tn.Plugin.__init__(notify)
            notify.settings["confirm_files"] = 0
            notify.telegram_folders[("tg", "Share\\Tg")] = {
                "offer_id": "x", "chat_id": "42", "topic": None, "confirmed": True, "time": 0}

            if order == "tn first":
                notify.hook_large_folders()

            wishlist = self.make()
            wishlist.started_folders[("bw", "Share\\Bw")] = 0

            if order == "bw first":
                notify.hook_large_folders()

            callbacks = bw.events._callbacks["download-large-folder"]
            self.assertEqual(len(callbacks), 3, "one shared wrapper and each plugin's handler")

            self.nicotine_asks("tg", "Share\\Tg", 150)
            self.nicotine_asks("bw", "Share\\Bw", 150)
            self.nicotine_asks("you", "Share\\Yours", 150)
            self.assertEqual(len(self.downloaded), 2, "each plugin downloads its own")
            self.assertEqual(self.shown, [("you", "Share\\Yours", 150)])

            # Turning one off keeps the other working; both off puts Nicotine+'s window back
            first, second = (wishlist.unhook_large_folders, notify.unhook_large_folders) if order == "bw first" \
                else (notify.unhook_large_folders, wishlist.unhook_large_folders)
            first()
            self.assertEqual(len(callbacks), 2)
            self.assertNotEqual(callbacks[0], self.window)
            second()
            self.assertEqual(callbacks, [self.window])


class AlreadyHaveTest(Plugins):

    def test_in_shares_is_got_before_downloading(self):
        plugin = self.make()
        plugin.core.shares.file_path_index = ["Music\\Artist\\Album\\01.flac"]
        plugin.local_cache.clear()
        self.search_and_collect(plugin, [("user", "Artist\\Album", FLAC_ALBUM)])
        self.assertEqual(plugin.core.downloads.enqueued, [])
        self.assertEqual(self.item(plugin)["note"], "In your shares: Music/Artist/Album")
        self.assertEqual(self.wishes, [])

    def test_new_items_are_checked_straight_away(self):
        plugin = self.make([])
        os.makedirs(os.path.join(plugin.core.downloads.folder, "Artist - Album (2001)"))
        plugin.core.search.add_wish("artist album")
        plugin.tick()
        self.assertEqual(self.item(plugin)["state"], bw.GOT)
        self.assertEqual(self.telegram.sent[-1][0],
                         "📚 Wishlist: you already have artist album\nIn your downloads folder: "
                         "Artist - Album (2001)\nRemoved it from the wishlist.")

    def test_close_name_asks_and_waits(self):
        plugin = self.make([])
        os.makedirs(os.path.join(plugin.core.downloads.folder, "Beatles", "Abbey Road"))
        plugin.core.search.add_wish("beatels abbey road")
        plugin.tick()

        item = self.item(plugin, "beatels abbey road")
        self.assertEqual(item["state"], bw.WANTED)
        self.assertEqual(item["maybe"]["where"], "In your downloads folder: Beatles/Abbey Road")
        text, _kind, buttons = self.telegram.sent[-1]
        self.assertTrue(text.startswith("❓ Wishlist: do you already have beatels abbey road?"))
        self.assertEqual([button["callback_data"][:5] for button in buttons[0]], ["bw:y:", "bw:n:"])

        # It doesn't download while waiting for the answer
        self.search_and_collect(plugin, [("user", "Beatles\\Abbey Road", FLAC_ALBUM)])
        self.assertEqual(plugin.core.downloads.enqueued, [])

    def test_answer_yes(self):
        plugin = self.make()
        plugin.maybe_have("artist album", "In Navidrome: Artist - Albums")
        key = bw.wish_key("artist album")
        self.assertEqual(plugin.answer_telegram_button("y:" + key), "✅ Marked \"artist album\" as got.")
        self.assertEqual(self.item(plugin)["state"], bw.GOT)
        self.assertEqual(plugin.answer_telegram_button("y:" + key), "Already answered.")
        self.assertEqual(plugin.answer_telegram_button("y:" + bw.wish_key("gone")),
                         "That item isn't on the wishlist any more.")

    def test_answer_no_isnt_asked_again(self):
        plugin = self.make()
        plugin.maybe_have("artist album", "In Navidrome: Artist - Albums")
        self.assertEqual(plugin.answer_maybe("artist album", False), "🔎 Still looking for \"artist album\".")
        asked = len(self.telegram.sent)

        plugin.maybe_have("artist album", "In Navidrome: Artist - Albums")
        self.assertEqual(len(self.telegram.sent), asked)
        self.assertIsNone(self.item(plugin)["maybe"])

    def test_one_word_items_are_never_got_by_themselves(self):
        plugin = self.make(["artist"])
        plugin.core.shares.file_path_index = ["Music\\Artist\\Album\\01.flac"]
        plugin.local_cache.clear()
        self.assertEqual(plugin.local_have("artist"), (None, ""))

    def test_keep_on_the_wishlist(self):
        plugin = self.make(already_have=bw.Plugin.HAVE_KEEP)
        plugin.got_already("artist album", "In Navidrome: Artist - Album")
        self.assertEqual(self.wishes, ["artist album"])
        self.assertEqual(self.item(plugin)["state"], bw.GOT)

    def test_check_now(self):
        plugin = self.make(["a b", "c d"], navidrome_url="http://nd", navidrome_api_key="key")
        # Asked once they were added, on the next tick
        plugin.tick()
        self.assertEqual(sorted(plugin.navidrome.asked), ["a b", "c d"])

        plugin.navidrome.asked.clear()
        plugin.library_asked.clear()
        self.assertEqual(plugin.check_everything_now(), 2)
        self.assertEqual(sorted(plugin.navidrome.asked), ["a b", "c d"])


class NavidromeTest(Plugins):

    def test_api_key(self):
        url = bw.Navidrome.build_url({"navidrome_url": "http://nd:4533/", "navidrome_api_key": "abc"},
                                     "search3", query="x")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertTrue(url.startswith("http://nd:4533/rest/search3?"))
        self.assertEqual(query["apiKey"], ["abc"])
        self.assertNotIn("u", query)
        self.assertNotIn("p", query)

    def test_password_is_never_sent(self):
        url = bw.Navidrome.build_url({"navidrome_url": "http://nd", "navidrome_user": "ryan",
                                      "navidrome_password": "secret", "navidrome_api_key": ""}, "search3")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertNotIn("secret", url)
        self.assertEqual(query["t"][0], hashlib.md5(("secret" + query["s"][0]).encode()).hexdigest())

    def fake(self, answers):
        navidrome = bw.Navidrome.__new__(bw.Navidrome)
        navidrome.queries = []

        def call(settings, method, **params):
            navidrome.queries.append(params["query"])
            return {"searchResult3": answers.get(params["query"], {})}

        navidrome.call = call
        return navidrome

    def test_album_found(self):
        navidrome = self.fake({"artist album": {"album": [{"artist": "Artist", "name": "Album (Deluxe)"}]}})
        self.assertEqual(navidrome.find({}, "artist album"), ("exact", "Artist - Album (Deluxe)"))

    def test_song_found(self):
        navidrome = self.fake({"artist song": {"song": [{"artist": "Artist", "title": "Song", "album": "X"}]}})
        self.assertEqual(navidrome.find({}, "artist song"), ("exact", "Artist - Song"))

    def test_misspelt_finds_something_close(self):
        navidrome = self.fake({"abbey": {"album": [{"artist": "The Beatles", "name": "Abbey Road"}]}})
        self.assertEqual(navidrome.find({}, "beatels abbey road"), ("close", "The Beatles - Abbey Road"))
        self.assertEqual(navidrome.queries[0], "beatels abbey road")

    def test_not_there(self):
        navidrome = self.fake({})
        self.assertEqual(navidrome.find({}, "artist album"), (None, ""))

    def test_answers(self):
        plugin = self.make(["a b", "c d", "e f"])
        plugin.library_answer("a b", ("exact", "A - B"))
        plugin.library_answer("c d", ("close", "C - D!"))
        plugin.library_answer("e f", None)

        self.assertEqual(plugin.database.get("a b")["note"], "In Navidrome: A - B")
        self.assertEqual(plugin.database.get("c d")["maybe"]["where"], "In Navidrome: C - D!")
        self.assertIsNone(plugin.database.get("e f")["library_checked"])

    def test_asked_again_after_a_while_a_few_at_a_time(self):
        plugin = self.make(["a %d" % number + " b" for number in range(6)], navidrome_url="http://nd",
                           navidrome_user="ryan")
        plugin.navidrome.asked.clear()
        plugin.library_asked.clear()
        plugin.check_library_now()
        self.assertEqual(len(plugin.navidrome.asked), 3)

    def test_new_details_ask_again(self):
        plugin = self.make(navidrome_url="http://nd", navidrome_api_key="key")
        plugin.library_answer("artist album", (None, ""))
        plugin.tick()
        self.assertTrue(self.item(plugin)["library_checked"])

        plugin.settings["navidrome_api_key"] = "other"
        plugin.tick()
        self.assertIsNone(self.item(plugin)["library_checked"])

    def test_timeout(self):
        seen = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def read(self):
                return b'{"subsonic-response": {"status": "ok"}}'

        def urlopen(request, timeout=None, context=None):
            seen["timeout"] = timeout
            return Response()

        real = bw.urllib.request.urlopen
        bw.urllib.request.urlopen = urlopen

        try:
            bw.Navidrome.call(bw.Navidrome, {"navidrome_url": "http://nd", "navidrome_api_key": "k",
                                     "navidrome_check_certificate": True, "navidrome_timeout": 4}, "ping")
        finally:
            bw.urllib.request.urlopen = real

        self.assertEqual(seen["timeout"], 4)

    def thread(self, call):
        """A Navidrome without its thread: run() is called here, until stop()."""
        navidrome = bw.Navidrome.__new__(bw.Navidrome)
        navidrome.jobs = bw.queue.Queue()
        navidrome.report = lambda text: None
        navidrome.calls = []

        def counting(settings, method, **params):
            navidrome.calls.append(method)
            return call(settings, method, **params)

        navidrome.call = counting
        return navidrome

    def test_one_failure_stops_asking_about_the_rest(self):
        def call(settings, method, **params):
            raise urllib.error.URLError("timed out")

        navidrome = self.thread(call)
        answers = []

        for number in range(5):
            navidrome.check({}, "artist album %d" % number, lambda *args: answers.append(args))

        navidrome.stop()
        navidrome.run()
        self.assertEqual(navidrome.calls, ["search3"])
        self.assertEqual(answers[0], ("artist album 0", None, "can't reach it: timed out"))
        self.assertEqual(answers[1:], [("artist album %d" % number, None, None) for number in range(1, 5)])

    def test_test_button(self):
        navidrome = self.thread(lambda settings, method, **params: {
            "status": "ok", "type": "navidrome", "serverVersion": "0.65.0"})
        answers = []
        navidrome.test({}, lambda *args: answers.append(args))
        navidrome.stop()
        navidrome.run()
        self.assertEqual(navidrome.calls, ["ping"])
        self.assertTrue(answers[0][0].startswith("Navidrome 0.65.0 answered in "))
        self.assertIsNone(answers[0][1])

    def test_test_from_the_plugin(self):
        plugin = self.make()
        self.assertTrue(plugin.test_navidrome().startswith("Fill in the Navidrome address"))
        plugin.settings.update(navidrome_url="http://nd", navidrome_api_key="key")
        plugin.wl_command("test")
        self.assertEqual(plugin.navidrome.asked[-1], "(test)")
        self.assertIn("Asking Navidrome", plugin.output_lines[-1])

        plugin.test_answer("Navidrome 0.65.0 answered in 0.1 s", None)
        self.assertIn("Navidrome: ✅ Navidrome 0.65.0 answered in 0.1 s", plugin.summary_text())
        plugin.test_answer(None, "it said 401 Unauthorized")
        self.assertIn("Navidrome: ❌ it said 401 Unauthorized", plugin.summary_text())

    def test_waits_longer_after_each_failure(self):
        plugin = self.make(["a %d b" % number for number in range(6)], navidrome_url="http://nd",
                           navidrome_api_key="key")
        plugin.library_asked.clear()
        plugin.navidrome.asked.clear()

        for minutes in (1, 2, 5, 15, 30, 60, 60):
            plugin.library_answer("a 0 b", None, "can't reach it: timed out")
            self.assertIn("Asking again in %s" % bw.plural(minutes, "minute"), plugin.logs[-1])

        # Not asked while waiting, by itself or by a new item
        plugin.check_library_now()
        plugin.ask_library("a 1 b")
        self.assertEqual(plugin.navidrome.asked, [])
        self.assertIn("not answering", plugin.summary_text())

        # After the wait it is
        plugin.navidrome_down["until"] = 0
        plugin.check_library_now()
        self.assertEqual(len(plugin.navidrome.asked), 3)

        # It answers: back to normal
        plugin.library_answer("a 0 b", (None, ""))
        self.assertIsNone(plugin.navidrome_down)
        self.assertEqual(plugin.logs[-1], "Better Wishlist: Navidrome answers again.")

    def test_check_now_asks_straight_away(self):
        plugin = self.make(navidrome_url="http://nd", navidrome_api_key="key")
        plugin.library_asked.clear()
        plugin.navidrome.asked.clear()
        plugin.library_answer("artist album", None, "can't reach it: timed out")
        plugin.check_everything_now()
        self.assertEqual(plugin.navidrome.asked, ["artist album"])

    def test_not_set_up(self):
        plugin = self.make()
        self.assertFalse(plugin.navidrome_ready())
        plugin.settings.update(navidrome_url="http://nd", navidrome_api_key="key")
        self.assertTrue(plugin.navidrome_ready())


class EditTest(Plugins):

    def test_search_now(self):
        plugin = self.make(["artist album", "other thing"])
        self.assertEqual(plugin.search_now("artist album"),
                         "Searching for \"artist album\" now. Results in about 75 seconds.")
        self.assertEqual(plugin.core.search.searched, [("artist album", "global", True)])
        token = plugin.core.search.token
        self.assertEqual(self.item(plugin)["searches"], 1)

        # Its results count like a wishlist search's
        self.results(plugin, token, "user", "Artist\\Album", FLAC_ALBUM)
        plugin.searching[token]["until"] = 0
        plugin.tick()
        self.assertEqual(plugin.core.downloads.enqueued, [("user", "Artist\\Album")])

    def test_search_now_when_offline(self):
        plugin = self.make()
        plugin.core.users.login_status = 0
        self.assertEqual(plugin.search_now("artist album"), "Not connected to Soulseek.")
        self.assertEqual(plugin.core.search.searched, [])

    def test_search_command(self):
        plugin = self.make()
        plugin.wl_command("search Artist  Album")
        self.assertEqual(plugin.core.search.searched[0][0], "artist album")
        plugin.wl_command("search nothing here")
        self.assertEqual(plugin.output_lines[-1], "Better Wishlist: \"nothing here\" isn't on the wishlist.")

    def test_rename(self):
        plugin = self.make(["artist album", "other thing"])
        plugin.set_rules("artist album", {"format": "flac", "min_files": 6})
        plugin.database.update("artist album", best={"user": "u", "folder": "f", "summary": ""}, misses=4,
                               tried=["x\ny"], last_searched=time.time())

        self.assertEqual(plugin.rename_item("artist album", "  artist  album  deluxe "),
                         (True, "Changed to \"artist album deluxe\"."))
        self.assertIsNone(plugin.database.get("artist album"))
        item = self.item(plugin, "artist album deluxe")
        self.assertEqual(item["rules"], {"format": "flac", "min_files": 6})
        self.assertIsNone(item["best"])
        self.assertEqual((item["misses"], item["tried"], item["last_searched"]), (0, [], None))
        self.assertTrue(item["bump"])
        self.assertEqual(sorted(self.wishes), ["artist album deluxe", "other thing"])

        # The next sync doesn't undo it
        plugin.sync_items()
        self.assertEqual(sorted(item["wish"] for item in plugin.database.all()),
                         ["artist album deluxe", "other thing"])

    def test_rename_to_something_already_there(self):
        plugin = self.make(["artist album", "other thing"])
        self.assertEqual(plugin.rename_item("artist album", "other thing"),
                         (False, "\"other thing\" is already on your wishlist."))
        self.assertEqual(plugin.rename_item("artist album", " artist album "), (False, ""))
        self.assertEqual(plugin.rename_item("artist album", ""), (False, ""))
        self.assertEqual(sorted(self.wishes), ["artist album", "other thing"])

    def test_rename_while_downloading_keeps_the_download(self):
        plugin = self.make()
        plugin.database.update("artist album", state=bw.DOWNLOADING, source={"user": "u", "folder": "f"})
        plugin.rename_item("artist album", "artist album 2001")
        item = self.item(plugin, "artist album 2001")
        self.assertEqual(item["state"], bw.DOWNLOADING)
        self.assertEqual(item["source"], {"user": "u", "folder": "f"})

    def test_renaming_a_got_item_wants_it(self):
        plugin = self.make()
        plugin.mark_got("artist album", "You said you have it", remove=True)
        self.assertNotIn("artist album", self.wishes)
        plugin.rename_item("artist album", "artist other album")
        self.assertEqual(self.item(plugin, "artist other album")["state"], bw.WANTED)
        self.assertIn("artist other album", self.wishes)


class ShowTest(Plugins):

    def test_describe(self):
        plugin = self.make()
        plugin.placed = None
        plugin.database.update("artist album", last_searched=time.time() - 7200, searches=3,
                               best={"user": "u", "folder": "A\\Album", "summary": "10 files, FLAC, 300.0 MB"})
        self.assertEqual(plugin.describe_item(self.item(plugin)), (
            "🔎 Wanted", "searched 2 h ago (3 times) · best find: Album from u (10 files, FLAC, 300.0 MB)"))

    def test_command(self):
        plugin = self.make()
        plugin.wl_command("")
        self.assertTrue(plugin.output_lines[-1].startswith("Better Wishlist: 1 wanted · 0 downloading · 0 got"))
        plugin.wl_command("check")
        self.assertIn("checking 1 item", plugin.output_lines[-1])


class SettingsSizeTest(Plugins):

    def setUp(self):
        super().setUp()

        class Dialog:
            def __init__(self, plugin_id=None):
                self.plugin_id = plugin_id
                self.default_width, self.default_height = 600, 425

            def update_settings(self, plugin_id, plugin_settings=None):
                self.plugin_id = plugin_id

        self.Dialog = Dialog
        bw.sys.modules["pynicotine.gtkgui.dialogs.pluginsettings"] = types.SimpleNamespace(PluginSettings=Dialog)
        self.addCleanup(bw.sys.modules.pop, "pynicotine.gtkgui.dialogs.pluginsettings", None)
        self.plugin = self.make()
        self.plugin.internal_name = "better-wishlist-for-nicotine"

    def test_own_settings_open_bigger(self):
        dialog = self.Dialog()
        dialog.update_settings("better-wishlist-for-nicotine", {})
        self.assertEqual((dialog.default_width, dialog.default_height), (900, 900))

        # Other plugins go back to Nicotine+'s size
        dialog.update_settings("some-other-plugin", {})
        self.assertEqual((dialog.default_width, dialog.default_height), (600, 425))

    def test_api_key_and_password_show_as_stars(self):
        class Entry:
            def __init__(self):
                self.visible, self.char = True, None

            def set_visibility(self, visible):
                self.visible = visible

            def set_invisible_char(self, char):
                self.char = char

        widgets = {name: Entry() for name in ("navidrome_api_key", "navidrome_password", "navidrome_url")}

        def update_settings(dialog, plugin_id, plugin_settings=None):
            dialog.plugin_id = plugin_id
            dialog.option_widgets = widgets

        self.Dialog.update_settings = update_settings
        self.plugin.size_hook = None
        self.plugin.install_settings_size()
        self.Dialog().update_settings("better-wishlist-for-nicotine", {})

        for name in ("navidrome_api_key", "navidrome_password"):
            self.assertFalse(widgets[name].visible)
            self.assertEqual(widgets[name].char, "*")

        self.assertTrue(widgets["navidrome_url"].visible)

    def test_leaves_sizes_other_plugins_chose(self):
        dialog = self.Dialog()
        dialog.default_width, dialog.default_height = 760, 800      # Telegram Notify's size
        dialog.update_settings("telegram-notify-for-nicotine", {})
        self.assertEqual((dialog.default_width, dialog.default_height), (760, 800))

    def test_put_back_when_turned_off(self):
        wrapped = self.Dialog.update_settings
        self.plugin.disable()
        self.assertIsNot(self.Dialog.update_settings, wrapped)
        self.assertNotIn("better-wishlist-for-nicotine", self.Dialog.plugin_window_sizes)

        dialog = self.Dialog()
        dialog.update_settings("better-wishlist-for-nicotine", {})
        self.assertEqual((dialog.default_width, dialog.default_height), (600, 425))

    def test_installed_once(self):
        hook = self.plugin.size_hook
        self.plugin.tick()
        self.assertIs(self.plugin.size_hook, hook)


def gtk_available():
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        return False

    try:
        import gi
        # BW_TEST_GTK=3 tests the tab with GTK 3
        gi.require_version("Gtk", os.environ.get("BW_TEST_GTK", "4") + ".0")
        from gi.repository import Gtk
        return Gtk.init_check() if hasattr(Gtk, "init_check") else True
    except Exception:
        return False


def bw_gtk():
    from gi.repository import Gtk
    return Gtk


@unittest.skipUnless(gtk_available(), "no display for GTK")
class TabTest(Plugins):

    def test_tab_shows_items_and_saves_rules(self):
        plugin = self.make(["artist album", "other thing"])
        plugin.maybe_have("other thing", "In Navidrome: Other Things")
        tab = bw.WishlistTab(plugin, types.SimpleNamespace(window=None))
        tab.refresh(force=True)
        self.assertEqual(tab.rows, ["artist album", "other thing"])

        tab.list_box.select_row(tab.list_box.get_row_at_index(1))
        self.assertEqual(tab.selected, "other thing")
        self.assertTrue(tab.question.get_visible())

        tab.list_box.unselect_all()
        tab.list_box.select_row(tab.list_box.get_row_at_index(0))
        self.assertEqual(tab.selected, "artist album")
        tab.format_combo.set_active_id("flac")
        tab.min_files.set_value(6)
        tab.exclude_entry.set_text("live")
        tab.on_save_rules()
        self.assertEqual(self.item(plugin)["rules"], {"format": "flac", "min_files": 6, "exclude": "live"})

        tab.view_combo.set_active_id("ask")
        self.assertEqual(tab.rows, ["other thing"])

        tab.selected = "other thing"
        tab.on_answer(None, False)
        self.assertEqual(tab.rows, [])

    def test_edit_search_now_and_right_click_menu(self):
        from gi.repository import Gtk

        plugin = self.make(["artist album", "other thing"])
        tab = bw.WishlistTab(plugin, types.SimpleNamespace(window=None))
        # In a window, as in Nicotine+, so the menu can open
        window = Gtk.Window()
        window.set_child(tab.page) if hasattr(window, "set_child") else window.add(tab.page)
        window.present()
        self.addCleanup(window.destroy)
        tab.refresh(force=True)
        tab.list_box.select_row(tab.list_box.get_row_at_index(0))
        self.assertEqual(tab.name_entry.get_text(), "artist album")

        # Change what it searches for
        tab.name_entry.set_text("artist album deluxe")
        tab.on_rename()
        self.assertEqual(tab.selected, "artist album deluxe")
        self.assertEqual(tab.rows, ["artist album deluxe", "other thing"])
        self.assertEqual(tab.rename_message.get_label(), "Changed to \"artist album deluxe\".")

        tab.name_entry.set_text("other thing")
        tab.on_rename()
        self.assertEqual(tab.rename_message.get_label(), "\"other thing\" is already on your wishlist.")

        # Right-click menu
        tab.show_menu(10, 10)
        self.assertTrue(tab.popover.get_visible())
        tab.popover.popdown()
        tab.refresh(force=True)
        self.assertFalse(tab.actions.lookup_action("download").get_enabled())
        self.assertTrue(tab.actions.lookup_action("remove").get_enabled())
        tab.actions.activate_action("search-now", None)
        self.assertEqual(plugin.core.search.searched[-1][0], "artist album deluxe")
        tab.actions.activate_action("remove", None)
        self.assertEqual(tab.rows, ["other thing"])
        self.assertEqual(self.wishes, ["other thing"])

    def test_select_several(self):
        plugin = self.make(["a b", "c d", "e f"])
        plugin.database.update("e f", state=bw.GOT)
        tab = bw.WishlistTab(plugin, types.SimpleNamespace(window=None))
        Gtk = bw_gtk()
        window = Gtk.Window()
        window.set_child(tab.page) if hasattr(window, "set_child") else window.add(tab.page)
        window.present()
        self.addCleanup(window.destroy)
        tab.view_combo.set_active_id("all")
        tab.refresh(force=True)
        self.assertEqual(tab.list_box.get_selection_mode(), bw_gtk().SelectionMode.MULTIPLE)

        for index in (0, 1, 2):
            tab.list_box.select_row(tab.list_box.get_row_at_index(index))

        self.assertEqual(tab.chosen, ["a b", "c d", "e f"])
        self.assertIsNone(tab.selected)
        self.assertEqual(tab.editor_title.get_label(), "3 items selected")
        self.assertFalse(tab.name_box.get_visible())
        self.assertEqual(tab.save_button.get_label(), "Apply Rules to 3 Items")
        self.assertTrue(tab.got_button.get_visible() and tab.again_button.get_visible())

        # The same rules for all of them
        tab.format_combo.set_active_id("mp3")
        tab.on_save_rules()
        self.assertEqual([plugin.database.get(wish)["rules"] for wish in ("a b", "c d", "e f")],
                         [{"format": "mp3"}] * 3)

        # A new list keeps the selection
        plugin.database.update("a b", searches=5)
        tab.refresh(force=True)
        self.assertEqual(len(tab.list_box.get_selected_rows()), 3)
        self.assertEqual(tab.chosen, ["a b", "c d", "e f"])

        # The menu acts on all of them; Edit only works on one
        tab.show_menu(5, 5)
        self.assertFalse(tab.actions.lookup_action("edit").get_enabled())
        tab.actions.activate_action("search-now", None)
        self.assertEqual(plugin.core.search.searched,
                         [("a b", "global", False), ("c d", "global", False), ("e f", "global", False)])

        tab.on_got()
        self.assertEqual({item["state"] for item in plugin.database.all()}, {bw.GOT})

        # Several are removed together (Nicotine+ asks first; here there's no window to ask in)
        tab.on_remove()
        self.assertEqual(self.wishes, [])
        self.assertEqual(tab.chosen, [])
        self.assertFalse(tab.editor.get_visible())

    def test_editor_can_be_resized(self):
        plugin = self.make()
        tab = bw.WishlistTab(plugin, types.SimpleNamespace(window=None))
        Gtk = bw_gtk()
        end = tab.paned.get_end_child() if hasattr(tab.paned, "get_end_child") else tab.paned.get_child2()
        self.assertIs(end, tab.editor)
        self.assertIsInstance(tab.editor.get_child(), Gtk.ScrolledWindow)


if __name__ == "__main__":
    # The tab uses GTK widgets Nicotine+ itself still uses, some deprecated in GTK 4
    unittest.main(verbosity=1, warnings="ignore")
