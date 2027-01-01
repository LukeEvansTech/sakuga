# sakuga agent guide

Single-user catalogue of Japanese anime production cels for sale. `README.md` covers what it does and
how to run it; this file holds what the code does not say.

- Pipeline: `sakuga/sweep.py` `run()` (sources → regular expression first pass → photo + pHash → LLM verdict →
  group into a cel → second looks (`recheck.py`) → retire what is gone → instant GAINAX alerts). `alerts.digest()` sends the daily Pushover alert and
  the email (`mail.py`).
  Rules that decide anything are pure and tested: `filters.py` (regular expression), `catalog.py` (keep, group).
- Deployed on the talos-cluster (`kubernetes/apps/custom/sakuga`), which alerts on
  `sakuga_last_success_timestamp_seconds` from `GET /metrics`. The cluster runs the image of the
  latest `v*` tag: a merge to `main` deploys nothing until `deploy/release.sh <version> --yes` tags it and its pin PR merges. Live state: `/runs` shows each sweep
  and the last email's result; the pod's database is `/data/sakuga.db` (`kv(key, value)`). To check
  a sweep or an email, run `deploy/live.py` in the pod (its docstring says how): read-only, it prints
  the last sweeps, failed searches, new cels and emails.
- Linting: `.lefthook.toml` runs black, isort, flake8, pylint, ruff and mypy on commit with the
  configs in `.github/linters/` (super-linter runs the same); `lefthook install` once per clone.
  Before pushing: `python -m pytest -q`.

## Review rules

- **A cel is announced once.** New means new to the catalogue (`cels.first_seen`), never a new
  listing ID. Never alert per listing.
- **Mark an alert sent only after the send succeeded.** `instant_sent`, `digest_id` and `mailed` are
  written after delivery succeeds, and only on the cels it carried. Instant alerts use one
  `delivery.deliver` event per discovery, and the digest's push one per set of discoveries: a retry
  skips what accepted it. While its cels are still owed and nobody can tell whether one path got it, the next
  digest sends it to everyone again (one digest later if the process died during the send): twice is better
  than never (owner's decision, 2026-12-30). A receipt is abandoned only once its event can never be sent again:
  a rejected or badly rated cel, or a digest's set that changed, may come back. The ordered `mail_editions`
  row is saved before sending so the link survives a restart. It records only the selection and never confirms delivery.
- **A failed search is not an empty one.** `retire()` skips every listing of a site whose search failed
  this sweep, or live cels go dark.
- **A listing that cannot be stored is left out.** `recheck.one_listing` logs it, the rest of the sweep goes
  on, and the run is marked partial. It is not retired, it is tried again next sweep, and on a quiet read it stays
  quiet. A listing and its new cel are written in one transaction, so no cel is left without a listing.
- **Every source is searched in every sweep, twice a day** (owner's decision, 2026-12-16): do not add sweeps. A listing
  that comes and goes between two is never seen: replayed over six weeks, 4 of 342 cels.
- **The email never mentions sweeps, searches or sources that failed** (owner's decision, 2026-12-16): `/runs`
  does, and when no search works an alert goes out, once until a sweep reads something again. The model's notes say
  "you", never "he".
- **The first sweep is a baseline.** Its cels carry `baseline = 1` and never reach a digest. So does a
  source (`baselined_sources`) or franchise (`baselined_franchises`) added later, until it has read once.
- **The regular expression finds the franchise; the LLM may only narrow.** `catalog.keep` lets the LLM drop
  another show, a print or a reproduction, never add a franchise. Yahoo titles are padded with other shows'
  names, so a title's franchise stands only when the LLM names it too (`catalog.wrong_show`; Dragon Ball's
  the series counts, not the character: any Dragon Ball cel stands under broly, vegeta, goku or trunks, and any Ghibli cel under any of the Ghibli entries). A Yahoo category's hint (`hinted`) needs the same.
- **A Cel Club cel is never wanted** (owner's decision, 2026-12-16), Sega's Evangelion Cellu Club, printed and hand-painted, above
  all: no alert, no email, not in the catalogue. Sellers list them as a plain "cel", so the prompt in `llm.py` names
  the set's pictures; add one there when a new one gets through, and try it on the accepted Evangelion cels first. GAINAX's numbered
  reproductions are a different thing, and wanted. So are Studio Ghibli's own limited editions (owner's decision,
  2026-12-16), kept as the kind `limited` with no instant alert; its boxed replica sets and postcards are not.
- **A verdict has one write.** Good or Bad on a cel goes through `votes.put` from the page, the phone and the
  signed links of emails sent before 2026-12-16 (new ones carry none), with a version (`vote_rev`) for the phone's stale check and the email's Undo. A cel rated
  bad leaves Today and the catalogue's For sale and No longer for sale; it is never deleted.
- **A rating comes back to where it was made.** Today draws the same cels in four views (fieldkit's
  `views.BROWSE`) and opens in the one kept on Settings, as `/` opens the page kept there. The viewer's
  form sends the cel's place (`at`) and the vote route answers with Today in the viewer at `#at<place>`:
  the cel's place as it is then (`web.viewer_place`, a sweep may have put others ahead), or the one sent
  once a Bad has taken it off Today. A card or a row sends its view in `return`. A Good is saved in place
  on the Photos grid only: under the viewer a cel has two forms, so a vote there draws the page again.
  Cards is an overview, with no rating, and the List is not sorted by its heads (a price is in yen or in
  pounds). The Catalogue keeps its one grid: it draws every match on one page, too many for a viewer.
- **Keep the best photo a site has.** A search page shows thumbnails: `images.larger` maps an address to its full
  size, and a Mandarake auction's full photos are named only on its lot page (`sources.more_photos`). A new
  source needs the same check: compare the stored size with what its item page shows.
- **Taste ranks, it never hides.** Once cels are rated, the model is told the latest of each (`votes.taste`) and adds
  `liked` 0 to 3 to a new listing's verdict. It orders the email and the catalogue's match sort only: `catalog.keep`
  does not read it. A cel rated bad before its digest is left out of the email and the push.
- **A report never says sold.** No sale, final price or seller is stored: a cel that is gone has no listing still
  up, and `reports.py` words it that way. Its price figures are fixed prices only (an auction can start at ¥1), one
  for each cel, and every section's note says what it covers.
- **A refused source may be worked around** (owner's decision, 2026-12-13): a browser's handshake or User-Agent, a rendered browser, proxy rotation and captcha solving are all allowed for a source that refuses a plain fetch. Use the lightest one that works. As built, a blocked load is retried as is.

## Tell fieldkit what you build

When a change adds or alters something that does not come from fieldkit (a page part, a mail
part, a helper, an API shape, an alert, how a scheduled run behaves; on the phone a view, a
modifier or a setting), open an issue before you merge:

- server or web or mail: `gh issue create -R LukeEvansTech/fieldkit --label from-app`
- phone: `gh issue create -R LukeEvansTech/fieldkit-ios --label from-app`

Title: `<app>: <what it is>`. Body: what it does, the pull request, and which other apps could
use it. Do not wait for an answer; merge as usual.

fieldkit is a public repository: no personal data, prices, customer names or cluster internals
in the issue.

Not needed for wording, prompts, sources, version pins, or a fix inside logic only this app has.

## Different from fieldkit's APP.md, on purpose

- **Two schedules.** The sweep (`SAKUGA_SCHEDULE`, 07:00 and 19:00) finds cels; the digest
  (`SAKUGA_DIGEST`, daily) sends the alert and the email. A missed sweep is made up at start-up; a
  missed digest is not, since the next one carries the same cels.
- **No `seen.SCHEMA`.** What is new is `cels.first_seen`, because one cel has many listings: the
  listing ID that `seen` would key on is the wrong thing to announce once.
- **Rules live in `filters.py` and `catalog.py`,** not a `judge.py`, and the model call is the
  app's own `llm.py`.
- **Commands beyond the three:** `digest [--no-notify]` and `pictures [--max N] [--dry-run]`.
- **`POST /api/v1/sweep`** is the phone's "Sweep now"; it calls the same start as the page's Run now.
- **The crash alert carries the exception's type only.** Its message can quote a source's address.
