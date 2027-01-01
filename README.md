# nexcrate-tofa-bridge

Lets Tofa send its requests to nexcrate. Tofa sees a Radarr and a Sonarr; nexcrate sees a program using its `/api/v1`.

Unofficial: not affiliated with Tofa or nexcrate.

## Before you install

In nexcrate, create an API key with the scope **request** (add **operate** to remove downloads from Tofa), and switch on
**Settings > System > Bazarr and Lingarr**. The bridge reads file paths there; you do not need Bazarr itself.

Make up a secret for Tofa with `openssl rand -hex 24`. This is `BRIDGE_API_KEY`.

## Install on Unraid

1. In the Unraid terminal, download the template:

   ```bash
   wget -O /boot/config/plugins/dockerMan/templates-user/my-nexcrate-tofa-bridge.xml \
     https://raw.githubusercontent.com/ldoctoru/nexcrate-tofa-bridge/main/unraid/nexcrate-tofa-bridge.xml
   ```

2. Open **Docker > Add Container**, pick **nexcrate-tofa-bridge** under *Template*, fill in the fields and click **Apply**.

Coming from the locally built 1.0.0? Remove that container first. Keep the same data path and `BRIDGE_API_KEY`, and Tofa
needs no change.

## Install with Docker Compose

```bash
cp env.example .env    # then fill it in
mkdir -p <APPDATA>/nexcrate-tofa-bridge/data && chown 99:100 <APPDATA>/nexcrate-tofa-bridge/data
docker compose up -d
```

## Check

`curl -H "X-Api-Key: <BRIDGE_API_KEY>" http://<unraid-ip>:8586/check`. `problems` should be empty and every version you
want to offer should say `"ready": true`.

## Connect Tofa (Admin > Integrations)

| Type | URL | API key |
|---|---|---|
| Radarr | `http://<unraid-ip>:8586/radarr` | `BRIDGE_API_KEY` |
| Sonarr | `http://<unraid-ip>:8586/sonarr` | `BRIDGE_API_KEY` |

nexcrate's versions (HD, 4K) appear as quality profiles. For a connection that offers one version only, use the
`address` that `/check` lists, such as `/sonarr/v_1f2ab729`.

## How it behaves

- **A 4K request adds a version.** HD stays, unlike a profile change in Radarr.
- **4K series:** use a one-version connection. On the shared one, a change to 4K asks for every season that HD watches.
- **Cancelling** withdraws only versions Tofa added. If Tofa added none, it withdraws all the connection can see.
- **Files are kept** when a title is deleted in Tofa, unless `ALLOW_DELETE_FILES=true`; then they go to the recycle bin.
- **A series TMDB and TVDB do not agree on is refused**, with the reason. Add it in nexcrate by hand.
- **Season numbers** go to nexcrate as Tofa sends them, and nexcrate counts as TMDB does. Shows numbered differently on
  TVDB (some anime) can end up with the wrong season.
- **Titles without a TVDB number** in nexcrate do not appear on the Sonarr side.

## When something is wrong

`docker logs nexcrate-tofa-bridge`. A line `Not supported: ...` is a call from Tofa the bridge does not know.
Saving a connection in Tofa again registers its webhook anew.

## nexcrate bug this works around (fixed in 1.14.1)

Reported as [DerKezorm/nexcrate#31](https://github.com/DerKezorm/nexcrate/issues/31) and fixed in nexcrate 1.14.1. The
workaround stays for older versions and does no harm on newer ones. In 1.14.0:

`POST /api/v1/titles/series/{ref}/withdraw` without `series` changes nothing when only some seasons were requested:
`writing.switch_off` returns early because the version's `watch_rule` is already `none` and `apply_rule("none")` always
counts 0 watched episodes. The bridge names the seasons instead.

## License

[AGPL-3.0](LICENSE), the same as nexcrate.
