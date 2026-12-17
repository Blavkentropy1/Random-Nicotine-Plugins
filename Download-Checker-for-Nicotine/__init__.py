# Download Checker for Nicotine+
#
# Checks every album you download once all its files have finished: fake lossless
# files (MP3s turned into FLAC), broken or cut-off files and missing tracks. Good
# albums are renamed from their tags (Artist/Year - Album/01 - Title.flac) and moved
# to a folder of your choice, e.g. Navidrome's "To be Sorted". Rejected ones go to a
# Rejected folder, and Telegram Notify tells you why, with a button that asks Better
# Wishlist to find another copy.
#
# The audio checks use ffmpeg. Without it, only the tags and track numbers are checked.
#
# SPDX-License-Identifier: GPL-3.0-or-later

import array
import cmath
import fnmatch
import json
import math
import operator
import os
import queue
import random
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid

from pynicotine.events import events
from pynicotine.pluginsystem import BasePlugin

AUDIO = {".flac", ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".aif", ".aiff", ".ape", ".wv",
         ".wma", ".dsf", ".dff", ".tta", ".mpc"}
LOSSLESS_CODECS = {"flac", "alac", "ape", "wavpack", "tta", "mlp", "truehd", "wmalossless"}


# Tags #

class BadFile(Exception):
    pass


TAG_NAMES = {
    "artist": "artist", "albumartist": "albumartist", "album artist": "albumartist", "album_artist": "albumartist",
    "album": "album", "title": "title", "tracknumber": "tracknumber", "track": "tracknumber",
    "discnumber": "discnumber", "disc": "discnumber", "tracktotal": "totaltracks", "totaltracks": "totaltracks",
    "disctotal": "totaldiscs", "totaldiscs": "totaldiscs", "date": "date", "year": "date",
    "originaldate": "originaldate", "originalyear": "originaldate", "original year": "originaldate",
    "compilation": "compilation",
}

ID3_FRAMES = {
    "TPE1": "artist", "TPE2": "albumartist", "TALB": "album", "TIT2": "title", "TRCK": "tracknumber",
    "TPOS": "discnumber", "TDRC": "date", "TYER": "date", "TDOR": "originaldate", "TORY": "originaldate",
    "TCMP": "compilation",
    "TP1": "artist", "TP2": "albumartist", "TAL": "album", "TT2": "title", "TRK": "tracknumber",
    "TPA": "discnumber", "TYE": "date", "TOR": "originaldate", "TCP": "compilation",
}

MP4_ATOMS = {b"\xa9ART": "artist", b"aART": "albumartist", b"\xa9alb": "album", b"\xa9nam": "title",
             b"\xa9day": "date", b"cpil": "compilation", b"trkn": "tracknumber", b"disk": "discnumber"}


def add_tag(tags, name, value):
    """Keep the first value of each tag, by its plain name."""

    name = TAG_NAMES.get(str(name).strip().lower())
    value = str(value).replace("\x00", " ").strip()

    if not name or not value or tags.get(name):
        return

    if name in ("tracknumber", "discnumber") and "/" in value:
        # 3/10: track 3 of 10
        value, _sep, total = value.partition("/")
        add_tag(tags, "totaltracks" if name == "tracknumber" else "totaldiscs", total)
        value = value.strip()

    tags[name] = value


def parse_vorbis_comment(data):
    tags = {}

    try:
        vendor_length = struct.unpack_from("<I", data, 0)[0]
        offset = 4 + vendor_length
        count = struct.unpack_from("<I", data, offset)[0]
        offset += 4

        for _index in range(count):
            length = struct.unpack_from("<I", data, offset)[0]
            offset += 4
            name, _sep, value = data[offset:offset + length].decode("utf-8", "replace").partition("=")
            offset += length
            add_tag(tags, name, value)

    except struct.error:
        pass

    return tags


def read_flac(handle):
    if handle.read(4) != b"fLaC":
        raise BadFile("it isn't a FLAC file inside")

    tags = {}
    info = {}

    while True:
        header = handle.read(4)

        if len(header) < 4:
            raise BadFile("its header is cut off")

        last, kind, length = header[0] & 0x80, header[0] & 0x7F, int.from_bytes(header[1:4], "big")

        if kind == 0:
            data = handle.read(length)

            if len(data) < 18:
                raise BadFile("its header is cut off")

            rate = int.from_bytes(data[10:13], "big") >> 4
            total = ((data[13] & 0x0F) << 32) | int.from_bytes(data[14:18], "big")
            info = {"rate": rate, "samples": total}

        elif kind == 4:
            tags = parse_vorbis_comment(handle.read(length))

        else:
            handle.seek(length, 1)

        if last:
            return tags, info


def read_ogg(handle):
    """Tags from the second packet of an Ogg Vorbis or Opus file."""

    packets = []
    current = b""

    for _page in range(200):
        header = handle.read(27)

        if len(header) < 27 or header[:4] != b"OggS":
            break

        lacing = handle.read(header[26])
        data = handle.read(sum(lacing))
        offset = 0

        for size in lacing:
            current += data[offset:offset + size]
            offset += size

            if size < 255:
                packets.append(current)
                current = b""

        if len(packets) >= 2:
            break

    if len(packets) < 2:
        raise BadFile("it isn't a complete Ogg file")

    packet = packets[1]

    for prefix in (b"\x03vorbis", b"OpusTags"):
        if packet.startswith(prefix):
            return parse_vorbis_comment(packet[len(prefix):]), {}

    return {}, {}


def unsync(data):
    return data.replace(b"\xff\x00", b"\xff")


def decode_id3_text(data):
    if not data:
        return ""

    encoding, data = data[0], data[1:]

    if encoding == 1:
        text = data.decode("utf-16", "replace")
    elif encoding == 2:
        text = data.decode("utf-16-be", "replace")
    elif encoding == 3:
        text = data.decode("utf-8", "replace")
    else:
        text = data.decode("latin-1", "replace")

    # Several values are separated by a null character: keep the first
    return text.strip("\x00").split("\x00")[0]


def read_id3v2(handle):
    tags = {}
    header = handle.read(10)

    if len(header) < 10 or header[:3] != b"ID3":
        return tags

    major, flags = header[3], header[5]
    size = (header[6] << 21) | (header[7] << 14) | (header[8] << 7) | header[9]
    data = handle.read(size)

    if flags & 0x80 and major < 4:
        data = unsync(data)

    offset = 0

    if flags & 0x40:
        # Extended header
        if major == 4:
            offset = (data[0] << 21) | (data[1] << 14) | (data[2] << 7) | data[3]
        else:
            offset = 4 + struct.unpack_from(">I", data, 0)[0]

    id_size, size_size, header_size = (3, 3, 6) if major == 2 else (4, 4, 10)

    while offset + header_size <= len(data):
        frame_id = data[offset:offset + id_size].decode("latin-1", "replace")

        if not frame_id.strip("\x00") or not frame_id.isalnum():
            break

        size_bytes = data[offset + id_size:offset + id_size + size_size]

        if major == 4:
            frame_size = (size_bytes[0] << 21) | (size_bytes[1] << 14) | (size_bytes[2] << 7) | size_bytes[3]
        else:
            frame_size = int.from_bytes(size_bytes, "big")

        frame_flags = data[offset + 8:offset + 10] if major >= 3 else b"\x00\x00"
        body = data[offset + header_size:offset + header_size + frame_size]
        offset += header_size + frame_size

        if major == 4 and frame_flags[1] & 0x02:
            body = unsync(body)

        if frame_id in ID3_FRAMES:
            add_tag(tags, ID3_FRAMES[frame_id], decode_id3_text(body))

        elif frame_id in ("TXXX", "TXX") and body:
            encoding = body[0]
            parts = body[1:]
            separator = b"\x00\x00" if encoding in (1, 2) else b"\x00"
            index = parts.find(separator)

            if encoding in (1, 2):
                while index != -1 and index % 2:
                    index = parts.find(separator, index + 1)

            if index != -1:
                name = decode_id3_text(bytes([encoding]) + parts[:index])
                value = decode_id3_text(bytes([encoding]) + parts[index + len(separator):])
                add_tag(tags, name, value)

    return tags


def read_id3v1(handle):
    tags = {}

    try:
        handle.seek(-128, 2)
    except OSError:
        return tags

    data = handle.read(128)

    if data[:3] != b"TAG":
        return tags

    def text(start, end):
        return data[start:end].split(b"\x00")[0].decode("latin-1", "replace").strip()

    add_tag(tags, "title", text(3, 33))
    add_tag(tags, "artist", text(33, 63))
    add_tag(tags, "album", text(63, 93))
    add_tag(tags, "date", text(93, 97))

    if data[125] == 0 and data[126]:
        add_tag(tags, "tracknumber", str(data[126]))

    return tags


def read_apev2(handle):
    tags = {}

    for end_offset in (0, 128):
        try:
            handle.seek(-32 - end_offset, 2)
        except OSError:
            return tags

        footer = handle.read(32)

        if footer[:8] == b"APETAGEX":
            break
    else:
        return tags

    size, count = struct.unpack_from("<II", footer, 12)

    try:
        handle.seek(-size - end_offset, 2)
    except OSError:
        return tags

    data = handle.read(size - 32)
    offset = 0

    for _index in range(count):
        if offset + 8 > len(data):
            break

        value_size, _flags = struct.unpack_from("<II", data, offset)
        offset += 8
        key_end = data.find(b"\x00", offset)

        if key_end == -1:
            break

        key = data[offset:key_end].decode("ascii", "replace")
        value = data[key_end + 1:key_end + 1 + value_size].decode("utf-8", "replace")
        offset = key_end + 1 + value_size
        add_tag(tags, key, value.split("\x00")[0])

    return tags


def read_mp3(handle):
    tags = read_id3v2(handle)

    for name, value in read_apev2(handle).items():
        tags.setdefault(name, value)

    for name, value in read_id3v1(handle).items():
        tags.setdefault(name, value)

    return tags, {}


def mp4_atoms(handle, end):
    """(name, start of its data, end) of each atom until end."""

    while handle.tell() + 8 <= end:
        start = handle.tell()
        header = handle.read(8)
        size, name = struct.unpack(">I4s", header)
        data_start = start + 8

        if size == 1:
            size = struct.unpack(">Q", handle.read(8))[0]
            data_start += 8
        elif size == 0:
            size = end - start

        if size < 8:
            return

        yield name, data_start, start + size
        handle.seek(start + size)


def read_mp4(handle):
    handle.seek(0, 2)
    file_end = handle.tell()
    handle.seek(0)
    tags = {}

    def find(path, end):
        for name, data_start, atom_end in mp4_atoms(handle, end):
            if name != path[0]:
                continue

            handle.seek(data_start + (4 if name == b"meta" else 0))

            if len(path) == 1:
                return handle.tell(), atom_end

            found = find(path[1:], atom_end)

            if found:
                return found

            handle.seek(atom_end)

        return None

    found = find((b"moov", b"udta", b"meta", b"ilst"), file_end)

    if not found:
        return tags, {}

    start, end = found
    handle.seek(start)

    for name, data_start, atom_end in list(mp4_atoms(handle, end)):
        if name not in MP4_ATOMS:
            continue

        handle.seek(data_start)

        for data_name, value_start, value_end in mp4_atoms(handle, atom_end):
            if data_name != b"data":
                continue

            handle.seek(value_start)
            data = handle.read(value_end - value_start)
            value = data[8:]

            if name in (b"trkn", b"disk"):
                if len(value) >= 6:
                    number, total = struct.unpack_from(">HH", value, 2)
                    add_tag(tags, MP4_ATOMS[name], "%d/%d" % (number, total) if total else str(number))
            elif name == b"cpil":
                add_tag(tags, "compilation", "1" if value[:1] == b"\x01" else "")
            else:
                add_tag(tags, MP4_ATOMS[name], value.decode("utf-8", "replace"))
            break

    return tags, {}


def read_tags(path):
    """(tags, info) of an audio file: tags by plain name (artist, album, title...), info
    has the sample rate and length of FLAC files. Raises BadFile if it can't be read."""

    extension = os.path.splitext(path)[1].lower()

    with open(path, "rb") as handle:
        if extension == ".flac":
            return read_flac(handle)

        if extension in (".ogg", ".oga", ".opus"):
            return read_ogg(handle)

        if extension == ".mp3":
            return read_mp3(handle)

        if extension in (".m4a", ".aac", ".mp4"):
            return read_mp4(handle)

        if extension in (".ape", ".wv", ".mpc", ".tta"):
            return read_apev2(handle), {}

        if extension in (".wav", ".aif", ".aiff", ".dsf"):
            return read_id3v2(handle), {}

    return {}, {}


# Names #

def clean_name(text, limit=150):
    """Text that works as a file or folder name on Linux, Windows and in Navidrome."""

    text = str(text).replace("/", "-").replace("\\", "-").replace(":", "-").replace("|", "-")
    text = text.replace('"', "'")
    text = re.sub(r'[<>?*\x00-\x1f]', "", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip(". ")

    if len(text) > limit:
        text = text[:limit].rstrip(". ")

    return text or "_"


def year_of(text):
    match = re.search(r"(1[89]\d\d|20\d\d)", str(text or ""))
    return match.group(1) if match else None


def track_label(tags, discs):
    """The track part of a file name: 01, A1, or 1-01 on albums with several discs."""

    track = str(tags.get("tracknumber") or "").strip()

    if not track.isdigit():
        return track

    width = 3 if int(track) > 99 else 2
    label = str(int(track)).zfill(width)

    if discs > 1:
        disc = str(tags.get("discnumber") or "1").strip()
        label = "%s-%s" % (int(disc) if disc.isdigit() else disc, label)

    return label


def track_key(tags):
    disc = str(tags.get("discnumber") or "1").strip()
    return (int(disc) if disc.isdigit() else disc, str(tags.get("tracknumber") or "").strip().lower())


# Spectrum #

class Spectrum:
    """Where the high frequencies of a track stop. MP3 and AAC encoders cut them off
    sharply (around 16 kHz at 128 kbps, 20 kHz at 320 kbps), so a lossless file with
    such a cut was made from one. Real recordings fade out gradually instead."""

    SIZE = 2048             # samples in each piece
    PIECES = 24             # loudest pieces used
    BAND = 250              # Hz in each band
    MIN_DROP = 30           # dB the level must fall within half a kHz
    SEGMENTS = (0.2, 0.5, 0.8)
    SEGMENT_SECONDS = 4

    def __init__(self):
        size = self.SIZE
        bits = size.bit_length() - 1
        self.window = [0.5 - 0.5 * math.cos(2 * math.pi * index / (size - 1)) for index in range(size)]
        self.reverse = [int(format(index, "0%db" % bits)[::-1], 2) for index in range(size)]
        self.twiddles = [cmath.exp(-2j * math.pi * index / size) for index in range(size // 2)]

    def power(self, piece):
        size = self.SIZE
        window = self.window
        data = [piece[index] * window[index] + 0j for index in self.reverse]
        step = 2

        while step <= size:
            half = step // 2
            twiddles = self.twiddles[::size // step]

            for start in range(0, size, step):
                for offset in range(half):
                    index = start + offset
                    other = data[index + half] * twiddles[offset]
                    value = data[index]
                    data[index] = value + other
                    data[index + half] = value - other

            step *= 2

        return [abs(value) ** 2 for value in data[:size // 2 + 1]]

    @staticmethod
    def to_db(power):
        return 10 * math.log10(power + 1e-9)

    def cutoff(self, samples, rate):
        """(Hz where the sound stops sharply, dB it falls), or None if it fades out
        gradually (or there's too little sound to tell)."""

        size = self.SIZE
        pieces = [samples[start:start + size] for start in range(0, len(samples) - size + 1, size)]
        pieces = sorted(pieces, key=lambda piece: sum(map(operator.mul, piece, piece)), reverse=True)
        pieces = [piece for piece in pieces[:self.PIECES] if any(piece)]

        if len(pieces) < 4:
            return None

        bin_hz = rate / size
        top = min(rate / 2, 24000)
        ranges = []
        start = 0

        while start + self.BAND <= top:
            ranges.append(range(int(start / bin_hz), max(int(start / bin_hz) + 1, int((start + self.BAND) / bin_hz))))
            start += self.BAND

        # Each band's level in each piece, then the middle one of those: a click or two
        # reaching up to 22 kHz can't hide the cut, real high sounds (in most pieces) still count
        levels = [[] for _bins in ranges]

        for piece in pieces:
            power = self.power(piece)

            for band, bins in enumerate(ranges):
                levels[band].append(sum(power[index] for index in bins) / len(bins))

        bands = [self.to_db(sorted(values)[len(values) // 2]) for values in levels]

        def average(levels):
            return self.to_db(sum(10 ** (level / 10) for level in levels) / len(levels))

        reference = average(bands[1000 // self.BAND:8000 // self.BAND])
        best = None

        for index in range(12000 // self.BAND, min(21000 // self.BAND, len(bands) - 3) + 1):
            before = average(bands[index - 3:index])
            drop = before - max(bands[index + 2:])

            if before >= reference - 60 and (best is None or drop > best[1]):
                best = (index * self.BAND, drop)

        if best is None or best[1] < self.MIN_DROP:
            return None

        return best


def guess_source(hertz):
    if hertz < 17000:
        return "a 128 kbps (or lower) MP3/AAC"
    if hertz < 19000:
        return "a 160-192 kbps MP3"
    if hertz < 19750:
        return "a 256 kbps or V0 MP3"
    return "a 320 kbps MP3"


def spectrogram_label(hertz):
    if hertz is None:
        return "No sharp cut-off found"

    return "Cut-off %.1f kHz  -  looks made from %s" % (hertz / 1000, guess_source(hertz))


# ffmpeg #

class Ffmpeg:

    TIMEOUT = 600

    def __init__(self, path):
        self.path = path

    def run(self, args, timeout=None):
        return subprocess.run([self.path, "-hide_banner", "-nostdin", *args], capture_output=True,
                              timeout=timeout or self.TIMEOUT, check=False)

    def probe(self, path):
        """{"codec", "rate", "seconds"} of the first audio stream."""

        text = self.run(["-i", path], timeout=60).stderr.decode("utf-8", "replace")
        info = {}
        match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", text)

        if match:
            hours, minutes, seconds = match.groups()
            info["seconds"] = int(hours) * 3600 + int(minutes) * 60 + float(seconds)

        match = re.search(r"Audio: (\w+)[^\n]*?(\d+) Hz", text)

        if match:
            info["codec"] = match.group(1).lower()
            info["rate"] = int(match.group(2))

        return info

    def decode_all(self, path):
        """(first error, or None, seconds decoded) after decoding the whole file."""

        result = self.run(["-v", "error", "-i", path, "-map", "0:a:0", "-f", "null", "-progress", "pipe:1", "-"])
        errors = [line.strip() for line in result.stderr.decode("utf-8", "replace").splitlines() if line.strip()]
        seconds = 0.0

        for line in result.stdout.decode("utf-8", "replace").splitlines():
            if line.startswith("out_time="):
                match = re.match(r"out_time=-?(\d+):(\d+):(\d+(?:\.\d+)?)", line)

                if match:
                    hours, minutes, secs = match.groups()
                    seconds = int(hours) * 3600 + int(minutes) * 60 + float(secs)

        if result.returncode and not errors:
            errors = ["ffmpeg couldn't decode it"]

        return (errors[0] if errors else None), seconds

    # Spectrogram pictures: the plot is this big, and ffmpeg puts its scale around it
    PICTURE_W, PICTURE_H = 1600, 800
    FONTS = ("DejaVuSans-Bold.ttf", "NotoSans-Bold.ttf", "LiberationSans-Bold.ttf", "DejaVuSans.ttf",
             "NotoSans-Regular.ttf", "LiberationSans-Regular.ttf", "FreeSansBold.ttf", "arialbd.ttf")
    font = None

    @classmethod
    def find_font(cls):
        """A font file for the label, or "" if there's none (then only the line is drawn)."""

        if cls.font is None:
            roots = ["/usr/share/fonts", "/usr/local/share/fonts", os.path.expanduser("~/.fonts"),
                     os.path.expanduser("~/.local/share/fonts"), "C:\\Windows\\Fonts", "/System/Library/Fonts",
                     "/Library/Fonts"]
            found = {}

            for root in roots:
                for folder, _subfolders, files in os.walk(root):
                    for name in files:
                        if name in cls.FONTS:
                            found.setdefault(name, os.path.join(folder, name))

            cls.font = next((found[name] for name in cls.FONTS if name in found), "")

        return cls.font

    @staticmethod
    def filter_text(text):
        """text for a filter option in single quotes."""

        return text.replace("\\", "/").replace("'", "").replace(":", "\\:").replace("%", "")

    def spectrogram(self, path, picture, rate=44100, cutoff=None, label=None):
        """Draws the file's spectrogram (frequency up, time across, with a scale) into a
        PNG. With a cutoff, a line marks it and label says what it means, like Fakin' The
        Funk. Returns the error, or None."""

        graph = "aformat=channel_layouts=mono,showspectrumpic=s=%dx%d:legend=1" % (self.PICTURE_W, self.PICTURE_H)
        # Where ffmpeg puts the plot inside the picture (see showspectrumpic's legend)
        left, top = int((math.log10(rate) + 1) * 25), 64
        line = None
        marks = []

        if cutoff and rate:
            line = top + round(self.PICTURE_H * (1 - min(cutoff, rate / 2) / (rate / 2)))
            marks.append("drawbox=x=%d:y=%d:w=%d:h=3:color=0x00E5FF@0.95:t=fill" % (left, line - 1, self.PICTURE_W))

        font = self.find_font()

        if label and font:
            y = top + 14 if line is None else max(top + 8, line - 52)
            marks.append("drawtext=fontfile='%s':text='%s':x=%d:y=%d:fontsize=28:fontcolor=white:box=1:"
                         "boxcolor=black@0.65:boxborderw=10" % (
                             self.filter_text(font), self.filter_text(label), left + 18, y))

        error = None

        # If the label can't be drawn (no font support), still draw the line, then just the picture
        for attempt in (marks, [mark for mark in marks if not mark.startswith("drawtext")], []):
            result = self.run(["-v", "error", "-y", "-i", path, "-lavfi", ",".join([graph, *attempt]),
                               "-frames:v", "1", picture], timeout=300)

            if not result.returncode and os.path.exists(picture):
                return None

            errors = [line.strip() for line in result.stderr.decode("utf-8", "replace").splitlines() if line.strip()]
            error = error or (errors[0] if errors else "ffmpeg couldn't draw it")

            if not attempt:
                break

        return error

    def samples(self, path, start, seconds):
        result = self.run(["-v", "error", "-ss", "%.2f" % start, "-t", str(seconds), "-i", path, "-map", "0:a:0",
                           "-ac", "1", "-f", "s16le", "-acodec", "pcm_s16le", "-"], timeout=120)
        data = result.stdout[:len(result.stdout) // 2 * 2]
        samples = array.array("h")
        samples.frombytes(data)

        if sys.byteorder == "big":
            samples.byteswap()

        return samples


# Checking an album #

class Album:
    """What was found in one downloaded folder."""

    def __init__(self, folder):
        self.folder = folder
        self.audio = []         # {"path", "tags", "info", "probe"}
        self.other = []         # paths of the other files
        self.problems = []      # reasons to reject it
        self.notes = []         # worth knowing, but it's still good
        self.fake = []          # (file name, cutoff Hz) of fake lossless files
        self.moved = {}         # old path -> new path of the files moved
        self.picture = None     # spectrogram of one track for Telegram: {"path", "track", "label"}
        self.destination = None
        self.renamed = False
        self.left_behind = []

    @property
    def rejected(self):
        return bool(self.problems)


class Checker:
    """Checks a downloaded folder and moves it. Runs in its own thread, so it reads its
    settings from a copy and only reports back."""

    MAX_FAKE_CHECKS = 6     # tracks whose spectrum is looked at, spread over the album
    CUT_OFF_SECONDS = 2.0   # decoding this much less than the file's length means it's cut off

    def __init__(self, settings, ffmpeg_path):
        self.settings = settings
        self.ffmpeg = Ffmpeg(ffmpeg_path) if ffmpeg_path else None
        self.spectrum = Spectrum()

    # Reading the folder #

    def is_left_behind(self, path):
        name = os.path.basename(path).lower()
        return any(fnmatch.fnmatch(name, pattern.strip().lower())
                   for pattern in self.settings["leave_behind"] if pattern.strip())

    def scan(self, folder):
        album = Album(folder)

        for current, folders, files in os.walk(folder):
            folders.sort(key=str.casefold)

            for name in sorted(files, key=str.casefold):
                path = os.path.join(current, name)

                if os.path.splitext(name)[1].lower() in AUDIO:
                    album.audio.append({"path": path, "tags": {}, "info": {}, "probe": {}})
                elif self.is_left_behind(path):
                    album.left_behind.append(path)
                else:
                    album.other.append(path)

        return album

    def read_all_tags(self, album):
        unreadable = []

        for track in album.audio:
            try:
                track["tags"], track["info"] = read_tags(track["path"])
            except (OSError, BadFile, struct.error, IndexError, ValueError) as error:
                unreadable.append("%s (%s)" % (os.path.basename(track["path"]), error))

        if unreadable:
            album.problems.append("Broken: %s" % self.list_some(unreadable))

    @staticmethod
    def list_some(items, limit=3):
        shown = ", ".join(items[:limit])
        return shown if len(items) <= limit else "%s and %d more" % (shown, len(items) - limit)

    # Checks #

    def check_missing_tracks(self, album):
        if not self.settings["check_missing"] or len(album.audio) < 2:
            return

        discs = {}

        for track in album.audio:
            tags = track["tags"]
            number = str(tags.get("tracknumber") or "").strip()

            if not number.isdigit():
                # No track numbers, or vinyl sides (A1, B2): can't tell
                return

            disc, _track = track_key(tags)
            discs.setdefault(disc, {"numbers": set(), "total": 0})
            discs[disc]["numbers"].add(int(number))
            total = str(tags.get("totaltracks") or "").strip()

            if total.isdigit():
                discs[disc]["total"] = max(discs[disc]["total"], int(total))

        missing = []

        for disc, found in sorted(discs.items(), key=lambda item: str(item[0])):
            last = max(max(found["numbers"]), found["total"])
            gaps = [number for number in range(1, last + 1) if number not in found["numbers"]]
            prefix = "%s-" % disc if len(discs) > 1 else ""
            missing += ["%s%d" % (prefix, number) for number in gaps]

        if missing:
            album.problems.append("Missing track%s: %s" % ("" if len(missing) == 1 else "s",
                                                            self.list_some(missing, 8)))

    def check_audio(self, album):
        """Decode every file for errors, and look at the spectrum of a few lossless ones."""

        if self.ffmpeg is None:
            if self.settings["check_broken"] or self.settings["check_fake"]:
                album.notes.append("Audio not checked: ffmpeg wasn't found")
            return

        broken = []
        lossless = []

        for track in album.audio:
            path = track["path"]
            name = os.path.basename(path)

            try:
                track["probe"] = probe = self.ffmpeg.probe(path)
            except (OSError, subprocess.SubprocessError) as error:
                broken.append("%s (%s)" % (name, error))
                continue

            if not probe.get("codec"):
                broken.append("%s (no sound in it)" % name)
                continue

            if probe["codec"] in LOSSLESS_CODECS or probe["codec"].startswith("pcm_"):
                lossless.append(track)

            if not self.settings["check_broken"]:
                continue

            try:
                error, seconds = self.ffmpeg.decode_all(path)
            except (OSError, subprocess.SubprocessError) as problem:
                broken.append("%s (%s)" % (name, problem))
                continue

            expected = probe.get("seconds") or 0

            if track["info"].get("rate") and track["info"].get("samples"):
                expected = track["info"]["samples"] / track["info"]["rate"]

            if error:
                broken.append("%s (%s)" % (name, error[:80]))
            elif expected and seconds and seconds < expected - self.CUT_OFF_SECONDS:
                broken.append("%s (cut off: plays %s of %s)" % (name, self.minutes(seconds), self.minutes(expected)))

        if broken:
            album.problems.append("Broken: %s" % self.list_some(broken))

        if self.settings["check_fake"] and lossless:
            self.check_fake(album, lossless)

    @staticmethod
    def minutes(seconds):
        return "%d:%02d" % (seconds // 60, seconds % 60)

    def fake_limit(self):
        return 20750 if self.settings["check_320"] else 19750

    def measure(self, track):
        """(cutoff Hz, drop dB) of the sharpest cut in the track, or None."""

        probe = track["probe"]
        seconds = probe.get("seconds") or 0
        rate = probe.get("rate") or 44100

        if seconds < 3 * Spectrum.SEGMENT_SECONDS:
            starts = [0]
        else:
            starts = [seconds * part for part in Spectrum.SEGMENTS]

        samples = array.array("h")

        for start in starts:
            samples.extend(self.ffmpeg.samples(track["path"], start, Spectrum.SEGMENT_SECONDS))

        return self.spectrum.cutoff(samples, rate)

    def check_fake(self, album, lossless):
        count = min(len(lossless), self.MAX_FAKE_CHECKS)
        picked = [lossless[round(index * (len(lossless) - 1) / max(1, count - 1))] for index in range(count)]
        picked = list({id(track): track for track in picked}.values())
        limit = self.fake_limit()
        checked = 0

        for track in picked:
            try:
                result = self.measure(track)
            except (OSError, subprocess.SubprocessError):
                continue

            checked += 1

            if result is not None and result[0] < limit:
                album.fake.append((os.path.basename(track["path"]), result[0]))

        if not checked or not album.fake:
            return

        if len(album.fake) * 2 >= checked:
            cutoffs = sorted(hertz for _name, hertz in album.fake)
            middle = cutoffs[len(cutoffs) // 2]
            album.problems.append(
                "Fake lossless: %d of %d tracks checked stop sharply at %.1f kHz, so they were probably "
                "made from %s. (A real recording with no high sounds can look like this too: listen first "
                "if you're unsure.)" % (len(album.fake), checked, middle / 1000, guess_source(middle)))
        else:
            album.notes.append("%d of %d tracks look made from MP3s, the rest are fine" % (len(album.fake), checked))

    # Renaming #

    def plan_names(self, album):
        """{file: new path inside the album folder} from the tags, and the album folder's
        new name (Artist/Year - Album), or None with the reason in the notes."""

        missing = {}
        tracks = [track["tags"] for track in album.audio]

        for tags in tracks:
            for name in ("title", "tracknumber", "album"):
                if not tags.get(name):
                    missing[name] = missing.get(name, 0) + 1

            if not tags.get("artist") and not tags.get("albumartist"):
                missing["artist"] = missing.get("artist", 0) + 1

            if not year_of(tags.get("originaldate")) and not year_of(tags.get("date")):
                missing["year"] = missing.get("year", 0) + 1

        if missing:
            album.notes.append("Not renamed: %s" % ", ".join(
                "%d track%s without %s" % (count, "" if count == 1 else "s", name)
                for name, count in missing.items()))
            return None

        albums = {tags["album"].strip().casefold() for tags in tracks}

        if len(albums) > 1:
            album.notes.append("Not renamed: the tracks have %d different album names" % len(albums))
            return None

        keys = [track_key(tags) for tags in tracks]

        if len(set(keys)) != len(keys):
            album.notes.append("Not renamed: some tracks have the same track number")
            return None

        album_artists = {tags.get("albumartist", "").strip() for tags in tracks}
        artists = {tags.get("artist", "").strip() for tags in tracks}

        if len(album_artists) == 1 and "" not in album_artists:
            album_artist = album_artists.pop()
        elif len(artists) == 1:
            album_artist = artists.pop()
        else:
            album_artist = "Various Artists"

        years = {year_of(tags.get("originaldate")) or year_of(tags.get("date")) for tags in tracks}
        year = min(years)
        discs = len({key[0] for key in keys})
        folder = os.path.join(clean_name(album_artist), clean_name("%s - %s" % (year, tracks[0]["album"])))
        names = {}

        for track in album.audio:
            tags = track["tags"]
            title = tags["title"]
            artist = tags.get("artist", "").strip()

            if artist and artist.casefold() != album_artist.casefold():
                # Various artists: 05 - Artist - Title
                title = "%s - %s" % (artist, title)

            extension = os.path.splitext(track["path"])[1].lower()
            names[track["path"]] = clean_name("%s - %s" % (track_label(tags, discs), title), 200) + extension

        return folder, names

    # Moving #

    @staticmethod
    def free_path(path):
        """path, or path (2), (3)... if it's taken."""

        if not os.path.lexists(path):
            return path

        stem, extension = os.path.splitext(path)

        if os.path.isdir(path):
            stem, extension = path, ""

        number = 2

        while os.path.lexists("%s (%d)%s" % (stem, number, extension)):
            number += 1

        return "%s (%d)%s" % (stem, number, extension)

    def move_album(self, album, target, names=None):
        """Moves the album's files (not the ones left behind) into target. names gives new
        names for the audio files; other files keep theirs, and their subfolders."""

        os.makedirs(target, exist_ok=True)

        for path in [track["path"] for track in album.audio] + album.other:
            if names and path in names:
                destination = os.path.join(target, names[path])
            else:
                destination = os.path.join(target, os.path.relpath(path, album.folder))

            os.makedirs(os.path.dirname(destination), exist_ok=True)
            destination = self.free_path(destination)
            shutil.move(path, destination)
            album.moved[path] = destination

        if self.settings["delete_left_behind"]:
            for path in album.left_behind:
                try:
                    os.remove(path)
                except OSError:
                    pass

        self.remove_empty_folders(album.folder)

    @staticmethod
    def remove_empty_folders(folder):
        # Deepest first, so a folder is empty once its subfolders are gone
        for current, _folders, _files in os.walk(folder, topdown=False):
            try:
                os.rmdir(current)
            except OSError:
                pass

    def hide_from_navidrome(self, folder):
        """An empty .ndignore makes Navidrome skip the folder, so Better Wishlist doesn't
        think you have what's in it."""

        path = os.path.join(folder, ".ndignore")

        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8"):
                pass

    # Spectrograms #

    def save_spectrograms(self, album):
        """For a fake album: a picture of every lossless track's spectrogram next to it
        ("01 - Song - spectrogram.png"), with the cut-off marked, to see it for yourself."""

        if not (album.rejected and album.fake and self.ffmpeg and self.settings["fake_spectrograms"]):
            return

        found = dict(album.fake)
        saved, failed = 0, None

        for track in album.audio:
            codec = track["probe"].get("codec") or ""

            if codec not in LOSSLESS_CODECS and not codec.startswith("pcm_"):
                continue

            name = os.path.basename(track["path"])
            hertz = found.get(name)

            try:
                if name not in found:
                    result = self.measure(track)
                    hertz = result[0] if result and result[0] < self.fake_limit() else None

                path = album.moved.get(track["path"], track["path"])
                picture = self.free_path(os.path.splitext(path)[0] + " - spectrogram.png")
                error = self.ffmpeg.spectrogram(path, picture, rate=track["probe"].get("rate") or 44100,
                                                cutoff=hertz, label=spectrogram_label(hertz))
            except (OSError, subprocess.SubprocessError) as exception:
                error = str(exception)

            if error:
                failed = failed or error
            else:
                saved += 1

        if saved:
            album.notes.append("Spectrogram%s of %s saved next to %s, with the cut-off marked" % (
                "s" if saved > 1 else "", "the track" if saved == 1 else "all %d tracks" % saved,
                "it" if saved == 1 else "them"))

        if failed:
            album.notes.append("Couldn't draw a spectrogram: %s" % failed)

    def telegram_picture(self, album):
        """A spectrogram of one random track (a fake one, if any) for Telegram, in the
        plugin's own folder: it's only saved next to the track if you ask."""

        folder = self.settings.get("_picture_folder")

        if not (folder and album.audio and self.ffmpeg and self.settings["telegram"]
                and self.settings["telegram_spectrogram"]):
            return

        found = dict(album.fake)
        fakes = [track for track in album.audio if os.path.basename(track["path"]) in found]
        track = random.choice(fakes or album.audio)
        name = os.path.basename(track["path"])
        codec = track["probe"].get("codec") or ""
        lossless = codec in LOSSLESS_CODECS or codec.startswith("pcm_")
        hertz, label = found.get(name), None

        try:
            if lossless:
                if name not in found:
                    result = self.measure(track)
                    hertz = result[0] if result and result[0] < self.fake_limit() else None

                label = spectrogram_label(hertz)

            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, uuid.uuid4().hex[:12] + ".png")
            error = self.ffmpeg.spectrogram(album.moved.get(track["path"], track["path"]), path,
                                            rate=track["probe"].get("rate") or 44100, cutoff=hertz, label=label)
        except (OSError, subprocess.SubprocessError) as exception:
            error = str(exception)

        if error is None:
            album.picture = {"path": path, "track": album.moved.get(track["path"], track["path"]), "label": label}

    # All of it #

    def check(self, folder):
        album = self.scan(folder)

        if not album.audio:
            return album

        self.read_all_tags(album)
        self.check_missing_tracks(album)
        self.check_audio(album)
        plan = self.plan_names(album) if self.settings["rename"] else None
        settings = self.settings

        try:
            if album.rejected:
                root = settings["rejected_folder"].strip()

                if settings["move_rejected"] and root:
                    os.makedirs(root, exist_ok=True)

                    if settings["hide_rejected"]:
                        self.hide_from_navidrome(root)

                    album.destination = self.free_path(os.path.join(root, os.path.basename(folder)))
                    self.move_album(album, album.destination)

            else:
                root = settings["good_folder"].strip()

                if settings["move_good"] and root:
                    if plan:
                        target, names = plan
                        album.destination = self.free_path(os.path.join(root, target))
                        album.renamed = True
                    else:
                        names = None
                        album.destination = self.free_path(os.path.join(root, os.path.basename(folder)))

                    self.move_album(album, album.destination, names)

        except OSError as error:
            album.notes.append("Couldn't move it: %s" % error)
            album.destination = None
            album.renamed = False

        self.save_spectrograms(album)
        self.telegram_picture(album)
        return album


# Plugin #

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

    TICK_SECONDS = 5
    SETTINGS_WIDTH = 900
    SETTINGS_HEIGHT = 900
    SETTLE_SECONDS = 20             # wait after the last file, in case more are coming
    BUSY_CHECK_SECONDS = 60
    MAX_WAIT_SECONDS = 24 * 3600    # give up waiting for an album still downloading
    MAX_REMEMBERED = 200            # rejected albums kept for the Telegram button
    PICTURE_DAYS = 14               # spectrograms sent to Telegram can be saved for this long
    STATE_NAME = "download_checker.json"
    UNFINISHED_IGNORED = ("Finished", "Filtered")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.size_hook = None
        self.settings = {
            "check_broken": True,
            "check_fake": True,
            "check_320": False,
            "telegram_spectrogram": True,
            "fake_spectrograms": False,
            "check_missing": True,
            "move_good": True,
            "good_folder": "/shared/To be Sorted",
            "rename": True,
            "move_rejected": True,
            "rejected_folder": "/shared/To be Sorted/Rejected",
            "hide_rejected": True,
            "leave_behind": ["*.nfo", "*.url", "*.lnk", "*.m3u", "*.m3u8", "*.sfv", "*.md5", "*.ffp",
                             "*.torrent", "Thumbs.db", "desktop.ini", ".DS_Store"],
            "delete_left_behind": False,
            "telegram": True,
            "ffmpeg": "",
        }
        self.metasettings = {
            "check_broken": {
                "description": "Find broken or cut-off files (needs ffmpeg)",
                "type": "bool"
            },
            "check_fake": {
                "description": "Find fake lossless files: FLACs made from MP3s (needs ffmpeg)",
                "type": "bool"
            },
            "check_320": {
                "description": "Also count a sharp cut at 20 kHz as fake. This catches FLACs made from 320 kbps "
                               "MP3s, but some real old CDs look like that too.",
                "type": "bool"
            },
            "telegram_spectrogram": {
                "description": "With each result on Telegram, send a spectrogram of one random track (a fake one "
                               "if there are any), with a button to save it next to the track",
                "type": "bool"
            },
            "fake_spectrograms": {
                "description": "Also save a spectrogram of every track of a fake album next to it, straight away "
                               "(\"01 - Song - spectrogram.png\")",
                "type": "bool"
            },
            "check_missing": {
                "description": "Find missing tracks (from the track numbers, e.g. 1, 2, 4 means 3 is missing)",
                "type": "bool"
            },
            "move_good": {
                "description": "Move good albums to the folder below",
                "type": "bool"
            },
            "good_folder": {
                "description": "Folder for good albums:",
                "type": "file",
                "chooser": "folder"
            },
            "rename": {
                "description": "Rename good albums to Artist/Year - Album/01 - Title, when their tags are "
                               "complete. Otherwise they keep their names.",
                "type": "bool"
            },
            "move_rejected": {
                "description": "Move rejected albums to the folder below",
                "type": "bool"
            },
            "rejected_folder": {
                "description": "Folder for rejected albums:",
                "type": "file",
                "chooser": "folder"
            },
            "hide_rejected": {
                "description": "Hide the rejected folder from Navidrome (so Better Wishlist doesn't think you "
                               "already have those albums)",
                "type": "bool"
            },
            "leave_behind": {
                "description": "Leave these files behind when moving an album (* means anything, e.g. *.nfo)",
                "type": "list string"
            },
            "delete_left_behind": {
                "description": "Delete the files left behind",
                "type": "bool"
            },
            "telegram": {
                "description": "Tell me the result on Telegram (needs the Telegram Notify plugin)",
                "type": "bool"
            },
            "ffmpeg": {
                "description": "ffmpeg program (leave empty to find it by itself, also in the bin folder of "
                               "Nicotine+'s data folder):",
                "type": "string"
            },
        }
        self.commands = {
            "dc": {
                "callback": self.dc_command,
                "description": "Download Checker: check a downloaded folder now (/dc check <folder>), or show "
                               "the status",
                "parameters": ["<check|status>", "[folder]"]
            }
        }

        self.pending = {}           # album folder -> {"users", "remote", "check_at", "started"}
        self.working = set()        # album folders being checked
        self.jobs = queue.Queue()
        self.worker = None
        self.timer_id = None
        self.state = {"rejected": {}, "pictures": {}}
        self.held_told = {}         # album folder -> unfinished count already told about

    # Start and stop #

    def loaded_notification(self):
        self.load_state()
        self.save_state()           # clears out old pictures
        self.worker = threading.Thread(target=self.work, name="DownloadChecker", daemon=True)
        self.worker.start()
        self.timer_id = events.schedule(delay=self.TICK_SECONDS, callback=self.tick, repeat=True)

        ffmpeg = self.find_ffmpeg()

        if ffmpeg:
            self.log("Download Checker: ready, using ffmpeg at %s.", ffmpeg)
        else:
            self.log("Download Checker: ready, but ffmpeg wasn't found, so only tags and track numbers are "
                     "checked. Put ffmpeg in %s to check the audio too.", self.data_bin_folder())

    def disable(self):
        if self.timer_id is not None:
            events.cancel_scheduled(self.timer_id)
            self.timer_id = None

        self.jobs.put(None)
        self.save_state()
        self.remove_settings_size()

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

    # Saved state #

    @staticmethod
    def data_folder():
        from pynicotine.config import config
        return config.data_folder_path

    def data_bin_folder(self):
        return os.path.join(self.data_folder(), "bin")

    def state_path(self):
        return os.path.join(self.data_folder(), self.STATE_NAME)

    def load_state(self):
        try:
            with open(self.state_path(), encoding="utf-8") as handle:
                state = json.load(handle)

            if isinstance(state, dict) and isinstance(state.get("rejected"), dict):
                self.state = state
        except (OSError, ValueError):
            pass

        self.state.setdefault("pictures", {})

    def save_state(self):
        rejected = self.state["rejected"]

        while len(rejected) > self.MAX_REMEMBERED:
            del rejected[min(rejected, key=lambda key: rejected[key].get("time", 0))]

        pictures = self.state.setdefault("pictures", {})

        for key, picture in list(pictures.items()):
            if len(pictures) > self.MAX_REMEMBERED or time.time() - picture.get("time", 0) > self.PICTURE_DAYS * 86400:
                self.forget_picture(key)

        path = self.state_path()

        try:
            with open(path + ".tmp", "w", encoding="utf-8") as handle:
                json.dump(self.state, handle)

            os.replace(path + ".tmp", path)
        except OSError as error:
            self.log("Download Checker: couldn't save %s: %s", (path, error))

    def picture_folder(self):
        return os.path.join(self.data_folder(), "download_checker_spectrograms")

    def forget_picture(self, key):
        picture = self.state.get("pictures", {}).pop(key, None)

        if picture:
            try:
                os.remove(picture["picture"])
            except OSError:
                pass

    # ffmpeg #

    def find_ffmpeg(self):
        chosen = self.settings["ffmpeg"].strip()

        if chosen:
            return chosen if os.path.isfile(chosen) and os.access(chosen, os.X_OK) else None

        found = shutil.which("ffmpeg")

        if found:
            return found

        for folder in (self.data_bin_folder(), os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")):
            for name in ("ffmpeg", "ffmpeg.exe"):
                path = os.path.join(folder, name)

                if os.path.isfile(path) and os.access(path, os.X_OK):
                    return path

        return None

    # Downloads #

    def download_root(self, user=None):
        downloads = getattr(self.core, "downloads", None)

        try:
            return os.path.normpath(downloads.get_default_download_folder(user))
        except Exception:
            return None

    def album_folder(self, user, real_path):
        """The folder the album was downloaded into: the first folder inside the downloads
        folder (so CD1 and CD2 count as one album), or None for loose files."""

        folder = os.path.dirname(os.path.normpath(real_path))
        root = self.download_root(user)

        if root and (folder + os.sep).startswith(root + os.sep):
            relative = os.path.relpath(folder, root)

            if relative == os.curdir:
                return None

            return os.path.join(root, relative.split(os.sep)[0])

        return folder

    def download_finished_notification(self, user, virtual_path, real_path):
        # Every finished file counts (covers, logs...). Folders without audio are skipped later.
        folder = self.album_folder(user, real_path)

        if folder is None:
            return

        now = time.monotonic()
        album = self.pending.get(folder)

        if album is None:
            album = self.pending[folder] = {"users": set(), "remote": set(), "started": now}

        album["users"].add(user)
        album["remote"].add(virtual_path.rpartition("\\")[0])
        album["check_at"] = now + self.SETTLE_SECONDS

    def transfers_in(self, folder, users):
        downloads = getattr(self.core, "downloads", None)

        if downloads is None:
            return []

        found = []

        for transfer in list(getattr(downloads, "transfers", {}).values()):
            if transfer.username not in users:
                continue

            path = os.path.normpath(transfer.folder_path or "")

            if path == folder or path.startswith(folder + os.sep):
                found.append(transfer)

        return found

    def tick(self):
        self.install_settings_size()        # the settings window only exists once it's needed
        now = time.monotonic()

        for folder, album in list(self.pending.items()):
            if now < album["check_at"] or folder in self.working:
                continue

            transfers = self.transfers_in(folder, album["users"])
            busy = [transfer for transfer in transfers
                    if transfer.status in ("Queued", "Getting status", "Transferring")]

            if busy and now - album["started"] < self.MAX_WAIT_SECONDS:
                album["check_at"] = now + self.BUSY_CHECK_SECONDS
                continue

            del self.pending[folder]
            unfinished = [transfer for transfer in transfers if transfer.status not in self.UNFINISHED_IGNORED]

            if unfinished:
                self.hold(folder, album, unfinished)
                continue

            self.held_told.pop(folder, None)
            self.start_check(folder, album["users"], album["remote"])

    def hold(self, folder, album, unfinished):
        """Some files didn't download. Leave the album alone until they're retried."""

        if self.held_told.get(folder) == len(unfinished):
            return

        self.held_told[folder] = len(unfinished)
        reasons = sorted({str(transfer.status) for transfer in unfinished})
        text = ("⏸ Not checked yet: %s\n%d file%s didn't download (%s). Retry them, and it's checked when they "
                "finish, or check it as it is with /dc check in Nicotine+." % (
                    os.path.basename(folder), len(unfinished), "" if len(unfinished) == 1 else "s", ", ".join(reasons)))
        self.log("Download Checker: %s", text.replace("\n", " "))
        self.tell(text)

    def start_check(self, folder, users=(), remote=()):
        if folder in self.working:
            return False

        self.working.add(folder)
        self.jobs.put((folder, sorted(users), sorted(remote), dict(self.settings,
                                                                     leave_behind=list(self.settings["leave_behind"]),
                                                                     _picture_folder=self.picture_folder()),
                       self.find_ffmpeg()))
        return True

    # Worker thread #

    def work(self):
        while True:
            job = self.jobs.get()

            if job is None:
                return

            folder, users, remote, settings, ffmpeg = job

            try:
                album = Checker(settings, ffmpeg).check(folder)
                error = None
            except Exception as problem:     # keep the thread alive whatever happens
                album, error = None, problem

            events.invoke_main_thread(self.finish_check, folder, users, remote, album, error)

    # Results #

    def finish_check(self, folder, users, remote, album, error):
        self.working.discard(folder)
        name = os.path.basename(folder)

        if error is not None:
            self.log("Download Checker: couldn't check %s: %s", (name, error))
            self.tell("⚠️ Couldn't check %s: %s" % (name, error))
            return

        if not album.audio:
            return

        source = " from %s" % ", ".join(users) if users else ""
        count = "%d track%s" % (len(album.audio), "" if len(album.audio) == 1 else "s")
        formats = "/".join(sorted({os.path.splitext(track["path"])[1][1:].upper() for track in album.audio}))
        where = self.describe_destination(album)
        lines = []

        if album.rejected:
            lines.append("❌ Rejected: %s" % name)
            lines.append("%s · %s%s" % (count, formats, source))
            lines += ["• %s" % problem for problem in album.problems]
        else:
            lines.append("✅ Checked: %s" % self.album_title(album, name))
            lines.append("%s · %s%s" % (count, formats, source))

        lines += ["• %s" % note for note in album.notes]

        if where:
            lines.append(where)

        text = "\n".join(lines)
        self.log("Download Checker: %s", text.replace("\n", " "))
        buttons = None

        if album.rejected:
            key = uuid.uuid4().hex[:12]
            self.state["rejected"][key] = {"wish": self.wish_text(album, name), "users": users, "remote": remote,
                                           "time": time.time()}
            self.save_state()
            buttons = [[{"text": "🔎 Find another copy", "callback_data": "dc:f:" + key}]]

        self.tell(text, buttons)
        self.send_picture(album, name)

    @staticmethod
    def saved_picture_path(track):
        return os.path.splitext(track)[0] + " - spectrogram.png"

    @staticmethod
    def picture_buttons(key, saved):
        if saved:
            return [[{"text": "🗑 Delete it from next to the track", "callback_data": "dc:x:" + key}]]

        return [[{"text": "💾 Save next to the track", "callback_data": "dc:k:" + key}]]

    def send_picture(self, album, name):
        picture = album.picture

        if not picture:
            return

        plugin = self.find_plugin(lambda plugin: hasattr(plugin, "send_photo")) if self.settings["telegram"] else None
        key = uuid.uuid4().hex[:12]
        self.state["pictures"][key] = {"picture": picture["path"], "track": picture["track"], "time": time.time()}
        saved = os.path.exists(self.saved_picture_path(picture["track"]))
        caption = "📊 %s\n%s%s" % (self.album_title(album, name), os.path.basename(picture["track"]),
                                   "\n" + picture["label"] if picture["label"] else "")
        sent = False

        if plugin is not None:
            try:
                sent = plugin.send_photo(picture["path"], caption, "downloads", buttons=self.picture_buttons(key, saved))
            except Exception as error:
                self.log("Download Checker: couldn't send the spectrogram to Telegram Notify: %s", error)

        if sent:
            self.save_state()
        else:
            self.forget_picture(key)

    def answer_picture_button(self, kind, key):
        picture = self.state["pictures"].get(key)

        if picture is None or not os.path.exists(picture["picture"]):
            return "That picture is too old now."

        track = picture["track"]
        saved = self.saved_picture_path(track)
        name = os.path.basename(track)

        if kind == "k":
            if not os.path.exists(track):
                return "%s isn't there any more, so there's nowhere to save it." % name

            try:
                shutil.copyfile(picture["picture"], saved)
            except OSError as error:
                return "Couldn't save it: %s" % error

            self.log("Download Checker: saved a spectrogram next to %s (asked from Telegram).", track)
            return "💾 Saved next to %s" % name, self.picture_buttons(key, True)

        try:
            os.remove(saved)
        except FileNotFoundError:
            pass
        except OSError as error:
            return "Couldn't delete it: %s" % error

        self.log("Download Checker: deleted the spectrogram next to %s (asked from Telegram).", track)
        return "🗑 Deleted it from next to %s" % name, self.picture_buttons(key, False)

    @staticmethod
    def album_title(album, fallback):
        tags = album.audio[0]["tags"] if album.audio else {}
        artist = tags.get("albumartist") or tags.get("artist")
        title = tags.get("album")
        return "%s - %s" % (artist, title) if artist and title else fallback

    def describe_destination(self, album):
        if not album.destination:
            return "Left in your downloads folder."

        parts = album.destination.replace("\\", "/").rstrip("/").split("/")
        short = "/".join(parts[-3:]) if album.renamed else "/".join(parts[-2:])
        return "%s to %s" % ("Renamed and moved" if album.renamed else "Moved", short)

    @staticmethod
    def wish_text(album, fallback):
        tags = album.audio[0]["tags"] if album.audio else {}
        artist = tags.get("albumartist") or tags.get("artist")
        title = tags.get("album")

        if artist and title and artist != "Various Artists":
            return "%s %s" % (artist, title)

        if title:
            return title

        # From the folder name: without [FLAC], (2019) and the like
        text = re.sub(r"[\[(][^\])]*[\])]", " ", fallback)
        text = re.sub(r"[-_.]+", " ", text)
        return re.sub(r"\s+", " ", text).strip() or fallback

    # Telegram #

    def find_plugin(self, test):
        handler = getattr(self.core, "pluginhandler", None)

        for plugin in list(getattr(handler, "enabled_plugins", {}).values()):
            if plugin is not self and test(plugin):
                return plugin

        return None

    def tell(self, text, buttons=None):
        if not self.settings["telegram"]:
            return

        plugin = self.find_plugin(lambda plugin: "telegram" in str(getattr(plugin, "internal_name", "")).lower()
                                  and hasattr(plugin, "notify"))

        if plugin is None:
            return

        try:
            plugin.notify(text, "downloads", buttons=buttons)
        except Exception as error:
            self.log("Download Checker: couldn't tell Telegram Notify: %s", error)

    def answer_download_checker_button(self, value):
        """A button from Telegram Notify: "f:<key>" finds another copy, "k:<key>" saves a
        spectrogram next to its track and "x:<key>" deletes it again. Returns the answer,
        or (answer, new buttons)."""

        kind, _sep, key = str(value).partition(":")

        if kind in ("k", "x"):
            return self.answer_picture_button(kind, key)

        record = self.state["rejected"].get(key)

        if kind != "f" or record is None:
            return "That's too old. Add it to your wishlist in Nicotine+."

        return self.find_another_copy(record)

    def find_another_copy(self, record):
        wish = record["wish"]
        users = record.get("users") or []
        wishlist = self.find_plugin(lambda plugin: hasattr(plugin, "find_another_copy"))

        if wishlist is not None:
            try:
                answer = wishlist.find_another_copy(wish, users[0] if users else "", record.get("remote") or [])
            except Exception as error:
                self.log("Download Checker: Better Wishlist couldn't take it: %s", error)
                answer = None

            if answer:
                return answer

        search = getattr(self.core, "search", None)

        if search is None:
            return "Nicotine+ isn't ready yet, try again in a moment."

        search.add_wish(wish)
        self.log("Download Checker: added \"%s\" to the wishlist (asked from Telegram).", wish)
        return "🔎 Added \"%s\" to your wishlist." % wish

    # Command #

    def dc_command(self, args, **_unused):
        action, _sep, folder = str(args or "").strip().partition(" ")
        action, folder = action.lower(), folder.strip()

        if action == "check" and folder:
            root = self.download_root() or ""
            path = os.path.normpath(folder if os.path.isabs(folder) else os.path.join(root, folder))

            if not os.path.isdir(path):
                self.output("Download Checker: there's no folder %s." % path)
                return

            self.pending.pop(path, None)

            if self.start_check(path):
                self.output("Download Checker: checking %s. The result shows in the log (and on Telegram)." % path)
            else:
                self.output("Download Checker: %s is already being checked." % path)
            return

        ffmpeg = self.find_ffmpeg()
        self.output("Download Checker: ffmpeg %s. %d album%s waiting to finish, %d being checked. Use /dc check "
                    "<folder> to check a folder in your downloads now." % (
                        "at " + ffmpeg if ffmpeg else "not found (audio isn't checked)", len(self.pending),
                        "" if len(self.pending) == 1 else "s", len(self.working)))
