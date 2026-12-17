"""Tests for Telegram Notify for Nicotine+.

Run from anywhere, with Nicotine+ installed:

    python3 tests/test_telegram_notify.py

They use a stand-in for Nicotine+'s core and a local fake Telegram server, so they
need no Soulseek connection, send nothing to Telegram and change nothing on disk.
"""

import http.client
import http.server
import io
import importlib.util
import json
import os
import tempfile
import threading
import time
import types
import urllib.error
import unittest
import warnings

# The tests leave their in-memory databases to the garbage collector
warnings.simplefilter("ignore", ResourceWarning)

PLUGIN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "__init__.py")

spec = importlib.util.spec_from_file_location("telegram_notify", PLUGIN_FILE)
tn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tn)

MB = 1024 ** 2
TOKEN = "123456:SECRET-test-token"


class FakeSender:
    """Records what would be sent; messages get ids 100, 101…"""

    def __init__(self):
        self.calls = []

    def send(self, token, method, params, callback=None):
        self.calls.append((method, params))

        if callback is not None:
            callback({"message_id": 99 + len(self.calls)})

    def stop(self):
        pass

    def messages(self):
        return [params for method, params in self.calls if method == "sendMessage"]


class FakeDownloads:

    def __init__(self, default_folder="/music/downloads"):
        self.queued_users = {}
        self.active_users = {}
        self.failed_users = {}
        self.default_folder = default_folder
        self.folders = []
        self.files = []

    def enqueue_folder(self, user, folder):
        self.folders.append((user, folder))

    def enqueue_download(self, user, virtual_path, folder_path=None, size=0, file_attributes=None):
        self.files.append((user, virtual_path, size, file_attributes))

    def get_default_download_folder(self, user=None):
        return self.default_folder

    def queue(self, user, folder, name):
        self.queued_users.setdefault(user, {})[name] = types.SimpleNamespace(folder_path=folder)

    def unqueue(self, user, name):
        self.queued_users.get(user, {}).pop(name, None)


def make_plugin(**settings):
    plugin = tn.Plugin.__new__(tn.Plugin)
    tn.Plugin.__init__(plugin)
    plugin.settings.update({"bot_token": TOKEN, "chat_id": "42"})
    plugin.settings.update(settings)
    plugin.core = types.SimpleNamespace(
        downloads=FakeDownloads(),
        search=types.SimpleNamespace(searches={}),
        users=types.SimpleNamespace(login_username="me"))
    plugin.sender = FakeSender()
    plugin.database = tn.NotifyDatabase(":memory:")
    plugin.logs = []
    plugin.output_lines = []
    plugin.log = lambda msg, args=None: plugin.logs.append(msg % args if args else msg)
    plugin.output = plugin.output_lines.append
    plugin.current_wishes = lambda: None
    plugin.commands_token = plugin.token()      # command menu already registered
    return plugin


def texts(plugin):
    return [params["text"] for params in plugin.sender.messages()]


# Messages sent from Nicotine+'s main thread straight away in the tests
tn.events = types.SimpleNamespace(
    invoke_main_thread=lambda callback, *args, **kwargs: callback(*args, **kwargs))


def run_timers(plugin):
    """Pretend enough time passed for every waiting folder and wishlist search."""

    for folder in plugin.folders.values():
        folder["check_at"] = 0

    for results in plugin.wishes.values():
        results["send_at"] = 0

    plugin.tick()


def finish(plugin, user, folder, name, size=10 * MB):
    """A file that finished downloading, written to disk so its size is known."""

    path = os.path.join(folder, name)
    os.makedirs(folder, exist_ok=True)

    with open(path, "wb") as file:
        file.truncate(size)

    plugin.download_finished_notification(user, "@@share\\" + name, path)


def fail(plugin, user, folder, name, status):
    transfer = types.SimpleNamespace(username=user, folder_path=folder, virtual_path="@@share\\" + name)
    plugin.on_download_aborted(transfer, status, True)


class DownloadTest(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.album = os.path.join(self.temp.name, "Artist - Album (2024) [FLAC]")

    def tearDown(self):
        self.temp.cleanup()

    def test_one_message_per_folder(self):
        plugin = make_plugin()

        for number in range(12):
            finish(plugin, "someone", self.album, "%02d.flac" % number, 40 * MB)

        run_timers(plugin)
        self.assertEqual(texts(plugin), [
            "✅ Downloaded: Artist - Album (2024) [FLAC]\n12 files · 480.0 MB · from someone"])
        self.assertEqual(plugin.folders, {})

    def test_waits_until_the_folder_is_done(self):
        plugin = make_plugin()
        plugin.core.downloads.queue("someone", self.album, "02.flac")
        finish(plugin, "someone", self.album, "01.flac")
        run_timers(plugin)
        self.assertEqual(texts(plugin), [], "still downloading, nothing sent yet")

        plugin.core.downloads.unqueue("someone", "02.flac")
        finish(plugin, "someone", self.album, "02.flac")
        run_timers(plugin)
        self.assertEqual(len(texts(plugin)), 1)
        self.assertIn("2 files", texts(plugin)[0])

    def test_gives_up_waiting_after_hours(self):
        plugin = make_plugin()
        plugin.core.downloads.queue("someone", self.album, "02.flac")
        finish(plugin, "someone", self.album, "01.flac")
        next(iter(plugin.folders.values()))["started"] -= plugin.FOLDER_MAX_WAIT + 1
        run_timers(plugin)
        self.assertEqual(len(texts(plugin)), 1)

    def test_partly_downloaded(self):
        plugin = make_plugin()
        finish(plugin, "someone", self.album, "01.flac")
        fail(plugin, "someone", self.album, "02.flac", "File not shared.")
        fail(plugin, "someone", self.album, "03.flac", "File not shared.")
        fail(plugin, "someone", self.album, "04.flac", "Banned")
        run_timers(plugin)
        self.assertEqual(texts(plugin), [
            "⚠️ Partly downloaded: Artist - Album (2024) [FLAC]\n1 of 4 files · 10.0 MB · from someone\n"
            "Failed: File not shared (2), Banned"])

    def test_all_failed(self):
        plugin = make_plugin()
        fail(plugin, "someone", self.album, "01.flac", "Banned")
        run_timers(plugin)
        self.assertEqual(texts(plugin), ["❌ Download failed: Artist - Album (2024) [FLAC]\n1 file from someone: Banned"])

    def test_pauses_and_queues_are_not_failures(self):
        plugin = make_plugin()

        for status in ("Paused", "Queued", "Filtered", "Finished", None):
            fail(plugin, "someone", self.album, "01.flac", status)

        run_timers(plugin)
        self.assertEqual(texts(plugin), [])

    def test_failures_nicotine_retries_are_off_by_default(self):
        plugin = make_plugin()
        fail(plugin, "someone", self.album, "01.flac", "User logged off")
        fail(plugin, "someone", self.album, "02.flac", "Connection timeout")
        run_timers(plugin)
        self.assertEqual(texts(plugin), [])

        plugin.settings["notify_retried"] = True
        fail(plugin, "someone", self.album, "01.flac", "User logged off")
        run_timers(plugin)
        self.assertIn("User logged off", texts(plugin)[0])

    def test_single_files_in_the_download_folder(self):
        plugin = make_plugin()
        plugin.core.downloads.default_folder = self.temp.name
        finish(plugin, "someone", self.temp.name, "song.mp3", 8 * MB)
        run_timers(plugin)
        self.assertEqual(texts(plugin), ["✅ Downloaded: 1 file\n1 file · 8.0 MB · from someone"])

    def test_options_turn_messages_off(self):
        plugin = make_plugin(notify_finished=False, notify_failed=False)
        finish(plugin, "someone", self.album, "01.flac")
        fail(plugin, "someone", self.album, "02.flac", "Banned")
        run_timers(plugin)
        self.assertEqual(texts(plugin), [])

        plugin.settings["notify_failed"] = True
        finish(plugin, "someone", self.album, "01.flac")
        fail(plugin, "someone", self.album, "02.flac", "Banned")
        run_timers(plugin)
        self.assertEqual(texts(plugin), ["❌ Download failed: Artist - Album (2024) [FLAC]\n1 file from someone: Banned"])

    def test_nothing_sent_without_a_chat(self):
        plugin = make_plugin(chat_id="")
        finish(plugin, "someone", self.album, "01.flac")
        run_timers(plugin)
        self.assertEqual(plugin.sender.messages(), [])

    def test_downloads_go_to_their_topic(self):
        plugin = make_plugin(chat_id="-1001", downloads_topic="7", wishlist_topic="9")
        finish(plugin, "someone", self.album, "01.flac")
        run_timers(plugin)
        message = plugin.sender.messages()[0]
        self.assertEqual((message["chat_id"], message["message_thread_id"]), ("-1001", 7))


def search_response(plugin, user, files, token=7, free=True, speed=1000000, queue=0, term="artist album"):
    plugin.core.search.searches.setdefault(token, types.SimpleNamespace(term=term, mode="wishlist"))
    msg = types.SimpleNamespace(
        token=token, username=user, freeulslots=free, ulspeed=speed, inqueue=queue,
        list=[(1, path, size, None, attrs) for path, size, attrs in files])
    plugin.on_search_response(msg)


def album(folder, extension="flac", count=10, size=30 * MB, bitrate=None):
    attrs = {0: bitrate} if bitrate else {}
    return [("%s\\%02d.%s" % (folder, number, extension), size, attrs) for number in range(count)]


class WishlistTest(unittest.TestCase):

    def test_best_matches_first(self):
        plugin = make_plugin(wishlist_matches=2)
        search_response(plugin, "mp3user", album("Music\\Album", "mp3", bitrate=320, size=8 * MB))
        search_response(plugin, "busyflac", album("Music\\Album [FLAC]"), free=False, queue=40)
        search_response(plugin, "freeflac", album("Share\\Artist - Album (FLAC)"))
        self.assertEqual(texts(plugin), [], "waits for more results first")

        run_timers(plugin)
        self.assertEqual(texts(plugin), [
            "🔎 Wishlist find: artist album\n3 new results from 3 users. Best:\n"
            "1. freeflac: Artist - Album (FLAC) (10 files, FLAC, 300.0 MB, free slot)\n"
            "2. mp3user: Album (10 files, MP3 320, 80.0 MB, free slot)\n"
            "Tap a number below, or reply with it, to download that folder."])
        buttons = plugin.sender.messages()[0]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([button["text"] for button in buttons], ["⬇️ 1", "⬇️ 2"])

    def test_same_results_are_not_sent_twice(self):
        plugin = make_plugin()
        search_response(plugin, "freeflac", album("Share\\Album"))
        run_timers(plugin)
        search_response(plugin, "freeflac", album("Share\\Album"))
        run_timers(plugin)
        self.assertEqual(len(texts(plugin)), 1)

        search_response(plugin, "newuser", album("Music\\Album"))
        run_timers(plugin)
        self.assertEqual(len(texts(plugin)), 2)
        self.assertIn("1 new result from 1 user", texts(plugin)[1])

    def test_only_wishlist_searches(self):
        plugin = make_plugin()
        plugin.core.search.searches[9] = types.SimpleNamespace(term="typed by hand", mode="global")
        search_response(plugin, "someone", album("Share\\Album"), token=9)
        run_timers(plugin)
        self.assertEqual(texts(plugin), [])

    def test_rejected_and_own_results_are_skipped(self):
        plugin = make_plugin()
        search_response(plugin, "me", album("Share\\Album"))
        plugin.core.search.searches[8] = types.SimpleNamespace(term="x", mode="wishlist")
        plugin.on_search_response(types.SimpleNamespace(token=None, username="ignored", list=[]))
        run_timers(plugin)
        self.assertEqual(texts(plugin), [])

    def test_off(self):
        plugin = make_plugin(notify_wishlist=False)
        search_response(plugin, "someone", album("Share\\Album"))
        run_timers(plugin)
        self.assertEqual(texts(plugin), [])

    def test_seen_results_are_saved_and_trimmed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "telegram_notify.db")
            plugin = make_plugin()
            plugin.database = tn.NotifyDatabase(path)
            plugin.MAX_SEEN_PER_WISH = 5

            for number in range(8):
                search_response(plugin, "user%d" % number, album("Share\\Album"))

            run_timers(plugin)
            saved = plugin.database.count_seen("artist album")
            plugin.database.close()

            # A restart remembers them
            plugin2 = make_plugin()
            plugin2.database = tn.NotifyDatabase(path)
            search_response(plugin2, "user7", album("Share\\Album"))
            run_timers(plugin2)
            plugin2.database.close()

        self.assertEqual(saved, 5)
        self.assertEqual(texts(plugin2), [])

    def test_removed_wishes_are_forgotten(self):
        plugin = make_plugin()
        search_response(plugin, "someone", album("Share\\Album"), term="old wish")
        run_timers(plugin)
        plugin.current_wishes = lambda: ["other wish"]
        search_response(plugin, "someone", album("Share\\Other"), token=8, term="other wish")
        run_timers(plugin)
        self.assertEqual(plugin.database.count_seen("old wish"), 0)
        self.assertEqual(plugin.database.count_seen("other wish"), 1)

    def test_no_buttons_when_remote_downloads_are_off(self):
        plugin = make_plugin(remote_downloads=False)
        search_response(plugin, "someone", album("Share\\Album"))
        run_timers(plugin)
        self.assertNotIn("reply_markup", plugin.sender.messages()[0])
        self.assertNotIn("Tap a number", texts(plugin)[0])

    def test_wishlist_goes_to_its_topic(self):
        plugin = make_plugin(chat_id="-1001", downloads_topic="7", wishlist_topic="9")
        search_response(plugin, "someone", album("Share\\Album"))
        run_timers(plugin)
        self.assertEqual(plugin.sender.messages()[0]["message_thread_id"], 9)


def offer_message(plugin, *users):
    """A wishlist message with download buttons, as sent to chat 42 (message id 100)."""

    for number, user in enumerate(users):
        search_response(plugin, user, album("Share\\Album %d" % number, count=10 - number))

    run_timers(plugin)
    return plugin.sender.messages()[-1]["reply_markup"]["inline_keyboard"][0]


def press(plugin, button, chat_id=42):
    plugin.handle_update({"callback_query": {"id": "q1", "data": button["callback_data"],
                                             "message": {"chat": {"id": chat_id}, "message_id": 100}}})
    answers = [params for method, params in plugin.sender.calls if method == "answerCallbackQuery"]
    return answers[-1].get("text")


class ReceiveTest(unittest.TestCase):

    def test_tapping_the_test_button(self):
        plugin = make_plugin(chat_id="-1001")
        plugin.handle_update({"callback_query": {"id": "q", "data": "test", "message": {
            "chat": {"id": -1001}, "message_id": 5, "message_thread_id": 12, "is_topic_message": True}}})
        answer = [params for method, params in plugin.sender.calls if method == "answerCallbackQuery"][0]
        self.assertEqual(answer["text"], "✅ Nicotine+ can read this chat.")
        reply = plugin.sender.messages()[0]
        self.assertEqual((reply["message_thread_id"], reply["text"]),
                         (12, "✅ Got your tap. Download buttons and replies will work here."))

    def test_test_button_from_another_chat(self):
        plugin = make_plugin()
        plugin.handle_update({"callback_query": {"id": "q", "data": "test", "message": {"chat": {"id": 666}}}})
        self.assertEqual(plugin.sender.calls[0][1]["text"], "This button isn't for this chat.")
        self.assertEqual(plugin.sender.messages(), [])

    def test_ping(self):
        plugin = make_plugin(chat_id="-1001")
        plugin.handle_update(telegram_message("/ping@MyBot", -1001, "supergroup", topic=12, title="Home"))
        self.assertEqual(texts(plugin), ["🏓 Nicotine+ is listening, in topic 12 of Home."])
        self.assertEqual(plugin.sender.messages()[0]["message_thread_id"], 12)

    def test_ping_from_another_chat_is_ignored(self):
        plugin = make_plugin()
        plugin.handle_update(telegram_message("/ping", 666))
        self.assertEqual(plugin.sender.calls, [])


def transfer(user, path, size=10 * MB, done=0, speed=0, folder=None):
    return types.SimpleNamespace(username=user, virtual_path=path, size=size, current_byte_offset=done,
                                 speed=speed, folder_path=folder)


def transfers(active=(), queued=(), failed=()):
    lists = {}

    for name, items in (("active_users", active), ("queued_users", queued), ("failed_users", failed)):
        users = {}

        for item in items:
            users.setdefault(item.username, {})[item.virtual_path] = item

        lists[name] = users

    return types.SimpleNamespace(**lists)


def command(plugin, text, chat_id=42, topic=None):
    plugin.sender.calls.clear()
    plugin.handle_update(telegram_message(text, chat_id, "supergroup" if topic else "private", topic=topic))
    messages = plugin.sender.messages()
    return messages[0] if messages else None


class CommandTest(unittest.TestCase):

    def test_downloads(self):
        plugin = make_plugin()
        plugin.core.downloads = transfers(
            active=[transfer("anna", "@@a\\Album\\01.flac", 40 * MB, 30 * MB, 2 * MB, "/dl/Album"),
                    transfer("anna", "@@a\\Album\\02.flac", 40 * MB, 10 * MB, 1 * MB, "/dl/Album")],
            queued=[transfer("bob", "@@b\\x.mp3"), transfer("cat", "@@c\\y.mp3")],
            failed=[transfer("dan", "@@d\\z.mp3")])
        self.assertEqual(command(plugin, "/downloads")["text"],
                         "⬇️ Downloading 2 files at 3.0 MB/s:\n"
                         "• Album: 2 files 50% · 3.0 MB/s · from anna\n"
                         "⏳ Waiting: 2 files from 2 users\n"
                         "❌ Failed: 1 file (retry them in Nicotine+)")

    def test_nothing_downloading(self):
        plugin = make_plugin()
        plugin.core.downloads = transfers()
        self.assertEqual(command(plugin, "/downloads")["text"], "Nothing is downloading.")

    def test_long_lists_are_cut(self):
        plugin = make_plugin()
        plugin.core.downloads = transfers(active=[
            transfer("u%d" % number, "@@x\\F%d\\1.flac" % number, folder="/dl/F%d" % number) for number in range(20)])
        text = command(plugin, "/downloads")["text"]
        self.assertEqual(text.count("• "), plugin.MAX_LISTED)
        self.assertIn("…and 8 more folders", text)

    def test_uploads(self):
        plugin = make_plugin()
        plugin.core.uploads = transfers(
            active=[transfer("eve", "@@me\\a.flac", speed=MB), transfer("eve", "@@me\\b.flac", speed=MB)],
            queued=[transfer("fay", "@@me\\c.flac")])
        self.assertEqual(command(plugin, "/uploads")["text"],
                         "⬆️ Uploading 2 files at 2.0 MB/s:\n• eve: 2 files · 2.0 MB/s\n⏳ Queued: 1 file for 1 user")

    def test_status(self):
        plugin = make_plugin()
        plugin.core.users.login_status = 2
        plugin.core.downloads = transfers(active=[transfer("anna", "@@a\\1.flac", speed=MB)])
        plugin.core.uploads = transfers()
        plugin.current_wishes = lambda: ["a", "b"]
        self.assertEqual(command(plugin, "/status")["text"],
                         "🟢 Connected as me\nDownloads: 1 active (1.0 MB/s), 0 queued\n"
                         "Uploads: 0 active (0 B/s), 0 queued\nWishlist: 2 items")

        plugin.core.users.login_status = 0
        self.assertTrue(command(plugin, "/status")["text"].startswith(
            "🔴 Not connected to Soulseek. Send /online to connect.\n"))

        plugin.settings["remote_connect"] = False
        self.assertTrue(command(plugin, "/status")["text"].startswith("🔴 Not connected to Soulseek\n"))

    def test_wishlist_shows_recent_finds_with_buttons(self):
        plugin = make_plugin()
        offer_message(plugin, "first", "second")
        buttons = plugin.sender.messages()[-1]["reply_markup"]["inline_keyboard"][0]
        press(plugin, buttons[0])
        plugin.current_wishes = lambda: ["artist album"]

        message = command(plugin, "/wishlist@MyBot")
        self.assertIn("🔎 Wishlist: 1 item\nLatest finds:", message["text"])
        self.assertIn("from first (10 files, FLAC, 300.0 MB, free slot) · ⬇️ downloading", message["text"])
        self.assertEqual([button["text"] for button in message["reply_markup"]["inline_keyboard"][0]], ["⬇️ 2"])

        press(plugin, message["reply_markup"]["inline_keyboard"][0][0])
        self.assertEqual(plugin.core.downloads.folders[-1], ("second", "Share\\Album 1"))

    def test_wishlist_without_finds(self):
        plugin = make_plugin()
        plugin.current_wishes = lambda: []
        self.assertEqual(command(plugin, "/wishlist")["text"], "🔎 Wishlist: 0 items\nNo finds in the last 14 days.")

    def test_answers_in_the_same_topic(self):
        plugin = make_plugin(chat_id="-1001")
        self.assertEqual(command(plugin, "/help", chat_id=-1001, topic=7)["message_thread_id"], 7)

    def test_help_lists_every_command(self):
        text = command(make_plugin(), "/help")["text"]

        for name, _description in tn.Plugin.BOT_COMMANDS:
            self.assertIn("/" + name, text)

    def test_help_has_setup_at_the_bottom(self):
        text = command(make_plugin(), "/help")["text"]
        self.assertTrue(text.startswith("📋 Commands\n/status"))
        self.assertLess(text.index("/stats"), text.index("🔎 Wishlist"))
        self.assertLess(text.index("🔎 Wishlist"), text.index("🔧 Setup"))

        for setup in ("/here", "/setdownloads", "/setwishlist", "/ping"):
            self.assertGreater(text.index(setup), text.index("🔧 Setup"))

        names = [name for name, _description in tn.Plugin.BOT_COMMANDS]
        self.assertEqual(names[-4:], ["here", "setdownloads", "setwishlist", "ping"], "Telegram's menu too")

    def test_stats(self):
        from pynicotine.config import config
        plugin = make_plugin()
        plugin.core.statistics = types.SimpleNamespace(session_stats={
            "started_downloads": 12, "completed_downloads": 10, "downloaded_size": 3 * 1024 ** 3,
            "started_uploads": 40, "completed_uploads": 38, "uploaded_size": 5 * 1024 ** 3})
        saved = config.sections.get("statistics")
        config.sections["statistics"] = {
            "since_timestamp": time.mktime((2026, 1, 3, 12, 0, 0, 0, 0, -1)), "started_downloads": 900,
            "completed_downloads": 850, "downloaded_size": 2 * 1024 ** 4, "started_uploads": 5000,
            "completed_uploads": 4900, "uploaded_size": 3 * 1024 ** 4}

        try:
            text = command(plugin, "/stats")["text"]
        finally:
            if saved is None:
                config.sections.pop("statistics", None)
            else:
                config.sections["statistics"] = saved

        self.assertEqual(text, "📊 Statistics\n\nSince Nicotine+ started:\n"
                               "⬇️ Downloads: 12 started, 10 finished, 3.0 GB\n"
                               "⬆️ Uploads: 40 started, 38 finished, 5.0 GB\n\n"
                               "Since 03 Jan 2026:\n"
                               "⬇️ Downloads: 900 started, 850 finished, 2.0 TB\n"
                               "⬆️ Uploads: 5000 started, 4900 finished, 3.0 TB")

    def test_other_chats_get_nothing(self):
        plugin = make_plugin()
        self.assertIsNone(command(plugin, "/downloads", chat_id=666))

    def test_old_setup_names_are_status_commands_now(self):
        plugin = make_plugin(chat_id="42", downloads_topic="3")
        command(plugin, "/downloads")
        self.assertEqual(plugin.settings["downloads_topic"], "3")

    def test_command_menu_is_registered_once_per_token(self):
        plugin = make_plugin()
        plugin.commands_token = None
        plugin.tick()
        plugin.tick()
        menus = [params for method, params in plugin.sender.calls if method == "setMyCommands"]
        self.assertEqual(len(menus), 1)
        self.assertEqual([item["command"] for item in menus[0]["commands"]][:2], ["status", "online"])

        plugin.settings["bot_token"] = "999:other"
        plugin.tick()
        self.assertEqual(len([1 for method, _params in plugin.sender.calls if method == "setMyCommands"]), 2)


class OnlineTest(unittest.TestCase):

    def make(self, status, **settings):
        plugin = make_plugin(**settings)
        plugin.core.users.login_status = status
        plugin.core.calls = []
        plugin.core.connect = lambda: plugin.core.calls.append("connect")
        plugin.core.disconnect = lambda: plugin.core.calls.append("disconnect")

        def set_away_mode(is_away, save_state=False):
            plugin.core.users.login_status = 1 if is_away else 2

        plugin.core.users.set_away_mode = set_away_mode
        return plugin

    def test_online_connects_and_says_when_it_has(self):
        plugin = self.make(0)
        self.assertEqual(command(plugin, "/online")["text"], "🟡 Connecting to Soulseek…")
        self.assertEqual(plugin.core.calls, ["connect"])

        plugin.sender.calls.clear()
        plugin.server_connect_notification()
        self.assertEqual(texts(plugin), ["🟢 Connected to Soulseek as me."])

        # Only once
        plugin.sender.calls.clear()
        plugin.server_connect_notification()
        self.assertEqual(texts(plugin), [])

    def test_online_answers_in_the_same_topic(self):
        plugin = self.make(0)
        command(plugin, "/online", topic=7)
        plugin.sender.calls.clear()
        plugin.server_connect_notification()
        self.assertEqual(plugin.sender.messages()[0].get("message_thread_id"), 7)

    def test_online_that_never_connects(self):
        plugin = self.make(0)
        command(plugin, "/online")
        plugin.sender.calls.clear()

        plugin.tick()
        self.assertEqual(texts(plugin), [])

        plugin.online_asked = plugin.online_asked[:2] + (plugin.online_asked[2] - plugin.ONLINE_WAIT,)
        plugin.tick()
        self.assertEqual(len(texts(plugin)), 1)
        self.assertTrue(texts(plugin)[0].startswith("⚠️ Still not connected after 2 minutes"))

    def test_online_when_away_turns_away_off(self):
        plugin = self.make(1)
        self.assertEqual(command(plugin, "/online")["text"], "🟢 Away is off, you're online on Soulseek.")
        self.assertEqual(plugin.core.users.login_status, 2)
        self.assertEqual(plugin.core.calls, [])

    def test_online_when_already_online(self):
        plugin = self.make(2)
        self.assertEqual(command(plugin, "/online")["text"], "🟢 Already connected to Soulseek.")
        self.assertEqual(plugin.core.calls, [])

    def test_offline_disconnects(self):
        plugin = self.make(2)
        self.assertTrue(command(plugin, "/offline")["text"].startswith("🔴 Disconnected from Soulseek."))
        self.assertEqual(plugin.core.calls, ["disconnect"])

        # Your own disconnect: no "lost its connection" alert
        plugin.server_disconnect_notification(True)
        self.assertIsNone(plugin.disconnected_at)

    def test_offline_when_already_offline(self):
        plugin = self.make(0)
        self.assertEqual(command(plugin, "/offline")["text"], "🔴 Already offline. Send /online to connect.")
        self.assertEqual(plugin.core.calls, [])

    def test_off_in_settings(self):
        plugin = self.make(0, remote_connect=False)
        self.assertIn("turned off", command(plugin, "/online")["text"])
        plugin.core.users.login_status = 2
        self.assertIn("turned off", command(plugin, "/offline")["text"])
        self.assertEqual(plugin.core.calls, [])

    def test_other_chats_cant_use_them(self):
        plugin = self.make(0)
        self.assertIsNone(command(plugin, "/online", chat_id=666))
        plugin.core.users.login_status = 2
        self.assertIsNone(command(plugin, "/offline", chat_id=666))
        self.assertEqual(plugin.core.calls, [])

    def test_in_the_menu_after_status(self):
        names = [name for name, _description in tn.Plugin.BOT_COMMANDS]
        self.assertEqual(names[:3], ["status", "online", "offline"])


class FakeSearch:

    def __init__(self, plugin):
        self.plugin = plugin
        self.searches = {}
        self.token = 100
        self.done = []
        self.wishes = []
        plugin.current_wishes = lambda: list(self.wishes)

    def do_search(self, term, mode, switch_page=True):
        self.token += 1
        self.searches[self.token] = types.SimpleNamespace(term=term, mode=mode)
        self.done.append((term, mode, switch_page))

    def add_wish(self, wish):
        self.wishes.append(wish)

    def remove_wish(self, wish):
        self.wishes.remove(wish)


def answer_search(plugin, user, files, free=True):
    msg = types.SimpleNamespace(token=plugin.core.search.token, username=user, freeulslots=free, ulspeed=MB,
                                inqueue=0, list=[(1, path, size, None, attrs) for path, size, attrs in files])
    plugin.on_search_response(msg)


class FileListTest(unittest.TestCase):
    """📂 buttons on finds that aren't music: see the files, download single ones."""

    def setUp(self):
        self.plugin = make_plugin(chat_id="-1001")
        self.plugin.core.search = FakeSearch(self.plugin)

    def search(self, *responses):
        command(self.plugin, "/search bible", chat_id=-1001, topic=5)

        for user, files in responses:
            answer_search(self.plugin, user, files)

        self.plugin.sender.calls.clear()
        for remote in self.plugin.remote_searches.values():
            remote["send_at"] = 0
        self.plugin.tick()
        return self.plugin.sender.messages()[-1]

    def books(self, count, folder="Books\\Bible"):
        return [("%s\\Book %02d.pdf" % (folder, number), 2 * MB, {}) for number in range(count, 0, -1)]

    def tap(self, button, message_id=100):
        self.plugin.handle_update({"callback_query": {"id": "q", "data": button["callback_data"], "message": {
            "chat": {"id": -1001}, "message_id": message_id, "is_topic_message": True, "message_thread_id": 5}}})
        answers = [params for method, params in self.plugin.sender.calls if method == "answerCallbackQuery"]
        return answers[-1].get("text")

    def test_only_finds_that_arent_music_get_a_files_button(self):
        message = self.search(("anna", self.books(3)), ("bob", album("Music\\Bible Songs")))
        rows = message["reply_markup"]["inline_keyboard"]
        self.assertEqual([button["text"] for button in rows[0]], ["⬇️ 1", "⬇️ 2"])
        self.assertEqual([button["text"] for button in rows[1]], ["📂 2"], "the FLAC album has none")
        self.assertIn("📂 shows the files in a folder", message["text"])

    def test_music_only_looks_as_before(self):
        message = self.search(("bob", album("Music\\Bible Songs")))
        self.assertEqual(len(message["reply_markup"]["inline_keyboard"]), 1)
        self.assertNotIn("📂", message["text"])

    def test_files_and_single_downloads(self):
        message = self.search(("anna", self.books(3)))
        self.plugin.sender.calls.clear()
        self.assertIsNone(self.tap(message["reply_markup"]["inline_keyboard"][1][0]))

        files = self.plugin.sender.messages()[-1]
        self.assertEqual(files["message_thread_id"], 5, "in the topic it was asked in")
        self.assertEqual(files["text"], "📂 anna: Bible\n3 files, 6.0 MB, free slot\n"
                         "1. Book 01.pdf · 2.0 MB\n2. Book 02.pdf · 2.0 MB\n3. Book 03.pdf · 2.0 MB\n"
                         "Tap a number to download that file.")
        rows = files["reply_markup"]["inline_keyboard"]
        self.assertEqual([button["text"] for button in rows[0]], ["⬇️ 1", "⬇️ 2", "⬇️ 3"])
        self.assertEqual(rows[-1][0]["text"], "⬇️ All (the whole folder)")

        self.assertEqual(self.tap(rows[0][1], message_id=101), "⬇️ Downloading Book 02.pdf from anna.")
        self.assertEqual(self.plugin.core.downloads.files, [("anna", "Books\\Bible\\Book 02.pdf", 2 * MB, {})])
        self.assertEqual(self.plugin.core.downloads.folders, [])

        edit = [params for method, params in self.plugin.sender.calls if method == "editMessageText"][-1]
        self.assertEqual(edit["message_id"], 101)
        self.assertIn("2. Book 02.pdf · 2.0 MB · ⬇️", edit["text"])

        self.assertEqual(self.tap(rows[0][1], message_id=101), "Already downloading Book 02.pdf from anna.")
        self.assertEqual(len(self.plugin.core.downloads.files), 1)

        self.assertEqual(self.tap(rows[-1][0], message_id=101), "⬇️ Downloading Bible from anna.")
        self.assertEqual(self.plugin.core.downloads.folders, [("anna", "Books\\Bible")])

    def test_long_lists_have_pages(self):
        message = self.search(("anna", self.books(23)))
        self.tap(message["reply_markup"]["inline_keyboard"][1][0])
        files = self.plugin.sender.messages()[-1]
        self.assertIn("Files 1 to 10 of 23:", files["text"])
        rows = files["reply_markup"]["inline_keyboard"]
        self.assertEqual([len(row) for row in rows], [5, 5, 1, 1], "two rows of numbers, Next, All")
        self.assertEqual(rows[2][0]["text"], "Next ▶")

        self.tap(rows[2][0], message_id=101)
        edit = [params for method, params in self.plugin.sender.calls if method == "editMessageText"][-1]
        self.assertIn("Files 11 to 20 of 23:", edit["text"])
        self.assertIn("11. Book 11.pdf", edit["text"])

        # Downloading from page 2 keeps page 2 open
        self.tap(edit["reply_markup"]["inline_keyboard"][0][0], message_id=101)
        self.assertEqual(self.plugin.core.downloads.files[0][1], "Books\\Bible\\Book 11.pdf")
        edit = [params for method, params in self.plugin.sender.calls if method == "editMessageText"][-1]
        self.assertIn("Files 11 to 20 of 23:", edit["text"])

    def test_next_page_of_results_keeps_the_files_buttons(self):
        self.plugin.settings["wishlist_matches"] = 1
        message = self.search(("anna", self.books(3)), ("bob", self.books(2, "Books\\Other")))
        next_button = message["reply_markup"]["inline_keyboard"][-1][0]
        self.tap(next_button)
        edit = [params for method, params in self.plugin.sender.calls if method == "editMessageText"][-1]
        self.assertEqual(edit["reply_markup"]["inline_keyboard"][1][0]["text"], "📂 2")

    def test_off_in_settings(self):
        self.plugin.settings["file_buttons"] = False
        message = self.search(("anna", self.books(3)))
        self.assertEqual(len(message["reply_markup"]["inline_keyboard"]), 1)
        self.assertEqual(self.plugin.database.get_offer_files(
            message["reply_markup"]["inline_keyboard"][0][0]["callback_data"][3:]), [])

    def test_old_lists_go_with_their_finds(self):
        message = self.search(("anna", self.books(3)))
        self.plugin.database.delete_old_offers(time.time() + 1)
        self.assertIn("too old", self.tap(message["reply_markup"]["inline_keyboard"][1][0]))
        self.assertEqual(self.plugin.database.connection.execute("SELECT COUNT(*) FROM offer_files").fetchone()[0], 0)


class SearchCommandTest(unittest.TestCase):

    def setUp(self):
        self.plugin = make_plugin(chat_id="-1001")
        self.plugin.core.search = FakeSearch(self.plugin)

    def reply(self, text, topic=5):
        message = command(self.plugin, text, chat_id=-1001, topic=topic)
        return message["text"] if message else None

    def test_search_sends_best_results_with_buttons(self):
        self.assertEqual(self.reply("/search  artist   album"),
                         "🔎 Searching for \"artist album\". Results in about 45 seconds.")
        self.assertEqual(self.plugin.core.search.done, [("artist album", "global", False)])

        answer_search(self.plugin, "anna", album("Music\\Artist - Album [FLAC]"))
        answer_search(self.plugin, "bob", album("Music\\Album", "mp3", bitrate=320))
        self.plugin.sender.calls.clear()
        for remote in self.plugin.remote_searches.values():
            remote["send_at"] = 0
        self.plugin.tick()

        message = self.plugin.sender.messages()[0]
        self.assertEqual(message["message_thread_id"], 5, "answers in the topic it was asked in")
        self.assertTrue(message["text"].startswith(
            "🔎 Search: artist album\n2 results from 2 users. Best:\n1. anna: Artist - Album [FLAC]"))
        press(self.plugin, message["reply_markup"]["inline_keyboard"][0][0], chat_id=-1001)
        self.assertEqual(self.plugin.core.downloads.folders, [("anna", "Music\\Artist - Album [FLAC]")])

    def test_no_results(self):
        self.reply("/search nothing like this")
        self.plugin.sender.calls.clear()
        for remote in self.plugin.remote_searches.values():
            remote["send_at"] = 0
        self.plugin.tick()
        self.assertEqual(texts(self.plugin), ["🔎 No results for \"nothing like this\"."])

    def test_search_needs_words_and_a_connection(self):
        self.assertIn("What should I search for?", self.reply("/search"))
        self.plugin.core.users.login_username = None
        self.assertIn("isn't connected to Soulseek", self.reply("/search abc"))
        self.assertEqual(self.plugin.core.search.done, [])

    def test_searches_are_spaced_out(self):
        self.reply("/search one")
        self.assertIn("Please wait", self.reply("/search two"))
        self.assertEqual(len(self.plugin.core.search.done), 1)

    def test_wishlist_add_searches_now_and_wont_repeat_results(self):
        self.assertEqual(self.reply("/wishlist add  Artist Album"),
                         "✅ Added \"Artist Album\" to your wishlist, and searching for it now. "
                         "Results in about 45 seconds.")
        self.assertEqual(self.plugin.core.search.wishes, ["Artist Album"])

        answer_search(self.plugin, "anna", album("Music\\Album"))
        for remote in self.plugin.remote_searches.values():
            remote["send_at"] = 0
        self.plugin.tick()
        self.assertIn("🔎 Added to wishlist and searched: Artist Album", texts(self.plugin)[-1])

        # Later the wishlist search finds the same folder: not sent again
        self.plugin.sender.calls.clear()
        search_response(self.plugin, "anna", album("Music\\Album"), token=500, term="Artist Album")
        run_timers(self.plugin)
        self.assertEqual(texts(self.plugin), [])

    def test_wishlist_add_twice(self):
        self.plugin.core.search.wishes = ["Artist Album"]
        self.assertEqual(self.reply("/wishlist add artist album"), "\"Artist Album\" is already on your wishlist.")

    def test_wishlist_add_while_searching_too_often(self):
        self.reply("/search one")
        self.assertEqual(self.reply("/wishlist add two"), "✅ Added \"two\" to your wishlist. It's searched in turn.")
        self.assertEqual(self.plugin.core.search.wishes, ["two"])

    def last_message(self):
        return self.plugin.sender.messages()[-1]

    def tap(self, button):
        self.plugin.handle_update({"callback_query": {"id": "q", "data": button["callback_data"], "message": {
            "chat": {"id": -1001}, "message_id": 300, "message_thread_id": 5, "is_topic_message": True}}})
        edits = [params for method, params in self.plugin.sender.calls if method == "editMessageText"]
        return edits[-1] if edits else None

    def test_wishlist_remove_by_name_asks_first(self):
        self.plugin.core.search.wishes = ["Artist Album"]
        self.assertIsNone(self.reply("/wishlist remove artist album") and None)
        message = self.last_message()
        self.assertEqual(message["text"], "Remove \"Artist Album\" from your wishlist?")
        self.assertEqual(self.plugin.core.search.wishes, ["Artist Album"], "nothing removed before you say so")

        edit = self.tap(message["reply_markup"]["inline_keyboard"][0][0])
        self.assertEqual(edit["text"], "🗑 Removed \"Artist Album\" from your wishlist.")
        self.assertEqual(self.plugin.core.search.wishes, [])

    def test_pick_from_the_list_with_pages(self):
        self.plugin.core.search.wishes = ["wish %02d" % number for number in range(20, 0, -1)]
        self.reply("/wishlist remove")
        message = self.last_message()
        self.assertEqual(message["message_thread_id"], 5)
        self.assertTrue(message["text"].startswith(
            "🗑 Which one should I remove?\nPage 1 of 3, 20 items\n1. wish 01\n2. wish 02"))
        rows = message["reply_markup"]["inline_keyboard"]
        self.assertEqual([button["text"] for button in rows[0]], ["🗑 1", "🗑 2", "🗑 3", "🗑 4"])
        self.assertEqual([button["text"] for button in rows[-1]], ["Next ▶"])

        page2 = self.tap(rows[-1][0])
        self.assertIn("Page 2 of 3", page2["text"])
        self.assertIn("1. wish 09", page2["text"])
        self.assertEqual([button["text"] for button in page2["reply_markup"]["inline_keyboard"][-1]],
                         ["◀ Previous", "Next ▶"])

        confirm = self.tap(page2["reply_markup"]["inline_keyboard"][0][2])
        self.assertEqual(confirm["text"], "Remove \"wish 11\" from your wishlist?")
        kept = self.tap(confirm["reply_markup"]["inline_keyboard"][0][1])
        self.assertEqual(kept["text"], "👍 Kept \"wish 11\" on your wishlist.")
        self.assertIn("wish 11", self.plugin.core.search.wishes)

        self.tap(confirm["reply_markup"]["inline_keyboard"][0][0])
        self.assertNotIn("wish 11", self.plugin.core.search.wishes)
        self.assertEqual(len(self.plugin.core.search.wishes), 19)

    def test_find_items_by_words(self):
        self.plugin.core.search.wishes = ["Abba Gold", "Abba Arrival", "Queen Live"]
        self.reply("/wishlist remove abba")
        message = self.last_message()
        self.assertEqual(message["text"],
                         "🗑 Which one should I remove? (matching \"abba\")\n1. Abba Arrival\n2. Abba Gold")

        self.reply("/wishlist remove nothing")
        self.assertEqual(self.last_message()["text"], "Nothing on your wishlist matches \"nothing\".")

    def test_empty_wishlist(self):
        self.reply("/wishlist remove")
        self.assertEqual(self.last_message()["text"], "Your wishlist is empty.")

    def test_item_removed_in_the_meantime(self):
        self.plugin.core.search.wishes = ["Artist Album"]
        self.reply("/wishlist remove")
        button = self.last_message()["reply_markup"]["inline_keyboard"][0][0]
        self.plugin.core.search.wishes = []
        self.assertEqual(self.tap(button)["text"], "That item isn't on your wishlist any more.")

    def test_buttons_fit_telegram(self):
        self.plugin.core.search.wishes = ["ä" * 300 + " %d" % number for number in range(30)]
        self.reply("/wishlist remove " + "ä" * 100)

        for row in self.last_message()["reply_markup"]["inline_keyboard"]:
            for button in row:
                self.assertLessEqual(len(button["callback_data"].encode("utf-8")), 64)

    def test_other_chats_cant_use_the_list(self):
        self.plugin.core.search.wishes = ["Artist Album"]
        self.reply("/wishlist remove")
        button = self.last_message()["reply_markup"]["inline_keyboard"][0][0]
        self.plugin.handle_update({"callback_query": {"id": "q", "data": button["callback_data"],
                                                      "message": {"chat": {"id": 666}, "message_id": 1}}})
        self.assertEqual(self.plugin.core.search.wishes, ["Artist Album"])
        self.assertFalse([1 for method, _params in self.plugin.sender.calls if method == "editMessageText"])

    def test_wishlist_help(self):
        self.assertIn("Use /wishlist add <item>", self.reply("/wishlist add"))
        self.assertIn("Use /wishlist add <item>", self.reply("/wishlist something"))

    def test_other_chats_cant_search_or_change_the_wishlist(self):
        command(self.plugin, "/search abc", chat_id=666)
        command(self.plugin, "/wishlist add abc", chat_id=666)
        self.assertEqual(self.plugin.core.search.done, [])
        self.assertEqual(self.plugin.core.search.wishes, [])


class RemoteDownloadTest(unittest.TestCase):

    def test_button_downloads_the_whole_folder(self):
        plugin = make_plugin()
        buttons = offer_message(plugin, "first", "second")
        self.assertEqual(press(plugin, buttons[1]), "⬇️ Downloading Album 1 from second.")
        self.assertEqual(plugin.core.downloads.folders, [("second", "Share\\Album 1")])

    def test_pressing_twice_downloads_once(self):
        plugin = make_plugin()
        buttons = offer_message(plugin, "first")
        press(plugin, buttons[0])
        self.assertEqual(press(plugin, buttons[0]), "Already downloading Album 0 from first.")
        self.assertEqual(len(plugin.core.downloads.folders), 1)

    def test_other_chats_cant_download(self):
        plugin = make_plugin()
        buttons = offer_message(plugin, "first")
        self.assertEqual(press(plugin, buttons[0], chat_id=666), "This button isn't for this chat.")
        self.assertEqual(plugin.core.downloads.folders, [])

    def test_better_wishlist_buttons_are_passed_on(self):
        plugin = make_plugin()
        answered = []
        wishlist = types.SimpleNamespace(
            answer_telegram_button=lambda value: answered.append(value) or "✅ Marked \"x\" as got.")
        plugin.core.pluginhandler = types.SimpleNamespace(enabled_plugins={"better": wishlist, "me": plugin})

        self.assertEqual(press(plugin, {"callback_data": "bw:y:abc123"}), "✅ Marked \"x\" as got.")
        self.assertEqual(answered, ["y:abc123"])

        # The question loses its buttons and shows the answer
        edit = [params for method, params in plugin.sender.calls if method == "editMessageText"][-1]
        self.assertEqual(edit["message_id"], 100)
        self.assertNotIn("reply_markup", edit)
        self.assertTrue(edit["text"].endswith("✅ Marked \"x\" as got."))

    def test_better_wishlist_buttons_without_the_plugin(self):
        plugin = make_plugin()
        plugin.core.pluginhandler = types.SimpleNamespace(enabled_plugins={})
        self.assertEqual(press(plugin, {"callback_data": "bw:y:abc"}), "Better Wishlist isn't turned on in Nicotine+.")
        self.assertEqual(press(plugin, {"callback_data": "bw:y:abc"}, chat_id=666), "This button isn't for this chat.")

    def test_download_checker_buttons_are_passed_on(self):
        plugin = make_plugin()
        answered = []
        checker = types.SimpleNamespace(
            answer_download_checker_button=lambda value: answered.append(value) or "🔎 Looking again")
        wishlist = types.SimpleNamespace(answer_telegram_button=lambda value: "wrong plugin")
        plugin.core.pluginhandler = types.SimpleNamespace(
            enabled_plugins={"better": wishlist, "checker": checker, "me": plugin})

        self.assertEqual(press(plugin, {"callback_data": "dc:f:abc123"}), "🔎 Looking again")
        self.assertEqual(answered, ["f:abc123"])

        plugin.core.pluginhandler = types.SimpleNamespace(enabled_plugins={"better": wishlist})
        self.assertEqual(press(plugin, {"callback_data": "dc:f:abc"}), "Download Checker isn't turned on in Nicotine+.")

    def test_made_up_buttons_do_nothing(self):
        plugin = make_plugin()
        self.assertIn("too old", press(plugin, {"callback_data": "dl:nothere"}))
        self.assertEqual(plugin.core.downloads.folders, [])

    def test_old_finds_expire(self):
        plugin = make_plugin()
        buttons = offer_message(plugin, "first")
        plugin.database.delete_old_offers(time.time() + 1)
        self.assertIn("too old", press(plugin, buttons[0]))

    def test_off_in_settings(self):
        plugin = make_plugin()
        buttons = offer_message(plugin, "first")
        plugin.settings["remote_downloads"] = False
        self.assertIn("turned off", press(plugin, buttons[0]))
        self.assertEqual(plugin.core.downloads.folders, [])

    def test_reply_with_a_number(self):
        plugin = make_plugin()
        offer_message(plugin, "first", "second")
        plugin.handle_update({"message": {"message_id": 101, "chat": {"id": 42, "type": "private"}, "text": "2",
                                          "reply_to_message": {"message_id": 100}}})
        self.assertEqual(plugin.core.downloads.folders, [("second", "Share\\Album 1")])
        self.assertEqual(texts(plugin)[-1], "⬇️ Downloading Album 1 from second.")

        plugin.handle_update({"message": {"message_id": 102, "chat": {"id": 42, "type": "private"}, "text": "7",
                                          "reply_to_message": {"message_id": 100}}})
        self.assertEqual(texts(plugin)[-1], "There's no result 7 in that message.")

    def big_find(self, plugin, files=106):
        """A wishlist message with one find of this many files; returns its download button."""

        search_response(plugin, "boxset", album("Share\\Discography", count=files))
        run_timers(plugin)
        return plugin.sender.messages()[-1]["reply_markup"]["inline_keyboard"][0][0]

    def question(self, plugin):
        message = plugin.sender.messages()[-1]
        return message["text"], message["reply_markup"]["inline_keyboard"][0]

    def test_big_folder_asks_first(self):
        plugin = make_plugin()
        press(plugin, self.big_find(plugin))
        self.assertEqual(plugin.core.downloads.folders, [], "nothing starts before you say yes")

        text, buttons = self.question(plugin)
        self.assertTrue(text.startswith("⚠️ Download all 106 files of Discography from boxset?"))
        self.assertEqual([button["text"] for button in buttons], ["⬇️ Download all 106", "✖️ Cancel"])

        self.assertEqual(press(plugin, buttons[0]), "⬇️ Downloading Discography from boxset.")
        self.assertEqual(plugin.core.downloads.folders, [("boxset", "Share\\Discography")])

        # The question loses its buttons and shows the answer
        edit = [params for method, params in plugin.sender.calls if method == "editMessageText"][-1]
        self.assertEqual(edit["text"], "⬇️ Downloading Discography from boxset.")
        self.assertNotIn("reply_markup", edit)

        # Tapping Download all again doesn't download twice
        self.assertEqual(press(plugin, buttons[0]), "Already downloading Discography from boxset.")
        self.assertEqual(len(plugin.core.downloads.folders), 1)

    def test_cancel(self):
        plugin = make_plugin()
        press(plugin, self.big_find(plugin))
        _text, buttons = self.question(plugin)
        self.assertEqual(press(plugin, buttons[1]), "✖️ Not downloading Discography from boxset.")
        self.assertEqual(plugin.core.downloads.folders, [])

    def test_reply_with_a_number_asks_too(self):
        plugin = make_plugin()
        self.big_find(plugin)
        plugin.handle_update({"message": {"message_id": 101, "chat": {"id": 42, "type": "private"}, "text": "1",
                                          "reply_to_message": {"message_id": 100}}})
        self.assertEqual(plugin.core.downloads.folders, [])
        text, _buttons = self.question(plugin)
        self.assertTrue(text.startswith("⚠️ Download all 106 files"))

    def test_small_folders_and_zero_dont_ask(self):
        plugin = make_plugin()
        self.assertIn("Downloading", press(plugin, self.big_find(plugin, files=49)))

        plugin = make_plugin(confirm_files=0)
        self.assertIn("Downloading", press(plugin, self.big_find(plugin)))

        plugin = make_plugin(confirm_files=106)
        press(plugin, self.big_find(plugin))
        self.assertEqual(plugin.core.downloads.folders, [], "this many or more asks")

    def test_works_after_a_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "telegram_notify.db")
            plugin = make_plugin()
            plugin.database = tn.NotifyDatabase(path)
            buttons = offer_message(plugin, "first")
            plugin.database.close()

            plugin2 = make_plugin()
            plugin2.database = tn.NotifyDatabase(path)
            press(plugin2, buttons[0])
            plugin2.database.close()

        self.assertEqual(plugin2.core.downloads.folders, [("first", "Share\\Album 0")])


class LargeFolderTest(unittest.TestCase):
    """Nicotine+'s own "Download 106 files?" window, for folders started from Telegram."""

    def setUp(self):
        self.plugin = make_plugin()
        self.shown = []        # Nicotine+'s window
        self.downloaded = []
        self.old_events = tn.events

        def window(*args):
            self.shown.append(args[:3])

        window.__module__ = "pynicotine.gtkgui.downloads"      # Nicotine+'s own
        tn.events = types.SimpleNamespace(
            invoke_main_thread=self.old_events.invoke_main_thread,
            _callbacks={"download-large-folder": [window]})
        self.window = tn.events._callbacks["download-large-folder"][0]
        self.plugin.hook_large_folders()

    def tearDown(self):
        tn.events = self.old_events

    def nicotine_asks(self, user, folder, files):
        """What Nicotine+ does when a folder's contents arrive and it has over 100 files."""

        for callback in list(tn.events._callbacks["download-large-folder"]):
            callback(user, folder, files, lambda *args: self.downloaded.append(args), ("msg", False))

    def tap(self, user, files):
        search_response(self.plugin, user, album("Share\\Box", count=files))
        run_timers(self.plugin)
        return press(self.plugin, self.plugin.sender.messages()[-1]["reply_markup"]["inline_keyboard"][0][0])

    def test_confirmed_in_telegram_downloads_without_the_window(self):
        self.tap("anna", 106)
        press(self.plugin, self.plugin.sender.messages()[-1]["reply_markup"]["inline_keyboard"][0][0])
        self.nicotine_asks("anna", "Share\\Box", 106)
        self.assertEqual(self.downloaded, [("msg", False)])
        self.assertEqual(self.shown, [], "no window waiting in Nicotine+")

    def test_bigger_than_the_find_asks_in_telegram(self):
        # The find counted 12 FLAC files, the folder also has scans
        self.assertEqual(self.tap("anna", 12), "⬇️ Downloading Box from anna.")
        self.nicotine_asks("anna", "Share\\Box", 112)
        self.assertEqual(self.downloaded, [])
        self.assertEqual(self.shown, [])

        message = self.plugin.sender.messages()[-1]
        self.assertEqual(message["text"], "⚠️ Download all 112 files of Box from anna?\n"
                         "(the find showed 12 of them, the folder has more, e.g. covers or scans)")

        # Yes: Nicotine+ is asked for the folder again, and this time it downloads
        self.assertEqual(press(self.plugin, message["reply_markup"]["inline_keyboard"][0][0]),
                         "⬇️ Downloading Box from anna.")
        self.nicotine_asks("anna", "Share\\Box", 112)
        self.assertEqual(self.downloaded, [("msg", False)])
        self.assertEqual(self.shown, [])

    def test_never_ask_downloads_straight_away(self):
        self.plugin.settings["confirm_files"] = 0
        self.tap("anna", 12)
        self.nicotine_asks("anna", "Share\\Box", 112)
        self.assertEqual(self.downloaded, [("msg", False)])

    def test_downloads_from_nicotine_still_get_its_window(self):
        self.nicotine_asks("bob", "Share\\Other", 300)
        self.assertEqual(self.shown, [("bob", "Share\\Other", 300)])
        self.assertEqual(self.downloaded, [])

    def test_turning_off_puts_the_window_back(self):
        self.plugin.hook_large_folders()        # twice does nothing
        self.assertEqual(len(tn.events._callbacks["download-large-folder"]), 2)

        self.plugin.unhook_large_folders()
        self.assertEqual(tn.events._callbacks["download-large-folder"], [self.window])

    def test_forgotten_after_an_hour(self):
        self.tap("anna", 12)
        for started in self.plugin.telegram_folders.values():
            started["time"] -= 3601
        self.plugin.tick()
        self.assertEqual(self.plugin.telegram_folders, {})


class SearchFileTypeTest(unittest.TestCase):

    def setUp(self):
        set_search_filters(["", "", "", ">=320", False, "", "flac", ""])
        self.plugin = make_plugin(chat_id="-1001")
        self.plugin.core.search = FakeSearch(self.plugin)

    def tearDown(self):
        clear_search_filters()

    def search(self, text):
        answer = command(self.plugin, text, chat_id=-1001, topic=5)["text"]
        answer_search(self.plugin, "anna", album("Books\\Bible", "pdf", count=2) + album("Books\\Bible EPUB", "epub")
                      + album("Music\\Bible Songs", bitrate=1000))
        self.plugin.sender.calls.clear()
        for remote in self.plugin.remote_searches.values():
            remote["send_at"] = 0
        self.plugin.tick()
        return answer, texts(self.plugin)[0]

    def test_file_type_instead_of_the_default(self):
        answer, results = self.search("/search bible __pdf")
        self.assertEqual(answer, "🔎 Searching for \"bible\" (pdf only). Results in about 45 seconds.")
        self.assertEqual(self.plugin.core.search.done[-1][0], "bible", "__pdf isn't sent to Soulseek")
        self.assertTrue(results.startswith("🔎 Search: bible (pdf only)\n1 result from 1 user."))
        self.assertIn("Bible (2 files", results)

    def test_several_types_and_no_filters(self):
        _answer, results = self.search("/search bible __pdf __epub")
        self.assertIn("2 results", results)

        self.plugin.last_remote_search = 0
        _answer, results = self.search("/search bible __all")
        self.assertTrue(results.startswith("🔎 Search: bible (no filters)\n3 results"))

    def test_default_filter_without_it(self):
        _answer, results = self.search("/search bible")
        self.assertTrue(results.startswith("🔎 Search: bible\n1 result"))
        self.assertIn("Bible Songs", results)

    def test_the_tab_in_nicotine_gets_the_same_file_types(self):
        class Box:
            def __init__(self, text):
                self.text = text

            def set_text(self, text):
                self.text = text

        class Page:
            FILTERS_EMPTY = {"filtertype": (None, "")}

            def __init__(self):
                self.filter_file_type_combobox = Box("flac")      # your default filter
                self.filter_bitrate_combobox = Box(">=320")
                self.refiltered = 0
                self.emptied = False

            def on_refilter(self):
                self.refiltered += 1

            def set_filters(self, filters):
                self.emptied = filters is self.FILTERS_EMPTY

        class Searches:                     # Nicotine+'s search tabs
            def __init__(self):
                self.pages = {}

            def add_search(self, token, *_args):
                self.pages[token] = Page()

        tabs = Searches()
        search = self.plugin.core.search
        real_do_search = search.do_search

        def do_search(term, mode, switch_page=True):
            real_do_search(term, mode, switch_page)
            for callback in tn.events._callbacks["add-search"]:
                callback(search.token)

        search.do_search = do_search
        old_events = tn.events
        tn.events = types.SimpleNamespace(**vars(old_events))
        tn.events._callbacks = {"add-search": [tabs.add_search]}
        self.addCleanup(setattr, tn, "events", old_events)

        command(self.plugin, "/search bible __pdf __epub", chat_id=-1001)
        page = tabs.pages[search.token]
        self.assertEqual(page.filter_file_type_combobox.text, "pdf epub")
        self.assertEqual(page.filter_bitrate_combobox.text, "")
        self.assertEqual(page.refiltered, 1)

        self.plugin.last_remote_search = 0
        command(self.plugin, "/search bible", chat_id=-1001)
        self.assertEqual(tabs.pages[search.token].filter_file_type_combobox.text, "flac", "default stays")

        self.plugin.last_remote_search = 0
        command(self.plugin, "/search bible __all", chat_id=-1001)
        self.assertTrue(tabs.pages[search.token].emptied)
        self.assertFalse(any("couldn't" in line for line in self.plugin.logs))

    def test_only_a_file_type_is_not_a_search(self):
        self.assertIn("What should I search for?", command(self.plugin, "/search __pdf", chat_id=-1001)["text"])


class ResultPagesTest(unittest.TestCase):
    """Next and Previous under search and wishlist messages."""

    def setUp(self):
        self.plugin = make_plugin()
        # Seven results, best first: more files rank higher
        for number in range(7):
            search_response(self.plugin, "user%d" % number, album("Share\\Album %d" % number, count=20 - number))

        run_timers(self.plugin)
        self.message = self.plugin.sender.messages()[-1]
        self.text = self.message["text"]

    def turn(self, button, chat_id=42, text=None):
        """Tap a Next or Previous button on message 100; returns the edited message."""

        self.plugin.sender.calls.clear()
        self.plugin.handle_update({"callback_query": {"id": "q", "data": button["callback_data"], "message": {
            "chat": {"id": chat_id}, "message_id": 100, "text": self.text if text is None else text}}})
        edits = [params for method, params in self.plugin.sender.calls if method == "editMessageText"]

        if edits:
            self.text = edits[-1]["text"]
            return edits[-1]

        return [params for method, params in self.plugin.sender.calls if method == "answerCallbackQuery"][-1]

    @staticmethod
    def labels(message):
        return [[button["text"] for button in row] for row in message["reply_markup"]["inline_keyboard"]]

    def test_first_page_has_a_next_button(self):
        self.assertTrue(self.text.startswith(
            "🔎 Wishlist find: artist album\n7 new results from 7 users. Best:\n1. user0: Album 0 (20 files"))
        self.assertNotIn("4. ", self.text)
        self.assertEqual(self.labels(self.message), [["⬇️ 1", "⬇️ 2", "⬇️ 3"], ["Next 3 ▶"]])

    def test_next_and_previous(self):
        second = self.turn(self.message["reply_markup"]["inline_keyboard"][1][0])
        self.assertEqual(second["message_id"], 100, "the same message changes")
        self.assertTrue(second["text"].startswith(
            "🔎 Wishlist find: artist album\n7 new results from 7 users. Best 4 to 6 of 7:\n4. user3: Album 3"))
        self.assertIn("6. user5: Album 5", second["text"])
        self.assertNotIn("3. ", second["text"])
        self.assertEqual(self.labels(second), [["⬇️ 4", "⬇️ 5", "⬇️ 6"], ["◀ Previous", "Next 1 ▶"]])

        last = self.turn(second["reply_markup"]["inline_keyboard"][1][1])
        self.assertIn("Best 7 to 7 of 7:\n7. user6: Album 6", last["text"])
        self.assertEqual(self.labels(last), [["⬇️ 7"], ["◀ Previous"]])

        # Its download button gets the right folder
        press(self.plugin, last["reply_markup"]["inline_keyboard"][0][0])
        self.assertEqual(self.plugin.core.downloads.folders, [("user6", "Share\\Album 6")])

        back = self.turn(last["reply_markup"]["inline_keyboard"][1][0])
        self.assertIn("7 new results from 7 users. Best 4 to 6 of 7:", back["text"])
        first = self.turn(back["reply_markup"]["inline_keyboard"][1][0])
        self.assertEqual(first["text"], self.message["text"])
        self.assertEqual(self.labels(first), self.labels(self.message))

    def test_downloads_show_on_every_page(self):
        press(self.plugin, self.message["reply_markup"]["inline_keyboard"][0][1])
        second = self.turn(self.message["reply_markup"]["inline_keyboard"][1][0])
        first = self.turn(second["reply_markup"]["inline_keyboard"][1][0])
        self.assertIn("2. user1: Album 1 (19 files, FLAC, 570.0 MB, free slot) · ⬇️ downloading", first["text"])

    def test_reply_with_a_number_from_any_page(self):
        self.plugin.handle_update({"message": {"message_id": 101, "chat": {"id": 42, "type": "private"},
                                               "text": "5", "reply_to_message": {"message_id": 100}}})
        self.assertEqual(self.plugin.core.downloads.folders, [("user4", "Share\\Album 4")])

    def test_page_size_follows_the_setting(self):
        self.plugin.settings["wishlist_matches"] = 5
        second = self.turn({"callback_data": "rp:1"})
        self.assertIn("Best 6 to 7 of 7:", second["text"])
        self.assertEqual(self.labels(second), [["⬇️ 6", "⬇️ 7"], ["◀ Previous"]])

    def test_without_download_buttons(self):
        self.plugin.settings["remote_downloads"] = False
        second = self.turn({"callback_data": "rp:1"})
        self.assertEqual(self.labels(second), [["◀ Previous", "Next 1 ▶"]])
        self.assertNotIn("Tap a number", second["text"])

    def test_old_and_other_chats(self):
        self.plugin.database.delete_old_offers(time.time() + 1)
        self.assertEqual(self.turn({"callback_data": "rp:1"})["text"], "Those results are too old. Search again.")
        self.assertEqual(self.turn({"callback_data": "rp:1"}, chat_id=666)["text"], "This button isn't for this chat.")

    def test_odd_pages_are_kept_in_range(self):
        self.assertIn("Best 7 to 7 of 7:", self.turn({"callback_data": "rp:99"})["text"])
        self.assertIn("Best:", self.turn({"callback_data": "rp:x"})["text"])

    def test_latest_finds_are_from_the_first_page(self):
        message = command(self.plugin, "/wishlist")
        self.assertEqual(message["text"].count("from user"), 3)
        self.assertNotIn("user3", message["text"])

    def test_results_kept_are_limited(self):
        plugin = make_plugin()
        for number in range(40):
            search_response(plugin, "user%d" % number, album("Share\\Album %d" % number))

        run_timers(plugin)
        self.assertIn("40 new results from 40 users. Best:", texts(plugin)[-1])
        self.assertEqual(len(plugin.database.get_message_offers("42", 100)), plugin.MAX_RESULTS)

    def test_one_page_has_no_next(self):
        plugin = make_plugin()
        offer_message(plugin, "first", "second")
        self.assertEqual(len(plugin.sender.messages()[-1]["reply_markup"]["inline_keyboard"]), 1)


class PhotoTest(unittest.TestCase):
    """Pictures from other plugins (Download Checker's spectrograms)."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.picture = os.path.join(self.folder, "spec.png")

        with open(self.picture, "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\nfake picture")

        self.plugin = make_plugin(downloads_topic="7")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_sent_as_a_photo_to_the_downloads_topic(self):
        buttons = [[{"text": "💾 Save next to the file", "callback_data": "dc:k:abc"}]]
        self.assertTrue(self.plugin.send_photo(self.picture, "📊 Album · 01.flac", buttons=buttons))
        method, params = self.plugin.sender.calls[-1]
        self.assertEqual(method, "sendPhoto")
        self.assertEqual(params["_photo"], self.picture)
        self.assertEqual(params["caption"], "📊 Album · 01.flac")
        self.assertEqual(params["message_thread_id"], 7)
        self.assertEqual(params["reply_markup"], {"inline_keyboard": buttons})

    def test_missing_picture_or_no_telegram(self):
        self.assertFalse(self.plugin.send_photo(os.path.join(self.folder, "gone.png"), "x"))
        self.plugin.settings["chat_id"] = ""
        self.assertFalse(self.plugin.send_photo(self.picture, "x"))
        self.assertEqual(self.plugin.sender.calls, [])

    def test_uploaded_as_a_form(self):
        data, content_type = tn.TelegramApi.form({"chat_id": "42", "caption": "Cut-off 16.2 kHz",
                                                  "reply_markup": {"inline_keyboard": []}, "_photo": self.picture})
        boundary = content_type.split("boundary=")[1]
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="chat_id"\r\n\r\n42\r\n', data)
        self.assertIn(b'name="caption"\r\n\r\nCut-off 16.2 kHz\r\n', data)
        self.assertIn(b'name="reply_markup"\r\n\r\n{"inline_keyboard": []}\r\n', data)
        self.assertIn(b'name="photo"; filename="spec.png"\r\nContent-Type: image/png\r\n\r\n\x89PNG', data)
        self.assertTrue(data.endswith(("--%s--\r\n" % boundary).encode()))
        self.assertNotIn(b"_photo", data)

    def test_waits_for_the_end_of_quiet_hours(self):
        self.plugin.is_quiet = lambda now=None: True
        self.plugin.send_photo(self.picture, "📊 Album")
        self.assertEqual(self.plugin.sender.calls, [])
        self.plugin.is_quiet = lambda now=None: False
        self.plugin.tick()
        methods = [method for method, _params in self.plugin.sender.calls]
        self.assertEqual(methods[-1], "sendPhoto")
        self.assertTrue(self.plugin.sender.calls[-1][1]["disable_notification"])

    def test_buttons_on_a_photo_change_its_caption_and_buttons(self):
        answered = []
        new_rows = [[{"text": "🗑 Delete it", "callback_data": "dc:x:abc"}]]
        checker = types.SimpleNamespace(answer_download_checker_button=lambda value: answered.append(value) or (
            "💾 Saved next to 01.flac", new_rows))
        self.plugin.core.pluginhandler = types.SimpleNamespace(enabled_plugins={"checker": checker})
        self.plugin.handle_update({"callback_query": {"id": "q", "data": "dc:k:abc", "message": {
            "chat": {"id": 42}, "message_id": 100, "photo": [{}], "caption": "📊 Album · 01.flac\nCut-off 16.2 kHz"}}})

        self.assertEqual(answered, ["k:abc"])
        edit = [params for method, params in self.plugin.sender.calls if method == "editMessageCaption"][-1]
        self.assertEqual(edit["caption"], "📊 Album · 01.flac\nCut-off 16.2 kHz\n\n💾 Saved next to 01.flac")
        self.assertEqual(edit["reply_markup"], {"inline_keyboard": new_rows})
        answer = [params for method, params in self.plugin.sender.calls if method == "answerCallbackQuery"][-1]
        self.assertEqual(answer["text"], "💾 Saved next to 01.flac")

        # Pressed again later: the old answer is replaced, not piled up
        self.plugin.handle_update({"callback_query": {"id": "q", "data": "dc:x:abc", "message": {
            "chat": {"id": 42}, "message_id": 100, "photo": [{}], "caption": edit["caption"]}}})
        edit = [params for method, params in self.plugin.sender.calls if method == "editMessageCaption"][-1]
        self.assertEqual(edit["caption"], "📊 Album · 01.flac\nCut-off 16.2 kHz\n\n💾 Saved next to 01.flac")


def telegram_message(text, chat_id, chat_type="private", topic=None, **chat):
    message = {"message_id": 5, "text": text, "chat": dict(chat, id=chat_id, type=chat_type)}

    if topic:
        message.update(message_thread_id=topic, is_topic_message=True)

    return {"message": message}


class ChatTest(unittest.TestCase):

    def test_first_private_message_sets_the_chat(self):
        plugin = make_plugin(chat_id="")
        plugin.handle_update(telegram_message("hi", 555, first_name="Ryan"))
        self.assertEqual(plugin.settings["chat_id"], "555")
        self.assertIn("connected", texts(plugin)[0])

    def test_here_in_a_group_topic(self):
        plugin = make_plugin(chat_id="")
        plugin.handle_update(telegram_message("/here@MyNicotineBot", -1001, "supergroup", topic=12, title="Home"))
        self.assertEqual((plugin.settings["chat_id"], plugin.settings["downloads_topic"],
                          plugin.settings["wishlist_topic"]), ("-1001", "12", "12"))
        self.assertEqual(plugin.sender.messages()[0]["message_thread_id"], 12)

    def test_separate_topics(self):
        plugin = make_plugin(chat_id="")
        plugin.handle_update(telegram_message("/setdownloads", -1001, "supergroup", topic=3))
        plugin.handle_update(telegram_message("/setwishlist", -1001, "supergroup", topic=4))
        self.assertEqual((plugin.settings["downloads_topic"], plugin.settings["wishlist_topic"]), ("3", "4"))

    def test_general_topic_is_the_main_chat(self):
        plugin = make_plugin(chat_id="-1001", downloads_topic="3", wishlist_topic="3")
        plugin.handle_update(telegram_message("/here", -1001, "supergroup"))
        self.assertEqual((plugin.settings["downloads_topic"], plugin.settings["wishlist_topic"]), ("", ""))
        self.assertNotIn("message_thread_id", plugin.sender.messages()[0])

    def test_other_chats_cant_take_over(self):
        plugin = make_plugin(chat_id="42")
        plugin.handle_update(telegram_message("/here", 666, first_name="Stranger"))
        plugin.handle_update(telegram_message("hello", 777))
        self.assertEqual(plugin.settings["chat_id"], "42")
        self.assertEqual(plugin.sender.calls, [])

    def test_test_command(self):
        plugin = make_plugin()
        plugin.tg_command("test")
        self.assertEqual(texts(plugin), [tn.Plugin.TEST_TEXT])
        self.assertEqual(plugin.sender.messages()[0]["reply_markup"]["inline_keyboard"], tn.Plugin.TEST_BUTTONS)

        plugin = make_plugin(bot_token="")
        plugin.tg_command("test")
        self.assertIn("token", plugin.output_lines[0])
        self.assertEqual(plugin.sender.calls, [])

    def test_test_command_with_two_topics(self):
        plugin = make_plugin(chat_id="-1001", downloads_topic="3", wishlist_topic="4")
        plugin.tg_command("test")
        self.assertEqual([message["message_thread_id"] for message in plugin.sender.messages()], [3, 4])


class FakeTelegram(http.server.BaseHTTPRequestHandler):

    requests = []
    replies = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeTelegram.requests.append((self.path, body))
        code, reply = FakeTelegram.replies.pop(0) if FakeTelegram.replies else (200, {"ok": True, "result": []})

        if code == "drop":
            # Hang up without answering, like a connection reset
            self.close_connection = True
            return

        data = json.dumps(reply).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):
        pass


class FakeTelegramTest(unittest.TestCase):

    def setUp(self):
        FakeTelegram.requests, FakeTelegram.replies = [], []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeTelegram)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d/bot%%s/%%s" % self.server.server_address[1]
        self.reports = []

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def wait(self, condition):
        deadline = time.monotonic() + 10

        while not condition() and time.monotonic() < deadline:
            time.sleep(0.02)

        return condition()


class SenderTest(FakeTelegramTest):

    def setUp(self):
        super().setUp()
        self.sender = tn.TelegramSender(self.reports.append)
        self.sender.API_URL = self.url
        self.sender.GAP = 0

    def tearDown(self):
        self.sender.stop()
        self.sender.thread.join(5)
        super().tearDown()

    def test_sends_message_and_returns_its_id(self):
        results = []
        FakeTelegram.replies = [(200, {"ok": True, "result": {"message_id": 77}})]
        self.sender.send(TOKEN, "sendMessage", {"chat_id": "42", "text": "hello"}, results.append)
        self.assertTrue(self.wait(lambda: results))
        self.assertEqual(FakeTelegram.requests[0], ("/bot%s/sendMessage" % TOKEN, {"chat_id": "42", "text": "hello"}))
        self.assertEqual(results, [{"message_id": 77}])

    def test_waits_when_telegram_says_slow_down(self):
        FakeTelegram.replies = [(429, {"ok": False, "parameters": {"retry_after": 0}})]
        self.sender.send(TOKEN, "sendMessage", {"chat_id": "42", "text": "hello"})
        self.assertTrue(self.wait(lambda: len(FakeTelegram.requests) == 2))
        self.assertEqual(self.reports, [])

    def test_errors_never_show_the_token(self):
        FakeTelegram.replies = [(401, {"ok": False, "description": "Unauthorized"})]
        self.sender.send(TOKEN, "sendMessage", {"chat_id": "42", "text": "hello"})
        self.assertTrue(self.wait(lambda: self.reports))
        self.assertEqual(self.reports, ["Telegram: couldn't send a message (Telegram said 401 Unauthorized)."])
        self.assertNotIn("SECRET", self.reports[0])

    def test_dropped_connection_is_sent_again_quietly(self):
        self.sender.NETWORK_WAITS = (0, 0)
        results = []
        FakeTelegram.replies = [("drop", None), ("drop", None), (200, {"ok": True, "result": {"message_id": 5}})]
        self.sender.send(TOKEN, "sendMessage", {"chat_id": "42", "text": "hello"}, results.append)
        self.assertTrue(self.wait(lambda: results))
        self.assertEqual(results, [{"message_id": 5}])
        self.assertEqual(len(FakeTelegram.requests), 3)
        self.assertEqual(self.reports, [])

    def test_gives_up_after_a_while(self):
        self.sender.NETWORK_WAITS = (0,)
        FakeTelegram.replies = [("drop", None), ("drop", None)]
        self.sender.send(TOKEN, "sendMessage", {"chat_id": "42", "text": "hello"})
        self.assertTrue(self.wait(lambda: self.reports))
        self.assertTrue(self.reports[0].startswith("Telegram: couldn't send a message (can't reach Telegram ("))
        self.assertEqual(len(FakeTelegram.requests), 2)

    def test_telegram_having_a_moment_is_tried_again(self):
        self.sender.NETWORK_WAITS = (0,)
        results = []
        FakeTelegram.replies = [(502, {"ok": False, "description": "Bad Gateway"}),
                                (200, {"ok": True, "result": {"message_id": 6}})]
        self.sender.send(TOKEN, "sendMessage", {"chat_id": "42", "text": "hello"}, results.append)
        self.assertTrue(self.wait(lambda: results))
        self.assertEqual(self.reports, [])

    def test_long_messages_are_cut(self):
        plugin = make_plugin()
        plugin.notify("x" * 5000)
        self.assertEqual(len(texts(plugin)[0]), 4000)


class NetworkErrorTest(unittest.TestCase):

    def test_describe(self):
        self.assertEqual(tn.describe_error(urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))),
                         "can't reach Telegram ([Errno 104] Connection reset by peer)")
        self.assertEqual(tn.describe_error(ConnectionResetError(104, "Connection reset by peer")),
                         "can't reach Telegram ([Errno 104] Connection reset by peer)")
        self.assertEqual(tn.describe_error(http.client.RemoteDisconnected("Remote end closed connection")),
                         "can't reach Telegram (Remote end closed connection)")
        self.assertEqual(tn.describe_error(urllib.error.URLError(TimeoutError("timed out"))),
                         "Telegram didn't answer in time")

    def test_worth_trying_again(self):
        def http_error(code):
            return urllib.error.HTTPError("https://x", code, "x", {}, io.BytesIO(b"{}"))

        for error in (urllib.error.URLError("x"), ConnectionResetError(), TimeoutError(),
                      http.client.RemoteDisconnected("x"), http_error(502)):
            self.assertTrue(tn.is_network_error(error), error)

        for error in (http_error(401), http_error(409), ValueError()):
            self.assertFalse(tn.is_network_error(error), error)


class PollerTest(FakeTelegramTest):

    def run_poller(self, replies, until, **waits):
        FakeTelegram.replies = replies
        saved = {name: getattr(tn.TelegramPoller, name) for name in waits}
        tn.TelegramPoller.API_URL = self.url

        for name, value in waits.items():
            setattr(tn.TelegramPoller, name, value)

        try:
            poller = tn.TelegramPoller(lambda: TOKEN, lambda update: None, self.reports.append)
            self.assertTrue(self.wait(until))
            poller.stop()
            poller.thread.join(10)
        finally:
            tn.TelegramPoller.API_URL = tn.TelegramApi.API_URL

            for name, value in saved.items():
                setattr(tn.TelegramPoller, name, value)

        return poller

    def test_a_dropped_connection_is_not_logged(self):
        poller = self.run_poller([("drop", None), (200, {"ok": True, "result": []})],
                                 lambda: len(FakeTelegram.requests) >= 3, NETWORK_WAITS=(0,), WAIT=0)
        self.assertEqual(self.reports, [])
        self.assertEqual(poller.network_failures, 0)

    def test_a_long_outage_is_logged_once_then_its_end(self):
        self.run_poller([("drop", None)] * 4 + [(200, {"ok": True, "result": []})],
                        lambda: len(self.reports) >= 2, NETWORK_WAITS=(0,), RETRY_AFTER=0, QUIET_SECONDS=0, WAIT=0)
        self.assertEqual(len(self.reports), 2)
        self.assertTrue(self.reports[0].startswith("Telegram: can't reach Telegram ("))
        self.assertIn("Commands and buttons wait until it's back", self.reports[0])
        self.assertEqual(self.reports[1], "Telegram: reachable again.")

    def test_reads_updates_in_order_and_moves_on(self):
        updates = []
        FakeTelegram.replies = [
            (200, {"ok": True, "result": [{"update_id": 10, "message": {"text": "a"}},
                                          {"update_id": 11, "message": {"text": "b"}}]}),
            (200, {"ok": True, "result": []})]
        tn.TelegramPoller.API_URL = self.url

        try:
            poller = tn.TelegramPoller(lambda: TOKEN, updates.append, self.reports.append)
            poller.WAIT = 0
            self.assertTrue(self.wait(lambda: len(FakeTelegram.requests) >= 2))
            poller.stop()
            poller.thread.join(10)
        finally:
            tn.TelegramPoller.API_URL = tn.TelegramApi.API_URL

        self.assertEqual([update["update_id"] for update in updates], [10, 11])
        self.assertEqual(FakeTelegram.requests[1][1]["offset"], 12, "doesn't read the same updates again")

    def test_another_program_reading_the_bot(self):
        FakeTelegram.replies = [(409, {"ok": False, "description": "Conflict: terminated by other getUpdates request"})]
        tn.TelegramPoller.API_URL = self.url

        try:
            poller = tn.TelegramPoller(lambda: TOKEN, lambda update: None, self.reports.append)
            self.assertTrue(self.wait(lambda: self.reports))
            poller.stop()
        finally:
            tn.TelegramPoller.API_URL = tn.TelegramApi.API_URL

        self.assertIn("another program is reading this bot", self.reports[0])


class TestButtonTest(FakeTelegramTest):

    def send_test(self, *values):
        results = []
        plugin = make_plugin()
        tn.TelegramApi.API_URL = self.url

        try:
            problem = plugin.send_test(*values, results.append)
            self.wait(lambda: results or problem)
        finally:
            tn.TelegramApi.API_URL = "https://api.telegram.org/bot%s/%s"

        return problem or results[0]

    def test_sends_with_what_is_typed(self):
        self.assertIn("✅ Sent. In Telegram, tap the button", self.send_test(TOKEN, "42", "", ""))
        self.assertEqual(FakeTelegram.requests[0][1], {
            "chat_id": "42", "text": tn.Plugin.TEST_TEXT, "reply_markup": {"inline_keyboard": tn.Plugin.TEST_BUTTONS}})

    def test_both_topics(self):
        self.assertIn("✅ Sent to both topics.", self.send_test(TOKEN, "-1001", "3", "4"))
        self.assertEqual([body["message_thread_id"] for _path, body in FakeTelegram.requests], [3, 4])

    def test_shows_why_it_failed(self):
        FakeTelegram.replies = [(400, {"ok": False, "description": "Bad Request: chat not found"})]
        self.assertEqual(self.send_test(TOKEN, "42", "", ""),
                         "❌ Not sent: Telegram said 400 Bad Request: chat not found.")

    def test_missing_token_or_chat(self):
        self.assertEqual(self.send_test("", "42", "", ""), "Paste your bot token first.")
        self.assertIn("send /here", self.send_test(TOKEN, "", "", ""))
        self.assertEqual(FakeTelegram.requests, [])


class SettingsHookTest(unittest.TestCase):
    """The button is added by wrapping the settings dialog, which Anti-Leecher also wraps."""

    def setUp(self):
        calls = self.calls = []

        class Dialog:
            def __init__(self, plugin_id):
                self.plugin_id = plugin_id

            def _add_options(self):
                calls.append(("options", self.plugin_id))

            def update_settings(self, plugin_id):
                self.plugin_id = plugin_id
                self._add_options()

        self.Dialog = Dialog
        tn.sys.modules["pynicotine.gtkgui.dialogs.pluginsettings"] = types.SimpleNamespace(PluginSettings=Dialog)
        self.plugin = make_plugin()
        self.plugin.internal_name = "telegram-notify-for-nicotine"
        self.plugin.add_test_button = lambda dialog: calls.append(("button", dialog.plugin_id))
        self.plugin.hide_token = lambda dialog: None

    def tearDown(self):
        tn.sys.modules.pop("pynicotine.gtkgui.dialogs.pluginsettings", None)

    def other_plugin_wraps(self):
        """Like Anti-Leecher: wraps whatever is there, and puts it back when turned off."""

        original = self.Dialog._add_options
        self.Dialog._add_options = lambda dialog: original(dialog)
        return lambda: setattr(self.Dialog, "_add_options", original)

    def test_only_on_its_own_settings(self):
        self.plugin.install_settings_button()
        self.Dialog("anti-leecher-for-nicotine")._add_options()
        self.Dialog("telegram-notify-for-nicotine")._add_options()
        self.assertEqual(self.calls, [("options", "anti-leecher-for-nicotine"),
                                      ("options", "telegram-notify-for-nicotine"),
                                      ("button", "telegram-notify-for-nicotine")])

    def test_turned_off_first(self):
        self.plugin.install_settings_button()
        remove_other = self.other_plugin_wraps()
        self.plugin.remove_settings_button()
        self.Dialog("telegram-notify-for-nicotine")._add_options()
        self.assertNotIn(("button", "telegram-notify-for-nicotine"), self.calls)

        remove_other()
        self.calls.clear()
        self.Dialog("telegram-notify-for-nicotine")._add_options()
        self.assertEqual(self.calls, [("options", "telegram-notify-for-nicotine")])

    def test_turned_off_last(self):
        remove_other = self.other_plugin_wraps()
        self.plugin.install_settings_button()
        remove_other()
        self.plugin.remove_settings_button()
        self.Dialog("telegram-notify-for-nicotine")._add_options()
        self.assertEqual(self.calls, [("options", "telegram-notify-for-nicotine")])

    def test_own_settings_open_bigger(self):
        self.plugin.install_settings_button()
        dialog = self.Dialog(None)
        dialog.default_width, dialog.default_height = 600, 425
        dialog.update_settings("telegram-notify-for-nicotine")
        self.assertEqual((dialog.default_width, dialog.default_height), (900, 900))

        # Other plugins go back to Nicotine+'s size
        dialog.update_settings("some-other-plugin")
        self.assertEqual((dialog.default_width, dialog.default_height), (600, 425))

    def test_leaves_sizes_other_plugins_chose(self):
        self.plugin.install_settings_button()
        dialog = self.Dialog(None)
        dialog.default_width, dialog.default_height = 900, 640     # Anti-Leecher's size
        dialog.update_settings("anti-leecher-for-nicotine")
        self.assertEqual((dialog.default_width, dialog.default_height), (900, 640))

    def test_size_hook_removed(self):
        original = self.Dialog.update_settings
        self.plugin.install_settings_button()
        self.assertEqual(self.Dialog.plugin_window_sizes["telegram-notify-for-nicotine"], (900, 900))
        self.plugin.remove_settings_button()
        self.assertIs(self.Dialog.update_settings, original)
        self.assertNotIn("telegram-notify-for-nicotine", self.Dialog.plugin_window_sizes)

    def test_installed_once(self):
        self.plugin.install_settings_button()
        self.plugin.install_settings_button()
        self.Dialog("telegram-notify-for-nicotine")._add_options()
        self.assertEqual(self.calls.count(("button", "telegram-notify-for-nicotine")), 1)


def set_search_filters(defilter, enabled=True):
    """Nicotine+'s default search filters, as saved in its config."""

    from pynicotine.config import config
    config.sections.setdefault("searches", {}).update(enablefilters=enabled, defilter=defilter)


def clear_search_filters():
    from pynicotine.config import config
    config.sections.get("searches", {}).pop("defilter", None)


class SearchFilterTest(unittest.TestCase):

    def tearDown(self):
        clear_search_filters()

    def found(self, plugin, files, free=True):
        search_response(plugin, "anna", files, free=free)
        return plugin.wishes["artist album"]["found"] if plugin.wishes else {}

    def test_flac_filter_like_yours(self):
        set_search_filters(["", "", "", "", False, "", "flac", ""])
        plugin = make_plugin()
        found = self.found(plugin, album("Share\\MP3 Album", "mp3", bitrate=320) + album("Share\\FLAC Album")
                           + [("Share\\FLAC Album\\cover.jpg", MB, {}), ("Share\\FLAC Album\\rip.log", 1000, {})])
        self.assertEqual(list(found), [("anna", "Share\\FLAC Album")])
        self.assertEqual(found[("anna", "Share\\FLAC Album")]["files"], 10, "only the FLAC files count")

    def test_mp3_only_finds_are_skipped_quietly_but_remembered(self):
        set_search_filters(["", "", "", "", False, "", "flac", ""])
        plugin = make_plugin()
        search_response(plugin, "anna", album("Share\\Album", "mp3"))
        run_timers(plugin)
        self.assertEqual(texts(plugin), [])

    def test_words_bitrate_and_free_slot(self):
        set_search_filters(["live", "bootleg", "", ">=320", True, "", "", ""])
        plugin = make_plugin()
        found = self.found(plugin, album("Share\\Album Live", "mp3", bitrate=320) + album("Share\\Album Studio", "mp3", bitrate=320)
                           + album("Share\\Live Bootleg", "mp3", bitrate=320) + album("Share\\Live 128", "mp3", bitrate=128))
        self.assertEqual(list(found), [("anna", "Share\\Album Live")])

        plugin = make_plugin()
        self.assertEqual(self.found(plugin, album("Share\\Album Live", "mp3", bitrate=320), free=False), {})

    def test_excluded_file_types(self):
        set_search_filters(["", "", "", "", False, "", "!mp3", ""])
        plugin = make_plugin()
        found = self.found(plugin, album("Share\\A", "mp3") + album("Share\\B", "flac"))
        self.assertEqual(list(found), [("anna", "Share\\B")])

    def test_off_in_settings_or_in_nicotine(self):
        set_search_filters(["", "", "", "", False, "", "flac", ""])
        plugin = make_plugin(use_search_filters=False)
        self.assertEqual(len(self.found(plugin, album("Share\\MP3", "mp3"))), 1)

        set_search_filters(["", "", "", "", False, "", "flac", ""], enabled=False)
        plugin = make_plugin()
        self.assertEqual(len(self.found(plugin, album("Share\\MP3", "mp3"))), 1)

    def test_searches_from_telegram_use_them_too(self):
        set_search_filters(["", "", "", "", False, "", "flac", ""])
        plugin = make_plugin(chat_id="-1001")
        plugin.core.search = FakeSearch(plugin)
        command(plugin, "/search artist album", chat_id=-1001, topic=5)
        answer_search(plugin, "anna", album("Music\\Album", "mp3"))
        self.assertEqual(next(iter(plugin.remote_searches.values()))["found"], {})


class RetryTest(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.album = os.path.join(self.temp.name, "Album")
        self.plugin = make_plugin()
        downloads = self.plugin.core.downloads
        downloads.transfers = {}
        downloads.retried = []
        downloads.retry_download = downloads.retried.append

    def tearDown(self):
        self.temp.cleanup()

    def failed_message(self):
        downloads = self.plugin.core.downloads
        finish(self.plugin, "anna", self.album, "01.flac")

        for name in ("02.flac", "03.flac"):
            downloads.transfers["anna@@share\\" + name] = types.SimpleNamespace(status="File not shared.")
            fail(self.plugin, "anna", self.album, name, "File not shared.")

        run_timers(self.plugin)
        return self.plugin.sender.messages()[-1]

    def test_failed_files_get_a_retry_button(self):
        message = self.failed_message()
        button = message["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "🔄 Retry failed files")
        self.assertEqual(press(self.plugin, button), "🔄 Retrying 2 files from anna.")
        self.assertEqual(len(self.plugin.core.downloads.retried), 2)

    def test_finished_or_removed_files_are_not_retried(self):
        message = self.failed_message()
        downloads = self.plugin.core.downloads
        downloads.transfers["anna@@share\\02.flac"].status = "Finished"
        del downloads.transfers["anna@@share\\03.flac"]
        self.assertIn("Nothing to retry", press(self.plugin, message["reply_markup"]["inline_keyboard"][0][0]))
        self.assertEqual(downloads.retried, [])

    def test_no_button_when_everything_finished(self):
        finish(self.plugin, "anna", self.album, "01.flac")
        run_timers(self.plugin)
        self.assertNotIn("reply_markup", self.plugin.sender.messages()[-1])

    def test_other_chats_cant_retry(self):
        message = self.failed_message()
        self.assertEqual(press(self.plugin, message["reply_markup"]["inline_keyboard"][0][0], chat_id=666),
                         "This button isn't for this chat.")
        self.assertEqual(self.plugin.core.downloads.retried, [])


class RemoveWishTest(unittest.TestCase):

    def setUp(self):
        self.plugin = make_plugin()
        self.plugin.core.search = FakeSearch(self.plugin)
        self.plugin.core.search.wishes = ["artist album"]
        self.buttons = offer_message(self.plugin, "anna")

    def question(self):
        press(self.plugin, self.buttons[0])
        return self.plugin.sender.messages()[-1]

    def test_asks_after_downloading_a_wish(self):
        message = self.question()
        self.assertEqual(message["text"], "Remove \"artist album\" from your wishlist?")
        remove, keep = message["reply_markup"]["inline_keyboard"][0]
        self.assertEqual((remove["text"], keep["text"]), ("🗑 Remove", "Keep"))

        self.assertEqual(press(self.plugin, remove), "🗑 Removed \"artist album\" from your wishlist.")
        self.assertEqual(self.plugin.core.search.wishes, [])
        edits = [params for method, params in self.plugin.sender.calls if method == "editMessageText"]
        self.assertEqual(edits[-1]["text"], "🗑 Removed \"artist album\" from your wishlist.")

    def test_keep(self):
        message = self.question()
        self.assertEqual(press(self.plugin, message["reply_markup"]["inline_keyboard"][0][1]),
                         "👍 Kept \"artist album\" on your wishlist.")
        self.assertEqual(self.plugin.core.search.wishes, ["artist album"])

    def test_option_off(self):
        self.plugin.settings["ask_remove_wish"] = False
        press(self.plugin, self.buttons[0])
        self.assertNotIn("Remove", texts(self.plugin)[-1])

    def test_not_asked_when_no_longer_a_wish(self):
        self.plugin.core.search.wishes = []
        press(self.plugin, self.buttons[0])
        self.assertFalse(any("from your wishlist?" in text for text in texts(self.plugin)))

    def test_reply_with_a_number_asks_too(self):
        self.plugin.handle_update({"message": {"message_id": 101, "chat": {"id": 42, "type": "private"}, "text": "1",
                                               "reply_to_message": {"message_id": 100}}})
        self.assertIn("Remove \"artist album\" from your wishlist?", texts(self.plugin))


class ConnectionAlertTest(unittest.TestCase):

    def test_alert_after_the_wait_then_back(self):
        plugin = make_plugin()
        plugin.server_disconnect_notification(False)
        plugin.tick()
        self.assertEqual(texts(plugin), [], "not before 5 minutes")

        plugin.disconnected_at -= 5 * 60
        plugin.tick()
        plugin.tick()
        self.assertEqual(texts(plugin), [
            "🔴 Nicotine+ lost its Soulseek connection 5 minutes ago. It keeps trying to reconnect."])

        plugin.disconnected_at -= 7 * 60
        plugin.server_connect_notification()
        self.assertEqual(texts(plugin)[-1], "🟢 Nicotine+ is back on Soulseek, after 12 minutes offline.")

    def test_short_drops_and_your_own_disconnects_say_nothing(self):
        plugin = make_plugin()
        plugin.server_disconnect_notification(False)
        plugin.server_connect_notification()
        plugin.server_disconnect_notification(True)
        plugin.tick()
        self.assertEqual(texts(plugin), [])
        self.assertIsNone(plugin.disconnected_at)

    def test_off(self):
        plugin = make_plugin(connection_alert_minutes=0)
        plugin.server_disconnect_notification(False)
        plugin.disconnected_at -= 3600
        plugin.tick()
        self.assertEqual(texts(plugin), [])


class QuietHoursTest(unittest.TestCase):

    def test_times(self):
        import datetime
        plugin = make_plugin(quiet_from="23:00", quiet_until="7:30")
        at = lambda hour, minute=0: datetime.datetime(2026, 12, 14, hour, minute)
        self.assertTrue(plugin.is_quiet(at(23)))
        self.assertTrue(plugin.is_quiet(at(3)))
        self.assertTrue(plugin.is_quiet(at(7, 29)))
        self.assertFalse(plugin.is_quiet(at(7, 30)))
        self.assertFalse(plugin.is_quiet(at(22, 59)))

        plugin.settings.update(quiet_from="13.00", quiet_until="14:00")
        self.assertTrue(plugin.is_quiet(at(13, 30)))
        self.assertFalse(plugin.is_quiet(at(14)))

        for start, end in (("", "07:00"), ("25:00", "07:00"), ("late", "07:00"), ("07:00", "07:00")):
            plugin.settings.update(quiet_from=start, quiet_until=end)
            self.assertFalse(plugin.is_quiet(at(3)), (start, end))

    def test_messages_wait_for_the_morning(self):
        with tempfile.TemporaryDirectory() as folder:
            plugin = make_plugin()
            plugin.core.search = FakeSearch(plugin)
            plugin.core.search.wishes = ["artist album"]
            plugin.is_quiet = lambda now=None: True
            finish(plugin, "anna", os.path.join(folder, "Album"), "01.flac")
            search_response(plugin, "bob", album("Share\\Album"))
            plugin.server_disconnect_notification(False)
            plugin.disconnected_at -= 3600
            run_timers(plugin)
            self.assertEqual(plugin.sender.calls, [], "nothing during quiet hours")
            self.assertEqual(plugin.database.count_held(), 3)

            # Commands still answer
            self.assertEqual(command(plugin, "/ping")["text"], "🏓 Nicotine+ is listening, in the main chat of this chat.")
            plugin.sender.calls.clear()

            plugin.is_quiet = lambda now=None: False
            plugin.tick()

        messages = plugin.sender.messages()
        self.assertEqual(messages[0]["text"],
                         "🌅 Quiet hours are over. While it was quiet: 1 download message, 1 wishlist find, "
                         "1 connection alert.")
        self.assertNotIn("disable_notification", messages[0], "the summary makes a sound")
        self.assertEqual([message.get("disable_notification") for message in messages[1:]], [True, True, True])
        self.assertEqual(plugin.database.count_held(), 0)

        # The wishlist find kept its buttons, and they work
        find = next(message for message in messages if message["text"].startswith("🔎"))
        press(plugin, find["reply_markup"]["inline_keyboard"][0][0])
        self.assertEqual(plugin.core.downloads.folders, [("bob", "Share\\Album")])

    def test_nothing_held_nothing_sent(self):
        plugin = make_plugin()
        plugin.tick()
        self.assertEqual(plugin.sender.messages(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
