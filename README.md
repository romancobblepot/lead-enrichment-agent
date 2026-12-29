# Lead Enrichment Agent

Finds US health practitioners and supplement businesses in Apollo, scores them against weighted criteria,
enriches only the best, and emails a spreadsheet every two weeks.

## Run locally

```sh
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -r requirements.txt pytest
.venv/bin/uvicorn app.web:app --port 8000      # http://localhost:8000, password: APP_PASSWORD in .env
.venv/bin/python -m pytest -q
```

`.env` keys: `APOLLO_API_KEY`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REFRESH_TOKEN`,
`APP_PASSWORD`, `SESSION_SECRET`, `OPERATOR_EMAIL`. Optional: `INSTALL_CREDIT_CAP`, `HEARTBEAT_URL`,
`SENDER_NAME`, `SENDER_EMAIL` (sign the lead email),
`DATA_DIR`, `COOKIE_SECURE=false` (needed for plain http).

## Deploy

Pushing to `main` redeploys the app automatically; the script below is only needed for a new setup or to
update variables.

```sh
./scripts/deploy.sh
```

Deploys to Railway as its own service, with a `/data` volume and the variables from `.env`. Also set
`RAILWAY_WORKSPACE_ID`, `RAILWAY_PROJECT` and `DEPLOY_CREDIT_CAP` in `.env`. Only the app's own files are uploaded.

A new deployment starts with an empty database. **Before its first paid run**, download the leads already
sent from the local app (Leads → Download CSV) and upload that file under Settings → "Do not send again".
Do the same with any earlier lead lists and a HubSpot export.

## Using it

- **Preview** searches and shows how many people would be picked per segment. It costs nothing.
- **Run now** finds the leads you asked for, spending at most twice that many credits, then emails them.
- **Settings**: recipients, schedule, limits, weights, segments (titles, keywords, rating), do-not-send list.
- **Leads**: filter by state, segment or status; record an outcome; download XLSX or CSV.

## Going live

1. Deploy, sign in, send a test email.
2. Upload earlier lead lists to the do-not-send list.
3. Add the recipients under Settings.
4. Set how many leads you want per run (the app works out the credits, never more than twice that), the next run date, then tick "Run automatically".
5. Optional: create a monitor at a heartbeat service and set `HEARTBEAT_URL`, so silence gets noticed even
   if the app itself is down.

## Limits to know

- **Phone** is the organisation's main line, which may be a head office in another state.
- **Not scored:** job postings and company "signals" (each has a small weight in the brief). NAICS and SIC weights are our
  assumption; so is which direction of company size, revenue and age is better.
- **Non-profit and institution filtering** is heuristic. Check the excluded leads now and then.
- **Thin segments** in Apollo: anti-aging, lifestyle medicine, animal nutritionists, equine vets.
- **Credits:** `INSTALL_CREDIT_CAP` is the most the app spends in one Apollo cycle; the count resets when Apollo renews.
  The app warns in the run log when the ceiling is close.
- If the Google sign-in is revoked, runs stop before spending credits, but the alert email cannot be sent
  either. The heartbeat monitor covers this.
