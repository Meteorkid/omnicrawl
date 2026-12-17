"""OmniCrawl 官方构建授权 — 7 天试用 + 激活码（最多 3 台）。

许可证定位（Apache-2.0，诚实说明）:
    本仓库源码按 Apache License 2.0 开放。自行从源码安装/编译的用户
    不受本模块限制，也不需要激活码。激活机制只在「官方构建」中启用，
    收费对象是官方构建的授权、更新与支持服务，不撤销 Apache-2.0
    授予的源码使用、修改与再分发权利。

官方构建的判定（任一即可）:
    1. 环境变量 ``OMNICRAWL_OFFICIAL_BUILD=1``；
    2. 官方打包时生成的 ``omnicrawl/_official_build.py`` 标记模块
       （该文件不进仓库，见 .gitignore 与 README「官方构建授权」）。
    显式设置 ``OMNICRAWL_OFFICIAL_BUILD=0`` 可关闭门控（源码用户）。

授权 API（base URL 可用环境变量覆盖，不硬编码任何密钥）:
    POST {base}/trial|activate|refresh|deactivate
    body: productId / deviceId / deviceName，
          activate 另带 code，refresh/deactivate 另带 deviceToken。
    返回 lease + deviceToken。默认 base:
    https://www.imagentx.top/api/software-licenses
    覆盖: OMNICRAWL_LICENSE_API_BASE（或 OMNICRAWL_LICENSE_BASE_URL）

行为:
    - 官方构建首次使用付费功能（抓取）时自动开始 7 天试用；
    - 到期后锁定抓取功能，但不删除任何本地数据/配置，
      ``convert`` / ``config`` / ``version`` / ``license`` 命令始终可用；
    - lease 到期后有 3 天离线宽限：宽限期内联网刷新失败仍可使用；
    - 激活码最多绑定 3 台设备，可用 ``omnicrawl license deactivate`` 解绑；
    - 激活码本身不落盘，只保存服务端返回的 deviceToken 与 lease 摘要。
"""

from __future__ import annotations

import base64
import json
import os
import platform
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

__all__ = [
    "PRODUCT_ID",
    "TRIAL_DAYS",
    "OFFLINE_GRACE_DAYS",
    "MAX_DEVICES",
    "DEFAULT_API_BASE",
    "LicenseError",
    "LicenseStatus",
    "LicenseManager",
    "is_official_build",
    "default_state_path",
]

PRODUCT_ID = "omnicrawl"
TRIAL_DAYS = 7
OFFLINE_GRACE_DAYS = 3
MAX_DEVICES = 3
DEFAULT_API_BASE = "https://www.imagentx.top/api/software-licenses"

# lease 到期前多久尝试静默刷新
_REFRESH_WINDOW = timedelta(days=1)
# 同一进程内成功校验的缓存时长，避免批量抓取反复读盘/联网
_CHECK_CACHE_SECONDS = 300

Transport = Callable[[str, dict], "tuple[int, dict]"]


class LicenseError(RuntimeError):
    """授权相关错误，消息为可直接展示给用户的中文提示。"""


class _NetworkError(LicenseError):
    """联网失败（离线/超时/DNS 等），与服务端明确拒绝相区分。"""


@dataclass
class LicenseStatus:
    """当前授权状态。state 取值见模块 docstring 与 status() 实现。"""

    state: (
        str  # unrestricted/trial/active/grace/expired/unactivated/revoked/deactivated
    )
    message: str
    official_build: bool = False
    expires_at: Optional[datetime] = None
    max_devices: int = MAX_DEVICES
    device_id: Optional[str] = None
    checked_at: Optional[datetime] = None

    @property
    def allowed(self) -> bool:
        return self.state in ("unrestricted", "trial", "active", "grace")

    @property
    def days_remaining(self) -> Optional[float]:
        if self.expires_at is None:
            return None
        return (
            self.expires_at - (self.checked_at or _utcnow())
        ).total_seconds() / 86400

    def to_dict(self) -> dict:
        return {
            "state": self.state,
            "allowed": self.allowed,
            "message": self.message,
            "official_build": self.official_build,
            "product_id": PRODUCT_ID,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "days_remaining": (
                round(self.days_remaining, 2)
                if self.days_remaining is not None
                else None
            ),
            "max_devices": self.max_devices,
            "device_id": self.device_id,
        }


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def is_official_build(env: Optional[dict] = None) -> bool:
    """判定是否为官方构建（源码安装默认 False，不受激活限制）。"""
    env = os.environ if env is None else env
    flag = str(env.get("OMNICRAWL_OFFICIAL_BUILD", "")).strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    try:
        from omnicrawl import _official_build  # type: ignore[attr-defined]

        return bool(getattr(_official_build, "OFFICIAL_BUILD", False))
    except Exception:
        return False


def default_state_path(env: Optional[dict] = None) -> Path:
    """授权状态文件路径（只存 deviceId/deviceToken/lease 摘要）。"""
    env = os.environ if env is None else env
    override = env.get("OMNICRAWL_LICENSE_STATE_FILE")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = Path(env.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return base / "omnicrawl" / "license.json"
    xdg = env.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "omnicrawl" / "license.json"


def _parse_datetime(value) -> Optional[datetime]:
    """容错解析服务端时间：ISO8601 字符串 / epoch 秒 / epoch 毫秒。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # 毫秒
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.replace(".", "", 1).isdigit():
            return _parse_datetime(float(text))
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _jwt_payload(token: str) -> dict:
    """若 lease 是 JWT，只解 payload 读 exp 等字段（不做本地验签，
    真伪以服务端 refresh/deactivate 的校验为准）。"""
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        raw = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(raw.encode("ascii")))
    except Exception:
        return {}


def _extract_lease(payload: dict, now: datetime, default_kind: str) -> dict:
    """从服务端响应提取 lease 摘要，容忍字段命名差异。

    支持形态: {"lease": {...}|"<jwt>", "deviceToken": "..."} 或平铺字段。
    找不到到期时间时：试用按 7 天、激活按 30 天刷新窗口兜底，
    到期后靠 refresh 续期（含离线宽限），不把买断误判为永久。
    """
    lease = payload.get("lease") if isinstance(payload, dict) else None
    source: dict = {}
    if isinstance(lease, dict):
        source.update(lease)
    elif isinstance(lease, str):
        source.update(_jwt_payload(lease))
    if isinstance(payload, dict):
        for key, value in payload.items():
            source.setdefault(key, value)

    expires_at = None
    for key in (
        "expiresAt",
        "expires_at",
        "leaseExpiresAt",
        "lease_expires_at",
        "validUntil",
        "valid_until",
        "expireAt",
        "exp",
    ):
        expires_at = _parse_datetime(source.get(key))
        if expires_at is not None:
            break
    if expires_at is None:
        days = TRIAL_DAYS if default_kind == "trial" else 30
        expires_at = now + timedelta(days=days)

    kind = str(
        source.get("kind")
        or source.get("type")
        or source.get("plan")
        or source.get("status")
        or default_kind
    ).lower()
    if "trial" in kind:
        kind = "trial"
    elif kind in ("active", "paid", "licensed", "perpetual", "buyout"):
        kind = "active"
    else:
        kind = default_kind

    max_devices = (
        source.get("maxDevices")
        or source.get("max_devices")
        or source.get("deviceLimit")
        or source.get("device_limit")
        or MAX_DEVICES
    )
    try:
        max_devices = int(max_devices)
    except (TypeError, ValueError):
        max_devices = MAX_DEVICES

    return {
        "kind": kind,
        "expires_at": expires_at.isoformat(),
        "max_devices": max_devices,
    }


def _server_message(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("message", "error", "code", "detail"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
        if isinstance(value, dict):
            nested = _server_message(value)
            if nested:
                return nested
    return ""


def _friendly_server_error(action: str, status: int, payload: dict) -> LicenseError:
    raw = _server_message(payload)
    lowered = raw.lower()
    if any(k in lowered for k in ("device", "limit", "too many", "max")) and (
        "device" in lowered or "limit" in lowered
    ):
        return LicenseError(
            f"激活失败：该激活码最多绑定 {MAX_DEVICES} 台设备，名额已满。"
            "请先在不用的设备上运行 `omnicrawl license deactivate` 解绑，再重试。"
        )
    if "trial" in lowered and any(
        k in lowered for k in ("used", "already", "expired", "exhaust")
    ):
        return LicenseError(
            "7 天试用已用完或已到期。请输入激活码继续使用："
            "`omnicrawl license activate <激活码>`。"
            "本地数据与配置不会被删除，convert/config/license 命令仍可用。"
        )
    if any(k in lowered for k in ("revoked", "disabled", "banned")):
        return LicenseError(
            "该授权已被撤销或停用，抓取功能已锁定。如有疑问请联系官方支持；"
            "本地数据与配置仍保留。"
        )
    if action == "activate" and (
        status in (400, 404, 422)
        or any(k in lowered for k in ("invalid", "not found", "code"))
    ):
        return LicenseError(
            "激活失败：激活码无效或与 OmniCrawl 不匹配，请核对后重试。"
            f"（服务端提示：{raw}）"
            if raw
            else "激活失败：激活码无效或与 OmniCrawl 不匹配，请核对后重试。"
        )
    if status in (401, 403):
        return LicenseError(
            "授权校验未通过（可能已解绑、被撤销或在其他设备上变更）。"
            "请运行 `omnicrawl license activate <激活码>` 重新激活；"
            "本地数据与配置仍保留。"
        )
    detail = f"（服务端提示：{raw}）" if raw else ""
    return LicenseError(f"授权服务返回错误（HTTP {status}），请稍后重试。{detail}")


@dataclass
class LicenseManager:
    """官方构建授权管理器。transport/clock 可注入，便于测试。"""

    state_path: Optional[Path] = None
    api_base: Optional[str] = None
    official: Optional[bool] = None
    transport: Optional[Transport] = None
    clock: Callable[[], datetime] = field(default=_utcnow)
    timeout: float = 10.0
    env: Optional[dict] = None

    def __post_init__(self):
        self._env = dict(os.environ) if self.env is None else self.env
        self.state_path = (
            Path(self.state_path) if self.state_path else default_state_path(self._env)
        )
        base = (
            self.api_base
            or self._env.get("OMNICRAWL_LICENSE_API_BASE")
            or self._env.get("OMNICRAWL_LICENSE_BASE_URL")
            or DEFAULT_API_BASE
        )
        self.api_base = str(base).rstrip("/")
        if not (
            self.api_base.startswith("https://")
            or self.api_base.startswith("http://127.0.0.1")
            or self.api_base.startswith("http://localhost")
        ):
            raise LicenseError(
                "授权 API 地址必须使用 HTTPS（本地调试可用 http://127.0.0.1）。"
                "请检查 OMNICRAWL_LICENSE_API_BASE。"
            )
        self.official = (
            is_official_build(self._env)
            if self.official is None
            else bool(self.official)
        )
        self._cached_status: Optional[LicenseStatus] = None
        self._cached_at: Optional[datetime] = None

    # ── 状态文件 ──────────────────────────────────────────────────────

    def _load_state(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self, state: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.state_path)

    def _state_with_device(self) -> dict:
        state = self._load_state()
        changed = False
        if not state.get("deviceId"):
            state["deviceId"] = str(uuid.uuid4())
            changed = True
        device_name = (
            self._env.get("OMNICRAWL_DEVICE_NAME")
            or platform.node()
            or "OmniCrawl 设备"
        )[:80]
        if state.get("deviceName") != device_name:
            state["deviceName"] = device_name
            changed = True
        state["productId"] = PRODUCT_ID
        state["version"] = 1
        if changed:
            self._save_state(state)
        return state

    # ── 网络 ──────────────────────────────────────────────────────────

    def _post(self, action: str, payload: dict) -> dict:
        url = f"{self.api_base}/{action}"
        if self.transport is not None:
            try:
                status, data = self.transport(url, payload)
            except LicenseError:
                raise
            except Exception as exc:  # 注入的 transport 模拟断网等
                raise _NetworkError(str(exc)) from exc
        else:
            request = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                    status = resp.status
                    body = resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                status = exc.code
                body = exc.read().decode("utf-8", errors="replace")
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise _NetworkError("无法连接授权服务（可能离线或网络异常）。") from exc
            try:
                data = json.loads(body) if body.strip() else {}
            except ValueError:
                data = {"message": body[:200]}
            if not isinstance(data, dict):
                data = {"data": data}
        if status >= 400:
            raise _friendly_server_error(action, status, data)
        return data

    def _base_payload(self, state: dict) -> dict:
        return {
            "productId": PRODUCT_ID,
            "deviceId": state["deviceId"],
            "deviceName": state.get("deviceName") or "OmniCrawl 设备",
        }

    def _store_lease(self, state: dict, payload: dict, default_kind: str) -> dict:
        now = self.clock()
        state["lease"] = _extract_lease(payload, now, default_kind)
        token = payload.get("deviceToken") or payload.get("device_token")
        if isinstance(token, str) and token:
            state["deviceToken"] = token
        state.pop("deactivated", None)
        state.pop("revoked", None)
        state["last_refresh_at"] = now.isoformat()
        self._save_state(state)
        self._cached_status = None
        return state

    # ── 对外操作 ──────────────────────────────────────────────────────

    def start_trial(self) -> LicenseStatus:
        """开始/恢复 7 天试用（服务端为准；离线时本地兜底计时）。"""
        state = self._state_with_device()
        if state.get("lease"):
            return self.status()
        try:
            payload = self._post("trial", self._base_payload(state))
        except _NetworkError:
            return self._offline_trial(state)
        state = self._store_lease(state, payload, "trial")
        state["trial_started_at"] = (
            state.get("trial_started_at") or self.clock().isoformat()
        )
        state.pop("trial_pending", None)
        self._save_state(state)
        return self.status()

    def _offline_trial(self, state: dict) -> LicenseStatus:
        """首次启动且离线：本地记录试用起点，联网后以服务端为准纠正。"""
        now = self.clock()
        started = _parse_datetime(state.get("trial_started_at"))
        if started is None:
            started = now
            state["trial_started_at"] = now.isoformat()
            state["trial_pending"] = True
            self._save_state(state)
        expires = started + timedelta(days=TRIAL_DAYS)
        if now < expires:
            return LicenseStatus(
                state="trial",
                message=(
                    "离线试用中（尚未连接授权服务确认），"
                    f"试用到期时间 {expires.date().isoformat()}。"
                    "联网后将自动向服务端确认试用。"
                ),
                official_build=self.official,
                expires_at=expires,
                device_id=state.get("deviceId"),
                checked_at=now,
            )
        raise LicenseError(
            "7 天试用已到期，且当前无法连接授权服务确认。"
            "请联网后运行 `omnicrawl license trial`，或输入激活码："
            "`omnicrawl license activate <激活码>`。本地数据与配置仍保留。"
        )

    def activate(self, code: str) -> LicenseStatus:
        """用激活码激活本机（最多 3 台，服务端计数）。"""
        code = (code or "").strip()
        if not code:
            raise LicenseError("请输入激活码：`omnicrawl license activate <激活码>`。")
        state = self._state_with_device()
        payload = self._base_payload(state)
        payload["code"] = code
        try:
            data = self._post("activate", payload)
        except _NetworkError as exc:
            raise LicenseError(
                "激活失败：无法连接授权服务，请联网后重试。激活码未被消耗前"
                "不要重复在多台设备上尝试。"
            ) from exc
        self._store_lease(state, data, "active")
        return self.status()

    def _refresh_raw(self) -> LicenseStatus:
        state = self._state_with_device()
        token = state.get("deviceToken")
        if not token:
            raise LicenseError(
                "本机尚无可刷新的授权。请先开始试用或激活："
                "`omnicrawl license trial` / `omnicrawl license activate <激活码>`。"
            )
        payload = self._base_payload(state)
        payload["deviceToken"] = token
        data = self._post("refresh", payload)  # _NetworkError 原样上抛
        kind = (state.get("lease") or {}).get("kind", "active")
        self._store_lease(state, data, kind)
        return self.status()

    def refresh(self) -> LicenseStatus:
        """向服务端刷新 lease（解绑/撤销/续期以服务端为准）。"""
        try:
            return self._refresh_raw()
        except _NetworkError as exc:
            raise LicenseError(
                "刷新失败：无法连接授权服务。lease 未到期或在 "
                f"{OFFLINE_GRACE_DAYS} 天离线宽限期内仍可继续使用。"
            ) from exc

    def deactivate(self, local_only: bool = False) -> LicenseStatus:
        """解绑本机，释放 1 个设备名额。默认先通知服务端再清本地。"""
        state = self._state_with_device()
        token = state.get("deviceToken")
        if token and not local_only:
            payload = self._base_payload(state)
            payload["deviceToken"] = token
            try:
                self._post("deactivate", payload)
            except _NetworkError as exc:
                raise LicenseError(
                    "解绑失败：无法连接授权服务，本地授权未清除，名额可能仍被占用。"
                    "请联网后重试；确需只清本地可用 "
                    "`omnicrawl license deactivate --local-only`"
                    "（服务端名额需另行释放）。"
                ) from exc
        state.pop("lease", None)
        state.pop("deviceToken", None)
        state["deactivated"] = True
        # 保留 deviceId 与 trial_started_at：解绑后不重新发放试用，
        # 也不删除用户数据/配置。
        self._save_state(state)
        self._cached_status = None
        return self.status()

    def status(self) -> LicenseStatus:
        """只读状态（不联网、不自动开始试用）。"""
        if not self.official:
            state = self._load_state()
            lease = state.get("lease") or {}
            return LicenseStatus(
                state="unrestricted",
                message=(
                    "源码版（Apache-2.0）：自行安装/编译不受激活限制。"
                    "激活仅适用于官方构建的授权与支持服务。"
                ),
                official_build=False,
                expires_at=_parse_datetime(lease.get("expires_at")),
                max_devices=int(lease.get("max_devices") or MAX_DEVICES),
                device_id=state.get("deviceId"),
            )
        state = self._state_with_device()
        return self._status_from_state(state)

    def _status_from_state(self, state: dict) -> LicenseStatus:
        now = self.clock()
        lease = state.get("lease") or {}
        expires = _parse_datetime(lease.get("expires_at"))
        max_devices = int(lease.get("max_devices") or MAX_DEVICES)
        common = {
            "official_build": True,
            "expires_at": expires,
            "max_devices": max_devices,
            "device_id": state.get("deviceId"),
            "checked_at": now,
        }
        if lease and expires is not None:
            if now < expires:
                if lease.get("kind") == "trial":
                    return LicenseStatus(
                        state="trial",
                        message=f"7 天试用中，到期时间 {expires.date().isoformat()}。"
                        "到期后可用 `omnicrawl license activate <激活码>` 激活。",
                        **common,
                    )
                return LicenseStatus(
                    state="active",
                    message=f"已激活（最多 {max_devices} 台设备），"
                    f"当前 lease 到期 {expires.date().isoformat()}，联网时自动刷新。",
                    **common,
                )
            if now < expires + timedelta(days=OFFLINE_GRACE_DAYS):
                return LicenseStatus(
                    state="grace",
                    message=(
                        f"授权 lease 已到期，处于 {OFFLINE_GRACE_DAYS} 天离线宽限期。"
                        "请尽快联网运行 `omnicrawl license refresh`，"
                        "或输入激活码继续使用。"
                    ),
                    **common,
                )
            return LicenseStatus(
                state="expired",
                message=(
                    "试用/授权已到期，抓取功能已锁定。本地数据与配置仍保留，"
                    "convert/config/license 命令可用。请输入激活码："
                    "`omnicrawl license activate <激活码>`。"
                ),
                **common,
            )
        if state.get("deactivated"):
            return LicenseStatus(
                state="deactivated",
                message=(
                    "本机已解绑。请输入激活码重新激活："
                    "`omnicrawl license activate <激活码>`。本地数据与配置仍保留。"
                ),
                **common,
            )
        if state.get("trial_started_at") and not state.get("trial_pending"):
            return LicenseStatus(
                state="expired",
                message=(
                    "7 天试用已用完，抓取功能已锁定。本地数据与配置仍保留。"
                    "请输入激活码：`omnicrawl license activate <激活码>`。"
                ),
                **common,
            )
        return LicenseStatus(
            state="unactivated",
            message=(
                "官方构建尚未开始试用。首次抓取将自动开始 7 天试用，"
                "或运行 `omnicrawl license trial`；已有激活码可直接 "
                "`omnicrawl license activate <激活码>`。"
            ),
            **common,
        )

    def ensure_access(self) -> LicenseStatus:
        """付费功能（抓取）入口校验。源码版直接放行。

        官方构建：无 lease 时自动开始试用；lease 临近/刚到期时尝试刷新；
        联网失败时按离线宽限放行或给出中文锁定提示。
        """
        if not self.official:
            return self.status()
        now = self.clock()
        if (
            self._cached_status is not None
            and self._cached_at is not None
            and timedelta(0)
            <= now - self._cached_at
            < timedelta(seconds=_CHECK_CACHE_SECONDS)
            and self._cached_status.allowed
        ):
            return self._cached_status

        state = self._state_with_device()
        lease = state.get("lease") or {}
        expires = _parse_datetime(lease.get("expires_at"))

        if lease and expires is not None:
            needs_refresh = expires - now <= _REFRESH_WINDOW
            if needs_refresh and state.get("deviceToken"):
                try:
                    status = self._refresh_raw()
                    return self._cache(status)
                except _NetworkError:
                    pass  # 落到下面的宽限/到期判断
                except LicenseError:
                    if now < expires:
                        # 刷新被拒但 lease 未到期：不提前锁定，
                        # 到期后 ensure 会再次校验并锁定。
                        return self._cache(self._status_from_state(state))
                    if now >= expires + timedelta(days=OFFLINE_GRACE_DAYS):
                        # 已超离线宽限：以到期锁定提示为准
                        raise LicenseError(
                            self._status_from_state(state).message
                        ) from None
                    raise
            status = self._status_from_state(state)
            if status.allowed:
                return self._cache(status)
            raise LicenseError(status.message)

        if state.get("deactivated") or (
            state.get("trial_started_at") and not state.get("trial_pending")
        ):
            raise LicenseError(self._status_from_state(state).message)

        # 首次使用：自动开始 7 天试用（离线则本地兜底计时）
        return self._cache(self.start_trial())

    def _cache(self, status: LicenseStatus) -> LicenseStatus:
        self._cached_status = status
        self._cached_at = self.clock()
        return status
