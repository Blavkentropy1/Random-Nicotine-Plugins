# Better Wishlist for Nicotine+

Nicotine+'s wishlist searches one item every few minutes (the Soulseek server sets the wait, usually 12 minutes), going down the list in order. With 100 items, each one is searched about once a day, whatever it is, and nothing happens with what it finds.

Better Wishlist uses the **same wishlist** and the **same searches the server allows**, but:

1. **Searches smarter.** New items are searched first. After a search that finds nothing, an item waits twice as long before the next one (1 hour, 2, 4… up to 7 days). Items you've got, or that are downloading, aren't searched. **Search Next** in the tab puts an item first.
2. **Has rules per item:** format (any, lossless, FLAC, MP3), at least how many audio files (e.g. 6 for whole albums), lowest bitrate for MP3s, words to skip (e.g. `live, karaoke`) and a size range. Items without their own rules use the defaults from the settings.
3. **Downloads clear matches by itself.** A folder is a clear match when every word of the item is in it (Nicotine+'s `-word` and `*word` work too) and it fits the rules. The **whole folder** downloads from the best source: free slot first, then lossless, bitrate, more files and speed. Banned and ignored users (e.g. by Anti-Leecher) are skipped. It also keeps up to 4 more sources. If the files never arrive, the download fails, or it hasn't started after 12 hours (the user is offline or has a long queue), it moves on to the next source. When it has finished, the item leaves the wishlist. At most 10 a day download by themselves.
   Nicotine+ normally asks "Download 106 files?" in its own window for folders of over 100 files, and waits for a click. For folders Better Wishlist starts, it answers that window itself, so big downloads (e.g. a discography) don't sit waiting. Folders you download in Nicotine+ yourself still get the window.

   Rather choose yourself? Untick **Download clear matches by themselves**: each clear match then comes to Telegram with **⬇️ Download** and **⏭️ Not this one** buttons instead.
4. **Skips what you already have,** in your **shares**, your **downloads folder** or **Navidrome**. It checks new items straight away, checks Navidrome again every 12 hours, and checks again before downloading. If the name is **exactly** there, the item is marked as got and removed from the wishlist. If it's **close** (a word spelt a bit differently, or a word missing), it **asks you**, and doesn't download until you answer.
5. **Adds a Wishlist+ tab** with every item, what it found and its rules.

## Setup

1. Copy this folder into your Nicotine+ plugins folder, then turn on **Better Wishlist** in *Preferences → Plugins*.
2. Check the defaults in its settings, especially **Default format** (lossless to start with).
3. For Navidrome, fill in its address and either an **API key** or your **username and password** (see below).

Your current wishlist items are picked up straight away. To start with, every item counts as new, so they're all searched once before the gaps between searches start growing.

## The Wishlist+ tab

- **Add and Search** adds an item to the wishlist and searches it next.
- **Show** picks a list: *Wanted*, *Already have?* (waiting for your answer), *Downloading*, *Got it* or *All*.
- Each item says when it was last searched and how many times, its best find so far, or how far its download has got.
- **Check Library Now** looks for every wanted item in your shares, downloads folder and Navidrome straight away.
- **Test Navidrome** checks that Navidrome answers with the address and login in the settings. The answer (e.g. *✅ Navidrome 0.65.0 answered in 0.1 s*, or *❌ it said 401 Unauthorized*) shows in the summary line and the log.
- Click an item to change what it **searches for** (type in *Search for*, then Enter or **Change**: its rules stay, what it found so far is forgotten, and it's searched again soon), its **rules** (then **Save Rules**), or:
  - **Search Now**: search straight away, as a normal search. The results open in Nicotine+'s *Search Files* tab, and count like a wishlist search's: a clear match downloads by itself, or comes to Telegram.
  - **Search Next**: search it at the wishlist's next turn (the server allows one every few minutes).
  - **Download Best Find**: download its best find now, even with *Download by itself* off.
  - **Check Library**: look for this one in your library now.
  - **I Have It** / **Want It Again**.
  - **Remove**: take it off the wishlist.
- **Select several** with Ctrl-click and Shift-click (Ctrl+A for all). The buttons and the right-click menu then act on all of them. **Apply Rules to N Items** gives them all the same rules, and removing several asks first.
- **Right-click** an item for **Search Now**, **Search Next**, **Download Best Find**, **Edit…**, **I Have It**, **Want It Again** and **Remove**. Right-clicking an item that isn't selected selects only that one.
- **Drag the line** between the list and the item below it to give either more room. The item scrolls when it doesn't fit.
- When something close was found, the item asks **"Do you already have it?"**. **Yes, I Have It** marks it as got. **No, Keep Looking** keeps it wanted, and that find never asks again.

In a chat, `/wl` shows a summary and what's downloading, and `/wl check` checks your library now, `/wl test` tests Navidrome, and `/wl search artist album` searches for that item now.

## Navidrome

Better Wishlist asks Navidrome's Subsonic API whether an album or song is in your library. It searches for the whole item first. If that finds nothing, it searches for its longest words one at a time, so a misspelt word doesn't hide it.

- **Address:** e.g. `http://192.168.1.200:4533`. If Nicotine+ runs in Docker behind a VPN container, use an address the VPN's firewall lets through to your network (with gluetun, `FIREWALL_OUTBOUND_SUBNETS`).
- **API key (Navidrome 0.65 or newer):** with a player API key from Navidrome, fill in only that. A wrong key gets *Invalid API key* in the log. It's sent as `apiKey`, so no username or password is needed.
- **Username and password:** the password itself is never sent, only a salted hash of it, as the Subsonic API expects.
- The API key and password show as `***` in the settings window.
- **Certificate:** for HTTPS with a self-signed certificate on your own network, untick *Check Navidrome's HTTPS certificate*.
- **Timeout:** it waits 10 seconds for an answer (*Give up waiting for Navidrome after*). If Navidrome doesn't answer, it stops asking about the other items waiting, and asks again after 1 minute, then 2, 5, 15, 30 and every hour, until it answers. **Check Library Now** and **Test Navidrome** ask straight away.
- **Test it** with **Test Navidrome** in the Wishlist+ tab, or `/wl test`.

Items with only one word (usually just an artist) are never marked as got by themselves, since having one album isn't having everything.

## Telegram

With the [Telegram Notify](../Telegram-Notify-for-Nicotine/) plugin turned on, you get a message in the wishlist topic when an item:

- starts downloading by itself: `⬇️ Wishlist: downloading artist album`
- has finished: `✅ Wishlist: got artist album`
- is already in your library: `📚 Wishlist: you already have artist album`
- may already be in your library, with **✅ Yes, I have it** and **❌ No, keep looking** buttons. The answer replaces the buttons.
- found a clear match that isn't downloading by itself (*Download by itself* off, or the daily limit reached): `🎵 Wishlist: found artist album`, with **⬇️ Download** and **⏭️ Not this one** buttons. You hear about each folder once. *Not this one* never picks that folder again for the item. Turn these off with *When a clear match isn't downloaded by itself, tell me on Telegram*.

Telegram Notify's own wishlist find messages keep coming as before.

## Settings

| Setting | Default |
|---|---|
| Search new items often, and items that keep finding nothing less often | On. Off = Nicotine+'s own order. |
| Search every item at least every this many days | 7 |
| Download clear matches by themselves | On (each item can say otherwise) |
| When a clear match isn't downloaded by itself, tell me on Telegram, with a Download button | On |
| Download at most this many items by themselves a day | 10 |
| Remove an item from the wishlist once it has downloaded | On |
| Try the next source if a download hasn't started after | 12 hours |
| Default format | Lossless (FLAC, ALAC, WAV…) |
| Default: at least this many audio files | 1 |
| Default: lowest bitrate for MP3 and other lossy files | 256 kbps |
| Default: skip folders with these words | none |
| Skip items already in my downloads folder / shares | On |
| When I already have an item | Remove it from the wishlist (or keep it there, but stop searching) |
| Navidrome address, username, password, API key | empty |
| Check Navidrome's HTTPS certificate | On |
| Give up waiting for Navidrome after | 10 seconds |
| Tell me on Telegram | On |
| Show the Wishlist+ tab | On |

## How it works

- **Order:** Nicotine+'s wishlist timer always searches the last item on the list. Better Wishlist moves the item it picked to the end before the timer runs. It also wraps the method that sends wishlist searches, to see what was searched. Turning the plugin off puts that method back.
- **Results** are collected for 75 seconds after each search.
- **The database** is `better_wishlist.db` in the Nicotine+ data folder. It keeps each item's searches, finds, rules and history. Items you've got stay in it (the *Got it* list) after they leave the wishlist. Adding one to the wishlist again wants it again.

## Tests

```
python3 tests/test_better_wishlist.py
xvfb-run python3 tests/test_better_wishlist.py    # also builds the tab
```

They use stand-ins for Nicotine+ and Navidrome, so they need no Soulseek connection and ask no server. One test uses Nicotine+'s own search class.

## Licence

GPL-3.0-or-later, see `LICENSE`.
