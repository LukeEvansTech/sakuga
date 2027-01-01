# sakuga

A personal catalogue of Japanese anime production cels for sale. It watches Yahoo Auctions (through
Buyee), Mercari, Mandarake and eBay for cels of a few franchises, recognises a relisted cel by its photo,
and sends one Pushover digest a day of the cels it has never seen before. Everything still for sale is
on the Catalogue page, however long it has been listed.

## How it works

```text
sweep (07:00, 19:00) ─▶ Buyee / Mercari / Mandarake shop + auctions (headless Chromium)
                     ─▶ eBay through the Browse API (UK marketplace, prices in pounds), when keys are set
                     ─▶ regular expression first pass (franchise from the title, prints and goods dropped)
                     ─▶ photo saved + perceptual hash
                     ─▶ LLM reads title + up to 3 photos: which show, cel / genga / print / Cel Club, English title
                        (asked again if further photos arrive later)
                     ─▶ same cel as one already catalogued? (pHash; LLM compares borderline photos)
                     ─▶ listings not seen any more retire; a cel stays available while any listing is
digest (08:00)       ─▶ one alert for the cels first seen since the last digest
                     ─▶ the daily email, every day: new cels with photos
```

- **Cel and listing.** A listing is one sighting on one site; a cel is the artwork. A relist, or the
  same cel on another site, joins the existing cel, so it is announced once.
- **Instant alerts** only for GAINAX's numbered limited reproduction cels; everything else waits for
  the digest. The first sweep is a baseline and is never announced, and so is a franchise's first
  full read after it is added.
- **Franchises** (Broly, Vegeta, Goku and Trunks from Dragon Ball, Fullmetal Alchemist, Evangelion, Pokémon,
  Kiki's Delivery Service, Princess Mononoke, Cowboy Bebop, My Neighbor Totoro, and the limited editions of Spirited Away and Howl's Moving Castle) and their searches live in
  `sakuga/filters.py`. On Yahoo each is a keyword search inside セル画, and where Yahoo has the
  franchise's own セル画 sub-category (Evangelion, Kiki, Mononoke, Bebop) that is read whole too, which
  finds titles the keywords miss (a typo, no name). Such a listing is catalogued only when the LLM names
  the same franchise (or, for Ghibli's films and Dragon Ball, another of the same family) from the photo, as the categories hold misfiled listings.
- **Drawings.** Fullmetal Alchemist's production drawings are catalogued beside its cels, under the kinds
  Genga and Douga. So are those of Evangelion, Kiki and Mononoke when the listing itself says 原画, 動画 or
  レイアウト (genga, douga or layout on eBay). 修正 or 設定 alone is not enough, and a copy, an exhibition's
  goods or 動画 meaning a video does not count. Their first full read is not announced.

## Run it

```sh
uv venv -p 3.13 .venv && uv pip install -p .venv -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m playwright install chromium
.venv/bin/python -m pytest -q
SAKUGA_DATA=data .venv/bin/python -m sakuga sweep --no-notify
SAKUGA_DATA=data .venv/bin/python -m sakuga digest   # send the digest now; stop the server first
SAKUGA_DATA=data .venv/bin/python -m sakuga push-test  # one test alert to every registered phone
SAKUGA_DATA=data .venv/bin/python -m sakuga push-forget a1b2c3d4  # remove the phone whose token starts with that
SAKUGA_DATA=data .venv/bin/python -m sakuga serve   # :8080, sweeps 07:00 and 19:00, digest 08:00
```

Docker: `docker build -t sakuga .` then
`docker run --read-only --tmpfs /tmp -v sakuga:/data -p 8080:8080 sakuga`. The image runs as uid
65532 with a read-only root filesystem as long as `/tmp` is writable.

## Configuration

| Variable                  | Default         | Description                                                                |
| ------------------------- | --------------- | -------------------------------------------------------------------------- |
| `SAKUGA_DATA`             | `data`          | Directory for `sakuga.db` and the stored photos (`img/`).                  |
| `SAKUGA_PUBLIC_URL`       | none            | Base URL of the web UI; alert links are absolute when set.                 |
| `SAKUGA_ALLOWED_HOSTS`    | none            | Hostnames answered besides that of the public URL, comma-separated.        |
| `SAKUGA_SCHEDULE`         | `0 7,19 * * *`  | Cron for sweeps.                                                           |
| `SAKUGA_DIGEST`           | `0 8 * * *`     | Cron for the daily digest.                                                 |
| `SAKUGA_TZ`               | `Europe/London` | Timezone both crons are read in.                                           |
| `APPRISE_URLS`            | none            | Comma-separated Apprise URLs. Empty sends nothing.                         |
| `SAKUGA_SMTP_HOST`        | none            | SMTP relay for the daily email (STARTTLS when offered). Empty: no email.   |
| `SAKUGA_SMTP_PORT`        | `25`            | Port on that relay.                                                        |
| `SAKUGA_MAIL_FROM`        | none            | Sender address of the daily email.                                         |
| `SAKUGA_DIGEST_TO`        | none            | First recipient of the daily email, which also needs `SAKUGA_PUBLIC_URL`.  |
| `SAKUGA_LLM_URL`          | none            | OpenAI-compatible endpoint. Empty: regular expression filter only, no LLM. |
| `SAKUGA_LLM_KEY`          | none            | Bearer key for that endpoint.                                              |
| `SAKUGA_LLM_MODEL`        | `claude`        | Model name; it must accept images.                                         |
| `SAKUGA_TRIES`            | `3`             | Page loads per search before it counts as failed.                          |
| `EBAY_CLIENT_ID`          | none            | eBay app ID (Browse API, client credentials). Empty: eBay not searched.    |
| `EBAY_CLIENT_SECRET`      | none            | eBay cert ID for that app.                                                 |
| `SAKUGA_EBAY_MARKETPLACE` | `EBAY_GB`       | eBay marketplace searched; its currency must be pounds.                    |
| `APNS_KEY_ID`             | none            | Apple push key ID. Set all four `APNS_*` settings for phone alerts.        |
| `APNS_KEEP_DAYS`          | `90`            | Days a phone stays registered after it was last seen; `0` keeps all.       |

Each person turns the daily email on or off with "Opt in to newsletter" on the Settings page, here or in the
phone app. It goes to the address they sign in with. The gateway must send their account in
`X-Signed-In-Account` and that address in `X-Signed-In-Email`, and drop any copy the caller sent.
Everybody starts with it on, from the first time they open the app. An address in `SAKUGA_DIGEST_TO` gets
the email even before its owner opens it.
With that setting empty, the email goes to whoever has it on.

A phone that has not opened the app for `APNS_KEEP_DAYS` days is dropped at the next send and registers
again when it is opened. `push-forget` removes one phone by the start of its token, as `push-test` shows it.

## Pages

`/today` (new since the last digest, and the last digest, as a viewer, photos, cards or a list),
`/catalogue` (search, filters and sorts),
`/cel/<id>` (photos, every sighting, price history), `/reports` (figures about the catalogue:
asking prices, new cels each week, where cels appear, your ratings, time on sale),
`/runs` (each sweep and its sources),
`/settings` (the page `/` opens, the view Today opens in, and the newsletter),
`/digest/last` (the last daily email, with linked photos),
`/digest/<id>` (the selection in a particular email, with current prices and availability),
`/health`, `/metrics`. The UI has no login: run it behind an internal-only route.

Requests are answered only under the host of `SAKUGA_PUBLIC_URL`, the names in
`SAKUGA_ALLOWED_HOSTS` and `localhost`; any other Host gets 400, except `/health` and `/metrics`
(probes and the scrape call by pod address). With neither setting, any Host is answered and a
warning is logged at start. A write (`POST`) that a browser says came from another site is refused
with 403; one with no browser headers (the phone app, a script) is accepted.

The same views as JSON for a phone app, under `/api/v1`: `status`, `runs?page=`, `today`, `digest/<id>`,
`filters`, `cels?q=&franchise=&source=&kind=&show=&sort=&page=`, `cels/<id>`, `PUT cels/<id>/vote` (`{"rating": "good" | "bad" | null, "seen": <vote_version>}`;
409 with `current` when the vote changed since it was read), `reports` (the Reports page's sections)
and `POST sweep`.
`tests/fixtures/phone/` holds an exact answer for each.
