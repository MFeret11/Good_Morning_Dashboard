# Good Morning Dashboard

A small FastAPI service that says when to leave for the train. It watches
SEPTA Regional Rail for a morning and evening commute (including trips that
need a transfer), adds the weather for the walk, and sends a push notification
on commute-day afternoons with the recommended train home. Commute days
default to Monday to Friday; set `COMMUTE_DAYS` for a hybrid schedule. Major
holidays (Thanksgiving, Christmas and so on; `HOLIDAYS` picks which) count as
days off.

Built to be polled by Home Assistant for a wall-mounted dashboard.

[![The kitchen display, a follow-up push and the evening trip plan after a missed connection, from the interactive demo](docs/demo.png)](https://mferet.com/commute.html)

*From the [interactive demo](https://mferet.com/commute.html), which walks through a weekday: late trains, a missed connection and the afternoon pushes. The stations are real SEPTA ones but not the actual rider's, and the train numbers and times are made up.*

## What it does

- **Trip planning with transfers.** Uses a direct trip when SEPTA has one.
  Otherwise it queries each leg separately and stitches them together, picking
  the earliest connecting train that can still be caught.
- **Live delay and stall tracking.** Pulls SEPTA TrainView positions to
  catch delays on either leg, and flags trains whose GPS position has stopped
  moving.
- **Leave-by times.** Accounts for the walk to the station, so the dashboard
  shows when to walk out the door, not just when the train departs.
- **Service alerts.** Filters SEPTA alerts down to the two lines that matter
  and separates urgent alerts from standing advisories.
- **Weather.** Open-Meteo forecast for both commute windows, with a clothing
  suggestion.
- **Fails soft.** Caches the last good SEPTA and weather responses and serves
  them when an upstream API times out.
- **Afternoon notification.** A scheduled job sends an ntfy.sh push each
  commute day with the recommended train home and any rain or snow on the way.
  It then re-checks every 5 minutes until that train leaves and pushes again
  only if things get worse: a cancellation, a stall, a missed connection, a
  new service alert, or 10 more minutes of delay.

## API

| Endpoint | Purpose |
|---|---|
| `GET /` | Health check: 503 when the afternoon push is no longer scheduled |
| `GET /api/dashboard` | Combined commute, weather and alerts payload |
| `GET /api/commute_morning` | Home to work |
| `GET /api/commute_return` | Work to home |
| `GET /api/commute` | Any origin/destination (query params) |
| `GET /api/trip_home?origin=...&walk=...` | From any station to home, on demand (`walk`: minutes to reach it, optional) |
| `POST /api/trip/location` | Rider's position for the trip tracker (from Home Assistant) |
| `GET /api/trip` | Stage of the trip under way, if any |
| `GET /api/alerts` | Filtered SEPTA alerts |
| `GET /api/weather` | Commute weather |
| `POST /api/test_notification` | Queue the afternoon check now |

## Running it

```bash
cp .env.example .env          # set NTFY_TOPIC and your stations
docker build -t good-morning-dashboard .
docker run -d --env-file .env -p 127.0.0.1:8000:8000 good-morning-dashboard
```

The API has no authentication, so publish the port on `127.0.0.1` (as above)
or another trusted interface only. The image defaults to
`TZ=America/New_York`; pass `-e TZ=...` to change it.

Or without Docker:

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

Your stations, walk times, target train home, push time and forecast
location are environment variables; see [.env.example](.env.example). Delay
thresholds and commute windows are in [app/config.py](app/config.py).

### Trip tracker

With a GPS feed from Home Assistant, `app/trip.py` follows one trip from door
to door: heading to the station, waiting, first train, changing, second train,
arrived. While a trip is under way it decides what the dashboard shows and what
the pushes say, whatever the hour, and it follows the train the rider is really
on. Each stage is confirmed by GPS or assumed from the timetable (the Center
City stations are underground), and the dashboard says which. Without a trip or
a GPS feed, the service goes by the commute windows.

### State and restarts

The service keeps its state in memory on purpose: the rider's GPS fix is
never written to disk, and nothing else is worth the extra disk writes on a
small home server. A restart forgets the trip in progress:

- which train the rider is on (it takes two new GPS fixes to find it again);
- the follow-up pushes for a trip already under way, which stop for the day;
- the trip under way. The rest of it goes by the commute windows, and no
  "Left work" push is sent for it.

Restarts only come from rebuilds, so these are accepted rather than solved
with a state file.

## Tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
```

All external API calls are mocked. CI runs the tests and a gitleaks secret
scan on every push.

## License

Apache 2.0. See [LICENSE](LICENSE).
