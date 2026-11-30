"""FastAPI application for Guangya Auth, Config management, Pipeline execution, and Unknown review."""

from __future__ import annotations

import logging
import secrets
import time
import httpx
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any, Callable, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from urllib.parse import urlsplit
from pydantic import BaseModel

from avmedia.config import AppConfig, load_config, resolve_config_path, save_config
from avmedia.database import StateDatabase
from avmedia.guangya.auth import GuangyaAuthenticator, GuangyaAuthError
from avmedia.guangya.client import GuangyaCloudService
from avmedia.guangya.organizer import CloudOrganizer
from avmedia.integrations.mdcz import MDCzClient
from avmedia.workflow import MetadataWorkflow
from avmedia.scraper.pipeline import LocalStrmPipeline
from avmedia.ttd.client import TgtoDriveClient
from avmedia.utils.logging_setup import RING_LOG_HANDLER
from avmedia.utils.progress import TaskProgress
from avmedia.web.auth import get_session_user
from avmedia.web.login_routes import create_login_router

logger = logging.getLogger(__name__)

TEMPLATE_PATH = Path(__file__).parent / "templates" / "index.html"


class SmsSendRequest(BaseModel):
    phone_number: str
    captcha_token: Optional[str] = None


class SmsVerifyRequest(BaseModel):
    phone_number: str
    verification_id: str
    verification_code: str
    captcha_token: str


class QrPollRequest(BaseModel):
    device_code: str


class ManualTokenRequest(BaseModel):
    access_token: str = ""
    refresh_token: str = ""


class OrganizeTaskRequest(BaseModel):
    dry_run: Optional[bool] = None


class TtdSyncRequest(BaseModel):
    full: bool = False
    mode: Optional[str] = None


class ScrapeTaskRequest(BaseModel):
    incremental: Optional[bool] = None
    scope: str = 'all'


class OutputTaskRequest(BaseModel):
    overwrite: bool = False


class PromoteUnknownRequest(BaseModel):
    strm_path: str
    code: str


def create_web_app(config_path: Optional[str | Path] = None) -> FastAPI:
    """Create FastAPI web console bound to `config_path`."""
    cfg_file = resolve_config_path(config_path)
    task_lock = Lock()
    stop_scheduler = Event()
    next_due = {}
    scheduler_status = {}
    progress = TaskProgress()
    qr_sessions: Dict[str, tuple[str, float]] = {}
    qr_lock = Lock()
    task_state: Dict[str, Any] = {
        "running": False,
        "current_task": "",
        "last_result": None,
        "run_id": "",
        "workspace": "dashboard",
    }

    def get_cfg() -> AppConfig:
        return load_config(cfg_file)

    def get_db(cfg: AppConfig) -> StateDatabase:
        return StateDatabase(cfg.schedule.state_db_path)

    def verify_token(
        request: Request,
        x_access_token: Optional[str] = Header(default=None),
        token: Optional[str] = Query(default=None),
    ) -> None:
        cfg = get_cfg()
        expected = cfg.schedule.web_access_token.strip()
        provided = (x_access_token or token or "").strip()
        session_user = get_session_user(request.cookies.get("avmedia_session"))

        # Keep legacy API-token authentication for scripts and integrations.
        if expected and provided and secrets.compare_digest(provided, expected):
            return

        # Browser sessions created by the admin login are also valid API credentials.
        if session_user:
            return

        if expected:
            raise HTTPException(status_code=401, detail="无效的 Web 访问令牌或登录会话")

        if not cfg.schedule.web_password.strip():
            raise HTTPException(
                status_code=503,
                detail=(
                    "尚未设置管理员密码。请设置 schedule.web_password "
                    "或环境变量 AVMEDIA_WEB_PASSWORD 后重启服务。"
                ),
            )
        raise HTTPException(status_code=401, detail="请先登录")

    app = FastAPI(
        title="AVmedia-nfo 控制台",
        version="0.1.0",
        description="光鸭云盘整理 + TgtoDrive STRM + 本地刮削与 Emby NFO 管理服务",
    )

    # 挂载单用户登录路由
    app.include_router(create_login_router(cfg_file))

    def _run_background(task_name: str, job_fn: Callable[[], Any], workspace: str = "") -> Dict[str, Any]:
        if not task_lock.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail=f"已有任务正在运行中: {task_state.get('current_task')}",
            )
        task_state["running"] = True
        task_state["current_task"] = task_name
        task_state["workspace"] = workspace or ("organize" if "整理" in task_name or "扫描" in task_name else "strm" if "STRM" in task_name else "emby" if "Emby" in task_name else "metadata" if "元数据" in task_name or "刮削" in task_name else "dashboard")
        task_state["last_result"] = None
        run_db = get_db(get_cfg())
        run_id = run_db.create_workflow_run(task_name)
        task_state["run_id"] = run_id
        progress.reset()
        progress.set_event_sink(lambda event, data: run_db.append_workflow_event(run_id, event, data))
        progress.emit("phase", phase="准备任务", detail=task_name)
        logger.info("[任务] 开始：%s", task_name)

        def _worker() -> None:
            try:
                res = job_fn()
                def has_errors(value):
                    return isinstance(value, dict) and (bool(value.get("errors")) or value.get("triggered") is False or value.get("emby_refresh_failed") is True or any(has_errors(value.get(key)) for key in ("organize", "ttd_sync", "ttd", "scrape", "metadata", "mdcz", "ffmpeg")))
                failed = has_errors(res)
                task_state["last_result"] = {"task": task_name, "ok": not failed, "data": res}
                pending = isinstance(res, dict) and (res.get("confirmed") is False or (res.get("ttd_sync") or {}).get("confirmed") is False or (res.get("ttd") or {}).get("confirmed") is False or (res.get("metadata") or {}).get("confirmed") is False)
                run_db.finish_workflow_run(run_id, status="partial" if failed else "submitted" if pending else "completed", summary=res)
                progress.emit("finish", state="partial" if failed else "submitted" if pending else "finished",
                              detail="存在失败项，请查看详情" if failed else "请求已提交，外部任务尚未确认完成" if pending else "任务结束")
                logger.info("[任务] 结束：%s", task_name)
            except Exception as exc:
                logger.exception("后台任务 [%s] 执行失败", task_name)
                task_state["last_result"] = {"task": task_name, "ok": False, "error": str(exc)}
                run_db.finish_workflow_run(run_id, status="failed", error=str(exc))
                progress.emit("finish", state="error", detail=str(exc))
            finally:
                task_state["running"] = False
                task_state["current_task"] = ""
                progress.set_event_sink(None)
                task_lock.release()

        Thread(target=_worker, daemon=True).start()
        return {"started": True, "task": task_name}

    @app.get("/", response_class=HTMLResponse)
    def index_page() -> HTMLResponse:
        return HTMLResponse(TEMPLATE_PATH.read_text(encoding="utf-8"))

    @app.get("/api/health")
    def health() -> Dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/status", dependencies=[Depends(verify_token)])
    def system_status() -> Dict[str, Any]:
        cfg = get_cfg()
        db = get_db(cfg)
        auth = GuangyaAuthenticator(cfg.guangya)
        try:
            guangya_info = {
                "configured": auth.creds.is_configured,
                "has_refresh_token": bool(auth.creds.refresh_token),
                "nickname": auth.creds.nickname,
                "user_id": auth.creds.user_id,
                "phone": auth.creds.phone,
            }
        finally:
            auth.close()

        # Status polling must not repeatedly mint OpenAPI tokens.
        with TgtoDriveClient(cfg.tgtodrive.model_copy(update={"web_password": "", "openapi_token": ""})) as ttd:
            ttd_health = ttd.check_health()

        return {
            "stats": db.stats(),
            "guangya": guangya_info,
            "tgtodrive": ttd_health,
            "task": dict(task_state),
        }

    # ------------------------------------------------------------------
    # Official Guangya Login Endpoints (QR Code + SMS + Manual Token)
    # ------------------------------------------------------------------
    @app.post("/api/auth/qrcode/start", dependencies=[Depends(verify_token)])
    def auth_qr_start() -> Dict[str, Any]:
        cfg = get_cfg()
        auth = GuangyaAuthenticator(cfg.guangya)
        try:
            session = auth.qrcode_start()
            with qr_lock:
                now = time.monotonic()
                for key in list(qr_sessions):
                    if qr_sessions[key][1] <= now:
                        qr_sessions.pop(key, None)
                if len(qr_sessions) >= 100:
                    qr_sessions.pop(next(iter(qr_sessions)))
                qr_sessions[session["device_code"]] = (auth.creds.device_id, now + session["expires_in"])
            return {
                "device_code": session["device_code"],
                "qr_image_data_url": session["qr_image_data_url"],
                "verification_uri_complete": session["verification_uri_complete"],
                "expires_in": session["expires_in"],
                "interval": session["interval"],
            }
        except GuangyaAuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            auth.close()

    @app.post("/api/auth/qrcode/poll", dependencies=[Depends(verify_token)])
    def auth_qr_poll(req: QrPollRequest) -> Dict[str, Any]:
        cfg = get_cfg()
        auth = GuangyaAuthenticator(cfg.guangya)
        try:
            with qr_lock:
                session = qr_sessions.get(req.device_code)
            if not session or session[1] <= time.monotonic():
                return {"status": "expired"}
            auth.creds.device_id = session[0]
            result = auth.qrcode_poll(req.device_code)
            if result.get("status") != "pending":
                with qr_lock:
                    qr_sessions.pop(req.device_code, None)
            return result
        except GuangyaAuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            auth.close()

    @app.post("/api/auth/sms/send", dependencies=[Depends(verify_token)])
    def auth_sms_send(req: SmsSendRequest) -> Dict[str, Any]:
        cfg = get_cfg()
        auth = GuangyaAuthenticator(cfg.guangya)
        try:
            return auth.sms_send_code(req.phone_number, captcha_token=req.captcha_token)
        except GuangyaAuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            auth.close()

    @app.post("/api/auth/sms/verify", dependencies=[Depends(verify_token)])
    def auth_sms_verify(req: SmsVerifyRequest) -> Dict[str, Any]:
        cfg = get_cfg()
        auth = GuangyaAuthenticator(cfg.guangya)
        try:
            creds = auth.sms_verify_and_signin(
                phone_number=req.phone_number,
                verification_id=req.verification_id,
                verification_code=req.verification_code,
                captcha_token=req.captcha_token,
            )
            return {
                "status": "authorized",
                "nickname": creds.nickname,
                "user_id": creds.user_id,
                "phone": creds.phone,
            }
        except GuangyaAuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            auth.close()

    @app.post("/api/auth/token", dependencies=[Depends(verify_token)])
    def auth_save_manual_token(req: ManualTokenRequest) -> Dict[str, Any]:
        if not req.access_token.strip() and not req.refresh_token.strip():
            raise HTTPException(status_code=400, detail="access_token 或 refresh_token 至少填写一项")
        cfg = get_cfg()
        auth = GuangyaAuthenticator(cfg.guangya)
        try:
            # Do not retain the previous account profile when importing new credentials.
            auth.creds.nickname = auth.creds.user_id = auth.creds.phone = ""
            auth.creds.access_token = req.access_token.strip().removeprefix("Bearer ").strip()
            auth.creds.refresh_token = req.refresh_token.strip()
            auth.creds.expires_at = 0.0
            if auth.creds.refresh_token and not auth.creds.access_token:
                auth.refresh_access_token()
            else:
                auth.save_credentials()
            return {"status": "saved", "configured": auth.creds.is_configured}
        except GuangyaAuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            auth.close()

    # ------------------------------------------------------------------
    # Configuration Read / Write
    # ------------------------------------------------------------------
    @app.get("/api/config", dependencies=[Depends(verify_token)])
    def read_config_api() -> Dict[str, Any]:
        return get_cfg().model_dump(mode="json")

    @app.put("/api/config", dependencies=[Depends(verify_token)])
    def update_config_api(payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            validated = AppConfig.model_validate(payload)
            validated.ui_managed_settings = True
            for label, url in (("TTD", validated.tgtodrive.base_url), ("MDCz", validated.mdcz.base_url), ("Emby", validated.emby.server_url)):
                parts = urlsplit(url)
                if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
                    raise ValueError(f"{label} 地址必须是有效的 HTTP/HTTPS 服务地址")
            source_dirs = {source.strip().rstrip("/") for source in validated.organize.source_dirs}
            target = validated.organize.target_root_dir.strip().rstrip("/")
            if target in source_dirs:
                raise ValueError("源目录与整理目标不能相同")
            if not Path(validated.scraper.strm_library_dir).is_absolute():
                raise ValueError("STRM 目录必须为容器内绝对路径")
            if not Path(validated.mdcz.media_root).is_absolute():
                raise ValueError("MDCz 媒体根目录必须为容器内绝对路径")
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"配置校验失败: {exc}") from exc
        # The local STRM library and TTD output must be the same mounted directory.
        validated.tgtodrive.strm_output_dir = validated.scraper.strm_library_dir
        save_config(validated, cfg_file)
        logger.info("已通过 Web 控制台保存配置文件: %s", cfg_file)
        return {"saved": True, "config": validated.model_dump(mode="json")}

    def _emby_info(cfg):
        info = {"reachable": False, "authorized": False, "movies": None, "mapping": None, "libraries": []}
        base = cfg.emby.server_url.rstrip("/")
        try:
            if not cfg.emby.api_key:
                return info
            response = httpx.get(base + "/emby/Library/VirtualFolders", headers={"X-Emby-Token": cfg.emby.api_key}, timeout=5.0, follow_redirects=False)
            info["reachable"] = response.status_code < 500
            if response.status_code != 200:
                return info
            libraries = response.json()
            if not isinstance(libraries, list):
                return info
            info["authorized"] = True
            selected = [item for item in libraries if isinstance(item, dict) and (not cfg.emby.library_id or str(item.get("ItemId")) == cfg.emby.library_id)]
            info["libraries"] = [{"id": str(item.get("ItemId") or ""), "name": str(item.get("Name") or ""), "locations": item.get("Locations") or []} for item in selected]
            locations = [str(loc).rstrip("/") for item in info["libraries"] for loc in item["locations"]]
            expected = cfg.emby.media_path.rstrip("/")
            info["mapping"] = any(expected == loc or expected.startswith(loc + "/") for loc in locations) if locations else None
            params = {"Recursive": "true", "IncludeItemTypes": "Movie", "Limit": 0}
            if cfg.emby.library_id:
                params["ParentId"] = cfg.emby.library_id
            count = httpx.get(base + "/emby/Items", headers={"X-Emby-Token": cfg.emby.api_key}, params=params, timeout=5.0, follow_redirects=False)
            if count.status_code == 200:
                info["movies"] = count.json().get("TotalRecordCount")
        except Exception:
            logger.debug("Emby 状态查询异常")
        return info

    @app.get("/api/dashboard", dependencies=[Depends(verify_token)])
    def dashboard_status():
        cfg = get_cfg()
        cloud_info = {"ok": False, "nickname": "", "root_entries": None}
        auth = GuangyaAuthenticator(cfg.guangya)
        try:
            cloud_info["nickname"] = auth.creds.nickname or auth.creds.user_id
            if auth.creds.is_configured:
                with GuangyaCloudService(cfg.guangya) as cloud:
                    cloud_info["root_entries"] = len(cloud.list_dir("", strict=True))
                    cloud_info["ok"] = True
        except Exception:
            pass
        finally:
            auth.close()
        return {"emby": _emby_info(cfg), "cloud": cloud_info, "local": _strm_inventory(cfg),
                "scheduler": dict(scheduler_status), "time": time.strftime("%H:%M:%S")}

    @app.get("/api/auth/profile", dependencies=[Depends(verify_token)])
    def auth_profile() -> Dict[str, Any]:
        auth = GuangyaAuthenticator(get_cfg().guangya)
        try:
            auth.ensure_valid_token()
            auth.update_profile()
            auth.save_credentials()
            return {"ok": True, "nickname": auth.creds.nickname, "user_id": auth.creds.user_id, "phone": auth.creds.phone}
        except Exception as exc:
            logger.warning("光鸭用户资料查询失败: %s", type(exc).__name__)
            raise HTTPException(status_code=502, detail="无法获取光鸭账号资料，请确认登录有效或重新登录") from exc
        finally:
            auth.close()

    @app.get("/api/directories/cloud", dependencies=[Depends(verify_token)])
    def cloud_directories(parent_id: str = "") -> Dict[str, Any]:
        if parent_id and not parent_id.isdigit():
            raise HTTPException(status_code=400, detail="目录 ID 无效")
        try:
            with GuangyaCloudService(get_cfg().guangya) as cloud:
                if not cloud.auth.creds.is_configured:
                    raise HTTPException(status_code=400, detail="请先登录光鸭网盘")
                entries = cloud.list_dir(parent_id)
            return {"parent_id": parent_id, "directories": [
                {"id": item.file_id, "name": item.name} for item in entries if item.is_dir
            ]}
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("光鸭目录读取失败: %s", type(exc).__name__)
            raise HTTPException(status_code=502, detail="网盘目录读取失败，请检查光鸭登录和网络") from exc

    @app.get("/api/directories/local", dependencies=[Depends(verify_token)])
    def local_directories(path: str = "") -> Dict[str, Any]:
        # Browse only the mounted media tree, plus an explicitly configured external root.
        configured = Path(get_cfg().scraper.strm_library_dir).resolve()
        roots = [root for root in (Path("/media").resolve(), configured) if root.is_dir()]
        if not roots:
            raise HTTPException(status_code=404, detail="媒体挂载目录不存在，请检查 Compose volumes")
        if not path:
            return {"path": "", "directories": [{"path": str(root), "name": str(root)} for root in dict.fromkeys(roots)]}
        target = Path(path).resolve()
        if not any(target.is_relative_to(root) for root in roots):
            raise HTTPException(status_code=403, detail="只能浏览媒体挂载目录")
        if not target.is_dir():
            raise HTTPException(status_code=404, detail="目录不存在")
        try:
            entries = [{"path": str(child.resolve()), "name": child.name}
                       for child in sorted(target.iterdir(), key=lambda item: item.name.casefold())
                       if child.is_dir() and any(child.resolve().is_relative_to(root) for root in roots)]
        except OSError as exc:
            raise HTTPException(status_code=403, detail="无法读取目录") from exc
        return {"path": str(target), "directories": entries}

    @app.post("/api/connections/test/{service}", dependencies=[Depends(verify_token)])
    def test_connection(service: str) -> Dict[str, Any]:
        cfg = get_cfg()
        try:
            if service == "guangya":
                profile = auth_profile()
                with GuangyaCloudService(cfg.guangya) as cloud:
                    count = len(cloud.list_dir(""))
                return {"ok": True, "message": "光鸭登录及目录读取正常", "profile": profile, "entries": count}
            if service == "ttd":
                with TgtoDriveClient(cfg.tgtodrive) as ttd:
                    return ttd.test_connection()
            if service == "mdcz":
                with MDCzClient(cfg.mdcz) as mdcz:
                    return mdcz.test_connection()
            if service == "emby":
                if not cfg.emby.api_key:
                    return {"ok": False, "message": "请填写 Emby API Key"}
                base = cfg.emby.server_url.rstrip("/")
                response = httpx.get(base + "/emby/Library/VirtualFolders", headers={"X-Emby-Token": cfg.emby.api_key}, timeout=10.0, follow_redirects=False)
                if response.status_code != 200:
                    return {"ok": False, "message": f"Emby API 返回 HTTP {response.status_code}"}
                data = response.json()
                if not isinstance(data, list):
                    return {"ok": False, "message": "Emby 媒体库响应格式异常"}
                return {"ok": True, "message": "Emby API 验证成功", "libraries": [
                    {"id": str(item.get("ItemId") or ""), "name": str(item.get("Name") or "")}
                    for item in data if isinstance(item, dict)
                ]}
            if service == "strm":
                root = Path(cfg.scraper.strm_library_dir)
                if not root.is_dir():
                    return {"ok": False, "message": "STRM 目录不存在，请检查挂载"}
                import os
                writable = os.access(root, os.R_OK | os.W_OK | os.X_OK)
                return {"ok": writable, "message": "目录可读写" if writable else "目录权限不足", "path": str(root)}
            raise HTTPException(status_code=404, detail="未知连接类型")
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("连接测试失败 (%s): %s", service, type(exc).__name__)
            return {"ok": False, "message": f"{service} 连接测试失败，请检查地址、凭据和网络"}

    # ------------------------------------------------------------------
    # Stage 1 / 2 / 3 Pipeline Runners
    # ------------------------------------------------------------------
    @app.post("/api/tasks/organize", dependencies=[Depends(verify_token)])
    def trigger_organize(req: OrganizeTaskRequest) -> Dict[str, Any]:
        def _job() -> Dict[str, Any]:
            cfg = get_cfg()
            db = get_db(cfg)
            with GuangyaCloudService(cfg.guangya) as cloud:
                organizer = CloudOrganizer(cfg.organize, cloud, db)
                return organizer.run(dry_run=req.dry_run, progress=progress.emit).to_dict()

        label = "阶段一：光鸭网盘整理 (演练)" if req.dry_run else "阶段一：光鸭网盘整理"
        return _run_background(label, _job)

    def _strm_inventory(cfg):
        root = Path(cfg.scraper.strm_library_dir)
        if not root.is_dir():
            return {"path": str(root), "exists": False, "strm": 0, "nfo": 0, "poster": 0}
        paths = [path for path in root.rglob("*.strm") if path.is_file()]
        return {"path": str(root), "exists": True, "strm": len(paths),
                "nfo": sum(path.with_suffix(".nfo").is_file() for path in paths),
                "poster": sum((path.parent / "poster.jpg").is_file() for path in paths)}

    @app.get("/api/library/inventory", dependencies=[Depends(verify_token)])
    def library_inventory():
        return _strm_inventory(get_cfg())

    def _sync_ttd(cfg, mode, cloud=None):
        progress.emit("phase", phase="TTD STRM 生成", detail="检查 TTD 连接和目录映射")
        before = _strm_inventory(cfg)
        if not before["exists"]:
            raise FileNotFoundError("本地 STRM 挂载目录不存在，请检查 Compose")
        if mode not in {"organized", "configured"}:
            raise ValueError("未知 STRM 生成模式")
        folder_ids = []
        if mode == "organized":
            if not cfg.organize.target_root_dir:
                raise ValueError("未配置网盘整理目标")
            def resolve(service):
                root_id = service.resolve_dir_id(cfg.organize.target_root_dir, create_if_missing=False)
                return [d.file_id for d in service.list_dir(root_id) if d.is_dir and d.name in {"有番号", "无番号"}]
            if cloud is None:
                with GuangyaCloudService(cfg.guangya) as service:
                    folder_ids = resolve(service)
            else:
                folder_ids = resolve(cloud)
            if not folder_ids:
                raise ValueError("整理目标没有有番号/无番号子目录；请先执行网盘整理，不会自动回退为全盘同步")
        with TgtoDriveClient(cfg.tgtodrive) as ttd:
            check = ttd.test_connection()
            if not check.get("ok"):
                raise RuntimeError(check.get("message") or "TTD API 验证失败")
            if check.get("guangya_logged_in") is False:
                raise RuntimeError("TTD 尚未登录光鸭，无法生成 STRM")
            result = ttd.trigger_strm_sync(folder_ids=folder_ids or None, wait=bool(folder_ids), progress=progress.emit)
        after = _strm_inventory(cfg)
        result["local_before"] = before
        result["local_after"] = after
        result["local_delta"] = after["strm"] - before["strm"]
        if result.get("confirmed") and not after["strm"]:
            result["triggered"] = False
            result["message"] = "TTD 报告完成但本地没有 STRM，请检查两个容器的共享挂载"
            progress.emit("message", detail=result["message"])
        return result

    @app.get("/api/workflow/overview", dependencies=[Depends(verify_token)])
    def workflow_overview():
        cfg = get_cfg()
        db = get_db(cfg)
        auth = GuangyaAuthenticator(cfg.guangya)
        try:
            cloud = {"configured": auth.creds.is_configured,
                     "nickname": auth.creds.nickname or auth.creds.user_id or ""}
        finally:
            auth.close()
        with TgtoDriveClient(cfg.tgtodrive.model_copy(update={"web_password": "", "openapi_token": ""})) as ttd:
            ttd_status = ttd.check_health()
        with MDCzClient(cfg.mdcz) as mdcz:
            mdcz_status = mdcz.test_connection() if cfg.mdcz.enabled else {"ok": False, "message": "未启用"}
        emby_status = _emby_info(cfg)
        inventory = MetadataWorkflow(cfg, db).inventory()
        return {
            "services": {"app": {"ok": True}, "cloud": cloud, "ttd": ttd_status,
                         "mdcz": mdcz_status, "emby": emby_status},
            "stats": {**db.stats(), "strm_total": inventory["total"],
                      "coded_total": inventory["coded"], "uncoded_total": inventory["uncoded"],
                      "coded_ready": inventory["coded_ready"], "uncoded_ready": inventory["uncoded_ready"],
                      "coded_missing": inventory["coded_missing"], "uncoded_missing": inventory["uncoded_missing"],
                      "emby_movies": emby_status.get("movies")},
            "inventory": {key: inventory[key] for key in ("root","total","coded","uncoded","coded_ready","uncoded_ready","coded_missing","uncoded_missing")},
            "task": dict(task_state), "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    @app.get("/api/workflow/resources", dependencies=[Depends(verify_token)])
    def workflow_resources(kind: str = "all", limit: int = 200):
        if kind not in {"all", "coded", "uncoded", "incomplete"}:
            raise HTTPException(status_code=400, detail="未知资源筛选条件")
        cfg = get_cfg()
        items = MetadataWorkflow(cfg, get_db(cfg)).inventory()["items"]
        if kind == "coded":
            items = [item for item in items if item["is_coded"]]
        elif kind == "uncoded":
            items = [item for item in items if not item["is_coded"]]
        elif kind == "incomplete":
            items = [item for item in items if item["status"] != "ready"]
        return {"total": len(items), "items": items[:max(1, min(500, limit))]}

    @app.get("/api/workflow/runs", dependencies=[Depends(verify_token)])
    def workflow_runs(limit: int = 50):
        return {"runs": get_db(get_cfg()).list_workflow_runs(limit)}

    @app.get("/api/workflow/runs/{run_id}/events", dependencies=[Depends(verify_token)])
    def workflow_run_events(run_id: str, limit: int = 500):
        return {"events": get_db(get_cfg()).list_workflow_events(run_id, limit)}

    @app.post("/api/workflow/preview", dependencies=[Depends(verify_token)])
    def workflow_preview():
        def job():
            cfg = get_cfg()
            with GuangyaCloudService(cfg.guangya) as cloud:
                report = CloudOrganizer(cfg.organize, cloud, get_db(cfg)).run(dry_run=True, progress=progress.emit)
            return report.to_dict()
        return _run_background("资源扫描与分类预览", job, workspace="organize")

    @app.post("/api/workflow/organize", dependencies=[Depends(verify_token)])
    def workflow_organize():
        def job():
            cfg = get_cfg()
            with GuangyaCloudService(cfg.guangya) as cloud:
                report = CloudOrganizer(cfg.organize, cloud, get_db(cfg)).run(dry_run=False, progress=progress.emit)
            return report.to_dict()
        return _run_background("网盘资源整理", job, workspace="organize")

    @app.post("/api/workflow/strm", dependencies=[Depends(verify_token)])
    def workflow_strm():
        return _run_background("TTD 生成 STRM", lambda: _sync_ttd(get_cfg(), "organized"), workspace="strm")

    def _metadata_stage(cfg, db, cloud):
        result = MetadataWorkflow(cfg, db).run(cloud_url_resolver=cloud.get_download_url, progress=progress.emit, incremental=True)
        if result.get("confirmed") and cfg.emby.enabled:
            with LocalStrmPipeline(cfg, db) as pipe:
                refreshed = pipe.notify_emby_refresh(force=True)
            result["emby_refresh"] = {"submitted": refreshed, "confirmed": False}
        return result

    @app.post("/api/workflow/metadata", dependencies=[Depends(verify_token)])
    def workflow_metadata():
        def job():
            cfg = get_cfg()
            db = get_db(cfg)
            with GuangyaCloudService(cfg.guangya) as cloud:
                return _metadata_stage(cfg, db, cloud)
        return _run_background("媒体元数据处理", job, workspace="metadata")

    @app.post("/api/workflow/run", dependencies=[Depends(verify_token)])
    def workflow_run_all():
        def job():
            cfg = get_cfg()
            db = get_db(cfg)
            result = {}
            with GuangyaCloudService(cfg.guangya) as cloud:
                org = CloudOrganizer(cfg.organize, cloud, db).run(dry_run=False, progress=progress.emit)
                result["organize"] = org.to_dict()
                if org.errors:
                    result["stopped_at"] = "organize"
                    result["reason"] = "网盘整理存在失败项，后续阶段已停止"
                    return result
                sync = _sync_ttd(cfg, "organized", cloud)
                result["ttd"] = sync
                if not sync.get("triggered") or not sync.get("confirmed"):
                    result["stopped_at"] = "strm"
                    result["reason"] = "TTD 尚未确认 STRM 生成完成，后续阶段已停止"
                    return result
                result["metadata"] = MetadataWorkflow(cfg, db).run(
                    cloud_url_resolver=cloud.get_download_url, progress=progress.emit, incremental=True
                )
                if result["metadata"].get("confirmed") and cfg.emby.enabled:
                    with LocalStrmPipeline(cfg, db) as pipe:
                        result["metadata"]["emby_refresh"] = {"submitted": pipe.notify_emby_refresh(force=True), "confirmed": False}
            result["confirmed"] = bool(result.get("metadata", {}).get("confirmed"))
            return result
        return _run_background("完整媒体处理流水线", job, workspace="dashboard")

    @app.post("/api/tasks/ttd-sync", dependencies=[Depends(verify_token)])
    def trigger_ttd_sync(req: TtdSyncRequest) -> Dict[str, Any]:
        mode = req.mode or ("configured" if req.full else "organized")
        return _run_background("阶段二：TTD 生成 STRM", lambda: _sync_ttd(get_cfg(), mode))

    @app.post("/api/tasks/emby-refresh", dependencies=[Depends(verify_token)])
    def trigger_emby_refresh() -> Dict[str, Any]:
        def job():
            cfg = get_cfg()
            progress.emit("phase", phase="Emby 媒体库刷新", detail="检查 Emby API")
            progress.emit("total", total=1)
            progress.emit("start", file=cfg.emby.library_id or "全部媒体库")
            with LocalStrmPipeline(cfg, get_db(cfg)) as pipe:
                ok = pipe.notify_emby_refresh(force=True)
            progress.emit("result", file=cfg.emby.library_id or "全部媒体库", status="success" if ok else "error",
                          action="提交刷新请求", detail="Emby 已接受请求，实际扫描进度请在 Emby 查看" if ok else "Emby API 刷新失败，请查看日志")
            return {"triggered": ok, "confirmed": False, "message": "刷新请求已提交" if ok else "刷新请求失败"}
        return _run_background("Emby 媒体库刷新", job)

    @app.post("/api/tasks/scrape", dependencies=[Depends(verify_token)])
    def trigger_scrape(req: ScrapeTaskRequest) -> Dict[str, Any]:
        def _job() -> Dict[str, Any]:
            cfg = get_cfg()
            db = get_db(cfg)
            cloud_ctx: Optional[GuangyaCloudService] = None
            try:
                resolver = None
                auth = GuangyaAuthenticator(cfg.guangya)
                has_creds = auth.creds.is_configured
                auth.close()
                if has_creds and cfg.scraper.guangya_direct_url_fallback:
                    cloud_ctx = GuangyaCloudService(cfg.guangya)
                    resolver = cloud_ctx.get_download_url

                with LocalStrmPipeline(cfg, db, guangya_url_resolver=resolver) as pipe:
                    result = pipe.run(incremental=req.incremental, progress=progress.emit, scope=req.scope).to_dict()
                    result["emby_refresh_failed"] = bool(cfg.emby.enabled and (result["coded_scraped"] + result["uncoded_processed"]) and not result["emby_refreshed"])
                    return result
            finally:
                if cloud_ctx is not None:
                    cloud_ctx.close()

        label = "阶段三：本地 STRM 刮削"
        return _run_background(label, _job)

    def _trigger_output(mode: str, req: OutputTaskRequest) -> Dict[str, Any]:
        def _job() -> Dict[str, Any]:
            cfg = get_cfg()
            cloud_ctx = None
            try:
                resolver = None
                if mode in {"poster", "uncoded"} and cfg.scraper.guangya_direct_url_fallback:
                    auth = GuangyaAuthenticator(cfg.guangya)
                    has_creds = auth.creds.is_configured
                    auth.close()
                    if has_creds:
                        try:
                            cloud_ctx = GuangyaCloudService(cfg.guangya)
                            resolver = cloud_ctx.get_download_url
                        except Exception:
                            logger.warning("光鸭直链兜底不可用，将尝试原 STRM 链接")
                with LocalStrmPipeline(cfg, get_db(cfg), guangya_url_resolver=resolver) as pipe:
                    result = pipe.run_outputs(mode, overwrite=req.overwrite, progress=progress.emit)
                    if cfg.emby.enabled and result["success"]:
                        result["emby_refreshed"] = pipe.notify_emby_refresh()
                        result["emby_refresh_failed"] = not result["emby_refreshed"]
                    return result
            finally:
                if cloud_ctx is not None:
                    cloud_ctx.close()
        return _run_background({"poster":"STRM 海报截图","nfo":"STRM NFO 生成","uncoded":"无番号网盘直链提取"}[mode], _job)

    @app.post("/api/tasks/posters", dependencies=[Depends(verify_token)])
    def trigger_posters(req: OutputTaskRequest) -> Dict[str, Any]:
        return _trigger_output("poster", req)

    @app.post("/api/tasks/uncoded", dependencies=[Depends(verify_token)])
    def trigger_uncoded(req: OutputTaskRequest):
        return _trigger_output("uncoded", req)

    @app.post("/api/tasks/nfo", dependencies=[Depends(verify_token)])
    def trigger_nfo(req: OutputTaskRequest) -> Dict[str, Any]:
        return _trigger_output("nfo", req)

    @app.post("/api/tasks/pipeline", dependencies=[Depends(verify_token)])
    def trigger_full_pipeline() -> Dict[str, Any]:
        def _job() -> Dict[str, Any]:
            cfg = get_cfg()
            db = get_db(cfg)
            out: Dict[str, Any] = {}
            folder_ids: list[str] = []
            with GuangyaCloudService(cfg.guangya) as cloud:
                if cfg.organize.enabled:
                    org_rep = CloudOrganizer(cfg.organize, cloud, db).run(progress=progress.emit)
                    out["organize"] = org_rep.to_dict()
                    folder_ids = list(org_rep.top_dir_ids.values())
                    if org_rep.dry_run:
                        progress.emit("message", detail="当前为整理预览模式，未继续执行 TTD 和刮削")
                        return out
                if out.get("organize", {}).get("errors"):
                    progress.emit("message", detail="网盘整理存在失败项，停止后续操作")
                    return out
                out["ttd_sync"] = _sync_ttd(cfg, "organized", cloud)
                if not out['ttd_sync'].get('confirmed') or not out['ttd_sync'].get('triggered'):
                    progress.emit('message', detail='TTD 未确认同步完成，暂停后续刮削；请在 TTD 确认后手动启动刮削')
                    out['scrape'] = {'skipped': True, 'reason': 'TTD 未确认完成'}
                    return out
                if cfg.scraper.enabled:
                    with LocalStrmPipeline(
                        cfg, db, guangya_url_resolver=cloud.get_download_url
                    ) as pipe:
                        out["scrape"] = pipe.run(incremental=True, scope="coded", progress=progress.emit).to_dict()
                        sr = out["scrape"]
                        sr["emby_refresh_failed"] = bool(cfg.emby.enabled and (sr["coded_scraped"] + sr["uncoded_processed"]) and not sr["emby_refreshed"])
            return out

        return _run_background("全流程流水线 (网盘整理 → TTD 同步 → 本地刮削)", _job)

    # ------------------------------------------------------------------
    # Pending Unknowns Workbench ("待人工完善" 列表、海报预览、whos.tv 识图辅助、手动补番号)
    # ------------------------------------------------------------------
    @app.get("/api/unknowns", dependencies=[Depends(verify_token)])
    def list_unknowns(status: str = "pending") -> Dict[str, Any]:
        cfg = get_cfg()
        db = get_db(cfg)
        q_status: Optional[str] = None if status == "all" else status
        items = db.list_pending_unknowns(status=q_status)
        return {
            "items": items,
            "reverse_image_tools": [
                {"name": "whos.tv (AV 演员/作品识图)", "url": "https://whos.tv"},
                {"name": "SauceNAO", "url": "https://saucenao.com"},
                {"name": "Yandex Images", "url": "https://yandex.com/images/"},
            ],
        }

    @app.get("/api/unknowns/poster", dependencies=[Depends(verify_token)])
    def serve_unknown_poster(path: str) -> FileResponse:
        cfg = get_cfg()
        lib_root = Path(cfg.scraper.strm_library_dir).resolve()
        target = Path(path).resolve()
        try:
            target.relative_to(lib_root)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail="禁止访问媒体库目录以外的文件") from exc
        if not target.exists() or target.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            raise HTTPException(status_code=404, detail="海报图片不存在")
        return FileResponse(target)

    @app.post("/api/unknowns/promote", dependencies=[Depends(verify_token)])
    def promote_unknown(req: PromoteUnknownRequest) -> Dict[str, Any]:
        if not req.code.strip():
            raise HTTPException(status_code=400, detail="请输入有效的番号")
        cfg = get_cfg()
        lib_root = Path(cfg.scraper.strm_library_dir).resolve()
        src = Path(req.strm_path).resolve()
        try:
            src.relative_to(lib_root)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail="STRM 文件不在受管媒体库目录内") from exc

        db = get_db(cfg)
        try:
            with LocalStrmPipeline(cfg, db) as pipe:
                res = pipe.promote_unknown_to_coded(src, req.code.strip())
                return {"ok": True, "result": res.__dict__}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/api/logs", dependencies=[Depends(verify_token)])
    def recent_logs(limit: int = 150) -> Dict[str, Any]:
        return {"logs": RING_LOG_HANDLER.get_entries(limit=min(500, max(10, limit)))}

    @app.get("/api/tasks/progress", dependencies=[Depends(verify_token)])
    def task_progress() -> Dict[str, Any]:
        return {"task": dict(task_state), "progress": progress.snapshot()}

    def scheduler_tick(now=None):
        now = time.monotonic() if now is None else now
        cfg = get_cfg().schedule
        options = [("sync", cfg.auto_strm_sync, cfg.sync_interval_min,
                    lambda: trigger_ttd_sync(TtdSyncRequest(mode="organized"))),
                   ("scrape", cfg.auto_scrape, cfg.scrape_interval_min,
                    lambda: trigger_scrape(ScrapeTaskRequest(incremental=True, scope="coded")))]
        for name, enabled, interval, run in options:
            if not cfg.enable_scheduler or not enabled:
                next_due.pop(name, None)
                scheduler_status[name] = {"enabled": False}
                continue
            if name not in next_due or scheduler_status.get(name, {}).get("interval") != interval:
                next_due[name] = now + interval * 60
            scheduler_status[name] = {"enabled": True, "interval": interval, "next_in_seconds": max(0, int(next_due[name] - now))}
            if now >= next_due[name] and not task_lock.locked():
                try:
                    run()
                    next_due[name] = now + interval * 60
                except HTTPException as exc:
                    if exc.status_code != 409:
                        logger.warning("自动任务启动失败：%s", name)
        return dict(scheduler_status)

    app.state.scheduler_tick = scheduler_tick

    @app.on_event("startup")
    def start_scheduler():
        stop_scheduler.clear()
        def loop():
            while not stop_scheduler.wait(5):
                try:
                    scheduler_tick()
                except Exception:
                    logger.exception("自动任务调度失败")
        Thread(target=loop, daemon=True, name="avmedia-scheduler").start()

    @app.on_event("shutdown")
    def shutdown_scheduler():
        stop_scheduler.set()

    return app
