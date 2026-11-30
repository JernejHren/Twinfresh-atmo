"""Unit tests for VENTS TwinFresh Atmo Mini protocol, client, and coordinator."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import socket
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
COMPONENT_DIR = ROOT / "custom_components" / "twinfresh_atmo"
sys.path.insert(0, str(COMPONENT_DIR))

import atmo_fan  # noqa: E402
from atmo_fan import (  # noqa: E402
    FUNC_READ,
    FUNC_RESPONSE,
    FUNC_WRITE_RETURN,
    HEADER_BYTES,
    PACKET_TYPE,
    AtmoFan,
    build_packet,
    chksum_bytes,
    decode,
    parse_response,
)


def _legacy_022_build_read_packet(device_id: str, password: str, param_id: int) -> bytes:
    """Exact read-packet builder from v0.2.2 for byte-for-byte equivalence checks."""
    id_hex = device_id.encode("ascii").hex()
    pwd_hex = password.encode("ascii").hex()
    header = f"02{len(device_id):02x}{id_hex}{len(password):02x}{pwd_hex}"
    body = f"{header}01{param_id:04x}"
    body_bytes = bytes.fromhex(body)
    crc = (sum(body_bytes) & 0xFFFF).to_bytes(2, "little").hex()
    return bytes.fromhex(f"fdfd{body}{crc}")


def _make_response_packet(
    device_id: str,
    password: str,
    payload_hex: str,
    func: int = FUNC_RESPONSE,
    packet_type: int = PACKET_TYPE,
    header: bytes = HEADER_BYTES,
    corrupt_crc: bool = False,
) -> bytes:
    """Construct a synthetic device reply packet for testing."""
    id_b = device_id.encode("ascii")
    pwd_b = password.encode("ascii")
    body = (
        bytes([packet_type, len(id_b)])
        + id_b
        + bytes([len(pwd_b)])
        + pwd_b
        + bytes([func])
        + bytes.fromhex(payload_hex)
    )
    crc = chksum_bytes(body)
    if corrupt_crc:
        crc = bytes([crc[0] ^ 0xFF, crc[1]])
    return header + body + crc


class TestProtocolPackets(unittest.TestCase):
    """Tests for packet building, checksums, response validation, and decoding."""

    DEVICE_ID = "002C004A4B465718"
    PASSWORD = "1111"

    def test_checksum_little_endian_and_wrap(self) -> None:
        self.assertEqual(chksum_bytes(b"\x01\x02\x03"), b"\x06\x00")
        # 257 * 0xFF = 65535 -> 0xFFFF; + 1 = 0x10000 -> wraps to 0x0000
        self.assertEqual(chksum_bytes(b"\xff" * 257 + b"\x01"), b"\x00\x00")

    def test_read_packet_equivalence_with_v022(self) -> None:
        for param_id in (0x0001, 0x0002, 0x0025, 0x007E, 0x00B7, 0x00B9):
            with self.subTest(param_id=hex(param_id)):
                new_pkt = build_packet(
                    self.DEVICE_ID,
                    self.PASSWORD,
                    FUNC_READ,
                    param_id.to_bytes(2, "big"),
                )
                old_pkt = _legacy_022_build_read_packet(
                    self.DEVICE_ID, self.PASSWORD, param_id
                )
                self.assertEqual(new_pkt, old_pkt)

    def test_parse_valid_response(self) -> None:
        # param 0x0002 = 0x03 (high speed)
        pkt = _make_response_packet(self.DEVICE_ID, self.PASSWORD, "0203")
        self.assertEqual(parse_response(pkt), {0x0002: "03"})

    def test_parse_rejects_bad_checksum(self) -> None:
        pkt = _make_response_packet(
            self.DEVICE_ID, self.PASSWORD, "0203", corrupt_crc=True
        )
        self.assertEqual(parse_response(pkt), {})

    def test_parse_rejects_bad_header_and_packet_type(self) -> None:
        bad_hdr = _make_response_packet(
            self.DEVICE_ID, self.PASSWORD, "0203", header=b"\xfe\xfe"
        )
        bad_type = _make_response_packet(
            self.DEVICE_ID, self.PASSWORD, "0203", packet_type=0x03
        )
        self.assertEqual(parse_response(bad_hdr), {})
        self.assertEqual(parse_response(bad_type), {})
        self.assertEqual(parse_response(b"\xfd\xfd\x02"), {})

    def test_parse_strictly_rejects_unexpected_function_code(self) -> None:
        for bad_func in (0x01, 0x03, 0x05, 0xFF):
            with self.subTest(bad_func=hex(bad_func)):
                pkt = _make_response_packet(
                    self.DEVICE_ID, self.PASSWORD, "0203", func=bad_func
                )
                self.assertEqual(parse_response(pkt), {})

    def test_write_packet_omits_zero_high_byte_and_encodes_multibyte(self) -> None:
        fan = AtmoFan("192.0.2.10", self.PASSWORD, self.DEVICE_ID)
        sent: list[bytes] = []

        def fake_exchange(sock, pkt, retries=1, resolved_ip=None, expected_param_id=None):
            sent.append(pkt)
            return {0x00B7: "01"}

        with patch.object(fan, "_exchange", side_effect=fake_exchange):
            self.assertTrue(fan.write_param(0x00B7, 1))
            self.assertTrue(fan.write_param(0x0105, 2))
            self.assertTrue(fan.write_param(0x0066, 0x0102))

        # 0x00B7 = 1 -> omits 0x00 high byte: payload "b701"
        self.assertEqual(
            sent[0],
            build_packet(self.DEVICE_ID, self.PASSWORD, FUNC_WRITE_RETURN, "b701"),
        )
        # 0x0105 = 2 -> non-zero high byte prefixed with 0xFF: "ff010502"
        self.assertEqual(
            sent[1],
            build_packet(self.DEVICE_ID, self.PASSWORD, FUNC_WRITE_RETURN, "ff010502"),
        )
        # 0x0066 = 0x0102 (2 bytes LE: 02 01) -> 0xFE <len=2> <lo=66> 02 01
        self.assertEqual(
            sent[2],
            build_packet(self.DEVICE_ID, self.PASSWORD, FUNC_WRITE_RETURN, "fe02660201"),
        )

    def test_machine_hours_decoding(self) -> None:
        # Jernej's unit: [35, 4, 148, 1] => 404d 4h 35m = 9700.6h
        self.assertEqual(decode(0x007E, "23049401"), 9700.6)
        # Zero hours
        self.assertEqual(decode(0x007E, "00000000"), 0.0)
        # 65d 12h 30m = 1572.5h
        self.assertEqual(decode(0x007E, "1e0c4100"), 1572.5)

    def test_unit_type_and_relay_status_decoding(self) -> None:
        self.assertEqual(decode(0x00B9, "1a00"), "TwinFresh Atmo Mini")
        self.assertEqual(decode(0x00B9, "1b00"), "TwinFresh Atmo")
        self.assertEqual(decode(0x0032, "00"), "off")
        self.assertEqual(decode(0x0032, "01"), "on")


class TestAtmoFanBehavior(unittest.TestCase):
    """Tests for UDP exchange, hostname resolution, mismatched replies, and commands."""

    DEVICE_ID = "002C004A4B465718"
    PASSWORD = "1111"

    def test_set_man_speed_always_writes_manual_mode_even_when_cached(self) -> None:
        fan = AtmoFan("192.0.2.10", self.PASSWORD, self.DEVICE_ID)
        fan.data[0x0002] = "manual"  # Stale cache already says "manual"

        calls: list[tuple[int, int]] = []

        def fake_write(param_id: int, value: int | str) -> bool:
            calls.append((param_id, int(value)))
            return True

        with patch.object(fan, "write_param", side_effect=fake_write):
            self.assertTrue(fan.set_man_speed(50))

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], 0x0044)
        self.assertEqual(calls[1], (0x0002, 0xFF))

    def test_hostname_resolved_dynamically_and_source_ip_checked(self) -> None:
        fan = AtmoFan("twinfresh.local", self.PASSWORD, self.DEVICE_ID)
        reply = _make_response_packet(self.DEVICE_ID, self.PASSWORD, "0203")

        fake_sock = MagicMock()
        # First datagram comes from wrong IP (ignored), second from resolved IP (accepted)
        fake_sock.recvfrom.side_effect = [
            (reply, ("192.0.2.99", 4000)),
            (reply, ("192.0.2.42", 4000)),
        ]

        with patch("atmo_fan.socket.gethostbyname", return_value="192.0.2.42") as mock_dns:
            parsed = fan._exchange(
                fake_sock,
                build_packet(self.DEVICE_ID, self.PASSWORD, FUNC_READ, "0002"),
                retries=0,
                expected_param_id=0x0002,
            )

        mock_dns.assert_called_once_with("twinfresh.local")
        fake_sock.sendto.assert_called_once()
        self.assertEqual(fake_sock.sendto.call_args[0][1], ("192.0.2.42", 4000))
        self.assertEqual(parsed, {0x0002: "03"})

    def test_late_mismatched_param_reply_is_discarded(self) -> None:
        fan = AtmoFan("192.0.2.10", self.PASSWORD, self.DEVICE_ID)
        late_reply = _make_response_packet(self.DEVICE_ID, self.PASSWORD, "0101")
        expected_reply = _make_response_packet(self.DEVICE_ID, self.PASSWORD, "0202")

        fake_sock = MagicMock()
        fake_sock.recvfrom.side_effect = [
            (late_reply, ("192.0.2.10", 4000)),
            (expected_reply, ("192.0.2.10", 4000)),
        ]

        with patch("atmo_fan.socket.gethostbyname", return_value="192.0.2.10"):
            val = fan.read_param(0x0002, sock=fake_sock)

        self.assertEqual(val, "medium")
        # Late reply for 0x0001 was discarded rather than stored
        self.assertNotIn(0x0001, fan.data)

    def test_only_mismatched_reply_before_timeout_returns_none(self) -> None:
        fan = AtmoFan("192.0.2.10", self.PASSWORD, self.DEVICE_ID)
        late_reply = _make_response_packet(self.DEVICE_ID, self.PASSWORD, "0101")

        fake_sock = MagicMock()
        fake_sock.recvfrom.side_effect = [
            (late_reply, ("192.0.2.10", 4000)),
            socket.timeout(),
            socket.timeout(),
        ]

        with patch("atmo_fan.socket.gethostbyname", return_value="192.0.2.10"), patch(
            "atmo_fan.time.sleep"
        ):
            val = fan.read_param(0x0002, sock=fake_sock)

        self.assertIsNone(val)
        self.assertNotIn(0x0001, fan.data)


class TestCoordinatorStaleTolerance(unittest.TestCase):
    """Tests for time-based stale-data tolerance in AtmoCoordinator."""

    @staticmethod
    def _load_coordinator_module():
        """Import coordinator.py with lightweight Home Assistant stubs."""
        class FakeUpdateFailed(Exception):
            pass

        class FakeDataUpdateCoordinator:
            def __init__(self, hass, logger, *, name, update_interval, config_entry=None):
                self.hass = hass
                self.logger = logger
                self.name = name
                self.update_interval = update_interval
                self.config_entry = config_entry

        stubs: dict[str, types.ModuleType] = {}

        def _mod(name: str, **attrs) -> types.ModuleType:
            m = types.ModuleType(name)
            for k, v in attrs.items():
                setattr(m, k, v)
            stubs[name] = m
            return m

        _mod("homeassistant")
        _mod("homeassistant.config_entries", ConfigEntry=object)
        _mod(
            "homeassistant.const",
            CONF_HOST="host",
            CONF_PASSWORD="password",
            CONF_PORT="port",
        )
        _mod("homeassistant.core", HomeAssistant=object)
        _mod("homeassistant.helpers")
        _mod("homeassistant.helpers.device_registry", DeviceInfo=dict)
        _mod(
            "homeassistant.helpers.update_coordinator",
            DataUpdateCoordinator=FakeDataUpdateCoordinator,
            UpdateFailed=FakeUpdateFailed,
        )
        _mod("homeassistant.util", slugify=lambda s: s.lower().replace(" ", "_"))

        pkg = _mod("twinfresh_atmo")
        pkg.__path__ = [str(COMPONENT_DIR)]

        with patch.dict(sys.modules, stubs):
            spec_const = importlib.util.spec_from_file_location(
                "twinfresh_atmo.const", COMPONENT_DIR / "const.py"
            )
            mod_const = importlib.util.module_from_spec(spec_const)
            sys.modules["twinfresh_atmo.const"] = mod_const
            spec_const.loader.exec_module(mod_const)

            sys.modules["twinfresh_atmo.atmo_fan"] = atmo_fan

            spec = importlib.util.spec_from_file_location(
                "twinfresh_atmo.coordinator", COMPONENT_DIR / "coordinator.py"
            )
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod, FakeUpdateFailed

    def test_stale_tolerance_is_time_based_not_poll_count(self) -> None:
        coord_mod, FakeUpdateFailed = self._load_coordinator_module()

        class FakeHass:
            async def async_add_executor_job(self, func, *args):
                return func(*args)

        class FakeEntry:
            data = {
                "host": "192.0.2.10",
                "password": "1111",
                "device_id": "002C004A4B465718",
                "port": 4000,
                "name": "TwinFresh",
            }
            options = {"update_interval": 600}

        coord = coord_mod.AtmoCoordinator(FakeHass(), FakeEntry())
        coord.fan.data = {0x0001: "on"}

        # Initial success at t = 1000.0
        with patch.object(coord.fan, "update", return_value=True), patch.object(
            coord_mod.time, "monotonic", return_value=1000.0
        ):
            res = asyncio.run(coord._async_update_data())
        self.assertEqual(res, {0x0001: "on"})

        # Miss at t = 1060.0 (60s <= 90s) -> returns cached data
        with patch.object(coord.fan, "update", return_value=False), patch.object(
            coord_mod.time, "monotonic", return_value=1060.0
        ):
            res = asyncio.run(coord._async_update_data())
        self.assertEqual(res, {0x0001: "on"})

        # Miss at t = 1091.0 (91s > 90s, even if only 1 poll at 600s interval) -> raises UpdateFailed
        with patch.object(coord.fan, "update", return_value=False), patch.object(
            coord_mod.time, "monotonic", return_value=1091.0
        ):
            with self.assertRaises(FakeUpdateFailed):
                asyncio.run(coord._async_update_data())


if __name__ == "__main__":
    unittest.main()
