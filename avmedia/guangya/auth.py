"""Guangya Cloud official authentication: SMS login, QR code device OAuth, and token persistence."""

from __future__ import annotations

import base64
import io
import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from secrets import token_hex
from time import sleep, time
from typing import Any, Callable, Dict, Optional

import httpx
import qrcode

from avmedia.config import GuangyaConfig

logger = logging.getLogger(__name__)

ACCOUNT_BASE_URL = "https://account.guangyapan.com"
DEFAULT_CLIENT_ID = "aMe-8VSlkrbQXpUR"


class GuangyaAuthError(RuntimeError):
    """Raised when Guangya authentication fails or requires manual verification."""


@dataclass
class GuangyaCredentials:
    """Persisted official Guangya OAuth credentials."""

    access_token: str = ""
    refresh_token: str = ""
    expires_at: float = 0.0
    device_id: str = ""
    client_id: str = DEFAULT_CLIENT_ID
    user_id: str = ""
    nickname: str = ""
    phone: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.access_token or self.refresh_token)

    @property
    def is_expired(self) -> bool:
        if not self.access_token:
            return True
        if self.expires_at <= 0:
            return False
        # Refresh 120 seconds ahead of expiry
        return time() >= (self.expires_at - 120)


class GuangyaAuthenticator:
    """Handles official Guangya Cloud SMS login, QR code Device Flow login, and token refresh."""

    def __init__(
        self,
        config: GuangyaConfig,
        *,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.config = config
        self.auth_file = Path(config.auth_file)
        self._external_client = http_client is not None
        self._http = http_client or httpx.Client(timeout=config.timeout_sec)
        self.creds = self._load_credentials()

    def close(self) -> None:
        if not self._external_client:
            self._http.close()

    def _generate_device_id(self) -> str:
        return token_hex(16)

    @staticmethod
    def _ttd_token_file() -> Optional[Path]:
        ttd_db = os.environ.get("AVMEDIA_TTD_DB_DIR", "").strip()
        if not ttd_db:
            return None
        cand = Path(ttd_db) / "guangya_token.json"
        if cand.parent.exists():
            return cand
        return None

    def _load_credentials(self) -> GuangyaCredentials:
        if self.auth_file.exists():
            try:
                raw = json.loads(self.auth_file.read_text(encoding="utf-8"))
                creds = GuangyaCredentials(**{
                    k: v for k, v in raw.items() if k in GuangyaCredentials.__dataclass_fields__
                })
                if not creds.device_id:
                    creds.device_id = self._generate_device_id()
                if creds.is_configured:
                    return creds
            except Exception as exc:
                logger.warning("Failed to parse %s: %s", self.auth_file, exc)

        # Fallback: import existing login from shared TgtoDrive db/guangya_token.json if present
        ttd_file = self._ttd_token_file()
        if ttd_file and ttd_file.exists():
            try:
                traw = json.loads(ttd_file.read_text(encoding="utf-8"))
                if traw.get("access_token") or traw.get("refresh_token"):
                    return GuangyaCredentials(
                        access_token=str(traw.get("access_token") or ""),
                        refresh_token=str(traw.get("refresh_token") or ""),
                        expires_at=float(traw.get("expires_at") or 0.0),
                        device_id=str(traw.get("device_id") or self._generate_device_id()),
                        client_id=str(traw.get("client_id") or self.config.client_id or DEFAULT_CLIENT_ID),
                        user_id=str(traw.get("sub") or ""),
                        nickname=str(traw.get("nickname") or traw.get("name") or ""),
                        phone=str(traw.get("phone_number") or self.config.phone_number),
                    )
            except Exception as exc:
                logger.debug("Optional TgtoDrive token import skipped: %s", exc)

        return GuangyaCredentials(
            access_token=self.config.access_token,
            refresh_token=self.config.refresh_token,
            device_id=self._generate_device_id(),
            client_id=self.config.client_id or DEFAULT_CLIENT_ID,
            phone=self.config.phone_number,
        )

    def save_credentials(self) -> None:
        """Persist credentials to auth_file (and sync to TgtoDrive db/guangya_token.json if mounted)."""
        self.auth_file.parent.mkdir(parents=True, exist_ok=True)
        self.auth_file.write_text(
            json.dumps(asdict(self.creds), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        try:
            os.chmod(self.auth_file, 0o600)
        except OSError:
            pass

        ttd_file = self._ttd_token_file()
        if ttd_file and self.creds.is_configured:
            try:
                now_int = int(time())
                exp_int = int(self.creds.expires_at) if self.creds.expires_at > 0 else (now_int + 7200)
                ttd_payload = {
                    "client_id": self.creds.client_id or DEFAULT_CLIENT_ID,
                    "token_type": "Bearer",
                    "access_token": self.creds.access_token,
                    "refresh_token": self.creds.refresh_token,
                    "expires_in": max(0, exp_int - now_int),
                    "expires_at": exp_int,
                    "sub": self.creds.user_id,
                    "nickname": self.creds.nickname,
                    "device_id": self.creds.device_id,
                    "phone_number": self.creds.phone,
                    "dt": "4",
                    "updated_at": now_int,
                }
                ttd_file.write_text(
                    json.dumps(ttd_payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception as exc:
                logger.debug("Syncing token to TgtoDrive db skipped: %s", exc)

    def _account_headers(self) -> Dict[str, str]:
        did = self.creds.device_id or self._generate_device_id()
        self.creds.device_id = did
        return {
            "accept": "*/*",
            "content-type": "application/json",
            "origin": "https://www.guangyapan.com",
            "referer": "https://www.guangyapan.com/",
            "user-agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "x-client-id": self.creds.client_id or DEFAULT_CLIENT_ID,
            "x-client-version": "0.0.1",
            "x-device-id": did,
            "x-device-model": "chrome%2F131.0.0.0",
            "x-device-name": "PC-Chrome",
            "x-device-sign": f"wdi10.{did}{token_hex(16)}",
            "x-net-work-type": "NONE",
            "x-os-version": "Linux",
            "x-platform-version": "1",
            "x-protocol-version": "301",
            "x-provider-name": "NONE",
            "x-sdk-version": "9.0.2",
        }

    def _apply_token_response(self, data: Dict[str, Any], phone: str = "") -> GuangyaCredentials:
        access_token = data.get("access_token")
        if not access_token:
            raise GuangyaAuthError(f"未获取到 access_token: {data}")
        self.creds.access_token = access_token
        if data.get("refresh_token"):
            self.creds.refresh_token = data["refresh_token"]
        expires_in = int(data.get("expires_in") or 7200)
        self.creds.expires_at = time() + expires_in
        if phone:
            self.creds.phone = phone

        # Best-effort fetch user profile. A token refresh must not erase known identity.
        try:
            self.update_profile()
        except Exception as exc:
            logger.debug("Optional user_info fetch skipped: %s", exc)

        self.save_credentials()
        return self.creds

    # ------------------------------------------------------------------
    # 1. Token Refresh & User Info
    # ------------------------------------------------------------------
    def refresh_access_token(self, refresh_token: Optional[str] = None) -> GuangyaCredentials:
        """Refresh access_token using official /v1/auth/token endpoint."""
        rt = refresh_token or self.creds.refresh_token
        if not rt:
            raise GuangyaAuthError("缺少 refresh_token，请先执行扫码登录或短信登录")
        headers = self._account_headers()
        headers["x-action"] = "401"
        resp = self._http.post(
            f"{ACCOUNT_BASE_URL}/v1/auth/token",
            headers=headers,
            json={
                "client_id": self.creds.client_id or DEFAULT_CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": rt,
            },
        )
        data = resp.json()
        if resp.status_code >= 400 or data.get("error"):
            raise GuangyaAuthError(f"刷新 Token 失败: {data}")
        return self._apply_token_response(data)

    def ensure_valid_token(self) -> str:
        """Return a valid access_token, refreshing automatically if expired."""
        if not self.creds.is_configured:
            raise GuangyaAuthError("尚未配置光鸭云盘登录凭据，请先通过 CLI 或 Web 界面登录")
        if self.creds.is_expired and self.creds.refresh_token:
            logger.info("Guangya access_token 即将过期或缺失，正在使用 refresh_token 自动续期...")
            self.refresh_access_token()
        return self.creds.access_token

    def update_profile(self) -> GuangyaCredentials:
        """Read real profile fields, including common nested response envelopes."""
        data = self.get_user_info()
        if not isinstance(data, dict):
            raise GuangyaAuthError("光鸭用户资料响应格式异常")
        if data.get("error") or data.get("success") is False:
            raise GuangyaAuthError("光鸭用户资料接口返回失败")
        candidates = [data]
        for obj in candidates:
            for key in ("data", "user", "profile", "userInfo", "user_info", "result"):
                child = obj.get(key)
                if isinstance(child, dict) and len(candidates) < 20:
                    candidates.append(child)
        for obj in reversed(candidates):
            name = obj.get("nickname") or obj.get("nickName") or obj.get("displayName") or obj.get("display_name") or obj.get("name") or obj.get("username")
            uid = obj.get("sub") or obj.get("user_id") or obj.get("userId") or obj.get("id")
            phone = obj.get("phone_number") or obj.get("phoneNumber") or obj.get("phone")
            if name and not self.creds.nickname:
                self.creds.nickname = str(name)
            if uid and not self.creds.user_id:
                self.creds.user_id = str(uid)
            if phone and not self.creds.phone:
                self.creds.phone = str(phone)
        # Prefer fresh, nonempty name over cached name when provided.
        for obj in reversed(candidates):
            name = obj.get("nickname") or obj.get("nickName") or obj.get("displayName") or obj.get("display_name") or obj.get("name") or obj.get("username")
            if name:
                self.creds.nickname = str(name)
                break
        return self.creds

    def get_user_info(self) -> Dict[str, Any]:
        """Fetch current logged-in user info from /v1/user/me."""
        headers = self._account_headers()
        headers["authorization"] = f"Bearer {self.creds.access_token}"
        resp = self._http.post(f"{ACCOUNT_BASE_URL}/v1/user/me", headers=headers)
        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------
    # 2. Official SMS Login Flow (两步式支持 Web UI & 一键式支持 CLI)
    # ------------------------------------------------------------------
    @staticmethod
    def normalize_phone(phone_number: str) -> str:
        phone = phone_number.strip()
        if not phone.startswith("+"):
            phone = f"+86 {phone}"
        elif phone.startswith("+86") and not phone.startswith("+86 "):
            phone = "+86 " + phone[3:].strip()
        return phone

    def sms_send_code(
        self, phone_number: str, captcha_token: Optional[str] = None
    ) -> Dict[str, Any]:
        """Step 1 of SMS login: initialize shield token & request SMS verification code.

        Note: If Guangya server requests human CAPTCHA verification (returns `url` without
        `captcha_token`), we do NOT attempt to solve/bypass CAPTCHA; we surface `captcha_url`
        directly so the user can complete verification or switch to QR code login.
        """
        phone = self.normalize_phone(phone_number)
        client_id = self.creds.client_id or DEFAULT_CLIENT_ID
        init_body: Dict[str, Any] = {
            "client_id": client_id,
            "action": "POST:/v1/auth/verification",
            "device_id": self.creds.device_id,
            "meta": {"phone_number": phone},
        }
        if captcha_token:
            init_body["captcha_token"] = captcha_token

        init_resp = self._http.post(
            f"{ACCOUNT_BASE_URL}/v1/shield/captcha/init",
            headers=self._account_headers(),
            json=init_body,
        )
        init_data = init_resp.json()
        c_token = init_data.get("captcha_token") or captcha_token
        if not c_token:
            captcha_url = init_data.get("url") or ""
            raise GuangyaAuthError(
                f"光鸭安全策略要求人工验证，请在浏览器完成验证或改用扫码登录。"
                f"{(' 验证链接: ' + captcha_url) if captcha_url else ''} 原始响应: {init_data}"
            )

        send_headers = self._account_headers()
        send_headers["x-captcha-token"] = c_token
        send_resp = self._http.post(
            f"{ACCOUNT_BASE_URL}/v1/auth/verification",
            headers=send_headers,
            json={
                "phone_number": phone,
                "target": "ANY",
                "client_id": client_id,
            },
        )
        send_data = send_resp.json()
        verification_id = send_data.get("verification_id")
        if not verification_id:
            raise GuangyaAuthError(f"发送短信验证码失败: {send_data}")

        self.creds.phone = phone
        self.save_credentials()

        return {
            "phone_number": phone,
            "captcha_token": c_token,
            "verification_id": verification_id,
        }

    def sms_verify_and_signin(
        self,
        *,
        phone_number: str,
        verification_id: str,
        verification_code: str,
        captcha_token: str,
    ) -> GuangyaCredentials:
        """Step 2 of SMS login: verify SMS code and exchange for access_token + refresh_token."""
        phone = self.normalize_phone(phone_number)
        code = verification_code.strip()
        client_id = self.creds.client_id or DEFAULT_CLIENT_ID

        verify_resp = self._http.post(
            f"{ACCOUNT_BASE_URL}/v1/auth/verification/verify",
            headers=self._account_headers(),
            json={
                "verification_id": verification_id,
                "verification_code": code,
                "client_id": client_id,
            },
        )
        verify_data = verify_resp.json()
        v_token = verify_data.get("verification_token")
        if not v_token:
            raise GuangyaAuthError(f"短信验证码校验失败: {verify_data}")

        signin_headers = self._account_headers()
        signin_headers["x-captcha-token"] = captcha_token
        signin_resp = self._http.post(
            f"{ACCOUNT_BASE_URL}/v1/auth/signin",
            headers=signin_headers,
            json={
                "verification_code": code,
                "verification_token": v_token,
                "username": phone,
                "client_id": client_id,
            },
        )
        signin_data = signin_resp.json()
        if signin_resp.status_code >= 400 or signin_data.get("error"):
            raise GuangyaAuthError(f"短信登录提交失败: {signin_data}")
        self.creds.nickname = self.creds.user_id = self.creds.phone = self.creds.refresh_token = ""
        return self._apply_token_response(signin_data, phone=phone)

    def login_sms_interactive(
        self,
        phone_number: str,
        code_reader: Callable[[], str] = lambda: input("请输入收到的光鸭短信验证码: "),
    ) -> GuangyaCredentials:
        """Interactive CLI SMS login helper."""
        session = self.sms_send_code(phone_number)
        logger.info("短信验证码已发送至 %s", session["phone_number"])
        code = code_reader().strip()
        return self.sms_verify_and_signin(
            phone_number=session["phone_number"],
            verification_id=session["verification_id"],
            verification_code=code,
            captcha_token=session["captcha_token"],
        )

    # ------------------------------------------------------------------
    # 3. Official QR Code Login (OAuth 2.0 Device Authorization Flow)
    # ------------------------------------------------------------------
    def qrcode_start(self) -> Dict[str, Any]:
        """Start official QR code login session via POST /v1/auth/device/code.

        Returns device_code, verification_uri_complete, ascii_qr, and png_data_url (for Web UI).
        """
        client_id = self.creds.client_id or DEFAULT_CLIENT_ID
        resp = self._http.post(
            f"{ACCOUNT_BASE_URL}/v1/auth/device/code",
            headers=self._account_headers(),
            json={"client_id": client_id, "scope": "user"},
        )
        data = resp.json()
        if resp.status_code >= 400 or data.get("error") or "device_code" not in data:
            raise GuangyaAuthError(f"创建扫码登录会话失败: {data}")

        verify_url = data.get("verification_uri_complete") or data.get("verification_uri") or ""
        qr = qrcode.QRCode(border=1)
        qr.add_data(verify_url)
        qr.make(fit=True)

        # Render ASCII QR for terminal
        ascii_buf = io.StringIO()
        qr.print_ascii(out=ascii_buf, invert=True)

        # Render PNG base64 Data URL for Web UI
        img = qr.make_image(fill_color="black", back_color="white")
        png_buf = io.BytesIO()
        img.save(png_buf, format="PNG")
        png_b64 = base64.b64encode(png_buf.getvalue()).decode("ascii")

        return {
            "device_code": data["device_code"],
            "user_code": data.get("user_code", ""),
            "verification_uri": data.get("verification_uri", ""),
            "verification_uri_complete": verify_url,
            "expires_in": int(data.get("expires_in") or 300),
            "interval": int(data.get("interval") or 3),
            "ascii_qr": ascii_buf.getvalue(),
            "qr_image_data_url": f"data:image/png;base64,{png_b64}",
        }

    def qrcode_poll(self, device_code: str) -> Dict[str, Any]:
        """Single poll check for QR code login status.

        Returns:
            {"status": "pending"} while waiting for user scan/confirm,
            {"status": "authorized", "credentials": ...} when succeeded,
            {"status": "expired" | "error", "detail": ...} on failure.
        """
        client_id = self.creds.client_id or DEFAULT_CLIENT_ID
        resp = self._http.post(
            f"{ACCOUNT_BASE_URL}/v1/auth/token",
            headers=self._account_headers(),
            json={
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": device_code,
                "client_id": client_id,
            },
        )
        data = resp.json()
        err = data.get("error")
        if err in {"authorization_pending", "slow_down"}:
            return {"status": "pending"}
        if err in {"expired_token", "access_denied"}:
            return {"status": "expired", "detail": str(data.get("error_description") or err)}
        if data.get("access_token"):
            self.creds.nickname = self.creds.user_id = self.creds.phone = self.creds.refresh_token = ""
            creds = self._apply_token_response(data)
            return {
                "status": "authorized",
                "nickname": creds.nickname,
                "user_id": creds.user_id,
            }
        return {"status": "error", "detail": str(data)}

    def login_qrcode_interactive(self, timeout_sec: int = 240) -> GuangyaCredentials:
        """Interactive CLI QR code login: prints QR in terminal and polls until confirmed."""
        session = self.qrcode_start()
        print("\n请打开手机【光鸭云盘 App】使用内置【扫一扫】扫描以下二维码确认登录（请勿用微信或浏览器直接打开链接）：")
        print(session["ascii_qr"])

        interval = max(2, int(session.get("interval", 3)))
        deadline = time() + min(timeout_sec, int(session.get("expires_in", 300)))
        while time() < deadline:
            res = self.qrcode_poll(session["device_code"])
            if res["status"] == "authorized":
                logger.info("扫码登录成功！当前用户: %s", self.creds.nickname or self.creds.user_id)
                return self.creds
            if res["status"] in {"expired", "error"}:
                raise GuangyaAuthError(f"扫码登录失败或已过期: {res.get('detail')}")
            sleep(interval)

        raise GuangyaAuthError("扫码登录等待超时，请重试")
