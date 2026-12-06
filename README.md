# People

A small self-hosted address book for a household's shared contacts: card lists, party invites, birthdays and reminders.

## What it does

- **Households.** A household is the mailing unit. Each one has an envelope name ("The Smith Family"), people, pets, addresses and dates.
- **People and pets.** People have first, middle, last and nickname fields, plus any number of other names (maiden or earlier married names). Both people and pets have birthdays (the year is optional), plus email, phone and notes.
- **Archive instead of delete.** Archive a member with a reason and date ("Passed away", "Moved out"). Archived members drop off lists, labels and the calendar, and their history is kept. A member can also be moved to another household, or to a new one.
- **Address history.** When a household moves, add the new address and the old one goes to history with an end date. "Make current" puts a past address back. "Fix typo" edits an address in place without archiving it.
- **Groups.** Examples: Christmas Cards, Graduation Party. Each group has:
  - a printable checklist with names, address and household members (pets included);
  - Avery 5160/8160 labels, with an option to skip labels already used on a partial sheet;
  - a CSV export for mail merge (Word, Canva, Avery Design & Print);
  - a yearly **sent / received tracker** with a "sent us one last year" column.
- **Reminders.** One-time or yearly, with an alert some number of days ahead. A reminder can link to a group, so "Mail Christmas cards" opens the list.
- **Calendar feeds.** Private ICS URLs on the Reminders page: one combined feed, or separate Birthdays, Anniversaries & dates, and To-do (reminders) feeds so each can be its own calendar with its own color. Add `&only=birthdays,dates` to combine any subset.
- **Push alerts.** A daily summary each morning through ntfy, or a JSON webhook (Home Assistant works).
- **Scan or paste an address.** On the add-household and new-address forms:
  - *Scan a label* takes a photo, reads it on your server with Tesseract and fills in the fields for you to check. The photo is processed in memory and never saved or sent anywhere. Printed labels work well. Handwriting usually doesn't, so use the iPhone Shortcut for handwritten envelopes.
  - *Paste an address* splits a copied block of text (from Live Text, a text or an email) into street, unit, city, state and ZIP. It uses `usaddress`, which runs offline.
  - *iPhone Shortcut* uses the phone's own text recognition (the Live Text engine), then opens the app with the address filled in. Setup steps are under Settings. The text is passed after `#` in the link, so it never reaches the server or Cloudflare logs.
  - If the scan finds a name line, it also fills in the household name ("Okafor") and envelope name ("The Okafor Family") when those are still empty.
- **Street-name correction.** Scanned or pasted street names are checked against the real streets in that ZIP. The first scan in a county fetches that county's street list (a Census Bureau TIGER/Line address-range file) and stores it; a one-time ZIP-to-county table tells it which county. Only public county files are requested, never your addresses. It fixes misreadings like "Orchnrd Ln" → "Orchard Ln" and offers choices when it isn't sure. It can't fix a misread house number.
- **USPS checking.** With a Google Maps API key (Address Validation, USPS CASS mode) or USPS API credentials set, scans are confirmed against USPS data and filled in with the post office's standard form and ZIP+4. Saved addresses are checked in the background, and you approve or dismiss each suggested change. Results are cached; with USPS the background checker stays under 48 lookups an hour, and with Google the app stops at a monthly cap below the free allowance. Home lists addresses that need a look.
- **Import contacts.** Upload a vCard (.vcf) from iPhone/iCloud, Mac Contacts, Google or Outlook, or a Google or Outlook CSV. A selection screen groups people who share an address into one household, unticks anyone already in People and business-only cards, and can add everything to groups. Birthdays (including Apple's no-year dates), anniversaries, emails, phones and home addresses come across; imported addresses get the same street and USPS checks.
- **Dashboard.** Shows the next 45 days and households with no current address.
- **Other.** Search across names (other names included), cities and streets. Multiple users. Database backup download and a full CSV export. Can be installed to the phone home screen (PWA).

## Run it

```bash
docker compose up -d --build
```

Go to `http://<host>:8085` and sign in with `INITIAL_USERNAME` / `INITIAL_PASSWORD`. Change the password under Settings, add your wife's account, then remove `INITIAL_PASSWORD` from the compose file.
Over plain-http LAN access, set `COOKIE_SECURE: "0"`. Otherwise the browser won't keep the login cookie.

CLI alternative: `docker exec -it people python -m app.cli adduser <name>` (also `passwd`, `deluser`).

Data is one SQLite file at `/data/people.db`. The session secret and ICS token are generated next to it on first run. Include `/mnt/user/appdata/people` in your backups.

## Expose at people.garrety.net (Cloudflare Tunnel)

1. Cloudflare Zero Trust → Networks → Tunnels → Create tunnel. Copy the token into `CF_TUNNEL_TOKEN` (put it in a `.env` file next to the compose file).
2. Add a public hostname: `people.garrety.net` → service `http://people:8000`.
3. No inbound ports open on the UCG.

**Optional second lock: Cloudflare Access.** Put an Access application on `people.garrety.net` with an email one-time-PIN policy for your two addresses. Then add a **Bypass** policy for the path `/calendar.ics`, because calendar apps can't do the Access login. The feed is still protected by its secret token.

## Push notifications

- **ntfy.** Set `NTFY_URL=https://ntfy.sh/<long-random-topic>` (or your own ntfy server) and subscribe to that topic in the ntfy app.
- **Home Assistant.** Create an automation with a Webhook trigger, ID `people-reminders`, local only. Its action is `notify.mobile_app_<phone>` with
  `title: "{{ trigger.json.title }}"` and `message: "{{ trigger.json.message }}"`.
  Set `NOTIFY_WEBHOOK_URL=http://192.168.50.100:8123/api/webhook/people-reminders`.

Use **Reminders → Send test notification** to check it. Alerts go out at `NOTIFY_HOUR` (container `TZ`). Birthday alerts come `BIRTHDAY_LEAD_DAYS` ahead and again on the day.

## USPS and street data setup

1. **Street lists:** nothing to set up. They're fetched one county at a time the first time a scan needs them.
2. **Address checking (pick one):**
   - **Google Address Validation (recommended, free for this use).** It returns USPS's own answer (CASS-certified, with the same Y/D/S/N codes) and gives 5,000 free requests a month.
     1. In the Google Cloud console, create a project, turn on billing (a card is required even for free use), and enable the **Address Validation API**.
     2. Under *APIs & Services → Credentials*, create an API key. Restrict it to the Address Validation API. Leave *Application restrictions* at *None* (the key is only used by the server and never reaches a browser); if you'd rather restrict it, use *IP addresses* with your home's public IP.
     3. Under *APIs & Services → Address Validation API → Quotas*, set requests per day to something like 200. This is a hard stop in Google's own system.
     4. Put the key in `.env` as `GOOGLE_MAPS_API_KEY` and run `docker compose up -d`. The log shows `Address checking uses Google Address Validation (USPS CASS)`. Then Settings → *USPS address checking* → *Check all addresses*.

     The app also counts its own requests and stops at `GOOGLE_MONTHLY_LIMIT` (default 4,500) each month, so it stays under the free 5,000.
   - **USPS Addresses API.** Since August 1, 2026 this needs a signed USPS Addresses API license and a funded Enterprise Payment Account, with a monthly fee. Without the license, sign-in works but every lookup returns 403. With a license, add an app at developers.usps.com, put its Consumer Key and Secret in `.env` as `USPS_CLIENT_ID` / `USPS_CLIENT_SECRET`, and run `docker compose up -d`.

   If both are set, Google is used. `ADDRESS_PROVIDER=usps` overrides that.

USPS's notice for its address APIs says they're for use with USPS shipping or mailing services. Checking addresses you mail cards to fits that, but read the current terms when you sign up.

## Installing on Unraid from the template

Every push to `main` runs the tests and publishes `ghcr.io/amgarrety/addressbook:latest`.

1. On the Unraid server: `mkdir -p /mnt/user/appdata/people && chown 99:100 /mnt/user/appdata/people`
2. Download the template:
   `wget -O /boot/config/plugins/dockerMan/templates-user/my-people.xml https://raw.githubusercontent.com/amgarrety/addressbook/main/unraid/people.xml`
3. Docker → Add Container → Template → **people**. Fill in the first password, then Apply.
4. Updates appear on the Docker tab like any other container.

The Cloudflare tunnel runs separately (for example the Cloudflared app from Community Applications), with its route pointing at `http://SERVER-IP:8085`.

## Deploying and developing on Unraid

- `deploy/unraid-live.yml`: the live stack (app plus Cloudflare tunnel), built from a checkout in `/mnt/user/appdata/people-src`.
- `deploy/unraid-dev.yml`: a development copy on port 8086. A sync container pulls `main` every 60 seconds, and the app reloads on changes: Python files restart it, and templates and CSS apply on the next page load. Rebuild it only when `requirements.txt` or the `Dockerfile` change. It has no USPS or alert settings, so it can't send notifications or use the USPS hourly quota.

## Notes

- Only US-format addresses are parsed. Other countries can still be typed in by hand.

- Feb 29 birthdays show on Feb 28 in non-leap years on the dashboard and in alerts. In the calendar feed they follow your calendar app's rule.
- Apple Calendar strips alerts from subscribed calendars by default, and Google ignores them. Use push for alerts you can't miss.
- Run a single uvicorn worker. The login lockout and the scheduler are in-process.
