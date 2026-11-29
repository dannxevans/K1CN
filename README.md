# K1CN: K1C notifier

Push notifications to your phone (via [ntfy](https://ntfy.sh)) when a Creality
K1C pauses (e.g. a colour-swap pause), runs out of filament, has an error,
finishes or is stopped.

It connects to the printer's own local WebSocket on port 9999, the same one the
printer's web page uses, so the printer needs no root and nothing goes through
Creality Cloud.

## Phone
1. Install **ntfy** from the App Store and allow notifications.
2. Tap **+**, enter your topic (the `NTFY_TOPIC` you choose), keep the server
   as `ntfy.sh`, and subscribe.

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
       logging:
         options:
           max-size: "1m"
           max-file: "2"
   ```

3. Stack cog > **Edit Stack** > **ENV File**, paste the contents of
   `.env.example` and fill in `PRINTER_HOST` and `NTFY_TOPIC`.
4. **Compose Up**. Your phone gets "K1C notifier running" within a few seconds.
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
| `PRINTER_NAME` | Name used in alert titles |

## Building locally instead
```bash
cp .env.example .env   # then edit it
docker compose up -d --build
```

## Updating
Push to `main`; GitHub Actions rebuilds the image. On Unraid: **Compose Pull**,
then **Compose Up**.
