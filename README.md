<p align="center">
  <img src="assets/logo.png" alt="weewx-reservoir logo" width="240">
</p>

# weewx-reservoir

[![CI](https://github.com/ziti/weewx-reservoir/actions/workflows/ci.yml/badge.svg)](https://github.com/ziti/weewx-reservoir/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/ziti/weewx-reservoir?sort=semver)](https://github.com/ziti/weewx-reservoir/releases)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)

A [WeeWX](https://weewx.com) extension that augments weather archive records with lake level and precipitation data from the [USGS Water Data API](https://api.waterdata.usgs.gov/) (OGC API v1, `latest-continuous` collection).

On each archive interval the extension supplies the latest reading from a configured USGS monitoring site and adds it to the WeeWX record, making it available to skins, reports, and the database like any other observation. The USGS feed is only fetched every `min_fetch_interval` seconds (the gauge itself updates every 15–60 minutes); in between, the last reading is reused.

## How It Works

`weewx-reservoir` runs as a WeeWX data service. On each archive interval it:

1. Retrieves the latest observation from a configured USGS monitoring site.
2. Caches the response to avoid unnecessary requests to the USGS API.
3. Adds the reservoir observations to the current WeeWX archive record.
4. Stores them alongside normal weather observations for use by skins, reports, graphs, and historical queries.

The extension currently supports reservoir surface elevation and precipitation observations exposed by the configured USGS site.

## Observation Types Added

| Field | WeeWX unit group | USGS parameter | Description |
|---|---|---|---|
| `lakeSurfaceLevel` | `group_altitude` | `62614` (instantaneous, `ft`) | Lake/reservoir water surface elevation above NGVD 1929 |
| `lakePrecipitation` | `group_rain` | `00045` (`in`) | Precipitation recorded at the USGS gauge |

A USGS series is used only if its parameter code, statistic and unit all match the table, and each field is checked for freshness against its own observation time.

> **Note on `lakePrecipitation`:** USGS parameter `00045` is labelled "Precipitation, total" and its meaning varies by site — it may be an interval total or a running daily total that resets at midnight. `group_rain` in WeeWX expects a per-interval amount. Check what your site actually reports before relying on aggregates like `$day.lakePrecipitation.sum`.

## Requirements

- WeeWX 5.x (uses `weewx.engine`; `weectl`)
- Python `requests` library (`pip install requests`)

## Installation

Install the latest release with `weectl`:

```sh
weectl extension install https://github.com/ziti/weewx-reservoir/releases/latest/download/weewx-reservoir.zip
```

Restart WeeWX:

```sh
sudo systemctl restart weewx
```

Add the observation columns to your WeeWX database:

```sh
weectl database add-column lakeSurfaceLevel --type REAL -y
weectl database add-column lakePrecipitation --type REAL -y
```

The installer adds a `[Reservoir]` section to `weewx.conf` and registers the extension as a WeeWX data service.

## Configuration

After installation, edit `weewx.conf` and locate the `[Reservoir]` section:

```ini
[Reservoir]
    # USGS site ID — find yours at https://waterdata.usgs.gov/nwis/rt
    site = 08063010

    # Unit system the USGS values are reported in: US, METRIC, or METRICWX
    unit_system = US

    # Set to false to disable without uninstalling
    enable = true

    # Seconds between USGS fetches; the reading is reused in between
    min_fetch_interval = 900

    # Skip a reading whose own timestamp is older than this (frozen feed)
    max_reading_age = 3600

    # HTTP request timeout, seconds
    timeout = 10

    # Optional: pin a field to one USGS time_series_id. Only needed if your
    # site publishes more than one matching series (the log will say so).
    # level_series_id =
    # precipitation_series_id =
```

After a failed fetch (timeout, HTTP error such as 429, or an unparseable response) the extension backs off before retrying: 5 minutes, doubling per consecutive failure up to an hour, or longer if USGS sends `Retry-After`. In the meantime it keeps using cached values only while each is younger than `max_reading_age`.

### Finding Your USGS Site ID

1. Go to https://waterdata.usgs.gov/nwis/rt
2. Select your state and the parameter types you want (e.g. "Lake/Res. Elevation" and "Precipitation").
3. The site ID is the numeric code shown in the URL or results table (e.g. `08063010`). A bare number is treated as a USGS site; an agency-prefixed ID such as `USGS-08063010` is also accepted.
4. To see what your site publishes, open
   `https://api.waterdata.usgs.gov/ogcapi/v1/collections/latest-continuous/items?monitoring_location_id=USGS-<site>&parameter_code=62614,00045`
   (replace `<site>`).

> Your selected USGS site must publish parameter 62614 for reservoir elevation and/or 00045 for precipitation. Sites that do not publish a supported parameter simply will not populate that observation.

## Displaying Data in Skins

`lakeSurfaceLevel` and `lakePrecipitation` are available as standard WeeWX observations. Example Cheetah template tags:

```
Current lake level: $current.lakeSurfaceLevel
```

For `$day.*` / `$week.*` aggregates the observation also needs a daily-summary table:

```sh
weectl database rebuild-daily --date=YYYY-mm-dd   # or a range; slow on a large DB
```

## Development & Testing

The test suite runs without a WeeWX installation — all WeeWX modules are stubbed at import time.

```sh
python3 -m venv .venv
.venv/bin/pip install pytest requests
.venv/bin/pytest tests/ -v
# or, with no extra deps:
python3 -m unittest discover -s tests
```

| Class | Covers |
|---|---|
| `TestParseLatestContinuous` | v1 GeoJSON parsing: series selection by parameter code, statistic and unit; multiple series and pinning; per-field observation times; valid zero rain; invalid values and times; missing series; malformed responses |
| `TestReservoirInit` | Config reading (incl. the `enabled` alias, overridable intervals and series pins), site ID prefixing, missing site, invalid unit system, enable/disable |
| `TestReservoirNewArchiveRecord` | Fetch path: v1 request for the configured site with a timeout, record update and unit conversion, per-field freshness, timeouts, HTTP errors incl. 429, non-JSON responses, caching, fresh-only cache fallback, retry backoff and `Retry-After` |

## Uninstall

```sh
weectl extension uninstall reservoir
sudo systemctl restart weewx
```

## Version History

See [CHANGELOG.md](CHANGELOG.md) for the full history. Recent releases:

| Version | Notes |
|---|---|
| 1.2.0 | Migrate to the USGS Water Data API v1 (legacy API retires 2027-02-22); per-field freshness, explicit series selection, retry backoff |
| 1.1.0 | Response caching, stale-reading detection, configurable timeouts, and improved USGS parsing |
| 1.0.3 | HTTP and parsing performance improvements |
| 1.0.2 | Unit tests and documentation |
| 1.0.1 | Bug fixes |
| 1.0.0 | Initial release |

## Contributing

Bug reports and pull requests are welcome. Please read
[CONTRIBUTING.md](CONTRIBUTING.md) first — it covers the coding standard,
commit-message convention, and what a good PR looks like. All participation is
governed by the [Code of Conduct](CODE_OF_CONDUCT.md).

Security issues: see [SECURITY.md](SECURITY.md).

## License

Distributed under the terms of the **GNU General Public License v3.0**. See
[LICENSE](LICENSE).
