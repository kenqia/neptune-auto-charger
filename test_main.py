import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, call, patch

import main
from config import BASE_URL, POWER_OFF_WINDOW_END_MINUTE


def record_at(end_time: datetime) -> dict:
    return {
        "devaddress": "50559154",
        "devport": "1",
        "endtype": 39,
        "enddt": int(end_time.timestamp() * 1000),
    }


class FakeResponse:
    def __init__(self, payload: dict):
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    async def json(self):
        return self.payload


class FakeSession:
    def __init__(self, device_infos):
        self.device_infos = list(device_infos)
        self.requests = []

    def post(self, url, data, headers):
        endpoint = url.rsplit("/", 1)[-1]
        self.requests.append((endpoint, dict(data)))

        if endpoint == "getUserInfo":
            return FakeResponse({"success": True, "obj": {"readyaccountmoney": 539}})

        if endpoint == "getChargeLog":
            return FakeResponse({"success": True, "obj": [record_at(datetime.now(main.TZ_BEIJING))]})

        if endpoint == "getDeviceInfo":
            return FakeResponse({"success": True, "obj": self.device_infos.pop(0)})

        if endpoint == "beginCharge":
            return FakeResponse({"success": False, "msg": "不应在端口状态变化后启动"})

        raise AssertionError(f"Unexpected endpoint: {endpoint}")


class PowerOffWindowTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 9, 21, 6, 7, tzinfo=main.TZ_BEIJING)

    def test_window_accepts_the_new_00_35_upper_boundary(self):
        end_time = datetime(2026, 9, 21, 0, 35, tzinfo=main.TZ_BEIJING)

        result = main.find_power_off_record([record_at(end_time)], now=self.now)

        self.assertIsNotNone(result)
        self.assertEqual(POWER_OFF_WINDOW_END_MINUTE, 35)

    def test_window_rejects_records_after_00_35(self):
        end_time = datetime(2026, 9, 21, 0, 36, tzinfo=main.TZ_BEIJING)

        result = main.find_power_off_record([record_at(end_time)], now=self.now)

        self.assertIsNone(result)

    def test_window_keeps_the_previous_day_23_30_lower_boundary(self):
        end_time = datetime(2026, 9, 20, 23, 30, tzinfo=main.TZ_BEIJING)

        result = main.find_power_off_record([record_at(end_time)], now=self.now)

        self.assertIsNotNone(result)


class PortRecheckTest(unittest.IsolatedAsyncioTestCase):
    async def test_does_not_start_charge_when_port_becomes_busy_before_start(self):
        session = FakeSession(
            [
                {"portstatur": "000000000000"},
                {"portstatur": "100000000000"},
            ]
        )
        record = record_at(datetime.now(main.TZ_BEIJING) - timedelta(minutes=5))

        with patch.object(main, "find_power_off_record", return_value=record):
            result, message = await main.try_charge(session)

        self.assertEqual(result, main.ChargeResult.PORT_BUSY)
        self.assertIn("非空闲", message)
        self.assertEqual(
            [endpoint for endpoint, _ in session.requests].count("getDeviceInfo"),
            2,
        )
        self.assertNotIn("beginCharge", [endpoint for endpoint, _ in session.requests])


class TransportSecurityTest(unittest.TestCase):
    def test_api_base_url_uses_https(self):
        self.assertTrue(BASE_URL.startswith("https://"))



class DryRunAndExitStatusTest(unittest.IsolatedAsyncioTestCase):
    async def test_dry_run_never_calls_begin_charge(self):
        session = FakeSession([{"portstatur": "000000000000"}])
        record = record_at(datetime.now(main.TZ_BEIJING))
        with patch.object(main, "find_power_off_record", return_value=record), \
             patch.object(main, "begin_charge", new_callable=AsyncMock) as begin:
            result, _ = await main.try_charge(session, dry_run=True)
        self.assertEqual(result, main.ChargeResult.DRY_RUN)
        begin.assert_not_awaited()
        self.assertNotIn("beginCharge", [name for name, _ in session.requests])

    async def test_preview_error_returns_nonzero_exit_status(self):
        with patch.object(main, "validate_config", return_value=[]), \
             patch.object(main, "try_charge", new_callable=AsyncMock,
                          return_value=(main.ChargeResult.ERROR, "mock failure")):
            self.assertEqual(await main.main(dry_run=True), 1)

    async def test_no_record_returns_zero_exit_status(self):
        with patch.object(main, "validate_config", return_value=[]), \
             patch.object(main, "try_charge", new_callable=AsyncMock,
                          return_value=(main.ChargeResult.NO_RECORD, "no matching record")):
            self.assertEqual(await main.main(dry_run=True), 0)


class MorningRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_does_not_start_when_station_reports_closed_even_with_a_free_port(self):
        session = FakeSession([{"isWorkTime": 0, "portstatur": "000000000000"}])
        record = record_at(datetime(2026, 12, 3, 0, 5, tzinfo=main.TZ_BEIJING))
        with patch.object(main, "find_power_off_record", return_value=record):
            result, _ = await main.try_charge(session)

        self.assertEqual(result, main.ChargeResult.OUTSIDE_WORK_TIME)
        self.assertNotIn("beginCharge", [name for name, _ in session.requests])

    async def test_invalid_order_does_not_mask_a_failed_recovery(self):
        now = datetime(2026, 12, 3, 6, 5, tzinfo=main.TZ_BEIJING)
        outage = record_at(now.replace(hour=0))
        orders = [outage, {
            **outage,
            "dealmark": 2,
            "createDate": int(now.timestamp() * 1000),
        }]
        session = FakeSession([{"portstatur": "100000000000"}])
        with patch.object(main, "get_charge_log", return_value=orders), \
             patch.object(main, "find_power_off_record", return_value=outage):
            result, _ = await main.try_charge(session)

        self.assertEqual(result, main.ChargeResult.PORT_BUSY)

    async def test_existing_order_on_same_port_prevents_a_second_start(self):
        now = datetime(2026, 12, 3, 6, 5, tzinfo=main.TZ_BEIJING)
        outage = record_at(now.replace(hour=0))
        orders = [outage, {
            **outage,
            "dealmark": "0",
            "devport": "01",
            "createDate": int(now.timestamp() * 1000),
            "enddt": None,
        }]
        session = FakeSession([])
        with patch.object(main, "get_charge_log", return_value=orders), \
             patch.object(main, "find_power_off_record", return_value=outage):
            result, message = await main.try_charge(session)

        self.assertEqual(result, main.ChargeResult.ALREADY_RECOVERED)
        self.assertIn("06:05:00", message)
        self.assertNotIn("beginCharge", [name for name, _ in session.requests])

    async def test_failed_history_query_is_not_an_empty_history(self):
        session = FakeSession([])
        session.post = lambda url, data, headers: FakeResponse(
            {"success": True, "obj": {"readyaccountmoney": 539}}
            if url.endswith("getUserInfo") else {"success": False}
        )

        result, _ = await main.try_charge(session)

        self.assertEqual(result, main.ChargeResult.ERROR)

    async def test_keeps_polling_after_missing_history_and_offline_port(self):
        now = datetime(2026, 12, 3, 5, 57, tzinfo=main.TZ_BEIJING)
        with patch.object(main, "validate_config", return_value=[]), \
             patch.object(main, "beijing_now", side_effect=[
                 now, now, now, now + timedelta(minutes=2),
                 now + timedelta(minutes=2), now + timedelta(minutes=4),
             ]), \
             patch.object(main, "try_charge", new_callable=AsyncMock, side_effect=[
                 (main.ChargeResult.NO_RECORD, "history not posted yet"),
                 (main.ChargeResult.PORT_BUSY, "station unavailable"),
                 (main.ChargeResult.SUCCESS, "device confirmed"),
             ]) as attempt, \
             patch.object(main.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            self.assertEqual(await main.main(morning=True), 0)
            self.assertEqual(attempt.await_count, 3)
            self.assertEqual(sleep.await_args_list, [call(120), call(120)])

    async def test_late_workflow_skips_neptune_requests(self):
        now = datetime(2026, 12, 3, 7, tzinfo=main.TZ_BEIJING)
        with patch.object(main, "validate_config", return_value=[]), \
             patch.object(main, "beijing_now", return_value=now), \
             patch.object(main, "try_charge", new_callable=AsyncMock) as attempt:
            self.assertEqual(await main.main(morning=True), 1)
            attempt.assert_not_awaited()

if __name__ == "__main__":
    unittest.main()
