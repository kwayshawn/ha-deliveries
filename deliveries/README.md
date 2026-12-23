# Deliveries

A self-hosted app for Home Assistant that finds packages and mail in your email, checks them against the door camera, and learns when each carrier really reaches this house.

## Install
1. Copy this whole `deliveries` folder into the `addons` share of the Home Assistant server, or add this repository's address under App store > Repositories.
2. Settings > Apps > App store > menu > Check for updates. **Deliveries** appears under Local apps. Install it. The first build takes a few minutes.
3. In its Configuration tab set `home_street` (house number and street name, as emails print it). `move_in_date` is the first day treated as the current home when an email shows no address.
4. Start it, turn on **Show in sidebar**, open it, then Settings > Connect an account.

On the iPhone and iPad it opens inside the Home Assistant app, at home or away, through the existing Home Assistant Link connection. No port is opened. Outside Home Assistant, use `docker-compose.yml` with a password and a VPN.

## Email sign-in
| Mail | How | Notes |
|---|---|---|
| Gmail | App password | Google's own OAuth route expires every 7 days for unverified personal projects, so an app password is the reliable choice. It can technically do more than read; this app opens folders read-only and never sends or changes mail. |
| iCloud, Yahoo | App password | Same |
| Outlook.com | Microsoft sign-in | Needs a free Entra app registration with `IMAP.AccessAsUser.All` and public client flows allowed |

The last 90 days are read first, then everything older, in pieces, resuming after restarts. Bodies are not stored.

## What it keeps
- `/data/deliveries.sqlite`: shipments, history, encrypted sign-ins. Included in every Home Assistant backup as a consistent copy.
- `/media/deliveries`: photos, clips, mail previews. **Not** in backups. Retention is set in the app.
- Restore: restore the app from a Home Assistant backup. If the database is damaged, stop the app and rename `backup.sqlite` to `deliveries.sqlite`.

The encryption key sits beside the database. It protects a copied database, not a server someone has fully taken over.

## What leaves the house
Mail server connections, a location rounded to about 1 km for weather (Open-Meteo), city names from scan events (OpenStreetMap), map tiles viewed on the phone, and tracking data if you connect Parcel. Emails, photos and video do not. The separate, existing "Package detector" automation does send porch images to Google Gemini.

## Predictions
Four estimators compete per carrier, each past delivery predicted using only earlier days. Tree models (Random Forest, XGBoost, LightGBM) are not included: with tens of deliveries per carrier they would memorise noise. Revisit once a carrier passes about 300 camera-verified arrivals.
- Under 4 timed deliveries: no prediction, only the carrier's estimate.
- A percentage appears after 30 scored tests, and is the measured hit rate.
- If the carrier's own window has been closer, the app says so and uses it.
- Evidence ranking: camera, then the carrier's stated time, then the email's arrival minus that source's learned delay.

## Troubleshooting
| Symptom | Fix |
|---|---|
| Not in the app store | Check the path is `addons/deliveries/config.yaml`, then Check for updates |
| "Refused that sign-in" | Use an app password; Gmail needs 2-Step Verification first |
| No camera matches | Settings > Connections > Camera evidence shows the error; check the camera names in Configuration |
| Entities missing | Mosquitto must be running; restart this app |
| Predictions missing | Insights shows how many timed deliveries each carrier has |

## Development
`python3 -m pytest` runs the tests. `DEMO=1 DATA_DIR=./demo MEDIA_DIR=./demo/media python3 -m app.demo` creates demonstration data in its own file; run the server with the same variables to see it.
