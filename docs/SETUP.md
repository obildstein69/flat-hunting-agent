# Setup

Everything below is free. Steps marked **(you)** need you, because they create
accounts, accept terms or involve passwords. Put every secret in `.env` on the
server, never in the repository.

## 1. Telegram bot (5 minutes)

1. **(you)** In Telegram, open `@BotFather`, send `/newbot`, pick a name. Copy the token into `TELEGRAM_BOT_TOKEN`
2. **(you)** Create a group with your partner (optional), add the bot, and send any message in it
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id` into `TELEGRAM_CHAT_ID`
   (group ids start with `-`). Copy your own `from.id` (and your partner's) into `TELEGRAM_ALLOWED_USER_IDS`
4. `flathunt test-telegram`

The bot ignores every chat and every person not listed.

## 2. Mailbox: contact@materacapital.com

The agent uses one mailbox for three things: reading portal alerts, sending
enquiries you approve, and reading agents' replies.

The mailbox is on Google Workspace (Gmail). `.env.example` already has the Gmail settings:
`IMAP_HOST=imap.gmail.com`, `SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587`, and
`IMAP_USER` = `SMTP_USER` = `MAIL_FROM` = contact@materacapital.com. You only add the app password.

1. **(you, Workspace admin)** admin.google.com > Security > Authentication > 2-Step Verification:
   allow users to turn it on
2. **(you, Workspace admin)** Apps > Google Workspace > Gmail > End User Access: make sure
   IMAP access is on (it is by default)
3. **(you)** Signed in as contact@materacapital.com, turn on 2-Step Verification at
   myaccount.google.com/security
4. **(you)** Create an app password at myaccount.google.com/apppasswords (name it "flathunt").
   Paste the 16 characters, without spaces, as both `IMAP_PASSWORD` and `SMTP_PASSWORD` in `.env`
   on the server. Never send it in chat

If the App passwords page says the setting is not available, the account is enrolled in
Advanced Protection or only allows security keys; ask me and I will switch the agent to Gmail OAuth.

Reading is read-only (`BODY.PEEK`): the agent never deletes, moves or marks mail as read.

Tip: a Gmail/Workspace filter that labels portal alerts keeps your inbox tidy; set
`IMAP_FOLDER` to that label if you skip the inbox.

## 3. Portal alerts (the main early-warning channel)

**(you)** On each portal, create an account with the mailbox above, draw the search area
(use `flathunt boundary-map` as a guide), set rent up to £3,900 pcm, 1+ bedrooms, and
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

Add the agencies' sending domains to `IMAP_ALLOWED_SENDERS` once you see their emails;
links in them to sources the agent already knows are picked up on the next run.

## 5. Calendar (viewings)

- **(you)** Google Calendar > Settings > your calendar > "Secret address in iCal format":
  copy into `GOOGLE_CALENDAR_ICS_URL` (read-only; keep it secret)
- Set `CALENDAR_INVITE_TO` to the address of that calendar: confirmed viewings arrive there as
  invitations and Google adds them automatically
- Viewing windows and lengths are in `config/profile.yaml`

## 6. Claude (optional)

Leave `AI_ENABLED=false` for $0. To turn it on:

1. **(you)** Create an Anthropic Console account and an API key; set a monthly spend limit of $10 in the Console
2. `ANTHROPIC_API_KEY=...`, `AI_ENABLED=true`, `AI_MONTHLY_CAP_USD=10`
3. `/status` in Telegram shows the month's spend. The agent refuses calls that would cross the cap

Expected use: a few cents a day (Haiku on gaps in listing text, Sonnet only on shortlisted flats).

## 7. Tenant profile

Edit `config/profile.yaml`: the one-paragraph summary agents see, your move-in timing,
signature and phone. The code refuses to send drafts that mention documents or financial
details; those you share yourself.
