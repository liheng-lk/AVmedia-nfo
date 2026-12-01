"""FastAPI application for Guangya Auth, Config management, Pipeline execution, and Unknown review."""

from __future__ import annotations

from contextvars import ContextVar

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

from avmedia.config import AppConfig, MediaLibraryConfig, load_config, resolve_config_path, save_config
from avmedia.media_libraries import apply_media_library_to_config, validate_media_library
from avmedia.database import StateDatabase
from avmedia.guangya.auth import GuangyaAuthenticator, GuangyaAuthError
from avmedia.guangya.client import GuangyaCloudService
from avmedia.guangya.organizer import CloudOrganizer
from avmedia.mdcz.client import MdcxClient
from avmedia.scraper.aggregator import MetadataAggregator
from avmedia.scraper.pipeline import LocalStrmPipeline
from avmedia.scraper.inventory import inspect_media_branch
from avmedia.ttd.client import TgtoDriveClient, extract_guangya_file_id, read_strm_url
from avmedia.ttd.validation import validate_strm_manifest
from avmedia.utils.logging_setup import RING_LOG_HANDLER
from avmedia.utils.progress import TaskProgress
from avmedia.utils.task_store import TaskAlreadyRunning, TaskRunStore, sanitize_task_data, sanitize_task_text
from avmedia.web.auth import get_session_user
from avmedia.web.login_routes import create_login_router

logger = logging.getLogger(__name__)

TEMPLATE_PATH = Path(__file__).parent / "templates" / "workflow.html"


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


class WorkflowRequest(BaseModel):
    confirm_organize: bool = False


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
    task_store = TaskRunStore(load_config(cfg_file).schedule.state_db_path)
    workspace_history = {}
    qr_sessions: Dict[str, tuple[str, float]] = {}
    qr_lock = Lock()
    task_state: Dict[str, Any] = {
        "running": False,
        "current_task": "",
        "last_result": None,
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

    resume_source_context = ContextVar("avmedia_resume_source", default="")

    def _run_background(task_name: str, job_fn: Callable[[Callable[..., None], Callable[..., Any]], Any], *, task_type: str = "", payload: Any = None) -> Dict[str, Any]:
        resume_from = resume_source_context.get()
        if not task_lock.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail=f"已有任务正在运行中: {task_state.get('current_task')}",
            )

        task_id = secrets.token_hex(12)
        workspace = (
            "organize" if task_name.startswith("阶段一")
            else "strm" if task_name.startswith("阶段二")
            else "emby" if task_name.startswith("Emby")
            else "dashboard" if task_name.startswith(("全流程", "增量媒体工作流"))
            else "scrape"
        )
        try:
            task_store.create(task_id, task_name, workspace, task_type=task_type, payload=payload)
            if resume_from:
                task_store.copy_resumable_steps(resume_from, task_id)
        except TaskAlreadyRunning as exc:
            task_lock.release()
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            try:
                if task_store.get(task_id) and task_store.get(task_id).get("status") == "running":
                    task_store.finish(task_id, "failed", error=sanitize_task_text(exc))
            except Exception:
                logger.exception("无法回收创建失败的任务记录: %s", task_id)
            task_lock.release()
            logger.exception("无法创建或恢复持久化任务记录")
            if isinstance(exc, ValueError):
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            raise HTTPException(status_code=503, detail="任务存储不可用，未启动任务") from exc

        def emit_progress(event: str, **data: Any) -> None:
            safe_data = sanitize_task_data(data)
            progress.emit(event, **safe_data)
            try:
                task_store.append_event(task_id, event, safe_data)
            except Exception:
                # Progress persistence must never interrupt file operations.
                logger.exception("任务进度持久化失败: %s", task_id)

        def run_step(step_key: str, step_name: str, operation: Callable[[], Any], *, inputs: Any = None) -> Any:
            planned = task_store.plan_step(task_id, step_key, step_name, inputs=inputs)
            if planned["status"] == "succeeded":
                emit_progress("phase", phase=step_name, detail="已完成步骤，复用持久化结果")
                return planned["result"]
            task_store.start_step(task_id, step_key)
            emit_progress("phase", phase=step_name, detail="开始执行")
            try:
                result = operation()
                if isinstance(result, dict) and (
                    bool(result.get("errors"))
                    or result.get("triggered") is False
                    or result.get("ok") is False
                ):
                    step_status = "failed"
                elif isinstance(result, dict) and result.get("confirmed") is False:
                    step_status = "awaiting_confirmation"
                else:
                    step_status = "succeeded"
                task_store.finish_step(task_id, step_key, step_status, result=result)
                emit_progress(
                    "step", step=step_key, status=step_status,
                    detail="等待外部服务确认，禁止重复提交" if step_status == "awaiting_confirmation" else step_name,
                )
                return result
            except BaseException as exc:
                safe_error = sanitize_task_text(exc)
                # A timeout after a remote submit may mean the provider accepted it.
                # Hold these steps for reconciliation instead of blindly submitting twice.
                uncertain_external = step_key in {
                    "ttd_sync", "stage3.mdcz", "emby_refresh", "stage3.emby_refresh"
                }
                failure_status = "awaiting_confirmation" if uncertain_external else "failed"
                try:
                    task_store.finish_step(task_id, step_key, failure_status, error=safe_error)
                except Exception:
                    logger.exception("无法记录步骤失败状态: %s/%s", task_id, step_key)
                emit_progress(
                    "step", step=step_key, status=failure_status,
                    detail=("远程请求结果不确定，需先核验服务端状态，禁止自动重提：" + safe_error)
                    if uncertain_external else safe_error,
                )
                raise

        task_state.update({
            "task_id": task_id,
            "running": True,
            "current_task": task_name,
            "workspace": workspace,
            "last_result": None,
        })
        progress.reset()
        emit_progress("phase", phase="准备任务", detail=task_name)
        logger.info("[任务] 开始：%s", task_name)

        def _worker() -> None:
            try:
                result = job_fn(emit_progress, run_step)

                def has_errors(value: Any) -> bool:
                    if not isinstance(value, dict):
                        return False
                    if (
                        bool(value.get("errors"))
                        or value.get("triggered") is False
                        or value.get("emby_refresh_failed") is True
                        or (value.get("emby_refreshed") is False and "ttd_sync" in value)
                    ):
                        return True
                    return any(
                        has_errors(value.get(key))
                        for key in ("organize", "ttd_sync", "scrape", "mdcz", "uncoded")
                    )

                step_records = task_store.list_steps(task_id)
                failed = has_errors(result) or any(step.get("status") == "failed" for step in step_records)
                pending = (
                    isinstance(result, dict) and (
                        result.get("confirmed") is False
                        or (result.get("ttd_sync") or {}).get("confirmed") is False
                        or (result.get("mdcz") or {}).get("confirmed") is False
                    )
                ) or any(step.get("status") == "awaiting_confirmation" for step in step_records)
                task_state["last_result"] = sanitize_task_data({
                    "task": task_name,
                    "task_id": task_id,
                    "ok": not failed,
                    "data": result,
                })
                terminal_status = (
                    "failed" if failed
                    else "awaiting_confirmation" if pending
                    else "succeeded"
                )
                task_store.finish(task_id, terminal_status, result=task_state["last_result"])
                emit_progress(
                    "finish",
                    state="partial" if failed else "submitted" if pending else "finished",
                    detail=(
                        "存在失败项，请查看详情" if failed
                        else "请求已提交，外部任务尚未确认完成" if pending
                        else "任务结束"
                    ),
                )
                logger.info("[任务] 结束：%s", task_name)
            except BaseException as exc:
                # Background threads must persist a terminal state even for
                # SystemExit/KeyboardInterrupt; otherwise the DB slot stays stuck.
                safe_error = sanitize_task_text(exc)
                logger.error("后台任务 [%s] 异常终止: %s: %s", task_name, type(exc).__name__, safe_error)
                task_state["last_result"] = {
                    "task": task_name,
                    "task_id": task_id,
                    "ok": False,
                    "error": safe_error,
                }
                try:
                    task_store.finish(
                        task_id, "failed",
                        result=task_state["last_result"],
                        error=safe_error,
                    )
                except Exception:
                    logger.exception("无法写入任务失败终态: %s", task_id)
                emit_progress("finish", state="error", detail=safe_error)
            finally:
                try:
                    task_state["running"] = False
                    task_state["current_task"] = ""
                    workspace_history[workspace] = {
                        "task": dict(task_state),
                        "progress": progress.snapshot(),
                    }
                finally:
                    task_lock.release()

        worker = Thread(target=_worker, name=f"avmedia-task-{task_id}", daemon=True)
        try:
            worker.start()
        except Exception as exc:
            task_state["running"] = False
            task_state["current_task"] = ""
            try:
                task_store.finish(task_id, "failed", error=sanitize_task_text(f"后台线程启动失败: {exc}"))
            except Exception:
                logger.exception("无法记录线程启动失败: %s", task_id)
            task_lock.release()
            raise HTTPException(status_code=503, detail="后台任务启动失败") from exc

        return {"started": True, "task": task_name, "task_id": task_id}

    @app.get("/", response_class=HTMLResponse)
    def index_page() -> HTMLResponse:
        return HTMLResponse(TEMPLATE_PATH.read_text(encoding="utf-8"))

    @app.get("/api/health")
    def health() -> Dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/ready")
    def readiness() -> Dict[str, Any]:
        """Readiness probe: verify configuration and both local SQLite stores."""
        try:
            cfg = get_cfg()
            get_db(cfg).stats()
            task_store.list(limit=1)
            return {"status": "ready", "checks": {"config": True, "state_database": True, "task_store": True}}
        except Exception as exc:
            logger.warning("服务未就绪: %s", type(exc).__name__)
            raise HTTPException(
                status_code=503,
                detail={"status": "not_ready", "reason": "配置或本地数据库不可用"},
            ) from exc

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
            intermediate_raw = Path(validated.scraper.strm_library_dir)
            final_raw = Path(validated.scraper.final_media_dir)
            if not intermediate_raw.is_absolute():
                raise ValueError("STRM 中间目录必须为容器内绝对路径")
            if not final_raw.is_absolute():
                raise ValueError("最终媒体目录必须为容器内绝对路径")
            intermediate = intermediate_raw.resolve()
            final_root = final_raw.resolve()
            if intermediate == final_root or intermediate in final_root.parents or final_root in intermediate.parents:
                raise ValueError("STRM 中间目录与最终媒体目录不能相同或互相嵌套")
            if not Path(validated.mdcz.media_root).is_absolute():
                raise ValueError("MDCz 媒体根目录必须为容器内绝对路径")
            if not Path(validated.emby.media_path).is_absolute():
                raise ValueError("Emby 媒体路径必须为容器内绝对路径")
            library_ids = set()
            library_names = set()
            for library in validated.media_libraries:
                normalized_library = validate_media_library(library)
                library_id = normalized_library["id"]
                library_name = normalized_library["name"].casefold()
                if library_id in library_ids:
                    raise ValueError("媒体库 ID 不能重复")
                if library_name in library_names:
                    raise ValueError("媒体库名称不能重复")
                library_ids.add(library_id)
                library_names.add(library_name)
            if validated.media_libraries and validated.active_media_library_id not in library_ids:
                raise ValueError("当前选中的媒体库不存在")
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"配置校验失败: {exc}") from exc
        # AVmedia's staging path and TTD's local view refer to the same host directory.
        validated.tgtodrive.strm_output_dir = validated.scraper.strm_library_dir
        save_config(validated, cfg_file)
        logger.info("已通过 Web 控制台保存配置文件: %s", cfg_file)
        return {"saved": True, "config": validated.model_dump(mode="json")}

    # ------------------------------------------------------------------
    # Media Library Management
    # ------------------------------------------------------------------
    @app.get("/api/media-libraries", dependencies=[Depends(verify_token)])
    def list_media_libraries() -> Dict[str, Any]:
        cfg = get_cfg()
        return {"items": [item.model_dump(mode="json") for item in cfg.media_libraries],
                "active_id": cfg.active_media_library_id}

    @app.post("/api/media-libraries/{library_id}/activate", dependencies=[Depends(verify_token)])
    def activate_media_library(library_id: str) -> Dict[str, Any]:
        cfg = get_cfg()
        library = next((item for item in cfg.media_libraries if item.id == library_id), None)
        if library is None:
            raise HTTPException(status_code=404, detail="媒体库不存在")
        try:
            apply_media_library_to_config(cfg, library)
            save_config(cfg, cfg_file)
            return {"activated": True, "active_id": library_id,
                    "config": cfg.model_dump(mode="json")}
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"媒体库启用失败: {exc}") from exc

    @app.post("/api/media-libraries", dependencies=[Depends(verify_token)])
    def create_media_library(payload: Dict[str, Any]) -> Dict[str, Any]:
        cfg = get_cfg()
        try:
            candidate = MediaLibraryConfig.model_validate(payload)
            if not candidate.id.strip():
                candidate = candidate.model_copy(update={"id": secrets.token_hex(8)})
            normalized = validate_media_library(candidate)
            existing = list(cfg.media_libraries)
            if any(item.id == normalized["id"] for item in existing):
                raise ValueError("媒体库 ID 已存在")
            if any(item.name.casefold() == normalized["name"].casefold() for item in existing):
                raise ValueError("媒体库名称已存在")
            created = MediaLibraryConfig.model_validate(normalized)
            cfg.media_libraries = existing + [created]
            save_config(cfg, cfg_file)
            return {"created": True, "item": created.model_dump(mode="json")}
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"媒体库配置校验失败: {exc}") from exc

    @app.put("/api/media-libraries/{library_id}", dependencies=[Depends(verify_token)])
    def update_media_library(library_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        cfg = get_cfg()
        try:
            existing = list(cfg.media_libraries)
            index = next((i for i, item in enumerate(existing) if item.id == library_id), None)
            if index is None:
                raise HTTPException(status_code=404, detail="媒体库不存在")
            candidate = MediaLibraryConfig.model_validate(payload).model_copy(update={"id": library_id})
            normalized = validate_media_library(candidate)
            if any(i != index and item.name.casefold() == normalized["name"].casefold() for i, item in enumerate(existing)):
                raise ValueError("媒体库名称已存在")
            updated = MediaLibraryConfig.model_validate(normalized)
            existing[index] = updated
            cfg.media_libraries = existing
            if cfg.active_media_library_id == library_id:
                apply_media_library_to_config(cfg, updated)
            save_config(cfg, cfg_file)
            return {"updated": True, "item": updated.model_dump(mode="json"),
                    "active": cfg.active_media_library_id == library_id}
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"媒体库配置校验失败: {exc}") from exc

    @app.delete("/api/media-libraries/{library_id}", dependencies=[Depends(verify_token)])
    def delete_media_library(library_id: str) -> Dict[str, Any]:
        cfg = get_cfg()
        existing = list(cfg.media_libraries)
        if not any(item.id == library_id for item in existing):
            raise HTTPException(status_code=404, detail="媒体库不存在")
        if len(existing) <= 1:
            raise HTTPException(status_code=409, detail="至少保留一个媒体库")
        cfg.media_libraries = [item for item in existing if item.id != library_id]
        if cfg.active_media_library_id == library_id:
            fallback = cfg.media_libraries[0]
            apply_media_library_to_config(cfg, fallback)
        save_config(cfg, cfg_file)
        return {"deleted": True, "id": library_id,
                "active_id": cfg.active_media_library_id}

    @app.get("/api/tasks/history", dependencies=[Depends(verify_token)])
    def task_history(limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0)) -> Dict[str, Any]:
        return {"items": task_store.list(limit=limit, offset=offset)}

    @app.get("/api/tasks/history/{task_id}", dependencies=[Depends(verify_token)])
    def task_history_detail(task_id: str) -> Dict[str, Any]:
        item = task_store.get(task_id)
        if item is None:
            raise HTTPException(status_code=404, detail="任务记录不存在")
        return item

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
        with MdcxClient(cfg.mdcz) as mdcz:
            mdcz_info = mdcz.check_connection() if cfg.mdcz.enabled else {"ok": False, "message": "未启用"}
        with TgtoDriveClient(cfg.tgtodrive) as ttd:
            ttd_info = ttd.check_health()
        local = _strm_inventory(cfg)
        final = _strm_inventory(cfg, cfg.scraper.final_media_dir)
        return {"mdcz": mdcz_info, "ttd": ttd_info, "emby": _emby_info(cfg), "cloud": cloud_info,
                "local": local, "final": final,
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
        cfg = get_cfg()
        configured = Path(cfg.scraper.strm_library_dir).resolve()
        final_root = Path(cfg.scraper.final_media_dir).resolve()
        roots = [root for root in (Path("/media").resolve(), configured, final_root) if root.is_dir()]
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
                with MdcxClient(cfg.mdcz) as mdcz:
                    return mdcz.check_connection()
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
            if service in {"strm", "final"}:
                root = Path(cfg.scraper.strm_library_dir if service == "strm" else cfg.scraper.final_media_dir)
                if not root.is_dir():
                    return {"ok": False, "message": "目录不存在，请检查 Compose volumes", "path": str(root)}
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
        def _job(progress_callback, run_step):
            cfg = get_cfg()
            db = get_db(cfg)
            with GuangyaCloudService(cfg.guangya) as cloud:
                if cfg.organize.verify_metadata_on_organize:
                    with MetadataAggregator(cfg.scraper) as metadata:
                        organizer = CloudOrganizer(cfg.organize, cloud, db, metadata_lookup=metadata.scrape_with_status)
                        return run_step(
                            "organize", "网盘整理",
                            lambda: organizer.run(dry_run=req.dry_run, progress=progress_callback).to_dict(),
                            inputs={"dry_run": req.dry_run, "source_dir": cfg.organize.source_dir,
                                    "target_root_dir": cfg.organize.target_root_dir},
                        )
                organizer = CloudOrganizer(cfg.organize, cloud, db)
                return run_step(
                    "organize", "网盘整理",
                    lambda: organizer.run(dry_run=req.dry_run, progress=progress_callback).to_dict(),
                    inputs={"dry_run": req.dry_run, "source_dir": cfg.organize.source_dir,
                            "target_root_dir": cfg.organize.target_root_dir},
                )

        label = "阶段一：光鸭网盘整理 (演练)" if req.dry_run else "阶段一：光鸭网盘整理"
        return _run_background(label, _job, task_type="organize", payload=req.model_dump())

    def _strm_inventory(cfg, root_dir: Optional[str | Path] = None):
        root = Path(root_dir or cfg.scraper.strm_library_dir)
        if not root.is_dir():
            return {"path": str(root), "exists": False, "strm": 0, "nfo": 0, "poster": 0, "coded": 0, "uncoded": 0}
        paths = [path for path in root.rglob("*.strm") if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root.resolve())]
        coded_root, uncoded_root = root / cfg.scraper.coded_subdir, root / cfg.scraper.uncoded_subdir
        coded = sum(path.is_relative_to(coded_root) for path in paths)
        uncoded = sum(path.is_relative_to(uncoded_root) for path in paths)
        invalid = 0
        file_ids = []
        for path in paths:
            try:
                url = read_strm_url(path)
                fid = extract_guangya_file_id(url)
                if not url or not fid:
                    invalid += 1
                elif fid not in file_ids:
                    file_ids.append(fid)
            except Exception:
                invalid += 1
        return {"path": str(root), "exists": True, "strm": len(paths),
                "nfo": sum(path.with_suffix(".nfo").is_file() for path in paths),
                "poster": sum((path.parent / "poster.jpg").is_file() for path in paths),
                "coded": coded, "uncoded": uncoded, "invalid": invalid,
                "unique_file_ids": len(file_ids)}

    @app.get("/api/library/inventory", dependencies=[Depends(verify_token)])
    def library_inventory():
        cfg = get_cfg()
        staging = _strm_inventory(cfg)
        final = _strm_inventory(cfg, cfg.scraper.final_media_dir)
        return {"staging": staging, "final": final, **staging}

    def _branch_inventory(root: Path, subdir: str) -> Dict[str, Any]:
        return inspect_media_branch(root, subdir)

    def _run_stage_three(cfg: AppConfig, db: StateDatabase, cloud: GuangyaCloudService, progress_callback: Callable[..., None], run_step: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
        """Publish staged STRM, finish MDCz/FFmpeg metadata, then notify Emby."""
        if not cfg.scraper.enabled:
            return {"skipped": True, "reason": "阶段三已禁用"}
        final_root = Path(cfg.scraper.final_media_dir).resolve()
        staging_root = Path(cfg.scraper.strm_library_dir).resolve()
        if staging_root == final_root or staging_root in final_root.parents or final_root in staging_root.parents:
            raise ValueError("STRM 中间库与最终媒体库不能相同或互相嵌套")
        final_root.mkdir(parents=True, exist_ok=True)
        out: Dict[str, Any] = {}

        def execute_step(key: str, name: str, operation: Callable[[], Any], *, inputs: Any = None) -> Any:
            if run_step is None:
                return operation()
            return run_step(f"stage3.{key}", name, operation, inputs=inputs)

        with LocalStrmPipeline(cfg, db, guangya_url_resolver=cloud.get_download_url) as pipe:
            out["publish"] = execute_step(
                "publish", "发布 STRM 到最终媒体库",
                lambda: pipe.publish_strm_to_final(progress=progress_callback),
                inputs={"staging_dir": str(staging_root), "final_dir": str(final_root)},
            )
            if out["publish"]["errors"]:
                raise RuntimeError(f"STRM 发布到最终媒体库失败 {out['publish']['errors']} 项，停止刮削")
            coded_before = _branch_inventory(final_root, cfg.scraper.coded_subdir)
            uncoded_before = _branch_inventory(final_root, cfg.scraper.uncoded_subdir)

            if coded_before["strm"]:
                # MDCz may use a different in-container mount path; the operator
                # maps it to the same host directory as AVmedia's final library.
                if not Path(cfg.mdcz.media_root).is_absolute():
                    raise ValueError("MDCz 最终媒体库路径必须是容器内绝对路径")
                if not cfg.mdcz.enabled:
                    raise RuntimeError("最终媒体库存在有番号 STRM，但 MDCz 未启用")
                if coded_before["missing_metadata"]:
                    mdcz_path = str(Path(cfg.mdcz.media_root) / cfg.scraper.coded_subdir)
                    progress_callback("phase", phase="有番号 · MDCz", detail=f"待完善 {coded_before['missing_metadata']} 项")
                    with MdcxClient(cfg.mdcz) as mdcz:
                        out["mdcz"] = execute_step(
                            "mdcz", "MDCz 有番号元数据刮削",
                            lambda: mdcz.scrape_directory(mdcz_path, progress=progress_callback),
                            inputs={"media_path": mdcz_path},
                        )
                    if out["mdcz"].get("status") not in {"completed", "duplicate"}:
                        out["confirmed"] = False
                        out["message"] = "MDCz 已提交或正在处理，但尚未确认完成；暂停后续阶段，避免重复提交"
                        return out
                    coded_after = _branch_inventory(final_root, cfg.scraper.coded_subdir)
                    if coded_after["missing_metadata"]:
                        raise RuntimeError(f"MDCz 返回 {out['mdcz'].get('status')}，但仍有 {coded_after['missing_metadata']} 个有番号媒体缺少 NFO 或海报")
                    out["mdcz"]["verified_on_disk"] = True
                else:
                    coded_after = coded_before
                    out["mdcz"] = {"skipped": True, "status": "verified_existing",
                                   "reason": "最终媒体库已有完整 NFO 与海报", "verified_on_disk": True}
            else:
                coded_after = coded_before
                out["mdcz"] = {"skipped": True, "reason": "没有有番号 STRM"}

            if uncoded_before["strm"]:
                progress_callback("phase", phase="无番号 · FFmpeg", detail=f"待提取 {uncoded_before['strm']} 项媒体信息与截图")
                out["uncoded"] = execute_step(
                    "uncoded", "FFmpeg 无番号元数据处理",
                    lambda: pipe.run_outputs("uncoded", overwrite=False, progress=progress_callback,
                                             root_dir=final_root),
                    inputs={"root_dir": str(final_root), "overwrite": False},
                )
                if out["uncoded"]["errors"]:
                    raise RuntimeError(f"FFmpeg 无番号处理失败 {out['uncoded']['errors']} 项")
                uncoded_after = _branch_inventory(final_root, cfg.scraper.uncoded_subdir)
                if uncoded_after["missing_metadata"]:
                    raise RuntimeError(f"无番号媒体仍有 {uncoded_after['missing_metadata']} 项缺少 NFO 或海报")
                out["uncoded"]["verified_on_disk"] = True
            else:
                uncoded_after = uncoded_before
                out["uncoded"] = {"skipped": True, "reason": "没有无番号 STRM"}

            out["final_inventory"] = {
                "coded": coded_after, "uncoded": uncoded_after,
                "strm": coded_after["strm"] + uncoded_after["strm"],
                "complete": coded_after["complete"] + uncoded_after["complete"],
                "missing_metadata": coded_after["missing_metadata"] + uncoded_after["missing_metadata"],
            }
            if out["final_inventory"]["missing_metadata"]:
                raise RuntimeError("最终媒体库元数据完整性检查未通过，禁止触发 Emby")
            if out["final_inventory"]["strm"] and cfg.emby.enabled:
                if not Path(cfg.emby.media_path).is_absolute():
                    raise ValueError("Emby 媒体库路径必须是 Emby 容器内绝对路径")
                emby_state = _emby_info(cfg)
                if not emby_state.get("authorized") or emby_state.get("mapping") is not True:
                    raise RuntimeError("Emby 未授权或媒体库路径映射未确认；请检查 Emby 媒体库位置是否指向最终媒体目录")
                progress_callback("phase", phase="Emby 媒体库刷新", detail="元数据完整性与容器路径映射检查通过，提交刷新请求")
                accepted = execute_step(
                    "emby_refresh", "Emby 媒体库刷新",
                    lambda: pipe.notify_emby_refresh(force=True),
                    inputs={"server_url": cfg.emby.server_url, "library_id": cfg.emby.library_id},
                )
                out["emby_refresh"] = {"accepted": accepted, "scan_confirmed": False,
                                       "message": "Emby 已接受刷新请求，实际扫描完成状态需在 Emby 中确认" if accepted else "Emby 未接受刷新请求"}
                if not accepted:
                    raise RuntimeError("最终媒体库已准备完成，但 Emby 刷新请求失败")
            else:
                out["emby_refresh"] = {"accepted": False, "scan_confirmed": False,
                                       "skipped": True, "reason": "Emby 联动未启用或最终媒体库为空"}
        return out

    def _sync_ttd(cfg, mode, cloud=None, expected_file_ids=None, progress_callback=None):
        progress_callback("phase", phase="TTD STRM 生成", detail="检查 TTD 连接和目录映射")
        before = _strm_inventory(cfg)
        if not Path(cfg.scraper.strm_library_dir).is_absolute() or not Path(cfg.tgtodrive.strm_output_dir).is_absolute():
            raise ValueError("AVmedia 与 TTD 的 STRM 中间目录必须配置为绝对路径")
        if not Path(cfg.scraper.final_media_dir).is_absolute():
            raise ValueError("最终媒体目录必须配置为绝对路径")
        staging_root = Path(cfg.scraper.strm_library_dir).resolve()
        ttd_local_root = Path(cfg.tgtodrive.strm_output_dir).resolve()
        final_root = Path(cfg.scraper.final_media_dir).resolve()
        if staging_root != ttd_local_root:
            raise ValueError("AVmedia STRM 中间目录与 TTD 本地映射路径不一致")
        if staging_root == final_root or staging_root in final_root.parents or final_root in staging_root.parents:
            raise ValueError("STRM 中间目录与最终媒体目录不能相同或互相嵌套")
        if not cfg.tgtodrive.container_strm_dir.startswith("/"):
            raise ValueError("TTD 容器内 STRM 输出路径必须是绝对路径")
        if not before["exists"]:
            raise FileNotFoundError("本地 STRM 中间目录不存在，请检查 AVmedia 与 TTD 的共享挂载")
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
            result = ttd.trigger_strm_sync(folder_ids=folder_ids or None, wait=bool(folder_ids), progress=progress_callback)
        after = _strm_inventory(cfg)
        result["local_before"] = before
        result["local_after"] = after
        result["local_delta"] = after["strm"] - before["strm"]
        if result.get("confirmed") and not after["strm"]:
            result["triggered"] = False
            result["message"] = "TTD 报告完成但本地没有 STRM，请检查两个容器的共享挂载"
        if result.get("confirmed") and after.get("invalid", 0) > before.get("invalid", 0):
            result["triggered"] = False
            result["message"] = "TTD 新增了无法解析光鸭 file_id 的 STRM，已阻止进入刮削阶段"
        if result.get("confirmed") and mode == "organized":
            manifest_check = validate_strm_manifest(
                cfg.scraper.strm_library_dir, get_db(cfg),
                coded_dir=cfg.scraper.coded_subdir, uncoded_dir=cfg.scraper.uncoded_subdir,
                expected_file_ids=set(expected_file_ids) if expected_file_ids is not None else None,
            )
            result["manifest_check"] = manifest_check
            if not manifest_check["ok"]:
                result["triggered"] = False
                result["message"] = f"STRM 来源核对失败 {manifest_check['errors']} 项，已阻止进入刮削阶段"
        if not result.get("triggered") or not result.get("confirmed"):
            progress_callback("message", detail=result.get("message") or "TTD 未确认 STRM 生成完成")
        return result

    @app.post("/api/tasks/ttd-sync", dependencies=[Depends(verify_token)])
    def trigger_ttd_sync(req: TtdSyncRequest) -> Dict[str, Any]:
        mode = req.mode or ("configured" if req.full else "organized")
        return _run_background(
            "阶段二：TTD 生成 STRM",
            lambda progress_callback, run_step: run_step(
                "ttd_sync", "TTD 生成 STRM",
                lambda: _sync_ttd(get_cfg(), mode, progress_callback=progress_callback),
                inputs={"mode": mode},
            ),
            task_type="ttd_sync", payload=req.model_dump(),
        )

    def _notify_emby(cfg: AppConfig) -> bool:
        with LocalStrmPipeline(cfg, get_db(cfg)) as pipe:
            return pipe.notify_emby_refresh(force=True)

    @app.post("/api/tasks/emby-refresh", dependencies=[Depends(verify_token)])
    def trigger_emby_refresh() -> Dict[str, Any]:
        def job(progress_callback, run_step):
            cfg = get_cfg()
            progress_callback("phase", phase="Emby 媒体库刷新", detail="检查 Emby API")
            progress_callback("total", total=1)
            progress_callback("start", file=cfg.emby.library_id or "全部媒体库")
            ok = run_step(
                "emby_refresh", "Emby 媒体库刷新",
                lambda: _notify_emby(cfg),
                inputs={"server_url": cfg.emby.server_url, "library_id": cfg.emby.library_id},
            )
            progress_callback("result", file=cfg.emby.library_id or "全部媒体库", status="success" if ok else "error",
                          action="提交刷新请求", detail="Emby 已接受请求，实际扫描进度请在 Emby 查看" if ok else "Emby API 刷新失败，请查看日志")
            return {"triggered": ok, "confirmed": False, "message": "刷新请求已提交" if ok else "刷新请求失败"}
        return _run_background("Emby 媒体库刷新", job, task_type="emby_refresh", payload={})

    @app.post("/api/tasks/scrape", dependencies=[Depends(verify_token)])
    def trigger_scrape(req: ScrapeTaskRequest) -> Dict[str, Any]:
        def _job(progress_callback, run_step):
            cfg = get_cfg()
            db = get_db(cfg)
            with GuangyaCloudService(cfg.guangya) as cloud:
                return run_step(
                    "stage_three", "最终媒体库整理与刮削",
                    lambda: _run_stage_three(cfg, db, cloud, progress_callback, run_step),
                    inputs={"staging_dir": cfg.scraper.strm_library_dir,
                            "final_dir": cfg.scraper.final_media_dir},
                )

        label = "阶段三：本地 STRM 刮削"
        return _run_background(label, _job, task_type="scrape", payload=req.model_dump(), resume_from=_resume_from)

    def _trigger_output(mode: str, req: OutputTaskRequest) -> Dict[str, Any]:
        def _job(progress_callback, run_step):
            cfg = get_cfg()
            cloud_ctx = None
            try:
                resolver = None
                if cfg.scraper.guangya_direct_url_fallback and mode in {"uncoded", "poster"}:
                    auth = GuangyaAuthenticator(cfg.guangya)
                    has_creds = auth.creds.is_configured
                    auth.close()
                    if has_creds:
                        try:
                            cloud_ctx = GuangyaCloudService(cfg.guangya)
                            resolver = cloud_ctx.get_download_url
                        except Exception:
                            logger.warning("光鸭直链兜底不可用，将尝试原 STRM 链接")
                def execute_outputs():
                    with LocalStrmPipeline(cfg, get_db(cfg), guangya_url_resolver=resolver) as pipe:
                        return pipe.run_outputs(
                            mode, overwrite=req.overwrite, progress=progress_callback,
                            root_dir=cfg.scraper.final_media_dir,
                        )
                return run_step(
                    f"output_{mode}", {"poster":"生成海报截图","nfo":"生成 NFO","uncoded":"无番号处理"}[mode],
                    execute_outputs,
                    inputs={"mode": mode, "overwrite": req.overwrite,
                            "root_dir": cfg.scraper.final_media_dir},
                )
            finally:
                if cloud_ctx is not None:
                    cloud_ctx.close()
        return _run_background(
            {"poster":"STRM 海报截图","nfo":"STRM NFO 生成","uncoded":"无番号网盘直链提取"}[mode],
            _job, task_type=mode, payload=req.model_dump(),
        )

    @app.post("/api/tasks/posters", dependencies=[Depends(verify_token)])
    def trigger_posters(req: OutputTaskRequest) -> Dict[str, Any]:
        return _trigger_output("poster", req)

    @app.post("/api/tasks/uncoded", dependencies=[Depends(verify_token)])
    def trigger_uncoded(req: OutputTaskRequest):
        return _trigger_output("uncoded", req)

    @app.post("/api/tasks/nfo", dependencies=[Depends(verify_token)])
    def trigger_nfo(req: OutputTaskRequest) -> Dict[str, Any]:
        return _trigger_output("nfo", req)

    @app.post("/api/tasks/incremental", dependencies=[Depends(verify_token)])
    def trigger_incremental_pipeline() -> Dict[str, Any]:
        def _job(progress_callback, run_step):
            cfg = get_cfg()
            db = get_db(cfg)
            out: Dict[str, Any] = {}
            out["ttd_sync"] = run_step(
                "ttd_sync", "TTD 增量 STRM 生成",
                lambda: _sync_ttd(cfg, "organized", progress_callback=progress_callback),
                inputs={"mode": "organized", "staging_dir": cfg.scraper.strm_library_dir},
            )
            if not out["ttd_sync"].get("confirmed") or not out["ttd_sync"].get("triggered"):
                out["confirmed"] = False
                out["message"] = out["ttd_sync"].get("message") or "TTD 增量 STRM 未确认完成，等待核验"
                return out
            with GuangyaCloudService(cfg.guangya) as cloud:
                out["stage_three"] = run_step(
                    "stage_three", "最终媒体库整理与刮削",
                    lambda: _run_stage_three(cfg, db, cloud, progress_callback, run_step),
                    inputs={"staging_dir": cfg.scraper.strm_library_dir,
                            "final_dir": cfg.scraper.final_media_dir},
                )
            return out
        return _run_background(
            "增量媒体工作流（TTD → 最终媒体库 → MDCz / FFmpeg → Emby）",
            _job, task_type="incremental", payload={},
        )

    @app.post("/api/tasks/pipeline", dependencies=[Depends(verify_token)])
    def trigger_full_pipeline(req: WorkflowRequest) -> Dict[str, Any]:
        if not req.confirm_organize:
            raise HTTPException(status_code=400, detail="请先完成扫描预览并明确确认网盘整理")
        def _job(progress_callback, run_step):
            cfg = get_cfg()
            db = get_db(cfg)
            out: Dict[str, Any] = {}
            with GuangyaCloudService(cfg.guangya) as cloud:
                if cfg.organize.enabled:
                    def organize_operation():
                        if cfg.organize.verify_metadata_on_organize:
                            with MetadataAggregator(cfg.scraper) as metadata:
                                organizer = CloudOrganizer(
                                    cfg.organize, cloud, db,
                                    metadata_lookup=metadata.scrape_with_status,
                                )
                                report = organizer.run(dry_run=False, progress=progress_callback)
                        else:
                            report = CloudOrganizer(cfg.organize, cloud, db).run(
                                dry_run=False, progress=progress_callback
                            )
                        return {
                            "report": report.to_dict(),
                            "expected_file_ids": [
                                str(action.file_id) for action in report.actions
                                if action.action in {"organize_coded", "organize_uncoded"} and action.file_id
                            ],
                        }

                    organize_result = run_step(
                        "organize", "网盘整理", organize_operation,
                        inputs={"dry_run": False, "source_dir": cfg.organize.source_dir,
                                "target_root_dir": cfg.organize.target_root_dir},
                    )
                    out["organize"] = organize_result["report"]
                    if out["organize"].get("dry_run"):
                        progress_callback("message", detail="当前为整理预览模式，未继续执行 TTD 和刮削")
                        return out
                    if out["organize"].get("errors"):
                        raise RuntimeError(
                            f"网盘整理有 {out['organize']['errors']} 项错误，暂停 TTD 和后续刮削"
                        )
                    expected_ids = set(organize_result.get("expected_file_ids") or [])
                else:
                    expected_ids = None
                out["ttd_sync"] = run_step(
                    "ttd_sync", "TTD 生成 STRM",
                    lambda: _sync_ttd(
                        cfg, "organized", cloud, expected_file_ids=expected_ids,
                        progress_callback=progress_callback,
                    ),
                    inputs={"mode": "organized", "expected_file_ids": sorted(expected_ids or [])},
                )
                if not out["ttd_sync"].get("confirmed") or not out["ttd_sync"].get("triggered"):
                    out["confirmed"] = False
                    out["message"] = out["ttd_sync"].get("message") or "TTD 未确认 STRM 同步完成，等待核验"
                    return out
                out["stage_three"] = run_step(
                    "stage_three", "最终媒体库整理与刮削",
                    lambda: _run_stage_three(cfg, db, cloud, progress_callback, run_step),
                    inputs={"staging_dir": cfg.scraper.strm_library_dir,
                            "final_dir": cfg.scraper.final_media_dir},
                )
            return out
        return _run_background(
            "全流程（网盘整理 → TTD 中间库 → 最终媒体库刮削 → Emby）",
            _job, task_type="pipeline", payload=req.model_dump(),
        )

    @app.post("/api/tasks/history/{task_id}/resume", dependencies=[Depends(verify_token)])
    def resume_task(task_id: str) -> Dict[str, Any]:
        item = task_store.get(task_id)
        if item is None:
            raise HTTPException(status_code=404, detail="任务记录不存在")
        if any(step.get("status") == "awaiting_confirmation" for step in item.get("steps", [])):
            raise HTTPException(status_code=409, detail="存在尚未核验的外部任务，请先核验 TTD / MDCz 状态，禁止重复提交")
        if item.get("status") not in {"failed", "interrupted"}:
            raise HTTPException(status_code=409, detail="只有失败或中断的任务可以恢复")
        payload = item.get("payload") or {}
        kind = item.get("task_type")
        token = resume_source_context.set(task_id)
        try:
            if kind == "pipeline":
                return trigger_full_pipeline(WorkflowRequest(**payload))
            if kind == "incremental":
                return trigger_incremental_pipeline()
            if kind == "organize":
                return trigger_organize(OrganizeTaskRequest(**payload))
            if kind == "ttd_sync":
                return trigger_ttd_sync(TtdSyncRequest(**payload))
            if kind == "emby_refresh":
                return trigger_emby_refresh()
            if kind == "scrape":
                return trigger_scrape(ScrapeTaskRequest(**payload))
            if kind in {"poster", "nfo", "uncoded"}:
                return _trigger_output(kind, OutputTaskRequest(**payload))
            raise HTTPException(status_code=409, detail="该任务类型尚不支持断点恢复")
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            resume_source_context.reset(token)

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
        lib_root = Path(cfg.scraper.final_media_dir).resolve()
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
        lib_root = Path(cfg.scraper.final_media_dir).resolve()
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
    def task_progress(workspace: str = "") -> Dict[str, Any]:
        selected = {"task": dict(task_state), "progress": progress.snapshot()}
        if workspace in {"organize","strm","scrape","emby"} and task_state.get("workspace") != workspace:
            selected = workspace_history.get(workspace) or {"task":{"running":False,"current_task":"","last_result":None},"progress":TaskProgress().snapshot()}
        latest_workflow = workspace_history.get("dashboard", {}).get("task", {}).get("last_result")
        return {**selected, "latest_workflow": latest_workflow, "busy": bool(task_state["running"]), "active_task": task_state["current_task"]}

    def scheduler_tick(now=None):
        now = time.monotonic() if now is None else now
        schedule = get_cfg().schedule
        name, enabled, interval = "pipeline", schedule.enable_scheduler and schedule.auto_pipeline, schedule.pipeline_interval_min
        if not enabled:
            next_due.pop(name, None)
            scheduler_status[name] = {"enabled": False}
            return dict(scheduler_status)
        if name not in next_due or scheduler_status.get(name, {}).get("interval") != interval:
            next_due[name] = now + interval * 60
        scheduler_status[name] = {"enabled": True, "interval": interval,
                                  "next_in_seconds": max(0, int(next_due[name] - now))}
        if now >= next_due[name] and not task_lock.locked():
            try:
                trigger_incremental_pipeline()
                next_due[name] = now + interval * 60
                scheduler_status[name]["next_in_seconds"] = interval * 60
            except HTTPException as exc:
                if exc.status_code != 409:
                    logger.warning("自动增量工作流启动失败：%s", name)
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
