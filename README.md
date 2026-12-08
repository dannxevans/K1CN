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
"K1C paused: swap filament". With `LOG_FRAMES=1` the log shows every status
change the printer reports. Once it works, set `LOG_FRAMES=0` and Compose Up again.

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

## Live Activity
When a print starts, every iPhone with TDX registered gets a Live Activity
showing progress, layer and finish time. It updates on any status change
(pause, runout, error) straight away and otherwise every 5 minutes, and ends
when the print finishes, stops or fails. Needs iOS 17.2 or later.

## Building locally instead
```bash
cp .env.example .env   # then edit it
docker compose up -d --build
```

## Updating
Push to `main`; GitHub Actions rebuilds the image. On Unraid: **Compose Pull**,
then **Compose Up**.
