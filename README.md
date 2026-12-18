# neovac-collector

Copies daily water and heating consumption from NeoVac's myEnergy web app
into VictoriaMetrics.

NeoVac publishes one value per day, usually the morning after. Each value is
pushed with the timestamp of the day it belongs to (local midnight in Zurich),
so a graph shows it on the right day however late it arrived. Values NeoVac
marks as interpolated are skipped until a measured value replaces them.

This uses the web app's undocumented API, logged in with your own myEnergy
account. It can break whenever NeoVac changes the app. The login flow was
worked out by [ha-neovac](https://github.com/mats-21/ha-neovac), a Home
Assistant integration for the same API.

## What it writes

One series per usage unit and category:

```
neovac_daily_consumption{usage_unit="123456",category="water",unit="l"} 441.17 1796943600000
neovac_daily_consumption{usage_unit="123456",category="heating",unit="kWh"} 16.59 1796943600000
```

Categories are `water`, `water_warm`, `water_cold` and `heating` by default.
Ones your flat doesn't have are skipped.

In Grafana, a bar chart of `neovac_daily_consumption{category="water"}` with
the interval set to `1d` shows litres per day. Sum over a range with
`sum_over_time(neovac_daily_consumption{category="heating"}[30d])`.

## Configuration

| Variable                | Default                             | Meaning                                                        |
| ----------------------- | ----------------------------------- | -------------------------------------------------------------- |
| `NEOVAC_EMAIL`          | (required)                          | myEnergy login                                                 |
| `NEOVAC_PASSWORD`       | (required)                          | myEnergy password                                              |
| `VM_URL`                | (required)                          | VictoriaMetrics base URL, e.g. `http://victoriametrics:8428`   |
| `STATE_FILE`            | `/data/state.json`                  | Which days were already pushed                                 |
| `NEOVAC_CATEGORIES`     | `Water,WaterWarm,WaterCold,Heating` | Categories to fetch, as the API names them                     |
| `NEOVAC_LOOKBACK_DAYS`  | `10`                                | Days fetched on each run, to catch late values                 |
| `NEOVAC_BACKFILL_DAYS`  | `730`                               | Days fetched the first time a series is seen                   |
| `NEOVAC_INTERVAL_HOURS` | `6`                                 | Time between runs                                              |
| `HEALTHCHECK_URL`       | (none)                              | healthchecks.io URL, pinged after each run (`/fail` on errors) |

It runs in a loop by default. `--once` runs a single time and exits non-zero
on failure, for cron.

## Not pushing twice

VictoriaMetrics keeps every sample it is sent, so the same day pushed twice
would count twice in a sum. The state file records which days were pushed
for each series, and only new ones are sent. It is written after every
series, so a run that fails halfway doesn't resend what it already sent.
Losing the state file means the next run backfills again: either keep it on
a volume, or turn on deduplication in VictoriaMetrics
(`-dedup.minScrapeInterval=1d`).

Check that VictoriaMetrics keeps data long enough (`-retentionPeriod`). This
data is only interesting over years.

## Running it

```yaml
services:
  neovac-collector:
    image: ghcr.io/acoster/neovac-collector:0.1.1
    restart: unless-stopped
    environment:
      NEOVAC_EMAIL: ${NEOVAC_EMAIL}
      NEOVAC_PASSWORD: ${NEOVAC_PASSWORD}
      VM_URL: http://victoriametrics:8428
      HEALTHCHECK_URL: ${NEOVAC_HC_URL}
    volumes:
      - neovac-state:/data

volumes:
  neovac-state:
```

The container runs as `nobody` (65534). With a bind mount instead of a named
volume, `chown 65534:65534` the host directory first.

Images are built for amd64 and arm64. Releases come from tags: pushing
`v1.2.3` publishes `1.2.3`, `1.2`, `1` and `latest`. Every push to `main`
also publishes `main`, for trying things out before a release.

To release, tag a commit on `main` and push the tag:

```sh
git tag v0.1.1 && git push origin v0.1.1
```

## Development

```sh
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

The tests run the collector against fake NeoVac, auth and VictoriaMetrics
servers, including the login redirects, an expired session and a wrong
password.

## License

Licensed under the [Apache License 2.0](LICENSE).
