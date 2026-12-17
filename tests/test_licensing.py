"""授权测试 — 全 mock transport，不依赖网络。

覆盖：源码版不受限、官方构建 7 天试用、到期锁定、离线宽限、
激活/解绑、3 台上限提示、中文错误、CLI license 命令与抓取门控。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from omnicrawl.cli import app
from omnicrawl.licensing import (
    LicenseError,
    LicenseManager,
    is_official_build,
)

runner = CliRunner()
T0 = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


def lease_payload(clock, kind="trial", days=7, token="tok-1"):
    return {
        "lease": {
            "kind": kind,
            "expiresAt": (clock.now + timedelta(days=days)).isoformat(),
            "maxDevices": 3,
        },
        "deviceToken": token,
    }


def make_manager(tmp_path, transport, clock=None, official=True, env=None):
    return LicenseManager(
        state_path=tmp_path / "license.json",
        api_base="https://example.test/api/software-licenses",
        official=official,
        transport=transport,
        clock=clock or FakeClock(),
        env=env or {},
    )


class RecordingTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, url, payload):
        self.calls.append((url, dict(payload)))
        return self.handler(url, payload)


# ── 官方构建判定 / 源码版不受限 ─────────────────────────────────────


class TestOfficialBuild:
    def test_env_flag(self):
        assert is_official_build({"OMNICRAWL_OFFICIAL_BUILD": "1"}) is True
        assert is_official_build({"OMNICRAWL_OFFICIAL_BUILD": "0"}) is False
        # 仓库内无 _official_build.py 标记时，源码版默认不受限
        assert is_official_build({}) is False

    def test_source_build_unrestricted_no_network(self, tmp_path):
        def boom(url, payload):
            raise AssertionError("源码版不应联网校验")

        mgr = make_manager(tmp_path, boom, official=False)
        status = mgr.ensure_access()
        assert status.state == "unrestricted"
        assert status.allowed
        assert "Apache-2.0" in status.message


# ── 试用 ────────────────────────────────────────────────────────────


class TestTrial:
    def test_first_use_starts_7day_trial(self, tmp_path):
        clock = FakeClock()
        transport = RecordingTransport(
            lambda url, payload: (200, lease_payload(clock, "trial", 7))
        )
        mgr = make_manager(tmp_path, transport, clock)
        status = mgr.ensure_access()
        assert status.state == "trial"
        assert status.allowed
        assert status.days_remaining == pytest.approx(7, abs=0.01)
        url, payload = transport.calls[0]
        assert url.endswith("/trial")
        assert payload["productId"] == "omnicrawl"
        assert payload["deviceId"]
        assert payload["deviceName"]

    def test_trial_expired_locks_with_chinese_prompt(self, tmp_path):
        clock = FakeClock()
        transport = RecordingTransport(
            lambda url, payload: (200, lease_payload(clock, "trial", 7))
        )
        mgr = make_manager(tmp_path, transport, clock)
        mgr.ensure_access()
        # 到期 + 超过 3 天离线宽限，且刷新被服务端拒绝
        clock.advance(days=11)
        transport.handler = lambda url, payload: (403, {"message": "trial expired"})
        with pytest.raises(LicenseError, match="激活码"):
            mgr.ensure_access()
        # 数据/状态文件保留，激活入口仍在
        assert (tmp_path / "license.json").exists()
        assert mgr.status().state == "expired"
        assert not mgr.status().allowed

    def test_offline_first_use_local_trial_then_lock(self, tmp_path):
        clock = FakeClock()

        def offline(url, payload):
            raise ConnectionError("offline")

        mgr = make_manager(tmp_path, offline, clock)
        status = mgr.ensure_access()
        assert status.state == "trial"
        assert "离线" in status.message
        clock.advance(days=8)
        mgr2 = make_manager(tmp_path, offline, clock)
        with pytest.raises(LicenseError, match="试用已到期"):
            mgr2.ensure_access()

    def test_trial_already_used_server_rejection(self, tmp_path):
        transport = RecordingTransport(
            lambda url, payload: (409, {"message": "trial already used"})
        )
        mgr = make_manager(tmp_path, transport)
        with pytest.raises(LicenseError, match="试用已用完"):
            mgr.ensure_access()


# ── 激活 / 解绑 / 设备上限 ──────────────────────────────────────────


class TestActivate:
    def test_activate_success_code_not_stored(self, tmp_path):
        clock = FakeClock()
        transport = RecordingTransport(
            lambda url, payload: (200, lease_payload(clock, "active", 365))
        )
        mgr = make_manager(tmp_path, transport, clock)
        status = mgr.activate("  CODE-1234  ")
        assert status.state == "active"
        url, payload = transport.calls[0]
        assert url.endswith("/activate")
        assert payload["code"] == "CODE-1234"
        saved = (tmp_path / "license.json").read_text(encoding="utf-8")
        assert "CODE-1234" not in saved  # 激活码不落盘
        assert "tok-1" in saved

    def test_activate_invalid_code_chinese(self, tmp_path):
        transport = RecordingTransport(
            lambda url, payload: (404, {"message": "invalid code"})
        )
        mgr = make_manager(tmp_path, transport)
        with pytest.raises(LicenseError, match="激活码无效"):
            mgr.activate("BAD")

    def test_activate_device_limit_3(self, tmp_path):
        transport = RecordingTransport(
            lambda url, payload: (409, {"message": "device limit reached"})
        )
        mgr = make_manager(tmp_path, transport)
        with pytest.raises(LicenseError, match="最多绑定 3 台"):
            mgr.activate("CODE")

    def test_activate_empty_code(self, tmp_path):
        mgr = make_manager(tmp_path, lambda u, p: (200, {}))
        with pytest.raises(LicenseError, match="请输入激活码"):
            mgr.activate("   ")

    def test_deactivate_releases_and_blocks_new_trial(self, tmp_path):
        clock = FakeClock()

        def handler(url, payload):
            if url.endswith("/deactivate"):
                assert payload["deviceToken"] == "tok-1"
                return 200, {"ok": True}
            return 200, lease_payload(clock, "active", 365)

        transport = RecordingTransport(handler)
        mgr = make_manager(tmp_path, transport, clock)
        mgr.activate("CODE")
        status = mgr.deactivate()
        assert status.state == "deactivated"
        state = json.loads((tmp_path / "license.json").read_text())
        assert "deviceToken" not in state
        assert "lease" not in state
        assert state["deviceId"]  # 设备标识保留，解绑后不重发试用
        with pytest.raises(LicenseError, match="已解绑"):
            mgr.ensure_access()

    def test_deactivate_offline_keeps_local(self, tmp_path):
        clock = FakeClock()
        calls = {"n": 0}

        def handler(url, payload):
            calls["n"] += 1
            if url.endswith("/deactivate"):
                raise ConnectionError("offline")
            return 200, lease_payload(clock, "active", 365)

        mgr = make_manager(tmp_path, handler, clock)
        mgr.activate("CODE")
        with pytest.raises(LicenseError, match="解绑失败"):
            mgr.deactivate()
        assert mgr.status().state == "active"  # 本地未清，可联网重试


# ── 离线宽限 / 刷新 ─────────────────────────────────────────────────


class TestGraceAndRefresh:
    def test_offline_grace_3_days(self, tmp_path):
        clock = FakeClock()
        transport = RecordingTransport(
            lambda url, payload: (200, lease_payload(clock, "active", 30))
        )
        mgr = make_manager(tmp_path, transport, clock)
        mgr.activate("CODE")
        clock.advance(days=32)  # lease 到期后 2 天，宽限期内

        def offline(url, payload):
            raise ConnectionError("offline")

        mgr2 = make_manager(tmp_path, offline, clock)
        status = mgr2.ensure_access()
        assert status.state == "grace"
        assert status.allowed

        clock.advance(days=2)  # 超过宽限期
        mgr3 = make_manager(tmp_path, offline, clock)
        with pytest.raises(LicenseError, match="已到期"):
            mgr3.ensure_access()

    def test_refresh_extends_lease(self, tmp_path):
        clock = FakeClock()

        def handler(url, payload):
            if url.endswith("/refresh"):
                assert payload["deviceToken"] == "tok-1"
                return 200, lease_payload(clock, "active", 30, token="tok-2")
            return 200, lease_payload(clock, "active", 1)

        mgr = make_manager(tmp_path, handler, clock)
        mgr.activate("CODE")
        clock.advance(hours=12)  # 进入到期前 1 天刷新窗口
        status = mgr.ensure_access()
        assert status.state == "active"
        assert status.days_remaining > 29

    def test_base_url_env_override_and_https_required(self, tmp_path):
        mgr = LicenseManager(
            state_path=tmp_path / "license.json",
            official=True,
            transport=lambda u, p: (200, {}),
            env={"OMNICRAWL_LICENSE_API_BASE": "https://api.example.test/licenses/"},
        )
        assert mgr.api_base == "https://api.example.test/licenses"
        with pytest.raises(LicenseError, match="HTTPS"):
            LicenseManager(
                state_path=tmp_path / "license.json",
                api_base="http://evil.example.test/licenses",
                official=True,
                transport=lambda u, p: (200, {}),
                env={},
            )


# ── CLI ─────────────────────────────────────────────────────────────


class FakeManager:
    def __init__(self, status=None, error=None):
        self._status = status
        self._error = error
        self.activated = None

    def _result(self):
        if self._error:
            raise self._error
        return self._status

    def status(self):
        return self._result()

    def ensure_access(self):
        return self._result()

    def activate(self, code):
        self.activated = code
        return self._result()

    def deactivate(self, local_only=False):
        return self._result()


def _status(state="trial"):
    from omnicrawl.licensing import LicenseStatus

    return LicenseStatus(
        state=state,
        message="7 天试用中" if state == "trial" else "已解绑",
        official_build=True,
        expires_at=T0 + timedelta(days=7),
        checked_at=T0,
    )


class TestCliLicense:
    def test_license_status(self):
        with patch(
            "omnicrawl.cli._license_manager", return_value=FakeManager(_status())
        ):
            result = runner.invoke(app, ["license", "status"])
        assert result.exit_code == 0
        assert "试用" in result.output
        assert "最多 3 台" in result.output

    def test_license_status_json(self):
        with patch(
            "omnicrawl.cli._license_manager", return_value=FakeManager(_status())
        ):
            result = runner.invoke(app, ["license", "status", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["state"] == "trial"
        assert data["product_id"] == "omnicrawl"

    def test_license_activate(self):
        fake = FakeManager(_status("active"))
        with patch("omnicrawl.cli._license_manager", return_value=fake):
            result = runner.invoke(app, ["license", "activate", "CODE-1"])
        assert result.exit_code == 0
        assert fake.activated == "CODE-1"

    def test_fetch_locked_when_expired(self):
        fake = FakeManager(error=LicenseError("试用已到期，请输入激活码"))
        with patch("omnicrawl.cli._license_manager", return_value=fake):
            result = runner.invoke(app, ["fetch", "http://example.com"])
        assert result.exit_code == 2
        assert "激活码" in result.output

    def test_convert_not_locked(self, tmp_path):
        # convert 是本地数据处理，到期锁定后仍可用（不走门控）
        html_file = tmp_path / "page.html"
        html_file.write_text("<h1>Title</h1><p>Content</p>")
        fake = FakeManager(error=LicenseError("试用已到期"))
        with patch("omnicrawl.cli._license_manager", return_value=fake):
            result = runner.invoke(app, ["convert", str(html_file)])
        assert result.exit_code == 0
        assert "Title" in result.output


# ── OmniClient 门控 ─────────────────────────────────────────────────


class TestClientGate:
    @pytest.mark.asyncio
    async def test_client_fetch_blocked_when_locked(self):
        from omnicrawl.client import OmniClient

        fake = FakeManager(error=LicenseError("试用已到期，请输入激活码"))
        client = OmniClient(license_manager=fake)
        with pytest.raises(LicenseError, match="激活码"):
            await client.get("http://example.com")

    @pytest.mark.asyncio
    async def test_client_source_build_not_gated(self):
        # 无 license_manager 且非官方构建：不触发授权校验，
        # 这里只验证门控函数本身放行（不实际联网抓取）。
        from omnicrawl.client import OmniClient

        client = OmniClient()
        await client._ensure_license()  # 不应抛错、不联网
