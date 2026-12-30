# K1CN: K1C notifier

Push notifications to your phone when a Creality K1C pauses (e.g. a
colour-swap pause), runs out of filament, has an error, finishes or is stopped:
through [ntfy](https://ntfy.sh), and through Apple push to the TDX app, which
also shows the running print as a Live Activity on the Lock Screen.

It connects to the printer's own local WebSocket on port 9999, the same one the
printer's web page uses, so the printer needs no root and nothing goes through
Creality Cloud.

## Phone
**TDX:** Printer > gear > Notifier address `http://<unraid-ip>:8099`, turn on
alerts, then **Send test alert**. Each iPhone registers itself; its push token is
kept in `devices.json` in the data folder.

**ntfy (optional):** install **ntfy** from the App Store, tap **+**, enter your
topic (the `NTFY_TOPIC` you choose), keep the server as `ntfy.sh`, and subscribe.
Leave `NTFY_TOPIC` empty to use TDX only.

## Apple push key (for TDX)
1. developer.apple.com > Certificates, IDs & Profiles > **Keys**: use an
   existing APNs key (one key works for every app in the team) or create one
   with **Apple Push Notifications service** ticked.
2. Copy `AuthKey_XXXXXXXXXX.p8` into the data folder
   (`/mnt/user/appdata/k1cn`). The key ID comes from the file name.
3. Set `APNS_TEAM_ID` to your team ID.
4. Restart the stack; the log says `Apple push on: key ..., team ...`.

TestFlight and App Store builds use Apple's production push server, builds run
from Xcode use the sandbox; TDX tells the notifier which, so one key covers both.

## Unraid (Compose Manager plugin)
The image is built by GitHub Actions and published as
`ghcr.io/dannxevans/k1cn:latest`, so Unraid only has to pull it.

1. **Docker** tab > **Compose** section > **Add New Stack**, name it `k1cn`.
2. Stack cog > **Edit Stack** > **Compose File**, paste:

   ```yaml
   services:
     k1c-notify:
       image: ghcr.io/dannxevans/k1cn:latest
       container_name: k1c-notify
       restart: unless-stopped
       env_file: .env
       ports:
         - "8099:8099"
       volumes:
         - /mnt/user/appdata/k1cn:/data
       logging:
         options:
           max-size: "1m"
           max-file: "2"
   ```

3. Stack cog > **Edit Stack** > **ENV File**, paste the contents of
   `.env.example` and fill in `PRINTER_HOST`, `APNS_TEAM_ID` and (if you use
   ntfy) `NTFY_TOPIC`.
4. **Compose Up**. With ntfy, your phone gets "K1C notifier running" within a
   few seconds (TDX doesn't; use its test button).
5. Check the log (container icon > Logs, or `docker logs -f k1c-notify`): you
   should see `connected to ws://<printer>:9999` and `printer status: idle`.

## Test
Start any print and press **Pause** on the printer screen: you should get
"K1C paused". With `LOG_FRAMES=1` the log shows every status
change the printer reports. Once it works, set `LOG_FRAMES=0` and Compose Up again.

## Alerts page
Open `http://<unraid-ip>:8099` in a browser on the home network to see how the
print is getting on and the printer's temperatures over the last ten minutes, turn each
alert on or off, choose which are urgent (they break through a Focus), set how
sure Creality AI must be, and add alerts of your own: progress, layer, time left,
a long pause, chamber temperature, bed cooled after a print. Changes apply at once and are kept in `alerts.json`
in the data folder. What is changed there wins over `NOTIFY_ON`, `AI_WATCH`,
`AI_WARN_AT` and `AI_SURE_AT` below; the rest still follows them. The page has no
login, so don't open the port to the internet. The case fan's settings, Auto AI Management and Paused prints are the only
ones there that change anything on the printer. TDX has the same settings under
Settings > Notifications.

## Settings (.env)
| Setting | What it does |
|---|---|
| `PRINTER_HOST` | Printer IP address (reserve it in your router) |
| `NTFY_TOPIC` | Your private ntfy topic; anyone who knows it can read it, so make it random |
| `NTFY_SERVER` | `https://ntfy.sh`, or your own ntfy server |
| `NOTIFY_ON` | `paused, runout, error, completed, stopped, started, resumed` |
| `SEND_STARTUP` | `1` sends a test alert whenever the container starts |
| `LOG_FRAMES` | `1` logs every printer status change (test mode) |
| `PRINTER_NAME` | Name used in alert titles and the Live Activity |
| `APNS_TEAM_ID` | Apple team ID, for push to TDX |
| `APNS_KEY_ID` | Only if the `.p8` was renamed; otherwise read from `AuthKey_<id>.p8` |
| `APNS_KEY_FILE` | Path of the `.p8` if it isn't in the data folder |
| `APNS_TOPIC` | TDX's bundle ID, `uk.redwhitesky.tdx` |
| `LISTEN_PORT` | Port TDX talks to, `8099` |
| `AI_WATCH` | `1` reads Creality AI's log while printing for early warnings; `0` turns that off |
| `AI_WARN_AT` | Creality AI's score (0 to 1) that counts towards an early warning, `0.60`; it takes two within ten minutes |
| `AI_SURE_AT` | Its score for the stronger warning, `0.65` |

## Live Activity
When a print starts, every iPhone with TDX registered gets a Live Activity
showing progress, layer and finish time. It updates on any status change
(pause, runout, error) straight away and otherwise every minute, and ends
when the print finishes, stops or fails. Needs iOS 17.2 or later.

## Creality AI
With Creality AI's spaghetti and first-layer checks on, the printer pauses a
print it thinks has failed (codes 101, 103 and 104) and warns without pausing
for others (500 and up). These aren't printer errors: the alert says what the
AI saw and asks you to check the camera in TDX, then Resume or Stop. They come
under `paused` (the pauses) and `error` (the warnings) in `NOTIFY_ON`.

The AI only pauses when it's about 80 % sure, but it starts suspecting a failing
print well before that. While a print runs, the notifier reads the new lines of
the AI's own log (`solusp.log`, through Moonraker on port 7125) once a minute
and sends at most two early warnings a print: one when it scores 60 % or more
twice within ten minutes, and a stronger one from 65 %. Lower scores and a lone
high one are ignored, as good prints have those too.

To try it without a printer: `python tools/fake_printer.py`, then
`python tools/run_local.py <simulator UDID>`, and open http://127.0.0.1:7125/.

## Auto AI Management
Between the hours you set, a print Creality AI is sure has failed is stopped, and an alert says how sure it was. It's off
until you turn it on, on the alerts page or in TDX; it starts as 22:00 to 07:00 and 75 % sure. One score that high is
enough. If the printer doesn't stop after three tries, an urgent alert says so.

Print management on TDX's Printer page can set the running print to Off or Stop, whatever the switch says. The hours and
how sure the AI must be are the same for every print, and the next print goes back to the switch. It works with early
warnings off too, but Creality AI's own checks have to be on.

The hours are in the time zone of the browser or iPhone that last set them.

## Paused prints
Two switches, on the alerts page and in TDX. Both are off until you turn them on.

**Resume after a sensor blip**: the K1C pauses the moment its filament sensor loses the filament, even for a few
milliseconds. When a print pauses, the notifier reads the end of the printer's log. If the sensor lost the filament and
had it back within a second, it waits 10 seconds, checks again and presses Resume, then sends one quiet alert. The print
stays paused if the filament really ran out, if you, the print file, a layer rule or Creality AI paused it, if it's the
third blip in 10 minutes, or if the log can't be read.

**Nozzle and fan off after 15 min**: once a print has waited that long, whatever paused it, the nozzle heater and
part fan are turned off and an urgent alert says so. The bed stays on so the print doesn't come loose, and the case fan
goes on following the chamber if its switch is on. Changing the filament or the nozzle's temperature starts the 15
minutes again. Resume heats the nozzle back up, and the part fan goes back to its earlier speed.

"K1C paused: swap filament" is sent only when the print file itself asked for the pause.

## Case fan
While PLA or PETG prints, the notifier sets the case fan's speed by how warm the chamber is, and sends an alert if
it's too warm even with the fan at its fastest:

| | Fan | PLA | PETG |
|---|---|---|---|
| Low | 20 % | from 33 °C | from 38 °C |
| Medium | 50 % | from 38 °C | from 44 °C |
| High | 100 % | from 40 °C | from 46 °C |
| Alert | | 42 °C | 48 °C |

The switch, the speeds and the temperatures are on the alerts page and in TDX. The fan speeds up as soon as the chamber
gets to a step and slows down once it's 2 °C below that step. The alert waits until the fan has had five minutes.

It goes by the filament the print really uses, from Moonraker on port 7125; a print with both follows PLA's
temperatures, and one with anything else is left alone. If the print's file puts the fan on full as it starts, it's
turned down to match. After that, if you change the fan yourself it's left alone for the rest of that print. One that's
off after a pause is put back, as the printer may have done that itself. The fan is turned off when the print is over.

## Layer rules
While a print runs, Print management on TDX's Printer page can set rules for it,
which the notifier carries out, so they work with TDX closed:
- **Alert** at a layer: a push to every registered iPhone when that layer starts.
- **Pause** at a layer: pauses the print a second or two after that layer
  starts, and sends an alert. Resume from the printer or TDX.
- **Speed** for a run of layers: sets the print speed (30 % up) at the first
  layer and puts the old speed back after the last.

Rules belong to the print that's running. They're kept in `rules.json` in the
data folder, so they survive a restart, and are cleared when the print ends or
another file starts. TDX reaches them at `GET /rules`, `POST /rules` and
`POST /rules/remove`, signed with a registered device's push token.

### Trying them without the printer
`tools/fake_printer.py` pretends to be the K1C's websocket on port 9999 and runs
a fake print (it obeys pause, resume and speed):
```bash
python tools/fake_printer.py --layers 60 --secs 20
DATA_DIR=./data PRINTER_HOST=127.0.0.1 python notifier.py
```
Point TDX at `127.0.0.1` for the printer and `127.0.0.1:8099` for the notifier.
Tests: `pip install pytest websockets`, then `python -m pytest -q`.

## Building locally instead
```bash
cp .env.example .env   # then edit it
docker compose up -d --build
```

## Updating
Push to `main`; GitHub Actions rebuilds the image. On Unraid: **Compose Pull**,
then **Compose Up**.
