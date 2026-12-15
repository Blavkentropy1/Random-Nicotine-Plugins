"""Tests for Download Checker for Nicotine+.

Run from anywhere, with Nicotine+ installed:

    python3 tests/test_download_checker.py

The audio tests make small albums with ffmpeg, flac and lame in a temporary folder
(deleted afterwards), and are skipped if those programs aren't installed. Nothing
else on disk is changed and no Soulseek connection is needed.
"""

import importlib.util
import os
import shutil
import subprocess
import tempfile
import types
import unittest
import warnings

warnings.simplefilter("ignore", ResourceWarning)

PLUGIN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "__init__.py")

spec = importlib.util.spec_from_file_location("download_checker", PLUGIN_FILE)
dc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dc)

FFMPEG = shutil.which("ffmpeg")
HAVE_TOOLS = bool(FFMPEG and shutil.which("lame"))


def run(*args):
    subprocess.run(args, check=True, capture_output=True)


class Audio:
    """Makes audio files: real (full of high sounds) or made from an MP3."""

    def __init__(self, folder):
        self.folder = folder
        self.noise = os.path.join(folder, "noise.wav")
        run(FFMPEG, "-v", "error", "-f", "lavfi", "-i",
            "anoisesrc=color=pink:sample_rate=44100:duration=14:amplitude=0.3", "-ac", "2", self.noise)
        self.from_mp3 = {}

    def source(self, kind):
        if kind == "real":
            return self.noise

        if kind not in self.from_mp3:
            mp3 = os.path.join(self.folder, "%s.mp3" % kind)
            wav = os.path.join(self.folder, "%s.wav" % kind)
            run("lame", "--quiet", "-b", kind.lstrip("mp"), self.noise, mp3)
            run(FFMPEG, "-v", "error", "-i", mp3, wav)
            self.from_mp3[kind] = wav

        return self.from_mp3[kind]

    def make(self, path, kind="real", tags=None, extra=()):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        args = [FFMPEG, "-v", "error", "-y", "-i", self.source(kind)]

        for name, value in (tags or {}).items():
            args += ["-metadata", "%s=%s" % (name, value)]

        run(*args, *extra, path)
        return path


def album_tags(number, title, total=3, **more):
    tags = {"artist": "Darkthrone", "album_artist": "Darkthrone", "album": "Transilvanian Hunger",
            "title": title, "track": "%d/%d" % (number, total), "date": "1994"}
    tags.update(more)
    return tags


def settings(root, **changes):
    plugin = make_plugin()
    values = dict(plugin.settings)
    values.update(good_folder=os.path.join(root, "To be Sorted"),
                  rejected_folder=os.path.join(root, "To be Sorted", "Rejected"))
    values.update(changes)
    return values


def make_plugin(**settings_changes):
    plugin = dc.Plugin.__new__(dc.Plugin)
    dc.Plugin.__init__(plugin)
    plugin.settings.update(settings_changes)
    plugin.logs = []
    plugin.told = []
    plugin.log = lambda text, args=None: plugin.logs.append(text % args if args else text)
    plugin.output = lambda text: plugin.logs.append(text)
    return plugin


# Names and tags #

class NameTest(unittest.TestCase):

    def test_clean_names(self):
        self.assertEqual(dc.clean_name('1065: Aika'), "1065- Aika")
        self.assertEqual(dc.clean_name('AC/DC'), "AC-DC")
        self.assertEqual(dc.clean_name('What? "Now" <x>*'), "What 'Now' x")
        self.assertEqual(dc.clean_name("Trailing dots..."), "Trailing dots")
        self.assertEqual(dc.clean_name("   "), "_")

    def test_track_labels(self):
        self.assertEqual(dc.track_label({"tracknumber": "3"}, 1), "03")
        self.assertEqual(dc.track_label({"tracknumber": "A1"}, 1), "A1")
        self.assertEqual(dc.track_label({"tracknumber": "3", "discnumber": "2"}, 2), "2-03")
        self.assertEqual(dc.track_label({"tracknumber": "120"}, 1), "120")

    def test_years(self):
        self.assertEqual(dc.year_of("1994-02-17"), "1994")
        self.assertEqual(dc.year_of("17/02/2004"), "2004")
        self.assertIsNone(dc.year_of("unknown"))

    def test_track_and_disc_totals_split(self):
        tags = {}
        dc.add_tag(tags, "TRACKNUMBER", "3/10")
        dc.add_tag(tags, "Album Artist", "Someone")
        dc.add_tag(tags, "DISCNUMBER", "1/2")
        self.assertEqual(tags, {"tracknumber": "3", "totaltracks": "10", "albumartist": "Someone",
                                "discnumber": "1", "totaldiscs": "2"})

    def test_wish_text(self):
        album = dc.Album("/downloads/x")
        album.audio = [{"tags": {"albumartist": "Burzum", "album": "Filosofem"}}]
        self.assertEqual(dc.Plugin.wish_text(album, "x"), "Burzum Filosofem")
        album.audio = [{"tags": {}}]
        self.assertEqual(dc.Plugin.wish_text(album, "Burzum - Filosofem (1996) [FLAC]"), "Burzum Filosofem")


@unittest.skipUnless(HAVE_TOOLS, "needs ffmpeg and lame")
class TagTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.mkdtemp(prefix="dc-tags-")
        cls.audio = Audio(cls.folder)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.folder)

    def check(self, name, extra=()):
        tags = album_tags(2, "Over fjell og gjennom torner", disc="1/2", date="1994-02-17")
        path = self.audio.make(os.path.join(self.folder, name), tags=tags, extra=extra)
        found, _info = dc.read_tags(path)

        self.assertEqual(found.get("artist"), "Darkthrone", name)
        self.assertEqual(found.get("albumartist"), "Darkthrone", name)
        self.assertEqual(found.get("album"), "Transilvanian Hunger", name)
        self.assertEqual(found.get("title"), "Over fjell og gjennom torner", name)
        self.assertEqual(found.get("tracknumber"), "2", name)
        self.assertEqual(found.get("discnumber"), "1", name)
        self.assertEqual(dc.year_of(found.get("date")), "1994", name)
        return found

    def test_flac(self):
        self.check("a.flac")
        _tags, info = dc.read_tags(os.path.join(self.folder, "a.flac"))
        self.assertEqual(info["rate"], 44100)
        self.assertAlmostEqual(info["samples"] / info["rate"], 14, delta=0.1)

    def test_mp3_id3v24_and_v23(self):
        self.check("a.mp3", ("-id3v2_version", "4"))
        self.check("b.mp3", ("-id3v2_version", "3"))

    def test_m4a(self):
        self.check("a.m4a", ("-c:a", "aac", "-b:a", "128k"))

    def test_ogg_and_opus(self):
        self.check("a.ogg", ("-c:a", "libvorbis"))
        self.check("a.opus", ("-c:a", "libopus"))

    def test_not_a_flac(self):
        path = os.path.join(self.folder, "fake.flac")

        with open(path, "wb") as handle:
            handle.write(b"ID3 this is no flac")

        with self.assertRaises(dc.BadFile):
            dc.read_tags(path)


# Audio checks #

@unittest.skipUnless(HAVE_TOOLS, "needs ffmpeg and lame")
class SpectrumTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.mkdtemp(prefix="dc-spectrum-")
        cls.audio = Audio(cls.folder)
        cls.ffmpeg = dc.Ffmpeg(FFMPEG)
        cls.spectrum = dc.Spectrum()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.folder)

    def cutoff(self, kind, extra=()):
        path = self.audio.make(os.path.join(self.folder, "%s.flac" % kind), kind, extra=extra)
        samples = self.ffmpeg.samples(path, 2, 8)
        return self.spectrum.cutoff(samples, 44100)

    def test_real_flac_has_no_sharp_cut(self):
        self.assertIsNone(self.cutoff("real"))

    def test_dull_recording_fades_out(self):
        path = self.audio.make(os.path.join(self.folder, "dull.flac"), extra=("-af", "lowpass=f=6000,lowpass=f=6000"))
        self.assertIsNone(self.spectrum.cutoff(self.ffmpeg.samples(path, 2, 8), 44100))

    def test_flac_from_mp3s(self):
        hertz, drop = self.cutoff("mp128")
        self.assertLess(hertz, 17500)
        self.assertGreater(drop, 30)
        self.assertIn("128", dc.guess_source(hertz))

        hertz, _drop = self.cutoff("mp320")
        self.assertGreaterEqual(hertz, 19750)
        self.assertIn("320", dc.guess_source(hertz))


@unittest.skipUnless(HAVE_TOOLS, "needs ffmpeg and lame")
class AlbumTest(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="dc-album-")
        self.addCleanup(shutil.rmtree, self.root)
        work = os.path.join(self.root, "work")
        os.makedirs(work)
        self.audio = Audio(work)
        self.downloads = os.path.join(self.root, "downloads")

    def make_album(self, name="Darkthrone - Transilvanian Hunger (1994) [FLAC]", kinds=("real",) * 3,
                   numbers=(1, 2, 3), tags=None):
        folder = os.path.join(self.downloads, name)
        titles = ["Transilvanian Hunger", "Over fjell og gjennom torner", "Skald av Satans sol",
                  "Slottet i det fjerne"]

        for kind, number in zip(kinds, numbers):
            track_tags = album_tags(number, titles[number - 1]) if tags is None else tags(number)
            self.audio.make(os.path.join(folder, "track%02d.flac" % number), kind, track_tags)

        for extra in ("cover.jpg", "rip.log", "info.nfo", "Scans/back.jpg"):
            path = os.path.join(folder, extra)
            os.makedirs(os.path.dirname(path), exist_ok=True)

            with open(path, "w", encoding="utf-8") as handle:
                handle.write(extra)

        return folder

    def check(self, folder, **changes):
        return dc.Checker(settings(self.root, **changes), FFMPEG).check(folder)

    def test_good_album_is_renamed_and_moved(self):
        folder = self.make_album()
        album = self.check(folder)
        target = os.path.join(self.root, "To be Sorted", "Darkthrone", "1994 - Transilvanian Hunger")

        self.assertFalse(album.rejected, album.problems)
        self.assertTrue(album.renamed)
        self.assertEqual(album.destination, target)
        self.assertEqual(sorted(os.listdir(target)), [
            "01 - Transilvanian Hunger.flac", "02 - Over fjell og gjennom torner.flac",
            "03 - Skald av Satans sol.flac", "Scans", "cover.jpg", "rip.log"])
        self.assertEqual(os.listdir(os.path.join(target, "Scans")), ["back.jpg"])
        # The .nfo is left behind, so the download folder stays with only that in it
        self.assertEqual(os.listdir(folder), ["info.nfo"])

    def test_left_behind_files_can_be_deleted(self):
        folder = self.make_album()
        self.check(folder, delete_left_behind=True)
        self.assertFalse(os.path.exists(folder))

    def test_same_album_twice_gets_a_number(self):
        self.check(self.make_album())
        album = self.check(self.make_album())
        self.assertTrue(album.destination.endswith("1994 - Transilvanian Hunger (2)"))

    def test_incomplete_tags_keep_their_names(self):
        def tags(number):
            values = album_tags(number, "Track %d" % number)

            if number == 2:
                del values["title"]

            return values

        folder = self.make_album(tags=tags)
        album = self.check(folder)

        self.assertFalse(album.rejected)
        self.assertFalse(album.renamed)
        self.assertIn("Not renamed: 1 track without title", album.notes)
        self.assertEqual(album.destination,
                         os.path.join(self.root, "To be Sorted", os.path.basename(folder)))
        self.assertIn("track02.flac", os.listdir(album.destination))

    def test_various_artists(self):
        def tags(number):
            return {"artist": "Band %d" % number, "album": "Split", "title": "Song", "track": str(number),
                    "date": "2020"}

        album = self.check(self.make_album(tags=tags))
        self.assertEqual(sorted(name for name in os.listdir(album.destination) if name.endswith(".flac")),
                         ["01 - Band 1 - Song.flac", "02 - Band 2 - Song.flac", "03 - Band 3 - Song.flac"])
        self.assertIn("Various Artists", album.destination)

    def test_missing_track_is_rejected(self):
        folder = self.make_album(kinds=("real",) * 3, numbers=(1, 2, 4))
        album = self.check(folder)

        self.assertTrue(album.rejected)
        self.assertIn("Missing track: 3", album.problems)
        target = os.path.join(self.root, "To be Sorted", "Rejected", os.path.basename(folder))
        self.assertEqual(album.destination, target)
        # Rejected albums keep their names, and Navidrome is told to skip the folder
        self.assertIn("track04.flac", os.listdir(target))
        self.assertTrue(os.path.exists(os.path.join(self.root, "To be Sorted", "Rejected", ".ndignore")))

    def test_fake_flac_is_rejected(self):
        album = self.check(self.make_album(kinds=("mp128",) * 3))

        self.assertTrue(album.rejected)
        self.assertTrue(any(problem.startswith("Fake lossless: 3 of 3") for problem in album.problems),
                        album.problems)

    def test_flac_from_320_only_with_the_option(self):
        self.assertFalse(self.check(self.make_album(kinds=("mp320",) * 3)).rejected)
        self.assertTrue(self.check(self.make_album(name="again", kinds=("mp320",) * 3), check_320=True).rejected)

    def test_cut_off_file_is_rejected(self):
        folder = self.make_album()
        path = os.path.join(folder, "track02.flac")

        with open(path, "r+b") as handle:
            handle.truncate(os.path.getsize(path) // 2)

        album = self.check(folder)
        self.assertTrue(album.rejected)
        self.assertTrue(any("track02.flac" in problem for problem in album.problems), album.problems)

    def test_without_ffmpeg_only_tags_are_checked(self):
        album = dc.Checker(settings(self.root), None).check(self.make_album(kinds=("mp128",) * 3))
        self.assertFalse(album.rejected)
        self.assertIn("Audio not checked: ffmpeg wasn't found", album.notes)

    def test_nothing_moves_when_turned_off(self):
        folder = self.make_album()
        album = self.check(folder, move_good=False)
        self.assertIsNone(album.destination)
        self.assertIn("track01.flac", os.listdir(folder))


# The plugin #

class FakeTransfer:

    def __init__(self, user, folder, status):
        self.username = user
        self.folder_path = folder
        self.status = status
        self.virtual_path = "@@share\\Album\\x.flac"


class FlowTest(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="dc-flow-")
        self.addCleanup(shutil.rmtree, self.root)
        self.plugin = make_plugin(good_folder=os.path.join(self.root, "sorted"),
                                  rejected_folder=os.path.join(self.root, "rejected"))
        self.transfers = {}
        self.telegram = types.SimpleNamespace(internal_name="telegram-notify-for-nicotine", told=[])
        self.telegram.notify = lambda text, kind, buttons=None: self.telegram.told.append((text, buttons))
        self.wishlist = types.SimpleNamespace(calls=[])
        self.wishlist.find_another_copy = lambda wish, user, remote: (
            self.wishlist.calls.append((wish, user, remote)) or "🔎 Looking again")
        self.plugin.core = types.SimpleNamespace(
            downloads=types.SimpleNamespace(transfers=self.transfers,
                                            get_default_download_folder=lambda user=None: self.root),
            pluginhandler=types.SimpleNamespace(enabled_plugins={"tg": self.telegram, "bw": self.wishlist}),
            search=types.SimpleNamespace(add_wish=lambda wish: None))
        self.plugin.data_folder = lambda: self.root
        self.started = []
        self.plugin.find_ffmpeg = lambda: None

    def finish(self, user, path):
        real = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(real), exist_ok=True)
        open(real, "w", encoding="utf-8").close()
        self.plugin.download_finished_notification(user, "@@share\\Music\\" + path.replace("/", "\\"), real)
        return real

    def ripen(self):
        for album in self.plugin.pending.values():
            album["check_at"] = 0

    def test_album_waits_until_every_file_is_done(self):
        self.finish("alice", "Album/CD1/01.flac")
        album = os.path.join(self.root, "Album")
        self.assertIn(album, self.plugin.pending)

        self.transfers["x"] = FakeTransfer("alice", os.path.join(album, "CD2"), "Transferring")
        self.ripen()
        self.plugin.tick()
        self.assertIn(album, self.plugin.pending)
        self.assertTrue(self.plugin.jobs.empty())

        self.transfers["x"].status = "Finished"
        self.ripen()
        self.plugin.tick()
        self.assertNotIn(album, self.plugin.pending)
        folder, users, remote, _settings, _ffmpeg = self.plugin.jobs.get_nowait()
        self.assertEqual((folder, users, remote), (album, ["alice"], ["@@share\\Music\\Album\\CD1"]))

    def test_failed_files_hold_the_album(self):
        self.finish("alice", "Album/01.flac")
        self.transfers["x"] = FakeTransfer("alice", os.path.join(self.root, "Album"), "User logged off")
        self.ripen()
        self.plugin.tick()

        self.assertTrue(self.plugin.jobs.empty())
        self.assertIn("Not checked yet: Album", self.telegram.told[0][0])
        self.assertIn("User logged off", self.telegram.told[0][0])

    def test_loose_files_are_ignored(self):
        self.finish("alice", "single.flac")
        self.assertEqual(self.plugin.pending, {})

    def test_result_on_telegram_and_find_another_copy(self):
        album = dc.Album(os.path.join(self.root, "Album"))
        album.audio = [{"path": "/x/01.flac", "tags": {"albumartist": "Burzum", "album": "Filosofem"}}]
        album.problems = ["Missing track: 3"]
        album.destination = os.path.join(self.root, "rejected", "Album")
        self.plugin.working.add(album.folder)
        self.plugin.finish_check(album.folder, ["alice"], ["@@share\\Music\\Album"], album, None)

        text, buttons = self.telegram.told[-1]
        self.assertTrue(text.startswith("❌ Rejected: Album\n1 track · FLAC from alice"))
        self.assertIn("• Missing track: 3", text)
        self.assertIn("Moved to rejected/Album", text)

        value = buttons[0][0]["callback_data"]
        self.assertTrue(value.startswith("dc:f:"))
        self.assertEqual(self.plugin.answer_download_checker_button(value[3:]), "🔎 Looking again")
        self.assertEqual(self.wishlist.calls, [("Burzum Filosofem", "alice", ["@@share\\Music\\Album"])])
        self.assertIn("too old", self.plugin.answer_download_checker_button("f:nope"))

        # Remembered across restarts
        again = make_plugin()
        again.data_folder = lambda: self.root
        again.load_state()
        self.assertEqual(len(again.state["rejected"]), 1)

    def test_good_result_on_telegram(self):
        album = dc.Album(os.path.join(self.root, "Album"))
        album.audio = [{"path": "/x/01.flac", "tags": {"albumartist": "Burzum", "album": "Filosofem"}}]
        album.destination = os.path.join(self.root, "sorted", "Burzum", "1996 - Filosofem")
        album.renamed = True
        self.plugin.finish_check(album.folder, ["alice"], [], album, None)

        text, buttons = self.telegram.told[-1]
        self.assertEqual(text, "✅ Checked: Burzum - Filosofem\n1 track · FLAC from alice\n"
                               "Renamed and moved to sorted/Burzum/1996 - Filosofem")
        self.assertIsNone(buttons)

    def test_check_command(self):
        os.makedirs(os.path.join(self.root, "Some Album"))
        self.plugin.dc_command("check Some Album")
        self.assertIn("checking", self.plugin.logs[-1])
        self.assertEqual(self.plugin.jobs.get_nowait()[0], os.path.join(self.root, "Some Album"))
        self.plugin.dc_command("check Nope")
        self.assertIn("there's no folder", self.plugin.logs[-1])
        self.plugin.dc_command("status")
        self.assertIn("ffmpeg not found", self.plugin.logs[-1])


if __name__ == "__main__":
    unittest.main(verbosity=2, warnings="ignore")
