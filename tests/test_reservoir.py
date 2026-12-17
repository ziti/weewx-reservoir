"""Unit tests for weewx-reservoir.

Can be run without a WeeWX installation:

    python -m pytest tests/
    # or
    python tests/test_reservoir.py
"""
import copy
import json
import logging
import sys
import types
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import requests

# The service logs on its error paths; keep that out of the test output.
logging.disable(logging.CRITICAL)


# ---------------------------------------------------------------------------
# Stub WeeWX modules so tests run without WeeWX installed
# ---------------------------------------------------------------------------

def _make_weewx_stubs():
    weewx_mod = types.ModuleType('weewx')
    weewx_mod.NEW_ARCHIVE_RECORD = 'NEW_ARCHIVE_RECORD'

    units_mod = types.ModuleType('weewx.units')
    units_mod.obs_group_dict = {}
    units_mod.unit_constants = {'US': 1, 'METRIC': 16, 'METRICWX': 17}
    # Return the record unchanged so tests can inspect values directly
    units_mod.to_std_system = MagicMock(side_effect=lambda record, _target: dict(record))
    weewx_mod.units = units_mod

    engine_mod = types.ModuleType('weewx.engine')

    class StdService:
        def __init__(self, engine, config_dict):
            self._bindings = {}

        def bind(self, event, handler):
            self._bindings[event] = handler

    engine_mod.StdService = StdService
    weewx_mod.engine = engine_mod

    weeutil_mod = types.ModuleType('weeutil')
    weeutil_util = types.ModuleType('weeutil.weeutil')
    weeutil_util.to_bool = lambda v: str(v).strip().lower() not in ('false', '0', 'no')
    weeutil_util.to_int = lambda v: int(v)
    weeutil_mod.weeutil = weeutil_util

    sys.modules['weewx'] = weewx_mod
    sys.modules['weewx.units'] = units_mod
    sys.modules['weewx.engine'] = engine_mod
    sys.modules['weeutil'] = weeutil_mod
    sys.modules['weeutil.weeutil'] = weeutil_util


_make_weewx_stubs()

# Place bin/ on the path so `user.reservoir` is importable
sys.path.insert(0, 'bin')
import user.reservoir as reservoir  # noqa: E402
from user.reservoir import Reservoir, parse_latest_continuous  # noqa: E402

# ---------------------------------------------------------------------------
# Sample USGS Water Data API v1 responses
# ---------------------------------------------------------------------------

LEVEL_ID = '148dd7743f974a9ab919f6e240452ce1'
PRECIP_ID = '41b7089563614bab91820c60ad3dd541'
SAMPLE_TIME = '2026-12-17T20:15:00+00:00'
SAMPLE_OBSERVED = datetime(2026, 12, 17, 20, 15, tzinfo=timezone.utc).timestamp()


def _feature(code, value, unit, stat='00011', series=None, time_=SAMPLE_TIME, qualifier=None):
    return {
        'type': 'Feature',
        'id': 'feature-%s-%s' % (code, series),
        'geometry': None,
        'properties': {
            'time_series_id': series or 'series-%s' % code,
            'monitoring_location_id': 'USGS-08063010',
            'parameter_code': code,
            'statistic_id': stat,
            'time': time_,
            'value': value,
            'unit_of_measure': unit,
            'approval_status': 'Provisional',
            'qualifier': qualifier,
            'last_modified': '2026-12-17T20:20:28.632806+00:00',
            'method_category': None,
        },
    }


def _collection(*features):
    return {'type': 'FeatureCollection', 'features': list(features),
            'numberReturned': len(features), 'links': []}


# Shape of a real Cedar Creek Reservoir (USGS-08063010) latest-continuous
# response, including series we must ignore (wind speed/direction, storage).
SAMPLE = _collection(
    _feature('00035', '3.3', 'mph', series='76bd363d0442469d9e4418924daa7728'),
    _feature('00054', '411300', 'Acre-ft', series='85aa56d24e9540928fae0dfbf19cb87c'),
    _feature('00036', '4', 'deg', series='a62cfa436b524a31861b5a1b0be9e2c5'),
    _feature('62614', '314.56', 'ft', series=LEVEL_ID),
    _feature('00045', '0.12', 'in', stat=None, series=PRECIP_ID),
)


def _sample_with(**props_by_code):
    """SAMPLE with properties of the given parameter codes overridden, e.g.
    ``_sample_with(p62614={'value': None})``."""
    payload = copy.deepcopy(SAMPLE)
    for key, props in props_by_code.items():
        for feature in payload['features']:
            if feature['properties']['parameter_code'] == key[1:]:
                feature['properties'].update(props)
    return payload


# ---------------------------------------------------------------------------
# parse_latest_continuous()
# ---------------------------------------------------------------------------

class TestParseLatestContinuous(unittest.TestCase):

    def test_parses_surface_level(self):
        obs = parse_latest_continuous(SAMPLE)['lakeSurfaceLevel']
        self.assertAlmostEqual(obs.value, 314.56)
        self.assertEqual(obs.series_id, LEVEL_ID)

    def test_parses_precipitation(self):
        obs = parse_latest_continuous(SAMPLE)['lakePrecipitation']
        self.assertAlmostEqual(obs.value, 0.12)
        self.assertEqual(obs.series_id, PRECIP_ID)

    def test_ignores_other_parameters(self):
        self.assertEqual(set(parse_latest_continuous(SAMPLE)),
                         {'lakeSurfaceLevel', 'lakePrecipitation'})

    def test_values_are_floats(self):
        reading = parse_latest_continuous(SAMPLE)
        self.assertIsInstance(reading['lakeSurfaceLevel'].value, float)
        self.assertIsInstance(reading['lakePrecipitation'].value, float)

    def test_zero_rain_is_valid(self):
        reading = parse_latest_continuous(_sample_with(p00045={'value': '0.00'}))
        self.assertEqual(reading['lakePrecipitation'].value, 0.0)

    def test_numeric_json_value_accepted(self):
        reading = parse_latest_continuous(_sample_with(p62614={'value': 314.5}))
        self.assertEqual(reading['lakeSurfaceLevel'].value, 314.5)

    def test_observation_time_per_field(self):
        later = '2026-12-17T20:30:00Z'
        reading = parse_latest_continuous(_sample_with(p00045={'time': later}))
        self.assertEqual(reading['lakeSurfaceLevel'].observed, SAMPLE_OBSERVED)
        self.assertEqual(reading['lakePrecipitation'].observed, SAMPLE_OBSERVED + 900)

    def test_non_utc_offset_parsed(self):
        reading = parse_latest_continuous(
            _sample_with(p62614={'time': '2026-12-17T14:15:00-06:00'}))
        self.assertEqual(reading['lakeSurfaceLevel'].observed, SAMPLE_OBSERVED)

    def test_invalid_values_omitted(self):
        for bad in (None, '', 'Ice', 'Eqp', '***', 'NaN', 'inf', True, [1]):
            with self.subTest(value=bad):
                reading = parse_latest_continuous(_sample_with(p62614={'value': bad}))
                self.assertNotIn('lakeSurfaceLevel', reading)
                self.assertIn('lakePrecipitation', reading)

    def test_invalid_time_omitted(self):
        for bad in (None, '', 'yesterday', '2026-12-17T20:15:00', 12345):
            with self.subTest(time=bad):
                reading = parse_latest_continuous(_sample_with(p62614={'time': bad}))
                self.assertNotIn('lakeSurfaceLevel', reading)

    def test_missing_series_omitted(self):
        payload = _collection(_feature('62614', '314.56', 'ft', series=LEVEL_ID))
        reading = parse_latest_continuous(payload)
        self.assertIn('lakeSurfaceLevel', reading)
        self.assertNotIn('lakePrecipitation', reading)

    def test_empty_collection(self):
        self.assertEqual(parse_latest_continuous(_collection()), {})

    def test_wrong_unit_rejected(self):
        reading = parse_latest_continuous(_sample_with(p62614={'unit_of_measure': 'm'}))
        self.assertNotIn('lakeSurfaceLevel', reading)

    def test_unit_match_is_case_insensitive(self):
        reading = parse_latest_continuous(_sample_with(p62614={'unit_of_measure': 'FT'}))
        self.assertIn('lakeSurfaceLevel', reading)

    def test_wrong_statistic_rejected(self):
        # e.g. a daily mean (00003) must never stand in for the instantaneous value
        reading = parse_latest_continuous(_sample_with(p62614={'statistic_id': '00003'}))
        self.assertNotIn('lakeSurfaceLevel', reading)

    def test_precipitation_accepts_instantaneous_statistic(self):
        reading = parse_latest_continuous(_sample_with(p00045={'statistic_id': '00011'}))
        self.assertIn('lakePrecipitation', reading)

    def test_multiple_series_skipped_without_pin(self):
        payload = copy.deepcopy(SAMPLE)
        payload['features'].append(_feature('62614', '1.00', 'ft', series='other'))
        reading = parse_latest_continuous(payload)
        self.assertNotIn('lakeSurfaceLevel', reading)
        self.assertIn('lakePrecipitation', reading)

    def test_multiple_series_resolved_by_pin(self):
        payload = copy.deepcopy(SAMPLE)
        payload['features'].append(_feature('62614', '1.00', 'ft', series='other'))
        reading = parse_latest_continuous(payload, {'lakeSurfaceLevel': LEVEL_ID})
        self.assertAlmostEqual(reading['lakeSurfaceLevel'].value, 314.56)

    def test_pinned_series_absent_omits_field(self):
        reading = parse_latest_continuous(SAMPLE, {'lakeSurfaceLevel': 'nope'})
        self.assertNotIn('lakeSurfaceLevel', reading)
        self.assertIn('lakePrecipitation', reading)

    def test_malformed_features_skipped(self):
        payload = copy.deepcopy(SAMPLE)
        payload['features'] += [None, 'x', {'properties': None}, {}]
        self.assertEqual(set(parse_latest_continuous(payload)),
                         {'lakeSurfaceLevel', 'lakePrecipitation'})

    def test_non_collection_raises_value_error(self):
        for bad in (None, [], 'text', {}, {'features': None}, {'type': 'Feature'}):
            with self.subTest(payload=bad), self.assertRaises(ValueError):
                parse_latest_continuous(bad)


# ---------------------------------------------------------------------------
# Reservoir.__init__()
# ---------------------------------------------------------------------------

class TestReservoirInit(unittest.TestCase):

    def _config(self, **overrides):
        cfg = {'Reservoir': {'site': '08063010', 'unit_system': 'US', 'enable': 'true'}}
        cfg['Reservoir'].update(overrides)
        return cfg

    def test_site_id_set_from_config(self):
        self.assertEqual(Reservoir(None, self._config()).site_id, '08063010')

    def test_bare_site_gets_usgs_prefix(self):
        svc = Reservoir(None, self._config())
        self.assertEqual(svc.params['monitoring_location_id'], 'USGS-08063010')

    def test_prefixed_site_used_as_is(self):
        svc = Reservoir(None, self._config(site='USGS-08063010'))
        self.assertEqual(svc.params['monitoring_location_id'], 'USGS-08063010')

    def test_requests_only_wanted_parameters(self):
        svc = Reservoir(None, self._config())
        self.assertEqual(set(svc.params['parameter_code'].split(',')), {'62614', '00045'})
        self.assertEqual(svc.params['f'], 'json')

    def test_series_pins_read_from_config(self):
        svc = Reservoir(None, self._config(level_series_id=' abc ',
                                           precipitation_series_id='def'))
        self.assertEqual(svc.series_ids,
                         {'lakeSurfaceLevel': 'abc', 'lakePrecipitation': 'def'})

    def test_series_pins_default_empty(self):
        self.assertEqual(Reservoir(None, self._config()).series_ids, {})

    def test_missing_site_raises_value_error(self):
        with self.assertRaises(ValueError):
            Reservoir(None, {'Reservoir': {'unit_system': 'US'}})

    def test_invalid_unit_system_raises_value_error(self):
        with self.assertRaises(ValueError):
            Reservoir(None, self._config(unit_system='IMPERIAL'))

    def test_disabled_does_not_bind_event(self):
        svc = Reservoir(None, self._config(enable='false'))
        self.assertNotIn('NEW_ARCHIVE_RECORD', svc._bindings)

    def test_enabled_binds_archive_record(self):
        svc = Reservoir(None, self._config())
        self.assertIn('NEW_ARCHIVE_RECORD', svc._bindings)

    def test_enabled_key_alias_accepted(self):
        """Older configs use 'enabled' rather than 'enable'."""
        cfg = {'Reservoir': {'site': '1', 'unit_system': 'US', 'enabled': 'false'}}
        self.assertNotIn('NEW_ARCHIVE_RECORD', Reservoir(None, cfg)._bindings)

    def test_config_overrides_defaults(self):
        svc = Reservoir(None, self._config(min_fetch_interval='120',
                                          max_reading_age='600', timeout='4'))
        self.assertEqual(svc.min_fetch_interval, 120)
        self.assertEqual(svc.max_reading_age, 600)
        self.assertEqual(svc.timeout, 4)

    def test_empty_reservoir_section_missing_site_raises(self):
        with self.assertRaises(ValueError):
            Reservoir(None, {'Reservoir': {}})


# ---------------------------------------------------------------------------
# Reservoir.new_archive_record()
# ---------------------------------------------------------------------------

def _response(payload=SAMPLE, status=200, headers=None, text=None):
    resp = MagicMock(status_code=status, headers=headers or {})
    if text is not None:
        resp.json.side_effect = json.JSONDecodeError('Expecting value', text, 0)
    else:
        resp.json.return_value = copy.deepcopy(payload)
    return resp


class TestReservoirNewArchiveRecord(unittest.TestCase):

    def setUp(self):
        patcher = patch('user.reservoir.requests.Session')
        self.mock_get = patcher.start().return_value.get
        self.addCleanup(patcher.stop)
        self.mock_get.return_value = _response()
        # Default clock: shortly after the sample observation.
        clock = patch('user.reservoir.time.time', return_value=SAMPLE_OBSERVED + 300)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def _service(self, **overrides):
        cfg = {'Reservoir': {'site': '08063010', 'unit_system': 'US', 'enable': 'true'}}
        cfg['Reservoir'].update(overrides)
        return Reservoir(None, cfg)

    def _run(self, svc):
        event = MagicMock()
        event.record = {'usUnits': 1, 'dateTime': 1700000000}
        svc.new_archive_record(event)
        return event.record

    def _assert_untouched(self, record):
        self.assertEqual(record, {'usUnits': 1, 'dateTime': 1700000000})

    # -- request ------------------------------------------------------------

    def test_request_targets_v1_latest_continuous(self):
        self._run(self._service(site='99887766'))
        args, kwargs = self.mock_get.call_args
        self.assertEqual(args[0], reservoir.BASE_URL)
        self.assertIn('/ogcapi/v1/collections/latest-continuous/items', args[0])
        self.assertEqual(kwargs['params']['monitoring_location_id'], 'USGS-99887766')
        self.assertEqual(kwargs['timeout'], 10)

    # -- record update ------------------------------------------------------

    def test_record_updated_with_surface_level_and_precipitation(self):
        record = self._run(self._service())
        self.assertAlmostEqual(record['lakeSurfaceLevel'], 314.56)
        self.assertAlmostEqual(record['lakePrecipitation'], 0.12)

    def test_zero_rain_written_to_record(self):
        self.mock_get.return_value = _response(_sample_with(p00045={'value': '0.00'}))
        record = self._run(self._service())
        self.assertEqual(record['lakePrecipitation'], 0.0)

    def test_unit_conversion_when_record_metric(self):
        units = sys.modules['weewx.units']
        units.to_std_system.reset_mock()
        event = MagicMock()
        event.record = {'usUnits': 16, 'dateTime': 1700000000}
        self._service().new_archive_record(event)
        data, target = units.to_std_system.call_args[0]
        self.assertEqual(target, 16)
        self.assertEqual(data['usUnits'], 1)
        self.assertAlmostEqual(data['lakeSurfaceLevel'], 314.56)

    def test_partial_update_when_only_level_present(self):
        self.mock_get.return_value = _response(
            _collection(_feature('62614', '314.56', 'ft', series=LEVEL_ID)))
        record = self._run(self._service())
        self.assertAlmostEqual(record['lakeSurfaceLevel'], 314.56)
        self.assertNotIn('lakePrecipitation', record)

    def test_no_recognised_series_leaves_record_unchanged(self):
        self.mock_get.return_value = _response(_collection(_feature('00035', '3', 'mph')))
        self._assert_untouched(self._run(self._service()))

    def test_invalid_values_leave_record_unchanged(self):
        self.mock_get.return_value = _response(
            _sample_with(p62614={'value': 'Ice'}, p00045={'value': None}))
        self._assert_untouched(self._run(self._service()))

    def test_multiple_series_without_pin_skips_field(self):
        payload = copy.deepcopy(SAMPLE)
        payload['features'].append(_feature('62614', '1.00', 'ft', series='other'))
        self.mock_get.return_value = _response(payload)
        record = self._run(self._service())
        self.assertNotIn('lakeSurfaceLevel', record)
        self.assertAlmostEqual(record['lakePrecipitation'], 0.12)

    def test_multiple_series_with_pin_uses_pinned(self):
        payload = copy.deepcopy(SAMPLE)
        payload['features'].append(_feature('62614', '1.00', 'ft', series='other'))
        self.mock_get.return_value = _response(payload)
        record = self._run(self._service(level_series_id='other'))
        self.assertAlmostEqual(record['lakeSurfaceLevel'], 1.00)

    # -- freshness ----------------------------------------------------------

    def test_stale_reading_not_applied(self):
        self.clock.return_value = SAMPLE_OBSERVED + 7200
        self._assert_untouched(self._run(self._service(max_reading_age='3600')))

    def test_fresh_reading_applied_when_age_ok(self):
        self.clock.return_value = SAMPLE_OBSERVED + 600
        record = self._run(self._service(max_reading_age='3600'))
        self.assertAlmostEqual(record['lakeSurfaceLevel'], 314.56)

    def test_freshness_checked_per_field(self):
        old = '2026-12-17T17:15:00+00:00'  # 3 h before SAMPLE_TIME
        self.mock_get.return_value = _response(_sample_with(p00045={'time': old}))
        record = self._run(self._service(max_reading_age='3600'))
        self.assertAlmostEqual(record['lakeSurfaceLevel'], 314.56)
        self.assertNotIn('lakePrecipitation', record)

    # -- errors -------------------------------------------------------------

    def test_http_error_leaves_record_unchanged(self):
        self.mock_get.return_value = _response(status=503)
        self._assert_untouched(self._run(self._service()))

    def test_http_429_leaves_record_unchanged(self):
        self.mock_get.return_value = _response(status=429, headers={'Retry-After': '120'})
        self._assert_untouched(self._run(self._service()))

    def test_timeout_does_not_propagate(self):
        self.mock_get.side_effect = requests.Timeout('read timed out')
        self._assert_untouched(self._run(self._service()))

    def test_network_error_does_not_propagate(self):
        self.mock_get.side_effect = requests.ConnectionError('refused')
        self._assert_untouched(self._run(self._service()))

    def test_non_json_response_leaves_record_unchanged(self):
        self.mock_get.return_value = _response(text='<html>Service Unavailable</html>')
        self._assert_untouched(self._run(self._service()))

    def test_json_but_not_geojson_leaves_record_unchanged(self):
        self.mock_get.return_value = _response({'code': 'InvalidParameterValue'})
        self._assert_untouched(self._run(self._service()))

    # -- caching and retry throttling ---------------------------------------

    def test_reading_cached_between_calls(self):
        svc = self._service()
        self._run(svc)
        self._run(svc)
        self.assertEqual(self.mock_get.call_count, 1)

    def test_refetches_after_min_interval(self):
        svc = self._service()
        self._run(svc)
        self.clock.return_value += svc.min_fetch_interval + 1
        self._run(svc)
        self.assertEqual(self.mock_get.call_count, 2)

    def test_fresh_cached_values_used_when_fetch_fails(self):
        svc = self._service()
        self._run(svc)
        self.clock.return_value += svc.min_fetch_interval + 1  # obs now ~20 min old
        self.mock_get.side_effect = requests.Timeout('timed out')
        record = self._run(svc)
        self.assertAlmostEqual(record['lakeSurfaceLevel'], 314.56)

    def test_stale_cached_values_dropped_when_fetch_fails(self):
        svc = self._service(max_reading_age='3600')
        self._run(svc)
        self.clock.return_value = SAMPLE_OBSERVED + 3601
        self.mock_get.side_effect = requests.Timeout('timed out')
        self._assert_untouched(self._run(svc))

    def test_cached_values_expire_per_field(self):
        old = '2026-12-17T19:45:00+00:00'  # 30 min before SAMPLE_TIME
        self.mock_get.return_value = _response(_sample_with(p00045={'time': old}))
        svc = self._service(max_reading_age='3600')
        self._run(svc)
        self.clock.return_value = SAMPLE_OBSERVED + 2700  # precip 75 min old, level 45
        self.mock_get.side_effect = requests.Timeout('timed out')
        record = self._run(svc)
        self.assertIn('lakeSurfaceLevel', record)
        self.assertNotIn('lakePrecipitation', record)

    def test_successful_fetch_replaces_cache(self):
        svc = self._service()
        self._run(svc)
        self.clock.return_value += svc.min_fetch_interval + 1
        self.mock_get.return_value = _response(
            _collection(_feature('62614', '315.00', 'ft', series=LEVEL_ID)))
        record = self._run(svc)
        self.assertAlmostEqual(record['lakeSurfaceLevel'], 315.00)
        self.assertNotIn('lakePrecipitation', record)

    def test_failure_throttles_retries(self):
        self.mock_get.side_effect = requests.Timeout('timed out')
        svc = self._service()
        self._run(svc)
        self.clock.return_value += reservoir.RETRY_BASE - 1
        self._run(svc)
        self.assertEqual(self.mock_get.call_count, 1)
        self.clock.return_value += 2
        self._run(svc)
        self.assertEqual(self.mock_get.call_count, 2)

    def test_backoff_doubles_and_caps(self):
        self.mock_get.side_effect = requests.Timeout('timed out')
        svc = self._service()
        delays = []
        for _ in range(8):
            start = self.clock.return_value
            self._run(svc)
            delays.append(svc._next_fetch - start)
            self.clock.return_value = svc._next_fetch
        self.assertEqual(delays[:4], [300, 600, 1200, 2400])
        self.assertEqual(max(delays), reservoir.RETRY_MAX)

    def test_success_resets_backoff(self):
        svc = self._service()
        self.mock_get.side_effect = requests.Timeout('timed out')
        self._run(svc)
        self.clock.return_value = svc._next_fetch
        self._run(svc)  # second failure
        self.mock_get.side_effect = None
        self.clock.return_value = svc._next_fetch
        self._run(svc)
        self.assertEqual(svc._failures, 0)
        self.assertEqual(svc._next_fetch, self.clock.return_value + svc.min_fetch_interval)

    def test_429_retry_after_seconds_honoured(self):
        self.mock_get.return_value = _response(status=429, headers={'Retry-After': '1800'})
        svc = self._service()
        self._run(svc)
        self.assertEqual(svc._next_fetch, self.clock.return_value + 1800)

    def test_429_retry_after_http_date_honoured(self):
        self.clock.return_value = datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc).timestamp()
        self.mock_get.return_value = _response(
            status=429, headers={'Retry-After': 'Thu, 17 Dec 2026 21:00:00 GMT'})
        svc = self._service()
        self._run(svc)
        self.assertEqual(svc._next_fetch, self.clock.return_value + 3600)

    def test_short_retry_after_does_not_undercut_backoff(self):
        self.mock_get.return_value = _response(status=429, headers={'Retry-After': '5'})
        svc = self._service()
        self._run(svc)
        self.assertEqual(svc._next_fetch, self.clock.return_value + reservoir.RETRY_BASE)

    def test_huge_retry_after_capped(self):
        self.mock_get.return_value = _response(status=429, headers={'Retry-After': '999999'})
        svc = self._service()
        self._run(svc)
        self.assertEqual(svc._next_fetch,
                         self.clock.return_value + reservoir.RETRY_AFTER_MAX)

    def test_garbage_retry_after_ignored(self):
        self.mock_get.return_value = _response(status=429, headers={'Retry-After': 'soon'})
        svc = self._service()
        self._run(svc)
        self.assertEqual(svc._next_fetch, self.clock.return_value + reservoir.RETRY_BASE)


if __name__ == '__main__':
    unittest.main()
