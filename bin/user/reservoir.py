"""weewx-reservoir: add USGS lake/reservoir data to WeeWX archive records.

On each archive interval the service returns the latest values from the USGS
Water Data API (OGC API v1, ``latest-continuous`` collection) for a configured
monitoring location and merges these observations into the record:

    lakeSurfaceLevel  (group_altitude)  - USGS parameter 62614, surface elevation
                                          above NGVD 1929, feet
    lakePrecipitation (group_rain)      - USGS parameter 00045, gauge
                                          precipitation, inches

The USGS feed is only fetched every ``min_fetch_interval`` seconds (the gauge
itself updates every 15-60 minutes); in between, the last reading is reused.
Each field carries its own observation time, and a field older than
``max_reading_age`` is treated as a frozen series and skipped rather than
pinned into the archive. Failed fetches are retried with exponential backoff,
honouring ``Retry-After`` on HTTP 429/503.
"""

import logging
import math
import time
from collections import namedtuple
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests
import weewx
import weewx.units
from weeutil.weeutil import to_bool, to_int
from weewx.engine import StdService

log = logging.getLogger(__name__)

VERSION = "1.2.0"

BASE_URL = "https://api.waterdata.usgs.gov/ogcapi/v1/collections/latest-continuous/items"

# How each WeeWX field is matched to a USGS series. A series is used only if
# its parameter code, unit and statistic all match, so a site's other series
# (or a change of units upstream) can never leak into the wrong field.
SeriesSpec = namedtuple("SeriesSpec", ["field", "unit", "statistics"])

WANTED_SERIES = {
    # Lake or reservoir water surface elevation above NGVD 1929, feet;
    # instantaneous (statistic 00011).
    "62614": SeriesSpec("lakeSurfaceLevel", "ft", ("00011",)),
    # Precipitation, total, inches. USGS publishes the continuous series
    # without a statistic code; accept 00011 too.
    "00045": SeriesSpec("lakePrecipitation", "in", (None, "00011")),
}

# Backoff after a failed fetch: RETRY_BASE, doubling per consecutive failure,
# capped at RETRY_MAX. A server Retry-After is honoured up to RETRY_AFTER_MAX.
RETRY_BASE = 300
RETRY_MAX = 3600
RETRY_AFTER_MAX = 6 * 3600

# Register the custom observation types' unit groups. This must happen at import.
weewx.units.obs_group_dict["lakeSurfaceLevel"] = "group_altitude"
weewx.units.obs_group_dict["lakePrecipitation"] = "group_rain"

# value:     float
# observed:  epoch seconds of this value's own observation time
# series_id: the USGS time_series_id it came from
Observation = namedtuple("Observation", ["value", "observed", "series_id"])


def _parse_time(raw):
    """Parse an ISO 8601 timestamp with an explicit offset to epoch seconds."""
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.timestamp()


def _parse_value(raw):
    """Return ``raw`` as a finite float, or None. Zero is a valid value."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def parse_latest_continuous(payload, series_ids=None):
    """Parse a ``latest-continuous`` GeoJSON response.

    Returns ``{field: Observation}`` for each field whose series is found and
    whose latest value and time are valid. ``series_ids`` optionally pins a
    field to one USGS ``time_series_id``. If more than one series matches a
    field and none is pinned, that field is skipped rather than guessed.

    Raises ``ValueError`` if the payload is not a FeatureCollection.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
        raise ValueError("USGS response is not a GeoJSON FeatureCollection")
    series_ids = series_ids or {}

    candidates = {spec.field: [] for spec in WANTED_SERIES.values()}
    for feature in payload["features"]:
        props = feature.get("properties") if isinstance(feature, dict) else None
        if not isinstance(props, dict):
            continue
        spec = WANTED_SERIES.get(props.get("parameter_code"))
        if spec is None or props.get("statistic_id") not in spec.statistics:
            continue
        pinned = series_ids.get(spec.field)
        if pinned and props.get("time_series_id") != pinned:
            continue
        unit = str(props.get("unit_of_measure") or "").strip().lower()
        if unit != spec.unit:
            log.warning("USGS series %s for %s reports unit %r, expected %r; ignoring",
                        props.get("time_series_id"), spec.field, unit, spec.unit)
            continue
        candidates[spec.field].append(props)

    result = {}
    for field, matches in candidates.items():
        if not matches:
            continue
        if len(matches) > 1:
            log.error("USGS returned %d series for %s (%s); set its series id in "
                      "[Reservoir] to choose one. Skipping.", len(matches), field,
                      ", ".join(str(p.get("time_series_id")) for p in matches))
            continue
        props = matches[0]
        value = _parse_value(props.get("value"))
        observed = _parse_time(props.get("time"))
        if value is None or observed is None:
            log.debug("Invalid %s from USGS: value=%r time=%r qualifier=%r", field,
                      props.get("value"), props.get("time"), props.get("qualifier"))
            continue
        result[field] = Observation(value, observed, props.get("time_series_id"))
    return result


def _retry_after(response):
    """Return the Retry-After delay in seconds, or None."""
    raw = (response.headers or {}).get("Retry-After")
    if not raw:
        return None
    raw = raw.strip()
    if raw.isdigit():
        return int(raw)
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, int(when.timestamp() - time.time()))


class Reservoir(StdService):

    def __init__(self, engine, config_dict):
        super().__init__(engine, config_dict)
        self.http = None
        self._cache = None       # {field: Observation} from the last good fetch
        self._next_fetch = 0.0   # epoch seconds before which no fetch is attempted
        self._failures = 0       # consecutive failed fetches

        cfg = config_dict.get("Reservoir", {})
        log.info("weewx-reservoir version %s", VERSION)

        # Accept either key; the installer writes "enable".
        if not to_bool(cfg.get("enable", cfg.get("enabled", True))):
            log.info("Not enabled, exiting.")
            return

        self.site_id = cfg.get("site")
        if not self.site_id:
            raise ValueError("Reservoir: 'site' is required in [Reservoir]")
        self.site_id = str(self.site_id).strip()
        # The v1 API wants an agency-prefixed id; bare site numbers are USGS.
        location = self.site_id if "-" in self.site_id else "USGS-" + self.site_id

        unit_name = cfg.get("unit_system", "US").strip().upper()
        if unit_name not in weewx.units.unit_constants:
            raise ValueError("Reservoir: unknown unit_system: %s" % unit_name)
        self.unit_system = weewx.units.unit_constants[unit_name]

        self.timeout = to_int(cfg.get("timeout", 10))
        self.min_fetch_interval = to_int(cfg.get("min_fetch_interval", 900))
        self.max_reading_age = to_int(cfg.get("max_reading_age", 3600))

        # Optional pins for sites that publish more than one matching series.
        self.series_ids = {}
        for key, field in (("level_series_id", "lakeSurfaceLevel"),
                           ("precipitation_series_id", "lakePrecipitation")):
            if cfg.get(key):
                self.series_ids[field] = str(cfg[key]).strip()

        self.params = {
            "f": "json",
            "monitoring_location_id": location,
            "parameter_code": ",".join(WANTED_SERIES),
            "skipGeometry": "true",
            "limit": 100,
        }
        self.http = requests.Session()

        self.bind(weewx.NEW_ARCHIVE_RECORD, self.new_archive_record)

    def shutDown(self):
        if self.http is not None:
            self.http.close()

    def _fetch_failed(self, now, retry_after=None):
        """Schedule the next attempt with backoff and return the cached reading."""
        self._failures += 1
        delay = min(RETRY_BASE * 2 ** (self._failures - 1), RETRY_MAX)
        if retry_after is not None:
            delay = max(delay, min(retry_after, RETRY_AFTER_MAX))
        self._next_fetch = now + delay
        log.info("Next USGS attempt for site %s in %d s", self.site_id, delay)
        return self._cache

    def _get_reading(self):
        """Return the current ``{field: Observation}`` reading.

        Fetches only when ``min_fetch_interval`` (or, after a failure, the
        backoff delay) has passed. On failure the last good reading is
        returned; each value's age is checked by the caller."""
        now = time.time()
        if now < self._next_fetch:
            return self._cache

        try:
            response = self.http.get(BASE_URL, params=self.params, timeout=self.timeout)
        except requests.RequestException as e:
            log.error("USGS fetch failed for site %s: %s", self.site_id, e)
            return self._fetch_failed(now)

        if response.status_code != 200:
            log.error("USGS fetch failed for site %s: HTTP %s", self.site_id,
                      response.status_code)
            retry_after = (_retry_after(response)
                           if response.status_code in (429, 503) else None)
            return self._fetch_failed(now, retry_after)

        try:
            reading = parse_latest_continuous(response.json(), self.series_ids)
        except ValueError as e:  # includes JSON decode errors
            log.error("Could not parse USGS response for site %s: %s", self.site_id, e)
            return self._fetch_failed(now)

        self._cache = reading
        self._failures = 0
        self._next_fetch = now + self.min_fetch_interval
        return reading

    def new_archive_record(self, event):
        try:
            reading = self._get_reading()
            if not reading:
                return

            now = time.time()
            data = {}
            for field, obs in reading.items():
                age = now - obs.observed
                if age > self.max_reading_age:
                    log.warning("USGS %s for site %s is stale (%.0f min old); skipping",
                                field, self.site_id, age / 60)
                    continue
                data[field] = obs.value
            if not data:
                return

            data["usUnits"] = self.unit_system
            if self.unit_system != event.record["usUnits"]:
                data = weewx.units.to_std_system(data, event.record["usUnits"])
            event.record.update(data)
        except Exception:
            log.exception("Unexpected error adding USGS data for site %s", self.site_id)
