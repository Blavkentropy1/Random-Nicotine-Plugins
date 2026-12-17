# Telegram Notify for Nicotine+

Get a Telegram message when:

- **Downloads finish.** One message per folder, not one per file:
  `✅ Downloaded: Artist - Album (2024) [FLAC]` · `12 files · 480.0 MB · from someuser`
- **Downloads fail and won't be tried again,** e.g. the file isn't shared any more, you're banned, or there's a disk problem. Folders that only partly finished say which failed and why, and get a **🔄 Retry failed files** button.
- **Nicotine+ loses its Soulseek connection** for more than 5 minutes (you choose how long), and again when it's back.
- **A wishlist search finds something new.** You see the best few results, each with a **⬇️ download button**:

  ```
  🔎 Wishlist find: artist album
  5 new results from 3 users. Best:
  1. someuser: Artist - Album (FLAC) (10 files, FLAC, 300.0 MB, free slot)
  2. other: Album (10 files, MP3 320, 80.0 MB, free slot)
  ```

  If there are more, tap **Next 3 ▶** to see the next ones in the same message (and **◀ Previous** to go back). Up to the best 30 are kept.

Works in a **private chat** with your bot, or in a **group**, including groups with **topics**, so downloads and wishlist finds can go to separate topics.

## Setup

1. In Telegram, talk to **@BotFather**, send `/newbot` and follow the steps. Copy the token it gives you.
   Use a bot **just for Nicotine+**. If another program also reads that bot's messages, the download buttons won't work, and the log says so.
2. Copy this folder into your Nicotine+ plugins folder (`~/.local/share/nicotine/plugins/`), then turn on **Telegram Notify** in *Preferences → Plugins*.
3. Paste the token into the plugin's settings. It's shown as dots. Click the eye icon to see it.
4. In Telegram, send `/here` to your bot, either in a private chat or in the group and topic where you want the messages. The Chat ID fills itself in, and the bot replies "✅ Nicotine+ connected".
5. Press **Send Test Message** at the bottom of the plugin's settings. It uses what's typed in the boxes, so you can test before pressing OK, and shows the result next to the button, e.g. "✅ Sent" or "❌ Not sent: Telegram said 401 Unauthorized" for a wrong token. Typing `/tg test` in any Nicotine+ chat does the same.
6. **Check Nicotine+ can read your chat:** tap **Tap to check replies** on the test message. You get a "✅ Nicotine+ can read this chat" pop-up and a "✅ Got your tap" reply. Or send `/ping` in the chat or topic, and the bot answers "🏓 Nicotine+ is listening". If nothing comes back, the download buttons won't work either: check the Nicotine+ log, and make sure no other program uses the same bot.

### Groups and topics

- Add the bot to your group. It doesn't need to be an admin.
- Send `/here` in a topic to get everything in that topic, or send:
  - `/setdownloads` in one topic for download messages;
  - `/setwishlist` in another for wishlist finds.
- `/here` in the main (General) topic sends everything to the main chat.
- Once a chat is set, other chats can't change it. To move to another chat, empty the **Chat ID** setting and send `/here` from the new one.

## Commands in Telegram

Type `/` in the chat to see them in Telegram's menu, with the setup ones at the bottom. They answer in the topic you send them from, and only in your chat.

| Command | What it shows |
|---|---|
| `/status` | Whether Nicotine+ is connected to Soulseek, downloads and uploads (active, speed, queued, failed) and wishlist size. |
| `/online` | Connects Nicotine+ to Soulseek, and tells you when it has (or if it still hasn't after 2 minutes). If you're Away, it turns Away off. With the [Office Hours](../Office-Hours-for-Nicotine/) plugin, this brings you back during office hours, and you stay online until they end. |
| `/offline` | Disconnects Nicotine+ from Soulseek. Downloads and uploads stop until you send `/online`. The bot keeps working, because it doesn't need Soulseek. |
| `/downloads` | What's downloading now, per folder, with progress and speed. Also how many files are waiting and how many failed. |
| `/uploads` | Who's downloading from you, with speeds, and how many files are queued. |
| `/stats` | Nicotine+'s transfer statistics: downloads and uploads started, finished and how much, since Nicotine+ started and in total. |
| `/wishlist` | How many wishlist items you have, and the last 5 finds, with download buttons for any not downloaded yet. |
| `/search artist album` | Searches Soulseek like the search box in Nicotine+, then sends the best results about 45 seconds later, with download buttons and **Next ▶** for more. The search also opens as a tab in Nicotine+. Searches from Telegram are at least 20 seconds apart, because Soulseek disconnects people who search too often. |
| `/search bible __pdf` | Words starting with `__` pick the file types for this search instead of your default filter: `__pdf` = only PDF files, `__pdf __epub` = PDF or EPUB, `__!mp3` = anything but MP3, `__all` = no filters. Your default bitrate filter is skipped too, as other files have none. The `__` words aren't sent to Soulseek. |
| `/wishlist add artist album` | Adds it to your wishlist and searches for it straight away, so you don't wait for its turn. Results from that search aren't sent again by the wishlist later. |
| `/wishlist remove` | Shows your wishlist, 8 items a page, with a 🗑 button for each. Tapping one asks "Remove … from your wishlist?" first. Add words to show only matching items, e.g. `/wishlist remove abba`. If the words are an item's exact name, it asks about that one straight away. |
| `/help` | Lists the commands: everyday ones first, the wishlist ones, then setup. |
| `/ping` | Checks that Nicotine+ can read the chat. |
| `/here`, `/setdownloads`, `/setwishlist` | Choose where messages go (see above). |

## Downloading wishlist finds from your phone

- Tap **⬇️ 1**, **⬇️ 2**… under a wishlist message, or reply to it with the number.
- Nicotine+ downloads the **whole folder**, the same as *Download Folder* in search results, so you get the full album and not only the files that matched.
- Big folders ask first: a find with **50 files or more** (e.g. a discography) gets a "⚠️ Download all 106 files of … ?" message with **⬇️ Download all** and **✖️ Cancel** buttons, so one tap can't start it by mistake. Change the number in the settings.
- Nicotine+ itself asks "Download 106 files?" in its own window for folders over 100 files. For downloads started from Telegram the plugin answers that window for you, so nothing waits for a click in Nicotine+. If a folder turns out bigger than the find showed (only its FLAC files were counted, and it also has scans), you're asked in Telegram instead.
- Finds that aren't music (e.g. books or PDFs) also get **📂 1**, **📂 2**… buttons. Tapping one sends the files in that folder (only the ones that passed your filter), 10 a page, with their sizes. Tap **⬇️ 3** to download just that file into your download folder, or **⬇️ All** for the whole folder. Music finds don't get them: the folder name and format say enough.
- Buttons work for **14 days**, also after Nicotine+ restarts. Pressing the same one twice downloads it once.
- Only the chat in the settings can use them. In a group, that means anyone in the group.
- To switch it off, untick **Download buttons under wishlist finds**.

The wishlist item stays on your wishlist. Remove it in Nicotine+ when you have what you want.

## Settings

| Setting | What it does |
|---|---|
| Bot token | From @BotFather. |
| Chat ID | Where messages go. Fills itself in when you send `/here`. |
| Topic for download messages | For groups with topics. Fills itself in with `/setdownloads` (or `/here`). Empty = the main chat. |
| Topic for wishlist finds | Fills itself in with `/setwishlist` (or `/here`). Empty = the main chat. |
| Tell me when downloads finish | One message per folder. Default on. |
| Tell me when downloads fail and won't be tried again | Default on. |
| Also tell me about failures Nicotine+ tries again by itself | When the other user goes offline or the connection drops. Nicotine+ retries those, so they're off by default. |
| Tell me when a wishlist search finds something new | Each result (one user's folder) is told about **once**, even a poor one, and that's remembered after a restart. Default on. |
| Results to show in each search and wishlist message | Default 3, up to 8. **Next ▶** shows the next ones, up to the best 30. Free slots first, then lossless, then higher bitrate, more files and faster users. |
| Only tell me about results that pass my default search filters | Default on. Uses your default search filters from *Preferences → Searches* for wishlist finds and `/search`, e.g. file type `flac` means only FLAC files count, and finds with no FLAC files are skipped quietly (but remembered, so they don't come back). Words to include and exclude, file type, bitrate and free slot are used. Size, length and country aren't. |
| Download buttons under wishlist finds | Default on. |
| Add 📂 buttons for finds that aren't music | Default on. Shows the files in a folder, to download single ones. Only on finds with no music files. |
| Ask "Download all … files?" first when a find has this many files or more | Default 50. `0` = never ask. Works for the buttons and for replying with a number. |
| Ask whether to remove it from the wishlist | Default on. After you download a wishlist find from Telegram, the bot asks "Remove … from your wishlist?" with **🗑 Remove** and **Keep** buttons. |
| Let /online and /offline connect and disconnect | Default on. Untick it to stop `/online` and `/offline` doing anything. Only your chat can use them. |
| Disconnected for this many minutes | Default 5. `0` = no connection alerts. Disconnecting yourself never sends one. The alert comes from Nicotine+, so it can only be sent while your internet works. |
| Quiet hours start / end | E.g. `23:00` and `07:00`. Empty = off (the default). During quiet hours nothing is sent. Afterwards you get one summary that makes a sound ("🌅 Quiet hours are over. While it was quiet: 3 download messages, 1 wishlist find"), then the messages themselves, silently, with their buttons working. Answers to your commands and `/search` are never held back. Kept messages are saved, so a restart overnight loses nothing. |

## With Better Wishlist

The [Better Wishlist](../Better-Wishlist-for-Nicotine/) plugin sends its messages through this one, to the wishlist topic. When it finds something close to an item in your library, its question has **✅ Yes, I have it** and **❌ No, keep looking** buttons. Tapping one answers Better Wishlist, and the buttons are replaced by its answer.

## With Download Checker

[Download Checker](../Download-Checker-for-Nicotine/) sends each album's result through this one, to the downloads topic, followed by a **spectrogram picture** of one of its tracks. Buttons on the picture (save it next to the track, delete it again) answer Download Checker, and the picture's caption says what was done. Pictures wait for the end of quiet hours like messages do.

## Notes

- **When a wishlist message arrives:** Nicotine+ searches one wishlist item every few minutes (the Soulseek server sets the wait), and this plugin collects results for a minute before sending one message.
- **The database:** `telegram_notify.db` in the Nicotine+ data folder (`~/.local/share/nicotine/`) keeps which results you've been told about and the download buttons. Results for items you've removed from your wishlist are forgotten.
- **The token** is never written to the log.
- **Dropped connections:** the plugin keeps a connection to Telegram open to hear your commands and buttons, and a VPN or Telegram itself sometimes cuts it. It reconnects after 2 seconds (then 5, 15, then every 30) without a word in the log. Only if Telegram can't be reached for 2 minutes does the log say so, once, and again when it's back. Messages that can't go out are sent again for about 2 minutes before the log says one couldn't be sent.
- **Chat command:** `/tg test` sends a test message (to both topics if they differ), and `/tg status` shows whether it's connected.

## Tests

```
python3 tests/test_telegram_notify.py
```

They use a stand-in for Nicotine+ and a local fake Telegram server, so they send nothing to Telegram.

## Licence

GPL-3.0-or-later, see `LICENSE`.
