# Download Checker for Nicotine+

Checks every album you download as soon as all its files have finished, then files it away:

- **Good albums** are renamed from their tags and moved, e.g. to Navidrome's *To be Sorted* folder:
  `Artist/Year - Album/01 - Title.flac`
- **Rejected albums** (fake FLAC, broken files, missing tracks) go to a *Rejected* folder, and Telegram tells you why, with a **🔎 Find another copy** button.
- **A spectrogram on Telegram** of one random track (a fake one, if any) comes with each result, with the cut-off marked like Fakin' The Funk. Tap **💾 Save next to the track** to keep it with the file.

## What it checks

| Check | How |
|---|---|
| Fake lossless files | FLACs (and other lossless files) made from MP3s. MP3 and AAC encoders cut off the high sounds sharply, around 16 kHz at 128 kbps and 20 kHz at 320 kbps. Real recordings fade out gradually instead. Up to 6 tracks spread over the album are looked at; if at least half of them have a sharp cut, the album is rejected. Short clicks that reach the top don't hide a cut: each band's level is the middle one of the pieces looked at. |
| Broken or cut-off files | Every audio file is decoded in full. Errors, or a file that stops early (e.g. a FLAC that plays 2:10 of 3:21), reject the album. |
| Missing tracks | From the track numbers: 1, 2, 4 means 3 is missing. Track totals (3/10) count too. Vinyl numbers (A1, B2) and albums without track numbers aren't checked. |
| Tags | Every track needs a title, track number, album, artist and year to be renamed. If any are missing, the album is still moved, with its original names, and the message says which tags are missing. |

The two audio checks need **ffmpeg** (see below). Without it, only the tags and track numbers are checked.

**When it runs:** a few seconds after the last file of an album finishes. CD1 and CD2 folders count as one album. If some files failed (e.g. the user logged off), the album is left alone and Telegram says so. Retry them and it's checked when they finish. Single files downloaded straight into your downloads folder aren't checked.

## Renaming

| Album | Becomes |
|---|---|
| One artist | `Darkthrone/1994 - Transilvanian Hunger/01 - Transilvanian Hunger.flac` |
| Several discs | `…/1-01 - Title.flac`, `…/2-01 - Title.flac` |
| Vinyl track numbers | `…/A1 - Title.flac` |
| Various artists | `Various Artists/2020 - Split/05 - Band - Title.flac` |

- The folder uses the **album artist**, and the **original year** if the tags have one (otherwise the release year).
- Characters that don't work in file names are replaced, e.g. `1065: Aika` becomes `1065- Aika`.
- Cover art, `.cue`, `.log` and other files move along with the album, keeping their names and subfolders (e.g. `Scans/`). Files on the **Leave these files behind** list (e.g. `*.nfo`) stay in the download folder, or are deleted if you choose so.
- If the album folder already exists, the new one gets ` (2)` added.

Rejected albums keep their original folder and file names.

## Telegram

With [Telegram Notify](../Telegram-Notify-for-Nicotine/) turned on, each result comes to your downloads topic:

```
✅ Checked: Darkthrone - Transilvanian Hunger
8 tracks · FLAC from someone
Renamed and moved to Darkthrone/1994 - Transilvanian Hunger
```

```
❌ Rejected: Darkthrone - Transilvanian Hunger [FLAC]
8 tracks · FLAC from someone
• Fake lossless: 6 of 6 tracks checked stop sharply at 16.5 kHz, so they were probably made from a 128 kbps (or lower) MP3/AAC.
Moved to Rejected/Darkthrone - Transilvanian Hunger [FLAC]
[🔎 Find another copy]
```

Then a spectrogram of one random track (a fake one, if any):

```
[picture: the spectrogram, with a cyan line along the cut]
📊 Darkthrone - Transilvanian Hunger
03 - Transilvanian Hunger.flac
Cut-off 16.5 kHz  -  looks made from a 128 kbps (or lower) MP3/AAC
[💾 Save next to the track]
```

**Save next to the track** copies it to `03 - Transilvanian Hunger - spectrogram.png` beside the file (in the Rejected or sorted folder, wherever the track went), and the button turns into **🗑 Delete it from next to the track**, to take it away again. Nothing is saved unless you ask. The pictures sent are kept in the Nicotine+ data folder (`download_checker_spectrograms`) for 14 days so the buttons keep working, then cleared away.

Frequency goes up the side, time across. A flat "ceiling" with nothing above it is an MP3's cut; real recordings fade out gradually and reach higher. The label needs a font on the system (DejaVu, Noto, Liberation…); without one, only the line is drawn. Lossy tracks (MP3 etc.) get the picture without a line.

**Find another copy** hands the album to [Better Wishlist](../Better-Wishlist-for-Nicotine/): it goes back on your wishlist, and the copy that was turned down is skipped. Without Better Wishlist, it's added to Nicotine+'s wishlist.

The **Rejected** folder gets an empty `.ndignore` file, so Navidrome skips it. Otherwise Better Wishlist would find the rejected copy in Navidrome and think you already have it.

## ffmpeg

The plugin looks for ffmpeg in this order:

1. The **ffmpeg program** setting, if you fill it in.
2. ffmpeg installed on the system (on the `PATH`).
3. A `bin` folder in Nicotine+'s data folder, e.g. `/data/bin/ffmpeg` in Docker.
4. A `bin` folder inside this plugin's folder.

**In Docker** (when the image has no ffmpeg), put a static build in the data folder you already mount. No change to your compose file is needed. On the server:

```sh
mkdir -p ~/Applications/Nicotine/data/bin && cd /tmp
curl -LO https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz   # arm64: ffmpeg-release-arm64-static.tar.xz
tar xf ffmpeg-release-amd64-static.tar.xz
cp ffmpeg-*-static/ffmpeg ~/Applications/Nicotine/data/bin/
```

Change `~/Applications/Nicotine/data` to the folder you mount as `/data`. When the plugin starts, the log says which ffmpeg it uses.

## Settings

| Setting | What it does |
|---|---|
| Find broken or cut-off files | Decodes every file in full (needs ffmpeg). |
| Find fake lossless files | Looks for the sharp cut MP3s leave (needs ffmpeg). |
| Send a spectrogram on Telegram | Default on. One random track's spectrogram (a fake one, if any) after each result, with a button to save it next to the track. Needs ffmpeg and Telegram Notify. |
| Save spectrograms of every track of fake albums | Default off. Saves a marked picture next to every track of a fake album straight away, without asking. |
| Also count a sharp cut at 20 kHz as fake | Catches FLACs made from 320 kbps MP3s. Off by default, since some real CDs from the 80s and 90s look like that too. |
| Find missing tracks | From the track numbers. |
| Move good albums / Folder for good albums | Where good albums go. Default `/shared/To be Sorted`. |
| Rename good albums | `Artist/Year - Album/01 - Title`, when the tags are complete. |
| Move rejected albums / Folder for rejected albums | Default `/shared/To be Sorted/Rejected`. |
| Hide the rejected folder from Navidrome | Adds the `.ndignore` file described above. |
| Leave these files behind | File names to leave in the download folder. `*` means anything: `*.nfo` is every .nfo file. |
| Delete the files left behind | Deletes them instead, and the download folder once it's empty. |
| Tell me the result on Telegram | Needs Telegram Notify. |
| ffmpeg program | Leave empty to find it by itself. |

If a folder doesn't exist, it's created. If moving fails (e.g. no permission), the album stays in your downloads and the message says why.

## Commands

| Command | What it does |
|---|---|
| `/dc check <folder>` | Checks a folder now, e.g. one downloaded before the plugin was on. A name is looked for in your downloads folder; a full path works too. It's moved like any other album. |
| `/dc status` | Shows the ffmpeg in use and how many albums are waiting. |

## Tests

```sh
python3 tests/test_download_checker.py
```

The audio tests make small albums with ffmpeg and lame in a temporary folder and are skipped if those aren't installed.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
