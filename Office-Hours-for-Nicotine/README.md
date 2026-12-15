# Office Hours for Nicotine+

Takes Nicotine+ off Soulseek during the hours you choose, and brings it back when they end. For example: offline **Monday to Friday, 8:00 to 17:00**, online the rest of the time.

## Setup

1. Copy this folder into your Nicotine+ plugins folder, then turn on **Office Hours** in *Preferences → Plugins*.
2. Open its settings and choose the times and days. The defaults are 08:00 to 17:00, Monday to Friday.

It uses the clock of the computer (or container) Nicotine+ runs on. In Docker, set `TZ`, e.g. `TZ=Australia/Melbourne`.

## What it does

- **When office hours start,** Nicotine+ disconnects from Soulseek. Downloads and uploads stop, and other users see you as offline.
- **When they end,** it connects again.
- **If Nicotine+ starts during office hours,** it goes offline as soon as it has logged in.
- **To come back early,** press *Connect* in Nicotine+, or send `/online` to your bot if you use [Telegram Notify](../Telegram-Notify-for-Nicotine/). Nicotine+ then stays online until office hours end, and goes offline again at the next office hours.
- **If you were already offline** when office hours started (you pressed *Disconnect*), it leaves you offline and doesn't connect you at the end.
- **Times past midnight** work too: 22:00 to 06:00 on Friday means Friday night until Saturday morning.

Type `/officehours` (or `/oh`) in any Nicotine+ chat to see the schedule, and whether Nicotine+ is offline now and until when.

## Settings

| Setting | What it does |
|---|---|
| Go offline at | When office hours start, in 24-hour time, e.g. `08:00`. `8`, `8:00` and `8.30` also work. |
| Come back online at | When they end, e.g. `17:00`. If it's earlier than the start, office hours go past midnight. |
| Monday … Sunday | The days with office hours. Monday to Friday are ticked. |
| During office hours | **Go offline** (the default) disconnects from Soulseek. **Stay online, but show me as Away** keeps downloads and uploads going and only changes what other users see. In Away mode, turning Away off (or `/online`) keeps you online until office hours end. |

If a time can't be read (e.g. `5pm`), there are no office hours and the log says why.

## Turning it off

Turning the plugin off during office hours leaves Nicotine+ as it is. Press *Connect* (or turn off Away) to come back.

## Tests

```
python3 tests/test_office_hours.py
```

They use a stand-in for Nicotine+ and a pretend clock, so they need no Soulseek connection and change nothing.

## Licence

GPL-3.0-or-later, see `LICENSE`.
