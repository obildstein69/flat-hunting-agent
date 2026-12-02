# flathunt - London flat sourcing agent

A small agent that finds rental flats in Marylebone, Fitzrovia,
Mayfair, St James's and Bloomsbury, scores them against our brief, and sends
Telegram alerts at 12:00 and 18:00 London time (instantly for 8.5+). From
Telegram you can enquire with an agent, and book viewings into your calendar.
Nothing is ever sent to an agent without a tap from you.

Runs at $0 by default: GitHub Actions every 30 minutes (no server), SQLite, Telegram, your
existing mailbox. Claude is optional and capped (`AI_MONTHLY_CAP_USD`, default $10).

## How it works

```
sources ─► collectors ─► locate + boundary ─► dedup ─► database ─► score ─► (Claude, optional) ─► Telegram
                                                                     │                               │
                                                     feedback ◄──────┴──── buttons: Enquire / Not for us / Tell me more
                                                                                                     │
                                                   approval ─► email to agent ─► reply ─► viewing slots ─► calendar invite
```

| Stage | What it does | Code |
|---|---|---|
| Discovery | Estate and agency sites every 20-30 min (robots.txt honoured, 3 s between requests); portal alert emails over IMAP (portals are never scraped); estate pages without listings are watched for changes | `collectors/`, `config/sources.yaml` |
| Location | Exact coordinates from the listing, else postcode via postcodes.io, else district only; checked against `config/boundary.geojson` with a 100 m Edgware Road buffer | `geo/` |
| Deduplication | Same listing id, exact address, lead-photo perceptual hash, 30 m + same beds/size, or same street + beds + rent | `dedup.py` |
| History | Every price, status and text change kept; price drops, relists and removals become events | `pipeline.py` |
| Scoring | Hard filters (rent £3,900, all-in £4,200 with estimated bills, 70 sqm, boundary, studios, short lets), then 7 weighted sub-scores and a confidence level; Tube lines lower the score and add a flag, never exclude | `scoring.py`, `geo/transport.py` |
| Claude (optional) | Haiku fills missing facts from listing text and reads agent replies; Sonnet looks at photos and floor plans of shortlisted flats only | `ai.py`, `enrich.py` |
| Alerts | Instant for 8.5+, digests at 12:00 and 18:00, price drops and relists for flats you saw or liked, source health | `notify.py` |
| Telegram | Buttons and commands (`/today`, `/top`, `/shortlist`, `/status`, `/pause`, `/resume`, `/weights`) from your chat or group only | `bot.py`, `telegram.py` |
| Agent emails | Draft from `config/profile.yaml`; sent from your address only after "Send"; approval logged; 10 a day max | `correspond.py` |
| Viewings | Agent-proposed times checked against your viewing windows and calendar (private iCal link); "Book" confirms with the agent and emails you a calendar invite | `viewings.py` |
| Learning | Your Enquire / Not for us taps nudge the 7 weights after every 5 answers (bounded, reversible) | `learn.py` |

Every fact carries its evidence level: **stated** (the listing says it),
**inferred** (derived by a clear rule or read by Claude), **estimated** (computed,
e.g. bills).

## Quick start (local)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,ai,calendar]"
cp .env.example .env            # fill in what you have; everything is optional except the DB path
flathunt init-db
flathunt check-source hdwe      # see what a source returns, without saving
flathunt run                    # run every source once, score, alert
flathunt top                    # best live flats in the terminal
pytest                          # tests run offline
```

Setting up accounts, Telegram and email: [docs/SETUP.md](docs/SETUP.md).
Running on GitHub Actions: [docs/SETUP.md](docs/SETUP.md), section 0. Alternative always-on server: [docs/DEPLOY.md](docs/DEPLOY.md).

## Commands

| Command | Purpose |
|---|---|
| `flathunt serve` | Always-on service (what Docker runs) |
| `flathunt run [source ...]` | Run sources once |
| `flathunt check-source <id>` | Dry run of one source |
| `flathunt score` | Re-score everything (after changing weights or criteria) |
| `flathunt top` | Print the best live flats |
| `flathunt digest` | Send the Telegram digest now |
| `flathunt test-telegram` | Check the bot is connected |
| `flathunt parse-email alert.eml` | Check the alert parser on a real portal email |
| `flathunt tick` | Run whatever is due once and exit (what the GitHub workflow calls) |
| `flathunt fetch-geodata` | Download Tube tunnel and main-road geometry from OpenStreetMap (the workflow runs it once) |
| `flathunt boundary-map` | HTML map of the search area |
| `flathunt weights [--reset]` | Show or reset learned weights |
| `flathunt backup` | Compressed database copy |
| `flathunt stats` | Counts and source health |

## Adding a source

Most agency sites work with the generic collector: add an entry to
`config/sources.yaml` with the index page (or a property sitemap) and a regex
for property links, then run `flathunt check-source <id>`. Check the site's
terms and robots.txt first; do not add sites that need a login or block bots.
