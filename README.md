# Random Nicotine+ Plugins

Plugins for [Nicotine+](https://nicotine-plus.org/) that I use myself. **Supplied as is:** they work for me, but there's no support, no promise of updates, and no warranty. Read each plugin's README before turning it on, especially Download Checker, which moves and renames files.

What's new: see [CHANGELOG.md](CHANGELOG.md).

My anti-leech plugin has its own repo: [Anti-Leecher for Nicotine](https://github.com/Blavkentropy1/Anti-Leecher-for-Nicotine).

## The plugins

| Plugin | What it does |
|---|---|
| [Telegram Notify](Telegram-Notify-for-Nicotine/) | Sends a Telegram message when downloads finish or fail, when the connection drops, and when a wishlist search finds something new. The messages have buttons to download or retry from your phone. Works in a private chat or a group with topics. |
| [Better Wishlist](Better-Wishlist-for-Nicotine/) | A smarter wishlist. It searches new items first and waits longer between searches for items that keep finding nothing. You can set rules per item (format, number of files, bitrate, words to skip). It downloads clear matches by itself, with backup sources, skips what you already have (Navidrome, your shares, your downloads folder), and adds a **Wishlist+** tab. |
| [Download Checker](Download-Checker-for-Nicotine/) | Checks every album once it has finished downloading, looking for fake FLACs made from MP3s, broken or cut-off files and missing tracks. Good albums are renamed from their tags (`Artist/Year - Album/01 - Title.flac`) and moved to a folder you choose. Rejected ones go to a Rejected folder, with a Telegram message saying why. |
| [Office Hours](Office-Hours-for-Nicotine/) | Takes Nicotine+ offline, or sets you to Away, during the hours you choose (e.g. weekdays 8:00 to 17:00), and brings it back afterwards. |

Each plugin works on its own. Used together, they also talk to each other:

- **Telegram Notify** carries the messages and buttons for the others:
  - Better Wishlist's finds and its "do you already have this?" questions
  - Download Checker's results and its **🔎 Find another copy** button
  - Office Hours' `/online` and `/offline` commands
- **Download Checker → Better Wishlist:** when an album is rejected, "Find another copy" puts it back on the wishlist and skips the copy that was turned down.
- **Better Wishlist + Anti-Leecher:** Better Wishlist skips users that Anti-Leecher has banned or ignored.

## Installing

1. Download this repo, or just the plugin folders you want.
2. Copy each plugin folder (e.g. `Telegram-Notify-for-Nicotine`) into your Nicotine+ plugins folder:
   - **Linux:** `~/.local/share/nicotine/plugins/`
   - **Windows:** `%AppData%\nicotine\plugins\`
   - **Docker:** the `plugins` folder inside the data folder you mount (often `/data/plugins`)
3. In Nicotine+, open *Preferences → Plugins*, turn the plugin on, and open its settings.

Keep the folder names as they are, and make sure they have no spaces at the start or end. Nicotine+ can't save the settings of a plugin whose folder name starts with a space.

## Requirements

- Nicotine+ 3.3. That's what I use; older versions may not work.
- **Telegram Notify:** a Telegram bot of your own, made with @BotFather. Its README walks you through it.
- **Better Wishlist:** optionally Navidrome, using an API key or your username and password.
- **Download Checker:** ffmpeg, for the audio checks. Many Docker images don't include it. Its README shows how to drop a static build into the data folder without changing your compose file.

No other Python packages are needed.

## Tests

Each plugin has tests that run without a Soulseek connection:

```sh
python3 Telegram-Notify-for-Nicotine/tests/test_telegram_notify.py
python3 Better-Wishlist-for-Nicotine/tests/test_better_wishlist.py
python3 Download-Checker-for-Nicotine/tests/test_download_checker.py
python3 Office-Hours-for-Nicotine/tests/test_office_hours.py
```

Notes:
- They need Nicotine+ installed, since they import `pynicotine`.
- Better Wishlist's tab tests need a display, e.g. `xvfb-run python3 …`.
- Download Checker's audio tests need ffmpeg and lame, and are skipped without them.

## License

GPL-3.0-or-later, the same as Nicotine+. See the `LICENSE` file in each plugin folder.
