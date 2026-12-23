# Coverage, costs and limits (checked December 23, 2026)

## How shipments are found
| Source | Address-based? | Needs | Gives | Refresh | Cost |
|---|---|---|---|---|---|
| USPS Informed Delivery email | **Yes** | Already arriving in Gmail | Envelope scans, counts, some package numbers | Each morning | Free |
| UPS My Choice email | **Yes** | Account (free) with email alerts on | Packages to the address, windows, delays, delivery | As sent | Free |
| FedEx Delivery Manager email | **Yes** | Free enrollment | Same | As sent | Free |
| DHL Express On Demand, OnTrac, UniUni, Veho, SpeedX | No | Their email or a retailer's | Status, sometimes a window | As sent | Free |
| Amazon and other retailers | No | The email that placed the order | Item, order, dates, delivery | As sent | Free |
| DoorDash, Uber Eats, Instacart, Gopuff, Roadie | No | Their email | Status only; live maps stay in their apps | As sent | Free |
| Household member's orders | No | Their mailbox, with their permission | Same as yours | As sent | Free |
| Door camera and porch sensor | Physical | Already installed | Anything that lands on the porch | 3 min, or at once from the sensor | Free |
| Parcel app API (optional) | No | Parcel Premium | Scan locations and dates for most carriers | 5 to 15 min; limit 20 calls an hour | $4.99 a year |

Recognised by number: USPS, UPS, FedEx, Amazon TBA, DHL Express, DHL eCommerce, OnTrac/LaserShip, UniUni, SpeedX, GOFO, YunExpress, Cainiao, Yanwen and international post. Veho, GLS, Better Trucks, Asendia, OSM, Passport, ACI, Landmark, Pitney Bowes and freight have no reliable public number format, so they rely on emails or Parcel.

## Considered and not used
| Option | Why |
|---|---|
| USPS Tracking API | Since April 1, 2026, third-party access is paid and tied to mailer IDs. Consumers keep usps.com and Informed Delivery. |
| UPS and FedEx developer APIs | Aimed at shippers and businesses. UPS remains possible later with a developer account; terms need reading first. |
| 17TRACK API | Prepaid, from $119 for 5,000 numbers a year |
| Ship24, TrackingMore | Free tiers of 10 and 50 shipments a month; too few for this house |
| Mail and Packages integration | Good daily counts, but no per-package history, merging or prediction |
| Amazon account scraping | No consumer API; breaks Amazon's rules and risks the account |
| Native iOS app | Yearly developer fee and a Mac, for little gain over the Home Assistant app |
| Lovelace-only dashboard | Cannot hold years of history or run backtests |

## Cost
Monthly $0, yearly $0. Optional: Parcel Premium $4.99 a year. Home Assistant Link is already being paid for.

## Limits that cannot be engineered away
1. A gift sent by Amazon or a small regional carrier, with no email to you, is unknown until it reaches the porch.
2. No carrier gives consumers a live truck position. "Stops away" shows only if an email says it.
3. Camera history starts about December 16, 2026: Frigate keeps 7 days of video and 2 days of snapshots. Home Assistant's own history starts December 13. Earlier deliveries can only be timed from emails.
4. The current Frigate model detects people and cars, not boxes, logos or vehicle makes. Vehicle make, model and colour, thrown packages and damage are therefore not reported. Logo recognition needs Frigate+, a paid model.
5. A camera match is by time. It is marked verified only if a package also appeared or a logo was seen. Couriers are never identified by face, and plates are never stored.
6. Mail that arrives cannot be confirmed by camera; you mark it received.
7. Porch detection depends on the existing Gemini automation, which looks after someone leaves and every 30 minutes.

## Status
| Part | Built | Tested here | On your server |
|---|---|---|---|
| Tracking numbers, email parsing, merging, noise filter | Yes | Yes, invented emails modelled on common formats | Waiting for install and email |
| Read-only mail sync with resume | Yes | Yes, simulated Gmail | Waiting for app password |
| Prediction, backtest, leak check | Yes | Yes, simulated history | Waiting for real history |
| Camera matching, clips, retrieval time | Yes | Yes, simulated Frigate | Waiting for install |
| 17 Home Assistant entities | Yes | Yes, real MQTT broker | Waiting for install |
| Phone notifications, buttons, quiet hours | Yes | Logic and button taps; no real phone | Waiting for install |
| Dashboard, iPhone and iPad | Yes | Yes, screenshots at both sizes | Waiting for install |
| Outlook sign-in | Yes | **No** | Needs a Microsoft app ID |
| Parcel connection | Yes | **No** | Needs a key |
| Weather, map tiles | Yes | **No**, blocked in the build workspace | Waiting for install |
| Container build | Yes | **No**, blocked in the build workspace | First install is the test |
| Envelope text reading | Yes | **No**, not on a real scan | Waiting for email |
| Local AI for unclear emails | Yes | **No** | Set `ollama_url` |

Not built in this version: `binary_sensor.delivery_vehicle_nearby` (household cars would trigger it), GIF or reel highlights, weekly report, product photos, PDF attachment reading, one-tap evidence package.
