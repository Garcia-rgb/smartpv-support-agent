"""SmartLogger E (OAM) conversation turn orchestration extracted from main.py."""

from __future__ import annotations

import base64
import io
import json
import re
import tarfile
import time
import xml.etree.ElementTree as ET
from typing import Any

from fastapi import Response, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..models import (
    AuditLog,
    Conversation,
    DocumentChunk,
    Message,
    MessageImage,
    OamPackageArtifact,
    OamSessionContext,
    SourceDocument,
    UserAccount,
    utcnow,
)
from ..observability import trace_event
from ..schemas import ChatResponse, GeneratedPackageView, UnifiedInputResponse
from .admission import RejectedBeforeProcessing, run_file_work
from .cache import get_rate_limiter
from .knowledge_access import readable_chunk_clause
from .llm import OpenAICompatibleClient
from .oam_models import compile_south_model, scan_model_library
from .oam_pack import (
    DevicePlan,
    build_oam_package,
    build_point_pack_zip,
    extract_device_plan,
    index_oam_tar,
    inspect_oam_backup,
)

OAM_FOLLOWUP_PATTERN = re.compile(
    r"(?i)(?:把|将)?\s*(?:\d*NB\d+|第\s*\d+\s*台|#\d+|通讯地址|波特率|串口|容量|视在功率|功率因数|SN|ESN|设备数量|台数|北向|南向|算法|配置包|备份包|还原包).{0,24}(?:改|换|设|调|加|减|增|删|去|填|重出|重新生成)"
    r"|(?:增加到|减少到|扩到|换成|改成)\s*\d+\s*[台个]"
    r"|重新出包|重新生成包|修改配置包"
    r"|(?:确认|同意|允许).{0,10}(?:跳过|联调|目标底包|目标设备)"
    r"|生成联调包|导出\s*点表\s*ZIP|点表\s*ZIP|点表包"
)
_OAM_POINT_ZIP_RE = re.compile(r"点表包|仅点表|点表\s*ZIP|导出\s*ZIP|点表移植", re.IGNORECASE)
_OAM_CANDIDATE_RE = re.compile(r"候选|先核对|先检查|不确定|是不是目标|确认是不是")
_OAM_EXPLICIT_ACTION_RE = re.compile(
    r"修改|改成|换成|出包|生成|确认(?:目标|跳过|生成|使用)?|按.{0,12}(?:出包|修改|生成|配)"
)
_WANTED_ESN_RE = re.compile(
    r"(?:目标\s*(?:ESN|SN)|数采(?:器)?\s*(?:ESN|SN))\s*[:：]?\s*([A-Z0-9_-]{6,32})"
    r"|\b(CLD[A-Z0-9]{6,24})\b",
    re.IGNORECASE,
)
_DEBUG_SKIP_RE = re.compile(
    r"(?:确认|同意|允许).{0,10}(?:跳过|联调)|生成联调包|按联调包导出"
)


async def _authorized_kb_models(
    db: AsyncSession, settings: Settings, user: UserAccount | None
) -> list:
    all_models = list(scan_model_library(settings.knowledge_base_dir).values())
    if not all_models or not settings.knowledge_access_enabled:
        return all_models
    if user is not None and user.role == "admin":
        return all_models
    perm = readable_chunk_clause(True, user)
    stmt = (
        select(SourceDocument.filename)
        .join(DocumentChunk, DocumentChunk.document_id == SourceDocument.id)
        .where(perm)
        .distinct()
    )
    allowed_names = set((await db.scalars(stmt)).all())
    return [m for m in all_models if m.source_name in allowed_names]


def _select_llm_extractor(settings: Settings):
    # Local model extractor is preferred; fallback to remote DeepSeek only when local
    # is unconfigured and strict approval / auto-public privacy isolation is not active.
    if settings.local_llm_enabled:
        return OpenAICompatibleClient(settings, local=True).extract_oam_json
    if (
        settings.llm_enabled
        and not settings.auto_public_chat
        and settings.approved_remote_payloads is None
    ):
        return OpenAICompatibleClient(settings, local=False).extract_oam_json
    return None


def _set_last_plan(
    oam_ctx: OamSessionContext, meta: dict[str, Any], plan: DevicePlan | None = None
) -> None:
    base = plan.to_dict() if plan is not None else (oam_ctx.last_plan or {})
    oam_ctx.last_plan = {**base, "_meta": meta}


async def _finish_oam_turn(
    *,
    db: AsyncSession,
    session_id: str,
    user_msg_id: str,
    recognized: str | None,
    identity: str,
    answer: str,
    mode: str,
    model_location: str = "none",
    duration_ms: float = 0.0,
    build_res: Any = None,
) -> UnifiedInputResponse:
    bot_msg = Message(session_id=session_id, role="assistant", content=answer, citations=[])
    db.add(bot_msg)
    artifact: OamPackageArtifact | None = None
    if build_res is not None:
        await db.flush()
        artifact = OamPackageArtifact(
            session_id=session_id,
            message_id=bot_msg.id,
            user_id=identity,
            filename=build_res.filename,
            size_bytes=len(build_res.tar_bytes),
            summary=build_res.summary,
            data=build_res.tar_bytes,
        )
        db.add(artifact)
    db.add(
        AuditLog(
            actor=identity,
            action="business_skill_activated",
            resource=session_id,
            detail={"skill": "oam_pack", "version": "1.0.0", "mode": mode},
        )
    )
    await db.commit()
    summary = build_res.summary if build_res is not None else {}
    trace_event(
        "oam_skill_turn",
        skill_id="oam_pack",
        mode=mode,
        status="completed" if build_res is not None else "needs_clarification",
        model_location=model_location,
        duration_ms=round(duration_ms, 2),
        south_devices=summary.get("south_devices", 0),
        north_points=sum((summary.get("north_counts") or {}).values()),
        unmapped_count=summary.get("unmapped_count", 0),
    )
    pkg_view = (
        GeneratedPackageView(
            id=artifact.id,
            filename=artifact.filename,
            size_bytes=artifact.size_bytes,
            download_url=f"/oam-packages/{artifact.id}",
            package_type=build_res.delivery_type,
            label=str(summary.get("label") or ""),
        )
        if artifact is not None
        else None
    )
    return UnifiedInputResponse(
        kind="chat",
        recognized_text=recognized,
        chat=ChatResponse(
            session_id=session_id,
            message_id=bot_msg.id,
            user_message_id=user_msg_id,
            status="completed" if build_res is not None else "needs_clarification",
            answer=answer,
            answer_source="tool",
            privacy_scope="private",
            skill_id="oam_pack",
            package=pkg_view,
        ),
    )


async def _handle_without_backup(
    *,
    settings: Settings,
    oam_ctx: OamSessionContext,
    prev_meta: dict[str, Any],
    prompt: str,
    image_texts: list[str],
    device_table_files: list[tuple[str, bytes]],
    north_files: list[tuple[str, bytes]],
    stored_models: dict[str, str],
    uploaded_models: list,
    kb_models: list,
    extract_plan,
    clarify,
    deliver,
) -> UnifiedInputResponse:
    wants_point_zip = bool(_OAM_POINT_ZIP_RE.search(prompt) and "还原" not in prompt)
    if wants_point_zip:
        try:
            plan = await extract_plan()
            build_res = await run_file_work(
                "point_table",
                settings.point_table_max_in_flight,
                lambda: build_point_pack_zip(
                    plan=plan,
                    uploaded_models=uploaded_models,
                    kb_models=kb_models,
                    north_files=north_files,
                    prompt=prompt,
                ),
            )
        except ValueError as exc:
            _set_last_plan(oam_ctx, prev_meta)
            return await clarify(f"数采E点表包 ZIP 暂缺必要条件：{exc}", mode="point_pack_zip")
        _set_last_plan(oam_ctx, prev_meta, build_res.plan)
        return await deliver(build_res, model_location=plan.llm_model_location)

    extracted_desc = ""
    model_loc = "none"
    if image_texts or device_table_files or prompt:
        try:
            partial_plan = await extract_plan()
            model_loc = partial_plan.llm_model_location
            _set_last_plan(oam_ctx, prev_meta, partial_plan)
            extracted_desc = f"；已识别南向设备 {len(partial_plan.devices)} 台"
        except ValueError as exc:
            _set_last_plan(oam_ctx, prev_meta)
            err_msg = str(exc)
            is_validation_conflict = "未能识别到南向设备列表" not in err_msg
            if is_validation_conflict or (image_texts and not stored_models and not north_files):
                reply_err = (
                    f"设备参数核对未通过：{err_msg}"
                    if is_validation_conflict
                    else (
                        f"已接收图片但未能完整解析设备表（{err_msg}）。"
                        "请补充清晰的设备清单/型号表 `.xlsx`，"
                        "以及目标设备的 `OAM_backup_*.tar.gz` 底包（或回复「导出点表 ZIP」）。"
                    )
                )
                return await clarify(reply_err, mode="consultation", model_location=model_loc)
    cached_parts = []
    if stored_models:
        cached_parts.append(f"南向点表：{', '.join(stored_models.keys())}")
    if oam_ctx.north_name:
        cached_parts.append(f"北向点表：{oam_ctx.north_name}")
    cached_desc = ("；".join(cached_parts) if cached_parts else "已暂存资料") + extracted_desc
    reply = (
        f"已接收并暂存（{cached_desc}）。请继续在对话框发送目标数采 E 导出的基础备份包 "
        "`OAM_backup_*.tar.gz`（含证书和通道配置）并确认目标设备；"
        "如果只需要不含底包的点位移植包，可直接回复 **「导出点表 ZIP」**。"
    )
    return await clarify(reply, mode="consultation", model_location=model_loc)


async def _handle_with_backup(
    *,
    settings: Settings,
    oam_ctx: OamSessionContext,
    prev_meta: dict[str, Any],
    backup_info: dict[str, Any] | None,
    new_backup: tuple[str, bytes] | None,
    backup_replaced: bool,
    prompt: str,
    north_files: list[tuple[str, bytes]],
    uploaded_models: list,
    kb_models: list,
    extract_plan,
    clarify,
    deliver,
) -> UnifiedInputResponse:
    if backup_info is None:
        backup_info = inspect_oam_backup(oam_ctx.base_backup_data)

    m_wanted_esn = _WANTED_ESN_RE.search(prompt)
    if m_wanted_esn:
        wanted_esn = (m_wanted_esn.group(1) or m_wanted_esn.group(2) or "").strip()
        if wanted_esn and wanted_esn.upper() != backup_info["logger_esn"].upper():
            _set_last_plan(oam_ctx, prev_meta)
            return await clarify(
                f"目标数采器标识不匹配，已阻断生成正式包：\n"
                f"- 你指定的目标 ESN：`{wanted_esn}`\n"
                f"- 当前底包内 ESN：`{backup_info['logger_esn']}`\n\n"
                "请上传属于目标设备的 `OAM_backup_*.tar.gz` 后再试。",
                mode="oam_formal",
            )

    explicit_confirm = bool(
        _OAM_EXPLICIT_ACTION_RE.search(prompt) or OAM_FOLLOWUP_PATTERN.search(prompt)
    )
    candidate_question = bool(_OAM_CANDIDATE_RE.search(prompt))
    if new_backup is not None:
        target_confirmed = (
            not candidate_question
            and bool(prompt.strip())
            and (explicit_confirm or not backup_replaced or "目标" in prompt)
        )
    elif prev_meta.get("target_confirmed") is False:
        target_confirmed = not candidate_question and explicit_confirm
    else:
        target_confirmed = not candidate_question
    prev_meta["target_confirmed"] = target_confirmed

    if not target_confirmed:
        _set_last_plan(oam_ctx, prev_meta)
        ch_desc = "、".join(backup_info["north_channels"]) or "无"
        busi_label = backup_info["busi_name"] or "未命名"
        reply = (
            "已解析候选备份包，请先确认目标设备归属后再生成正式还原包：\n"
            f"- **数采器 ESN**：`{backup_info['logger_esn']}`（名称：{busi_label}）\n"
            f"- **原南向设备**：{backup_info['south_count']} 台，**北向通道**：{ch_desc}\n\n"
            "确认该备份包属于目标设备后，请回复 **「确认目标底包，按此生成」**"
            "（可同时说明设备或点表修改要求）。"
        )
        return await clarify(reply, mode="oam_formal")

    with tarfile.open(fileobj=io.BytesIO(oam_ctx.base_backup_data), mode="r:gz") as base_tar:
        idx = index_oam_tar(base_tar)
        south_raw = base_tar.extractfile(idx["backup/device/south_device.xml"]).read()
        base_devices = ET.fromstring(south_raw).findall("Tag")
        base_algo_exists = "backup/algo_yaml/XN.yaml" in idx

    allow_debug_skip = bool(_DEBUG_SKIP_RE.search(prompt))
    delivery_mode = "oam_debug" if allow_debug_skip else "oam_formal"
    expected_sig = (
        "__invalidated_by_backup_change__"
        if backup_replaced and allow_debug_skip
        else prev_meta.get("pending_unmatched_sig")
    )

    try:
        plan = await extract_plan(
            base_devices=base_devices,
            base_algo_exists=base_algo_exists,
        )
        build_res = await run_file_work(
            "point_table",
            settings.point_table_max_in_flight,
            lambda: build_oam_package(
                base_backup_name=oam_ctx.base_backup_name or "OAM_backup.tar.gz",
                base_backup_bytes=oam_ctx.base_backup_data,
                plan=plan,
                uploaded_models=uploaded_models,
                kb_models=kb_models,
                north_files=north_files,
                prompt=prompt,
                delivery_mode=delivery_mode,
                allow_debug_skip=allow_debug_skip,
                expected_unmatched_sig=expected_sig,
            ),
        )
    except ValueError as exc:
        _set_last_plan(oam_ctx, prev_meta)
        return await clarify(f"数采E配置包校验/解析受阻：{exc}", mode=delivery_mode)

    if build_res.blocked:
        prev_meta["pending_unmatched_sig"] = build_res.unmatched_signature
        prev_meta["pending_unmatched_count"] = len(build_res.unmatched_details)
        _set_last_plan(oam_ctx, prev_meta, build_res.plan)
        return await clarify(
            build_res.reply_markdown,
            mode=delivery_mode,
            model_location=plan.llm_model_location,
        )

    prev_meta["pending_unmatched_sig"] = None
    prev_meta["pending_unmatched_count"] = 0
    _set_last_plan(oam_ctx, prev_meta, build_res.plan)
    return await deliver(build_res, model_location=plan.llm_model_location)


async def process_oam_pack_turn(
    *,
    db: AsyncSession,
    settings: Settings,
    response: Response,
    user: UserAccount | None,
    identity: str,
    session_id: str | None,
    oam_ctx: OamSessionContext | None,
    prompt: str,
    image_uploads: list[UploadFile],
    image_data: list[bytes],
    image_texts: list[str],
    recognized: str | None,
    classified_packs: list[tuple[str, bytes, str]],
) -> UnifiedInputResponse:
    started_at = time.monotonic()
    decision = await get_rate_limiter(settings).check(identity)
    if not decision.allowed:
        raise RejectedBeforeProcessing(
            429, f"请求过于频繁，请 {decision.retry_after} 秒后重试",
            headers=decision.headers,
        )
    response.headers.update(decision.headers)

    device_table_files: list[tuple[str, bytes]] = []
    north_files: list[tuple[str, bytes]] = []
    new_backup: tuple[str, bytes] | None = None
    new_south_models: dict[str, bytes] = {}
    for fname, data, role in classified_packs:
        if role == "oam_backup":
            new_backup = (fname, data)
        elif role == "south_model":
            new_south_models[fname] = data
        elif role == "north_table":
            north_files.append((fname, data))
        elif role == "combined_workbook":
            north_files.append((fname, data))
            device_table_files.append((fname, data))
        else:
            device_table_files.append((fname, data))

    if not session_id:
        conv = Conversation(user_id=identity)
        db.add(conv)
        await db.flush()
        session_id = conv.id
    if oam_ctx is None:
        oam_ctx = OamSessionContext(session_id=session_id, user_id=identity)
        db.add(oam_ctx)

    prev_meta = (
        dict(oam_ctx.last_plan.get("_meta") or {})
        if isinstance(oam_ctx.last_plan, dict)
        else {}
    )
    stored_models: dict[str, str] = {}
    if oam_ctx.south_models_blob:
        try:
            stored_models = json.loads(oam_ctx.south_models_blob.decode("utf-8"))
        except Exception:
            stored_models = {}
    if new_south_models and prev_meta.get("pending_unmatched_sig"):
        prev_meta["pending_unmatched_sig"] = "__invalidated__"
    for fname, mbytes in new_south_models.items():
        stored_models[fname] = base64.b64encode(mbytes).decode("ascii")
    oam_ctx.south_models_blob = json.dumps(stored_models, ensure_ascii=False).encode("utf-8")

    backup_replaced = False
    backup_info: dict[str, Any] | None = None
    if new_backup is not None:
        backup_info = inspect_oam_backup(new_backup[1])
        old_sha = prev_meta.get("backup_sha256")
        if old_sha and backup_info["backup_sha256"] != old_sha:
            backup_replaced = True
            if prev_meta.get("pending_unmatched_sig"):
                prev_meta["pending_unmatched_sig"] = "__invalidated__"
            prev_meta["pending_unmatched_count"] = 0
            if backup_info["logger_esn"] != prev_meta.get("logger_esn"):
                prev_meta["target_confirmed"] = False
        oam_ctx.base_backup_name, oam_ctx.base_backup_data = new_backup
        prev_meta["backup_sha256"] = backup_info["backup_sha256"]
        prev_meta["logger_esn"] = backup_info["logger_esn"]

    if north_files:
        if oam_ctx.north_data is not None and prev_meta.get("pending_unmatched_sig"):
            prev_meta["pending_unmatched_sig"] = "__invalidated__"
        oam_ctx.north_name, oam_ctx.north_data = north_files[-1]
    elif oam_ctx.north_name and oam_ctx.north_data:
        north_files = [(oam_ctx.north_name, oam_ctx.north_data)]
    oam_ctx.updated_at = utcnow()

    attached_names = [f for f, _, _ in classified_packs] + [
        u.filename or "image" for u in image_uploads
    ]
    user_summary = prompt or f"上传数采E配置资料：{', '.join(attached_names)}"
    if prompt and attached_names:
        user_summary = f"{prompt}\n[附件：{', '.join(attached_names)}]"
    user_msg = Message(session_id=session_id, role="user", content=user_summary, citations=[])
    db.add(user_msg)
    await db.flush()
    for pos, (upload, data) in enumerate(zip(image_uploads, image_data, strict=True)):
        db.add(MessageImage(
            message_id=user_msg.id, position=pos, content_type=upload.content_type, data=data
        ))

    llm_extractor = _select_llm_extractor(settings)
    previous_plan = (
        DevicePlan.from_dict(oam_ctx.last_plan)
        if isinstance(oam_ctx.last_plan, dict) and oam_ctx.last_plan.get("devices")
        else None
    )
    uploaded_models = [
        compile_south_model(fname, base64.b64decode(b64))
        for fname, b64 in stored_models.items()
    ]
    kb_models = await _authorized_kb_models(db, settings, user)

    def extract_plan(*, base_devices: list | None = None, base_algo_exists: bool = False):
        return extract_device_plan(
            prompt=prompt,
            image_texts=image_texts,
            device_table_files=device_table_files,
            base_devices=base_devices or [],
            base_algo_exists=base_algo_exists,
            previous_plan=previous_plan,
            llm_extractor=llm_extractor,
        )

    def clarify(answer: str, *, mode: str, model_location: str = "none"):
        return _finish_oam_turn(
            db=db,
            session_id=session_id,
            user_msg_id=user_msg.id,
            recognized=recognized,
            identity=identity,
            answer=answer,
            mode=mode,
            model_location=model_location,
            duration_ms=(time.monotonic() - started_at) * 1000,
        )

    def deliver(build_res: Any, *, model_location: str):
        return _finish_oam_turn(
            db=db,
            session_id=session_id,
            user_msg_id=user_msg.id,
            recognized=recognized,
            identity=identity,
            answer=build_res.reply_markdown,
            mode=build_res.delivery_type,
            model_location=model_location,
            duration_ms=(time.monotonic() - started_at) * 1000,
            build_res=build_res,
        )

    if not oam_ctx.base_backup_data:
        return await _handle_without_backup(
            settings=settings,
            oam_ctx=oam_ctx,
            prev_meta=prev_meta,
            prompt=prompt,
            image_texts=image_texts,
            device_table_files=device_table_files,
            north_files=north_files,
            stored_models=stored_models,
            uploaded_models=uploaded_models,
            kb_models=kb_models,
            extract_plan=extract_plan,
            clarify=clarify,
            deliver=deliver,
        )
    return await _handle_with_backup(
        settings=settings,
        oam_ctx=oam_ctx,
        prev_meta=prev_meta,
        backup_info=backup_info,
        new_backup=new_backup,
        backup_replaced=backup_replaced,
        prompt=prompt,
        north_files=north_files,
        uploaded_models=uploaded_models,
        kb_models=kb_models,
        extract_plan=extract_plan,
        clarify=clarify,
        deliver=deliver,
    )
