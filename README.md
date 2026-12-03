# Event Calendar (Flask + MySQL)

- **Public page (`/`)** — anyone can request an event: title, type, guest count, duration, an *available* date and start time, a table layout picked from images, and contact info. A Cloudflare Turnstile challenge is verified server-side before a request is saved. There is no pricing anywhere on the public side. The menu is a link to a menu image (`static/img/menu.png`, cropped to food/beverage options only). Submissions start as **pending**.
- **Admin area (`/admin/...`)** — requires login. Approve/reject pending requests, view the approved calendar, manage admins, and control **Availability**.

## Availability (admin → Availability)

- **Weekly hours**: per weekday, open/closed and from/until. Guests can start on any 30-minute mark, provided the whole event ends by closing time.
- **Specific dates**: close a single day or give it custom hours. Overrides beat weekly hours (so you can also open a normally-closed day).
- **Approved events block their time slot automatically**, and an admin can't approve a request that overlaps an already-approved event.
- The public form only offers dates/times that are open for the chosen duration; the server re-checks on submit.
- `flask init-db` seeds Mon–Fri 9:00–5:00 (Sat/Sun closed). Change it on the Availability page.

## Table layouts

Guests up to 35 choose from layouts A–D (`static/img/layout35-*.png`); 36–50 guests choose from A–B (`layout50-*.png`). Edit `LAYOUTS` at the top of `app.py` to change seat counts or swap images.

## Pricing (admin only)

Admins still see a base-package estimate (space rental + per-person menu + tax + 20% gratuity, plus deposit) on Pending Approvals and the calendar popup. Constants are in `app.py`. Add-ons (crepe/espresso/décor etc.) are not included since guests no longer select them.

## Setup

### For railway deployment:
Configure `TURNSTILE_SECRET` with the existing widget's secret and
`TURNSTILE_HOSTNAMES` with the exact hostnames allowed to submit requests. For local
development, use `localhost,127.0.0.1`; in production, use only the production hostname(s)
(no scheme or path, and do not include local hostnames). The app fails closed if the secret
or hostname allowlist is missing. Do not commit the secret.

### ❕ To run locally ❕
Add the following to .env:

    
    SECRET_KEY=generated_key
    DATABASE_URL=sqlite:///dev.db
    GMAIL_CLIENT_ID=
    GMAIL_CLIENT_SECRET=
    GMAIL_REFRESH_TOKEN=
    TURNSTILE_SECRET=1x0000000000000000000000000000000AA
    TURNSTILE_SITE_KEY=1x00000000000000000000AA

* Set `SECRET_KEY` to output of `python -c "import secrets; print(secrets.token_hex(32))"`
* Leave `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN` blank
* DO NOT COMMIT

To run application:
```bash
python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
flask init-db 
flask create-admin # Make a test admin with username, email, pwd
flask run
```

Upgrading an existing database: see the note at the bottom of `schema.sql`.

## Notes before deploying

- Set a real `SECRET_KEY`; run behind HTTPS and set `SESSION_COOKIE_SECURE = True`.
- Set the deployment's `TURNSTILE_SECRET` and production-only `TURNSTILE_HOSTNAMES` variables before accepting event requests.
- `/api/availability/*` is public and read-only; it exposes only which dates/times are open, not event details.
