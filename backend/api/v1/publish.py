"""
发布到海外平台（Upload-Post）的 API。

    GET  /publish/upload-post/config                       当前配置（key 打码）
    PUT  /publish/upload-post/config                       保存 key / 默认 profile（保存前先校验 key）
    DELETE /publish/upload-post/config                     删除本地保存的配置
    GET  /publish/upload-post/profiles                     API Key 下的 profile 与已连接平台
    POST /publish/upload-post/{project_id}/clips/{clip_id} 导出 + 提交发布（后台任务，返回 job_id）
    GET  /publish/upload-post/jobs/{job_id}                任务状态；已提交的附带各平台结果（remote）
    GET  /publish/upload-post/requests/{request_id}        直接按 request_id 查 Upload-Post
    GET  /publish/upload-post/{project_id}/records         这个项目提交过的发布记录

桌面 / Docker / 脚本模式都可用（不依赖 check_desktop_mode）。
"""
from __future__ import annotations

import asyncio
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from backend.core.secret_store import SecretEncryptionError
from backend.services import bilibili_publisher as bili
from backend.services import bluesky_publisher as bsky
from backend.services import cover as cover_svc
from backend.services import publish_gateway as gateway
from backend.services import upload_post_publisher as up
from backend.services import zernio_publisher as zernio
from backend.services import youtube_publish_service as yt
from backend.services.cover_brief import Options

router = APIRouter(prefix="/publish", tags=["publish"])


class UploadPostConfigBody(BaseModel):
    api_key: str | None = Field(None, description="Upload-Post API Key；不传则保留已有的")
    user: str | None = Field(None, description="默认 profile（Upload-Post 里的 user）")


class BilibiliConfigBody(BaseModel):
    cookie: str = Field(..., description="浏览器请求头里的 Cookie，需含 SESSDATA、bili_jct、DedeUserID")


class BasePublishBody(BaseModel):
    output_variant_id: str | None = Field(None, pattern=r'^[a-zA-Z0-9_-]{1,100}$', description="已完成的自动平台成片版本；传入时不重新导出")
    title: str | None = Field(None, description="标题；不填用切片标题")
    description: str | None = Field(None, description="平台视频描述")
    narration: bool | None = None
    narration_engine: str | None = None
    narration_voice: str | None = None
    narration_tone: str | None = None
    subtitles: bool = True
    title_card: bool = True
    scheduled_date: str | None = Field(None, description="ISO-8601 定时发布")
    timezone: str | None = Field(None, description="IANA 时区，配合 scheduled_date")


class BilibiliPublishBody(BasePublishBody):
    visibility: str = Field("private", description="private 仅自己 / public 公开")
    tid: int = Field(bili.DEFAULT_TID, ge=1, le=99999, description="B 站投稿分区 ID，默认 21（生活·日常）")


class ZernioConfigBody(BaseModel):
    api_key: str = Field(..., description="Zernio (getlate.dev) API Key")


class ZernioPublishBody(BasePublishBody):
    # YouTube-capable gateway body: altered/synthetic disclosure intent.
    contains_synthetic_media: bool | None = Field(None, description="Altered/synthetic disclosure (YouTube only); omit to auto-detect from applied AI narration")
    platforms: list[str] = Field(..., description="youtube / tiktok / instagram / x / linkedin / threads / bluesky …")
    preset: str | None = None
    visibility: str = Field("private", description="private 仅自己 / public 公开")
    tiktok_consent: bool = Field(False, description="发布到 TikTok 前需确认视频预览并同意发布条款")


class BlueskyConfigBody(BaseModel):
    handle: str = Field(..., description="Bluesky Handle，例如 name.bsky.social")
    app_password: str = Field(..., description="Bluesky App Password")
    pds_url: str | None = Field(None, description="可选自定义 PDS 地址，默认 https://bsky.social")


class BlueskyPublishBody(BasePublishBody):
    preset: str | None = None
    visibility: str = Field("public", description="Bluesky 仅支持 public 公开帖子")


class PublishBody(BasePublishBody):
    # YouTube-capable gateway body: altered/synthetic disclosure intent.
    contains_synthetic_media: bool | None = Field(None, description="Altered/synthetic disclosure (YouTube only); omit to auto-detect from applied AI narration")
    platforms: list[str] = Field(..., description="tiktok / instagram / youtube / facebook / linkedin / x / threads / pinterest / bluesky …")
    user: str | None = Field(None, description="Upload-Post profile；不填用配置里的默认值")
    preset: str | None = Field(None, description="发布导出预设；不填按平台自动选（竖屏平台 shorts，否则 original）")
    visibility: str | None = Field(None, description="private 仅自己 / public 公开")
    privacy: str | None = Field(None, description="visibility 别名（private / public）")
    extra: dict[str, Any] = Field(default_factory=dict, description="平台专属字段透传，如 privacy_level、privacyStatus、facebook_page_id、pinterest_board_id")


class YoutubeClientBody(BaseModel):
    client_json: str = Field(..., description="粘贴 Google Cloud 下载的 Desktop app OAuth client JSON")

class YoutubePublishBody(BasePublishBody):
    # Inherited from BasePublishBody: narration*, title, description,
    # subtitles, title_card, scheduled_date, timezone, output_variant_id
    # (defaults unchanged). Altered/synthetic disclosure is declared here
    # (not on the shared base) because only YouTube-capable bodies carry
    # it; preset is not in BasePublishBody either.
    contains_synthetic_media: bool | None = Field(None, description="Altered/synthetic disclosure (YouTube only); omit to auto-detect from applied AI narration")
    preset: str | None = Field(None, description="导出预设，默认 shorts（竖屏）")
    visibility: str = Field("public", description="public / unlisted / private；定时发布时自动以私密上传、到期转公开")
    category: str = Field("22", description="YouTube 分类 ID，默认 22（People & Blogs）")
    extra: dict[str, Any] = Field(default_factory=dict, description="如 privacyStatus / categoryId")


class CoverConfigBody(BaseModel):
    enabled: bool | None = None
    provider: str | None = Field(None, description="openai / seedream / dashscope")
    model: str | None = None
    api_key: str | None = Field(None, description="不传则保留已有密钥")
    base_url: str | None = None
    ocr_model: str | None = None
    allow_send_frame: bool | None = Field(None, description="是否允许把视频帧发给封面生图服务，默认开")
    mode: str | None = Field(None, description="text_model 跟随 AI 模型的服务商 / custom 单独配置")


class CoverGenerateBody(BaseModel):
    design: Options | None = None
    platform: str = Field("bilibili", description="bilibili 横屏 / douyin 竖屏")
    title: str | None = None
    subtitle: str | None = None
    badge: str | None = None
    content_type: str | None = Field(None, description="knowledge / interview / game / vlog / general")
    force_local: bool = False
    allow_reference_once: bool = False
    sync: bool = Field(False, description="True 时同步生成（测试用）；默认后台任务")


_PUBLISHER_STATUS_ALLOWLIST: tuple[tuple[type[Exception], tuple[int, ...]], ...] = (
    (bili.BilibiliError, (400, 401, 403, 404, 429)),
    (zernio.ZernioError, (400, 401, 402, 403, 404, 409, 422, 429)),
    (bsky.BlueskyError, (400, 401, 403, 404, 429)),
    (up.UploadPostError, (401, 402, 403, 404, 409, 422, 429)),
)


def _publisher_error(exc: Exception, *, file_not_found_status: int = 400) -> HTTPException:
    for err_cls, allowed in _PUBLISHER_STATUS_ALLOWLIST:
        if isinstance(exc, err_cls):
            raw_code = getattr(exc, "status_code", None)
            code = raw_code if raw_code in allowed else 400
            return HTTPException(status_code=code, detail=str(exc))
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=file_not_found_status, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


def _bili_error(exc: Exception) -> HTTPException:
    return _publisher_error(exc, file_not_found_status=404)


def _zernio_error(exc: Exception) -> HTTPException:
    return _publisher_error(exc)


def _bsky_error(exc: Exception) -> HTTPException:
    return _publisher_error(exc)


def _http_error(e: Exception) -> HTTPException:
    return _publisher_error(e)


def _require_clip_meta(project_id: str, clip_id: str) -> None:
    from backend.services.publish_export import load_clip_meta

    try:
        load_clip_meta(project_id, clip_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validate_preset(preset: str | None) -> None:
    if not preset:
        return
    from backend.services.publish_export import PRESETS

    if preset not in PRESETS:
        raise HTTPException(status_code=400, detail=f"未知预设: {preset}（可选 {', '.join(PRESETS)}）")


def _require_job(job: dict[str, Any] | None, detail: str = "没有这个发布任务") -> dict[str, Any]:
    if not job:
        raise HTTPException(status_code=404, detail=detail)
    return job


@router.get("/connectors")
async def get_publish_connectors(refresh: bool = False):
    return await asyncio.to_thread(gateway.get_connectors_overview, fetch_remote=refresh)


@router.get("/upload-post/config")
async def get_upload_post_config():
    cfg = up.load_config()
    return {
        "configured": cfg.configured,
        "source": cfg.source,
        "api_key_masked": cfg.masked_key(),
        "user": cfg.user,
        "base_url": cfg.base_url,
        "platforms": up.PLATFORMS,
    }


@router.put("/upload-post/config")
async def put_upload_post_config(body: UploadPostConfigBody):
    if body.api_key is None and body.user is None:
        raise HTTPException(status_code=400, detail="api_key 或 user 至少传一个")
    if body.api_key is not None:
        key = body.api_key.strip()
        if not key:
            raise HTTPException(status_code=400, detail="api_key 不能为空")
        try:
            verified = up.verify_api_key(up.UploadPostConfig(api_key=key, base_url=up.load_config().base_url))
        except up.UploadPostError as e:
            raise _http_error(e)
    else:
        verified = None
    try:
        cfg = up.save_config(api_key=body.api_key, user=body.user)
    except SecretEncryptionError as exc:
        raise HTTPException(status_code=500, detail="密钥加密失败，保存配置失败，请重试") from exc
    if cfg.source == "env":
        # 环境变量优先于文件：文件写了但不会生效，如实告诉调用方
        note = "已保存到文件，但当前进程用的是环境变量 UPLOAD_POST_API_KEY"
    else:
        note = None
    return {"ok": True, "configured": cfg.configured, "source": cfg.source, "api_key_masked": cfg.masked_key(),
            "user": cfg.user, "account": verified, "note": note}


@router.delete("/upload-post/config")
async def delete_upload_post_config():
    up.clear_config()
    return {"ok": True, "configured": up.load_config().configured}


@router.get("/upload-post/profiles")
async def get_upload_post_profiles():
    try:
        return {"profiles": up.list_profiles()}
    except Exception as e:  # noqa: BLE001
        raise _http_error(e)


@router.post("/upload-post/{project_id}/clips/{clip_id}")
async def start_upload_post_publish(project_id: str, clip_id: str, body: PublishBody):
    _require_clip_meta(project_id, clip_id)
    try:
        platforms = up.normalize_platforms(body.platforms)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    resolved_visibility = body.visibility or body.privacy
    try:
        up.validate_privacy_targets(platforms, visibility=resolved_visibility, extra=body.extra)
    except up.UploadPostError as e:
        detail = e.payload if isinstance(e.payload, dict) and e.payload.get("code") else str(e)
        raise HTTPException(status_code=e.status_code or 400, detail=detail)
    _validate_preset(body.preset)
    cfg = up.load_config()
    if not cfg.configured:
        raise HTTPException(status_code=400, detail="没有配置 Upload-Post API Key（PUT /publish/upload-post/config 或环境变量 UPLOAD_POST_API_KEY）")
    if not (body.user or cfg.user):
        raise HTTPException(status_code=400, detail="没有指定 Upload-Post profile（user）")
    return up.start_publish(up.PublishRequest(
        project_id=project_id, clip_id=clip_id, platforms=platforms, user=body.user, preset=body.preset, output_variant_id=body.output_variant_id,
        title=body.title, description=body.description, subtitles=body.subtitles, narration=body.narration, narration_engine=body.narration_engine, narration_voice=body.narration_voice, narration_tone=body.narration_tone, title_card=body.title_card,
        scheduled_date=body.scheduled_date, timezone=body.timezone, visibility=resolved_visibility, extra=body.extra,
        contains_synthetic_media=body.contains_synthetic_media if "youtube" in platforms else None,
    ))


@router.get("/upload-post/jobs/{job_id}")
async def get_upload_post_job(job_id: str):
    return _require_job(up.get_publish_job(job_id))


@router.get("/upload-post/requests/{request_id}")
async def get_upload_post_request(request_id: str, project_id: str | None = None):
    try:
        return up.get_status(request_id, project_id=project_id)
    except Exception as e:  # noqa: BLE001
        raise _http_error(e)


@router.get("/upload-post/{project_id}/records")
async def list_upload_post_records(project_id: str):
    try:
        return {"records": up.list_records(project_id)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/upload-post/{project_id}/records/{request_id}")
async def cancel_upload_post_record(project_id: str, request_id: str):
    try:
        return up.cancel_record(project_id, request_id)
    except bili.BilibiliError as e:
        raise _bili_error(e)
    except Exception as e:  # noqa: BLE001
        raise _http_error(e)


@router.get("/bilibili/config")
async def get_bilibili_config():
    return {
        **bili.load_config().public(),
        "partitions": list(bili.PARTITIONS),
        "lines": list(bili.UPOS_LINES),
    }


@router.post("/bilibili/qr-login")
async def start_bilibili_qr_login():
    try:
        res = await asyncio.to_thread(bili.start_qr_login)
    except bili.BilibiliError as e:
        raise _bili_error(e)
    return {
        "ok": True,
        "session_id": res["session_id"],
        "qr_image": res["qr_image"],
        "expires_in": res["expires_in"],
    }


@router.get("/bilibili/qr-login/{session_id}")
async def poll_bilibili_qr_login(session_id: str):
    if not session_id or len(session_id) > 64 or not session_id.isalnum():
        raise HTTPException(status_code=400, detail="无效的扫码会话")
    try:
        return await asyncio.to_thread(bili.poll_qr_login, session_id)
    except bili.BilibiliError as e:
        raise _bili_error(e)
    except SecretEncryptionError as exc:
        # DPAPI encrypt failure on confirm-save: safe detail, no secrets.
        # Plain RuntimeError propagates (generic 500, no DPAPI mislabel).
        raise HTTPException(status_code=500, detail="密钥加密失败，保存配置失败，请重试") from exc


@router.put("/bilibili/config")
async def put_bilibili_config(body: BilibiliConfigBody):
    cookie = body.cookie.strip()
    if not cookie:
        raise HTTPException(status_code=400, detail="Cookie 不能为空")
    try:
        account = bili.verify_cookie(cookie)
    except bili.BilibiliError as e:
        raise _bili_error(e)
    try:
        cfg = bili.save_config(account["cookie"], account["nickname"], account["uid"])
    except SecretEncryptionError as exc:
        raise HTTPException(status_code=500, detail="密钥加密失败，保存配置失败，请重试") from exc
    payload = {"ok": True, **cfg.public()}
    if cfg.source == "env":
        payload["note"] = "已保存到文件，但当前进程用的是环境变量 BILIBILI_COOKIE"
    return payload


@router.delete("/bilibili/config")
async def delete_bilibili_config():
    bili.clear_config()
    return {"ok": True, **bili.load_config().public()}


@router.post("/bilibili/{project_id}/clips/{clip_id}")
async def start_bilibili_publish(project_id: str, clip_id: str, body: BilibiliPublishBody):
    _require_clip_meta(project_id, clip_id)
    if body.visibility not in ("private", "public"):
        raise HTTPException(status_code=400, detail="可见范围只能是 private 或 public")
    if not bili.load_config().configured:
        raise HTTPException(status_code=400, detail="还没有配置 B 站账号")
    return bili.start_publish(bili.BilibiliPublishRequest(
        project_id=project_id,
        clip_id=clip_id,
        output_variant_id=body.output_variant_id,
        title=body.title,
        description=body.description,
        subtitles=body.subtitles, narration=body.narration, narration_engine=body.narration_engine, narration_voice=body.narration_voice, narration_tone=body.narration_tone,
        title_card=body.title_card,
        scheduled_date=body.scheduled_date,
        timezone=body.timezone,
        visibility=body.visibility,
        tid=body.tid,
    ))


@router.get("/bilibili/jobs/{job_id}")
async def get_bilibili_job(job_id: str):
    return _require_job(bili.get_publish_job(job_id))


@router.get("/zernio/config")
async def get_zernio_config():
    return zernio.load_config().public()


@router.put("/zernio/config")
async def put_zernio_config(body: ZernioConfigBody):
    key = body.api_key.strip()
    if not key:
        raise HTTPException(status_code=400, detail="api_key 不能为空")
    try:
        verified = await asyncio.to_thread(
            zernio.verify_api_key,
            zernio.ZernioConfig(api_key=key, base_url=zernio.load_config().base_url),
        )
    except Exception as exc:
        raise _zernio_error(exc) from exc
    try:
        cfg = zernio.save_config(key)
    except SecretEncryptionError as exc:
        raise HTTPException(status_code=500, detail="密钥加密失败，保存配置失败，请重试") from exc
    note = "已保存到文件，但当前进程用的是环境变量 ZERNIO_API_KEY" if cfg.source == "env" else None
    return {
        "ok": True,
        **cfg.public(),
        "accounts": verified["accounts"],
        "connected_platforms": verified["connected_platforms"],
        "reconnect_platforms": verified["reconnect_platforms"],
        "note": note,
    }


@router.delete("/zernio/config")
async def delete_zernio_config():
    zernio.clear_config()
    return {"ok": True, **zernio.load_config().public()}


@router.get("/zernio/accounts")
async def get_zernio_accounts():
    try:
        accounts = await asyncio.to_thread(zernio.list_accounts)
        return {
            "accounts": accounts,
            "connected_platforms": sorted({acc["platform"] for acc in accounts if acc["active"]}),
            "reconnect_platforms": sorted({acc["platform"] for acc in accounts if acc["needs_reconnect"]}),
        }
    except Exception as exc:
        raise _zernio_error(exc) from exc


@router.post("/zernio/{project_id}/clips/{clip_id}")
async def start_zernio_publish(project_id: str, clip_id: str, body: ZernioPublishBody):
    _require_clip_meta(project_id, clip_id)
    try:
        platforms = zernio.normalize_platforms(body.platforms)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _validate_preset(body.preset)
    if body.visibility not in ("private", "public"):
        raise HTTPException(status_code=400, detail="可见范围只能是 private 或 public")
    if body.visibility == "private":
        public_only = [p for p in platforms if p not in zernio.PRIVATE_SUPPORTED_PLATFORMS]
        if public_only:
            raise HTTPException(
                status_code=400,
                detail=f"{', '.join(public_only)} 暂不支持「仅自己可见」，请切为「公开」或取消勾选这些平台。",
            )
    if "tiktok" in platforms and not body.tiktok_consent:
        raise HTTPException(
            status_code=400,
            detail="发布到 TikTok 前需要先确认视频预览并授权 TikTok 发布条款。",
        )
    if not zernio.load_config().configured:
        raise HTTPException(status_code=400, detail="还没有配置 Zernio API Key")
    return zernio.start_publish(zernio.ZernioPublishRequest(
        project_id=project_id,
        clip_id=clip_id,
        platforms=platforms,
        preset=body.preset,
        output_variant_id=body.output_variant_id,
        title=body.title,
        description=body.description,
        subtitles=body.subtitles, narration=body.narration, narration_engine=body.narration_engine, narration_voice=body.narration_voice, narration_tone=body.narration_tone,
        title_card=body.title_card,
        scheduled_date=body.scheduled_date,
        timezone=body.timezone,
        visibility=body.visibility,
        tiktok_consent=body.tiktok_consent,
        contains_synthetic_media=body.contains_synthetic_media if "youtube" in platforms else None,
    ))


@router.get("/zernio/jobs/{job_id}")
async def get_zernio_job(job_id: str):
    return _require_job(await asyncio.to_thread(zernio.get_publish_job, job_id))


@router.get("/bluesky/config")
async def get_bluesky_config():
    try:
        return bsky.load_config().public()
    except Exception as exc:  # noqa: BLE001 - invalid configured PDS names the host
        raise _bsky_error(exc) from exc


@router.put("/bluesky/config")
async def put_bluesky_config(body: BlueskyConfigBody):
    handle = body.handle.strip()
    app_password = body.app_password.strip()
    if not handle or not app_password:
        raise HTTPException(status_code=400, detail="Bluesky Handle 与 App Password 不能为空")
    pds = (body.pds_url or "").strip() or bsky.DEFAULT_PDS_URL
    try:
        verified = await asyncio.to_thread(bsky.verify_credentials, handle, app_password, pds)
    except Exception as exc:
        raise _bsky_error(exc) from exc
    try:
        cfg = bsky.save_config(
            verified["handle"],
            app_password,
            did=verified["did"],
            pds_url=verified["pds_url"],
        )
    except bsky.BlueskyError as exc:
        # BlueskyError (e.g. invalid pds_url) has its own domain mapping;
        # it must win over the DPAPI catch below.
        raise _bsky_error(exc) from exc
    except SecretEncryptionError as exc:
        raise HTTPException(status_code=500, detail="密钥加密失败，保存配置失败，请重试") from exc
    payload = {"ok": True, **cfg.public()}
    if cfg.source == "env":
        payload["note"] = "已保存到文件，但当前进程用的是环境变量 BLUESKY_HANDLE / BLUESKY_APP_PASSWORD"
    return payload


@router.delete("/bluesky/config")
async def delete_bluesky_config():
    bsky.clear_config()
    try:
        return {"ok": True, **bsky.load_config().public()}
    except Exception as exc:  # noqa: BLE001
        raise _bsky_error(exc) from exc


@router.post("/bluesky/{project_id}/clips/{clip_id}")
async def start_bluesky_publish(project_id: str, clip_id: str, body: BlueskyPublishBody):
    _require_clip_meta(project_id, clip_id)
    _validate_preset(body.preset)
    if body.visibility != "public":
        raise HTTPException(status_code=400, detail="Bluesky 帖子固定公开，无法设为「仅自己可见」。请将可见范围切为「公开」后再发布。")
    if body.scheduled_date:
        raise HTTPException(status_code=400, detail="Bluesky 直连暂不支持定时发布，请选择「现在发」或通过海外聚合通道排期。")
    try:
        bsky_configured = bsky.load_config().configured
    except Exception as exc:  # noqa: BLE001
        raise _bsky_error(exc) from exc
    if not bsky_configured:
        raise HTTPException(status_code=400, detail="还没有配置 Bluesky 账号")
    return bsky.start_publish(bsky.BlueskyPublishRequest(
        project_id=project_id,
        clip_id=clip_id,
        preset=body.preset,
        output_variant_id=body.output_variant_id,
        title=body.title,
        description=body.description,
        subtitles=body.subtitles, narration=body.narration, narration_engine=body.narration_engine, narration_voice=body.narration_voice, narration_tone=body.narration_tone,
        title_card=body.title_card,
        scheduled_date=body.scheduled_date,
        timezone=body.timezone,
        visibility=body.visibility,
    ))


@router.get("/bluesky/jobs/{job_id}")
async def get_bluesky_job(job_id: str):
    return _require_job(bsky.get_publish_job(job_id))


def _yt_error(exc: Exception) -> HTTPException:
    from backend.services import youtube_publisher as core

    if isinstance(exc, core.NotConnected):
        return HTTPException(status_code=400, detail={"message": str(exc), "reconnect": True})
    if isinstance(exc, (ValueError, FileNotFoundError)):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, core.UploadError):
        return HTTPException(status_code=400, detail={"message": str(exc), "reason": exc.reason})
    return HTTPException(status_code=500, detail=str(exc))


@router.get("/youtube/config")
async def get_youtube_config():
    from backend.services import youtube_publisher as core

    return {**yt.load_status(), "categories": list(core.CATEGORIES.items())}


@router.put("/youtube/config")
async def put_youtube_client(body: YoutubeClientBody):
    try:
        return yt.save_client(body.client_json)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except SecretEncryptionError as exc:
        # DPAPI encrypt failure (fail-closed): safe detail, never the secret.
        raise HTTPException(status_code=500, detail="密钥加密失败，保存配置失败，请重试") from exc


@router.delete("/youtube/config")
async def delete_youtube_account():
    """Disconnect (revoke at Google, forget sign-in, keep the client)."""
    return yt.disconnect_account()


@router.delete("/youtube/client")
async def delete_youtube_client():
    return yt.clear_client()


@router.get("/youtube/connect")
async def start_youtube_connect(request: Request):
    # Desktop-app OAuth only accepts loopback redirects. The packaged app
    # serves on loopback so url_for is correct there; allow an explicit
    # override for Docker/LAN/dev-proxy setups (must match Google console).
    redirect_uri = os.environ.get("AUTOCLIP_YOUTUBE_REDIRECT_URI") or str(request.url_for("youtube_oauth_callback"))
    try:
        auth_url = yt.begin_connect_url(redirect_uri)
    except Exception as e:  # noqa: BLE001
        raise _yt_error(e)
    return {"auth_url": auth_url}


@router.get("/youtube/callback", name="youtube_oauth_callback")
async def youtube_oauth_callback(state: str = "", code: str = "", error: str = ""):
    import html as _html

    try:
        err = yt.finish_connect(state, code, error)
    except SecretEncryptionError:
        # DPAPI encrypt failure on save (fail-closed): same HTML error page
        # shape as other connect failures, safe detail only.
        return HTMLResponse(
            "<html><body><h2>连接失败</h2><p>密钥加密失败，保存配置失败，请重试</p>"
            "<p>请回到 AutoClip 重新点击连接。</p></body></html>", status_code=500)
    if err:
        return HTMLResponse(
            f"<html><body><h2>连接失败</h2><p>{_html.escape(err)}</p>"
            f"<p>请回到 AutoClip 重新点击连接。</p></body></html>", status_code=400)
    return HTMLResponse(
        "<html><body><h2>✅ 已连接 YouTube</h2><p>可以关闭这个标签页，回到 AutoClip 发布了。</p>"
        "<script>setTimeout(() => window.close(), 1500)</script></body></html>")


@router.get("/youtube/stats")
async def get_youtube_stats(refresh: bool = False):
    # Sync file/HTTP work runs in a thread so it never blocks the event loop.
    def _work() -> dict[str, Any]:
        from backend.services import youtube_performance as yperf
        from backend.services import youtube_stats as ystats

        records = yt.all_records()
        if not records:
            return {"records": [], "performance": yperf.analyse([])}
        attached = records
        if refresh:
            ids = [r["video_id"] for r in records if r.get("video_id")]
            if ids:
                stats = ystats.fetch_statistics(ids, yt.get_access_token)
                attached = ystats.attach_stats(records, stats)
        normalized = [yt.normalize_record_for_performance(r) for r in attached]
        return {"records": normalized, "performance": yperf.analyse(normalized)}

    try:
        return await asyncio.to_thread(_work)
    except Exception as e:  # noqa: BLE001
        raise _yt_error(e)


@router.get("/youtube/links")
async def get_youtube_links(include_channel: bool = False, include_stats: bool = False):
    """All published YouTube links as one batch list (records + optional channel sync)."""
    def _work() -> dict[str, Any]:
        return yt.list_published_links(include_channel=include_channel, include_stats=include_stats)

    try:
        return await asyncio.to_thread(_work)
    except Exception as e:  # noqa: BLE001
        raise _yt_error(e)


@router.get("/youtube/jobs/{job_id}")
async def get_youtube_job(job_id: str):
    job = yt.get_publish_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="没有这个发布任务")
    return job


@router.post("/youtube/{project_id}/clips/{clip_id}")
async def start_youtube_publish(project_id: str, clip_id: str, body: YoutubePublishBody):
    from backend.services.publish_export import PRESETS, load_clip_meta

    try:
        load_clip_meta(project_id, clip_id)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if body.preset and body.preset not in PRESETS:
        raise HTTPException(status_code=400, detail=f"未知预设: {body.preset}（可选 {', '.join(PRESETS)}）")
    if not yt.is_connected():
        raise HTTPException(status_code=400, detail="还没有连接 YouTube（先 PUT /publish/youtube/config 保存 Google client JSON，再打开 /publish/youtube/connect 的链接完成授权）")
    return yt.start_publish(yt.YoutubePublishRequest(
        project_id=project_id, clip_id=clip_id,
        title=body.title, description=body.description,
        subtitles=body.subtitles, narration=body.narration, narration_engine=body.narration_engine, narration_voice=body.narration_voice, narration_tone=body.narration_tone, title_card=body.title_card,
        preset=body.preset, scheduled_date=body.scheduled_date,
        timezone=body.timezone, visibility=body.visibility,
        category=body.category, contains_synthetic_media=body.contains_synthetic_media,
        output_variant_id=body.output_variant_id, extra=body.extra,
    ))


@router.get("/youtube/{project_id}/records")
async def list_youtube_records(project_id: str):
    try:
        return {"records": yt.list_records(project_id)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _cover_error(exc: Exception) -> HTTPException:
    if isinstance(exc, cover_svc.CoverError):
        code = exc.status_code if exc.status_code in (400, 401, 404) else 400
        return HTTPException(status_code=code, detail=str(exc))
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


@router.get("/covers/config")
async def get_cover_config():
    return cover_svc.load_config().public()


@router.put("/covers/config")
async def put_cover_config(body: CoverConfigBody):
    if body.mode is not None and body.mode not in ("text_model", "custom"):
        raise HTTPException(status_code=400, detail="mode 只能是 text_model 或 custom")
    if body.mode != "text_model" and body.provider is not None and body.provider.strip().lower() not in ("openai", "seedream", "dashscope"):
        raise HTTPException(status_code=400, detail="生图提供商只能是 openai、seedream 或 dashscope")
    try:
        cfg = cover_svc.save_config(
            enabled=body.enabled,
            provider=body.provider,
            model=body.model,
            api_key=body.api_key,
            base_url=body.base_url,
            ocr_model=body.ocr_model,
            allow_send_frame=body.allow_send_frame,
            mode=body.mode,
        )
    except SecretEncryptionError as exc:
        raise HTTPException(status_code=500, detail="密钥加密失败，保存配置失败，请重试") from exc
    payload = {"ok": True, **cfg.public()}
    if cfg.source == "env":
        payload["note"] = "密钥来自环境变量 IMAGE_API_KEY，这里的修改不会覆盖它。"
    return payload


@router.delete("/covers/config")
async def delete_cover_config():
    return {"ok": True, **cover_svc.clear_config().public()}


@router.get("/covers/{project_id}/clips/{clip_id}")
async def get_clip_cover(project_id: str, clip_id: str, platform: str = "bilibili"):
    _require_clip_meta(project_id, clip_id)
    found = cover_svc.get_cover(project_id, clip_id, platform)
    if not found:
        return {"ok": False, "platform": cover_svc.normalize_platform(platform), "url": None}
    return found


@router.get("/covers/{project_id}/clips/{clip_id}/file")
async def get_clip_cover_file(project_id: str, clip_id: str, platform: str = "bilibili"):
    _require_clip_meta(project_id, clip_id)
    platform = cover_svc.normalize_platform(platform)
    path = cover_svc.cover_path(project_id, clip_id, platform)
    if not path.exists() or path.stat().st_size <= 0:
        raise HTTPException(status_code=404, detail="还没有这张封面")
    return FileResponse(path, media_type="image/jpeg", filename=f"{clip_id}_{platform}.jpg", headers={"Cache-Control": "no-store"})


@router.post("/covers/{project_id}/clips/{clip_id}")
async def start_cover_generate(project_id: str, clip_id: str, body: CoverGenerateBody):
    _require_clip_meta(project_id, clip_id)
    platform = cover_svc.normalize_platform(body.platform)
    cover_kwargs: dict[str, Any] = {
        "project_id": project_id,
        "clip_id": clip_id,
        "platform": platform,
        "title": body.title,
        "subtitle": body.subtitle,
        "badge": body.badge,
        "content_type": body.content_type,
        "force_local": body.force_local,
    }
    if body.design:
        cover_kwargs["design_options"] = body.design.model_dump_json()
    if body.allow_reference_once:
        cover_kwargs["allow_reference_once"] = True
    if body.sync:
        try:
            return cover_svc.generate_cover(**cover_kwargs)
        except Exception as e:  # noqa: BLE001
            raise _cover_error(e)
    return cover_svc.start_generate(**cover_kwargs)


@router.get("/covers/jobs/{job_id}")
async def get_cover_job(job_id: str):
    return _require_job(cover_svc.get_job(job_id), detail="没有这个封面任务")


@router.post("/covers/jobs/{job_id}/cancel")
async def cancel_cover_job(job_id: str):
    try:
        return cover_svc.cancel_job(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
