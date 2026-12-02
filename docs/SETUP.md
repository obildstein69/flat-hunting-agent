# Setup

Everything below is free. Steps marked **(you)** need you, because they create
accounts, accept terms or involve passwords. The agent runs on GitHub Actions
(section 0), so every secret goes into the repository's **Actions secrets**, never
into a file in the repository. No server is needed.

## 0. Run on GitHub (10 minutes)

The workflow `.github/workflows/agent.yml` runs the agent every 30 minutes. Each run
collects what is due, scores, sends instant alerts, handles Telegram button taps
and agent replies, and sends the 12:00 or 18:00 digest if it is owed. The database is
kept between runs, encrypted, on the `agent-state` branch.

**(you)** On GitHub: the repository > Settings > Secrets and variables > Actions >
New repository secret. Add:

| Secret | Value |
| --- | --- |
| `STATE_KEY` | Any long random phrase. It encrypts the saved database; keep a copy, since losing it means starting fresh |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_ALLOWED_USER_IDS` | From section 1 |
| `MAIL_APP_PASSWORD` | The Gmail app password from section 2 |
| `GOOGLE_CALENDAR_ICS_URL`, `CALENDAR_INVITE_TO` | Optional, section 5 |
| `ANTHROPIC_API_KEY` | Optional, section 6. Leave it out for $0 |

Then Actions > agent > Run workflow once to start it. Anything not set yet is skipped,
so you can add secrets one at a time.

Good to know:

- Button taps in Telegram are handled at the next run, so a reply can take up to 30 minutes
- GitHub's schedule can run a few minutes late at busy times; a digest is never skipped,
  just sent by the first run after 12:00 or 18:00
- In a public repository Actions minutes are free and run logs are public: the agent only
  prints counts there, and the saved state is encrypted
- In a private repository the free plan includes 2,000 minutes a month; each run takes
  about 1 to 2 minutes, so change the schedule to hourly (`"7 * * * *"`) to stay inside it
- GitHub pauses scheduled workflows in a public repository after 60 days without commits;
  if the 12:00 digest stops arriving, re-enable it under Actions
- The Oracle server route in `docs/DEPLOY.md` still works if you ever want instant button replies

## 1. Telegram bot (5 minutes)

1. **(you)** In Telegram, open `@BotFather`, send `/newbot`, pick a name. Copy the token into `TELEGRAM_BOT_TOKEN`
2. **(you)** Create a group with your partner (optional), add the bot, and send any message in it
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id` into `TELEGRAM_CHAT_ID`
   (group ids start with `-`). Copy your own `from.id` (and your partner's, comma separated) into
   `TELEGRAM_ALLOWED_USER_IDS`
4. Run the workflow once (section 0): the digest or a "Nothing new" message confirms it works

The bot ignores every chat and every person not listed.

Moving alerts to a group later: create the group, add the bot, have both of you send one
message there, then read `getUpdates` again. Put the group's `chat.id` (it starts with `-`)
in `TELEGRAM_CHAT_ID` and both `from.id` values, comma separated, in
`TELEGRAM_ALLOWED_USER_IDS`. Either of you can then press the buttons and send commands.
If Telegram upgrades the group to a "supergroup" (it does this when you change some group
settings), the id changes to one starting with `-100`: the agent follows it automatically,
but update the secret to the new id when you can.

## 2. Mailbox: contact@materacapital.com

The agent uses one mailbox for three things: reading portal alerts, sending
enquiries you approve, and reading agents' replies.

The mailbox is on Google Workspace (Gmail). The workflow already has the Gmail settings
(`imap.gmail.com`, `smtp.gmail.com` port 587, contact@materacapital.com). You only add the app password.

1. **(you, Workspace admin)** admin.google.com > Security > Authentication > 2-Step Verification:
   allow users to turn it on
2. **(you, Workspace admin)** Apps > Google Workspace > Gmail > End User Access: make sure
   IMAP access is on (it is by default)
3. **(you)** Signed in as contact@materacapital.com, turn on 2-Step Verification at
   myaccount.google.com/security
4. **(you)** Create an app password at myaccount.google.com/apppasswords (name it "flathunt").
   Paste the 16 characters, without spaces, as the `MAIL_APP_PASSWORD` secret (section 0).
   Never send it in chat

If the App passwords page says the setting is not available, the account is enrolled in
Advanced Protection or only allows security keys; ask me and I will switch the agent to Gmail OAuth.

Reading is read-only (`BODY.PEEK`): the agent never deletes, moves or marks mail as read.

Tip: a Gmail/Workspace filter that labels portal alerts keeps your inbox tidy; set
`IMAP_FOLDER` to that label if you skip the inbox.

## 3. Portal alerts (the main early-warning channel)

**(you)** On each portal, create an account with the mailbox above, draw the search area
(the search area map is a guide), set rent up to £3,900 pcm, 1+ bedrooms, and
choose **instant** email alerts:

- Rightmove (alerts usually within minutes of a listing going live)
- Zoopla
- OnTheMarket
- PrimeLocation
- Rightmove alert on the Crown Estate's own branch: its homes in St James's and Regent Street
  are only published there (search "The Crown Estate" under agents)

The agent never visits the portals themselves; it reads these emails.

## 4. Agency and estate mailing lists (off-market and "coming soon")

**(you)** Register as an applicant (same mailbox) with the agencies that let for the
estates. These send pre-marketing emails before listings go public:

- Howard de Walden lettings team (hdwe.co.uk), Carter Jonas Marylebone, Jackson-Stops
- Portman Estate agents: Carter Jonas, Dexters Marylebone, Cluttons Hyde Park
- Bedford Estates agents: Greater London Properties, Chestertons Covent Garden
- Portico Bloomsbury, Dexters Fitzrovia and Mayfair, Knight Frank, Savills

Add the agencies' sending domains to `IMAP_ALLOWED_SENDERS` (Actions > Variables) once you see their emails;
links in them to sources the agent already knows are picked up on the next run.

## 5. Calendar (viewings)

- **(you)** Google Calendar > Settings > your calendar > "Secret address in iCal format":
  add it as the `GOOGLE_CALENDAR_ICS_URL` secret (read-only; keep it secret)
- Add the `CALENDAR_INVITE_TO` secret: the address to the address of that calendar: confirmed viewings arrive there as
  invitations and Google adds them automatically
- Viewing windows and lengths are in `config/profile.yaml`

## 6. Claude (optional)

Without a key the agent costs $0. To turn Claude on:

1. **(you)** Create an Anthropic Console account and an API key; set a monthly spend limit of $10 in the Console
2. Add it as the `ANTHROPIC_API_KEY` secret. The agent turns AI on when the key is present; the cap
   defaults to $10 (Actions variable `AI_MONTHLY_CAP_USD` to change it)
3. `/status` in Telegram shows the month's spend. The agent refuses calls that would cross the cap

Expected use: a few cents a day (Haiku on gaps in listing text, Sonnet only on shortlisted flats).

## 7. Tenant profile

Edit `config/profile.yaml`: the one-paragraph summary agents see, your move-in timing,
signature and phone. The code refuses to send drafts that mention documents or financial
details; those you share yourself.
