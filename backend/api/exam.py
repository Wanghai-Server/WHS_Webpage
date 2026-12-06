"""入服考试路由：考生端（答题/上传/交卷/重审）+ 管理端（试卷/答题卡/改分/复核）。"""
import datetime
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Body, Depends, File, Form, UploadFile
from fastapi.responses import FileResponse

from data.exam import ExamConfigError, save_exam_config
from mojang import lookup_premium_name
from upload_store import delete_upload, enforce_quota, register_upload

from main import (
    ERROR_STATUS,
    MC_NAME_RE,
    EXAM_IMAGE_DIR,
    EXAM_IMAGE_CONTENT_TYPES,
    EXAM_UPLOAD_DIR,
    EXAM_UPLOAD_CONTENT_TYPES,
    MAX_EXAM_DOC_SIZE,
    MAX_EXAM_IMAGE_SIZE,
    MAX_EXAM_UPLOAD_SIZE,
    _apply_exam_pass,
    _error_response,
    _exam_question_public,
    _grade_exam_question,
    _load_exam,
    _notify_exam_passed,
    _send_email,
    exam_db,
    get_current_user,
    message_db,
    remove_player_whitelist,
    upload_db,
    user_db,
    user_info_db,
    _config,
)

router = APIRouter()

# 每道题允许的附件数量上限（与单文件 20MB 限制配合，防止无限占用磁盘）
MAX_EXAM_ATTACHMENTS = 5

# 考试附件文件名：u<uid>_q<question_id>_<uuid hex>.<ext>。
# uid / 题目 id 限制为 1–10 位数字（L-5）：避免超长数字串进入 int() 触发
# CPython 的整数字符串长度限制导致 500。
EXAM_ATTACHMENT_RE = re.compile(
    r"^u(\d{1,10})_q(\d{1,10})_[0-9a-f]{32}\.(jpg|png|webp|gif)$"
)
EXAM_IMAGE_RE = re.compile(r"^cfg_[0-9a-f]+\.(jpg|png|webp|gif)$")
EXAM_DOC_RE = re.compile(r"^cfg_doc_[0-9a-f]+\.docx$")


# ---------------------------------------------------------------------------
# 复核状态 / 答卷状态辅助
# ---------------------------------------------------------------------------

def _verification_error(profile: dict | None) -> str | None:
    """待复核 / 已拒绝时返回对应错误码（H-9）；其余状态返回 None。"""
    status = str((profile or {}).get("verify_status") or "")
    if status == "pending":
        return "exam_verify_pending"
    if status == "rejected":
        return "exam_verify_rejected"
    return None


def _profile_is_complete(profile: dict | None) -> bool:
    """考生信息是否完整（游戏名合法 + 正版状态已选）。"""
    profile = profile or {}
    name = str(profile.get("player_name") or "").strip()
    return bool(MC_NAME_RE.fullmatch(name)) and str(
        profile.get("is_premium") or ""
    ) in ("premium", "offline")


def _answer_write_error(uid: int) -> str | None:
    """是否允许写入答案；返回错误码或 None。

    覆盖 H-1/H-2：复核未通过、次数用完/已及格、当前答卷已交卷都不允许再写。
    """
    profile = exam_db.get_profile(uid) or {}
    err = _verification_error(profile)
    if err:
        return err
    if not exam_db.can_answer(uid) or int(profile.get("submitted") or 0):
        return "exam_cannot_answer"
    return None


def _is_subjective_question(q: dict) -> bool:
    """是否为可人工改分的主观题。

    按用户确认的规则：**只有 type == "subjective"** 算主观题；标记了
    ``subjective=true`` 的选择题 / 填空题仍视为客观题，不允许人工改分。
    """
    return str((q or {}).get("type") or "") == "subjective"


def _answer_present(record: dict | None) -> bool:
    """主观题是否已作答：文字答案非空，或存在附件（附件也算作答）。"""
    if not record:
        return False
    answer = record.get("answer")
    if isinstance(answer, str):
        if answer.strip():
            return True
    elif isinstance(answer, list):
        if any(str(item).strip() for item in answer):
            return True
    elif answer not in (None, "", [], {}):
        return True
    return bool(record.get("attachment") or [])


def _effective_scores(cfg: dict, records: dict[int, dict]) -> dict[int, int]:
    """计算每题「计入总分」的有效得分（保证合计不超过试卷总分）。

    - 客观题：按题目配置满分封顶（C-1 纵深防御：历史脏数据不能突破满分）；
    - 主观题（type=subjective）：按题目 id 顺序共享「总分 - 客观题得分」的剩余
      额度，因此多道主观题合计也不会超过总分。
    """
    effective: dict[int, int] = {}
    objective_total = 0
    for qid, q in cfg["questions"].items():
        if _is_subjective_question(q):
            continue
        cap = int(q.get("score", 0) or 0)
        record = records.get(qid) or {}
        try:
            raw = int(record.get("obtained_score") or 0)
        except (TypeError, ValueError):
            raw = 0
        value = max(0, min(raw, cap))
        effective[qid] = value
        objective_total += value

    remaining = max(0, int(cfg.get("total_score") or 0) - objective_total)
    subjective_ids = sorted(
        qid for qid, q in cfg["questions"].items() if _is_subjective_question(q)
    )
    for qid in subjective_ids:
        record = records.get(qid) or {}
        try:
            raw = int(record.get("obtained_score") or 0)
        except (TypeError, ValueError):
            raw = 0
        value = max(0, min(raw, remaining))
        effective[qid] = value
        remaining -= value
    return effective


def _exam_total(cfg: dict, records: dict[int, dict]) -> int:
    """汇总得分：客观题按满分封顶，主观题共享剩余额度（合计不超过总分）。"""
    return sum(_effective_scores(cfg, records).values())


def _profile_status_fields(profile: dict | None) -> dict:
    """profile 中返回给前端的复核状态字段。"""
    profile = profile or {}
    return {
        "verify_status": str(profile.get("verify_status") or ""),
        "verify_note": str(profile.get("verify_note") or ""),
    }


# ---------------------------------------------------------------------------
# 考试附件辅助（M-13 / L-5）
# ---------------------------------------------------------------------------

def _attachment_owner_and_question(name: str) -> tuple[int, int] | None:
    """解析附件文件名；非法 / 超长数字返回 None（不会进入 int() 长串解析）。"""
    match = EXAM_ATTACHMENT_RE.fullmatch(str(name or ""))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _is_owned_attachment(name: str, uid: int, question_id: int | None = None) -> bool:
    """附件名是否属于该考生（可选限定题目）。"""
    parsed = _attachment_owner_and_question(name)
    if parsed is None:
        return False
    owner, qid = parsed
    if owner != int(uid):
        return False
    return question_id is None or qid == int(question_id)


def _question_attachment_names(uid: int, question_id: int) -> set[str]:
    """某考生某题已上传的附件名（台账 + 磁盘兼容旧版未登记文件）。"""
    names: set[str] = set()
    for row in upload_db.list_for_user(int(uid)):
        if str(row.get("kind") or "") != "exam_attachment":
            continue
        name = str(row.get("filename") or "")
        if _is_owned_attachment(name, uid, question_id):
            names.add(name)
    try:
        for path in EXAM_UPLOAD_DIR.glob(f"u{int(uid)}_q{int(question_id)}_*"):
            if _is_owned_attachment(path.name, uid, question_id):
                names.add(path.name)
    except OSError:
        pass
    return names


def _delete_exam_attachments(uid: int, question_id: int | None = None) -> int:
    """级联删除某考生（某题）的考试附件：台账 + 磁盘。

    用于考生重做、管理员删除答卷（M-13）。返回删除的文件数量。
    """
    removed: set[str] = set()
    for row in upload_db.list_for_user(int(uid)):
        if str(row.get("kind") or "") != "exam_attachment":
            continue
        name = str(row.get("filename") or "")
        if not _is_owned_attachment(name, uid, question_id):
            continue
        if delete_upload(int(row["id"])) is not None:
            removed.add(name)
    pattern = (
        f"u{int(uid)}_q{int(question_id)}_*"
        if question_id is not None
        else f"u{int(uid)}_q*"
    )
    try:
        for path in EXAM_UPLOAD_DIR.glob(pattern):
            if not _is_owned_attachment(path.name, uid, question_id):
                continue
            try:
                if path.is_file():
                    path.unlink()
                    removed.add(path.name)
            except OSError as exc:
                print(f"[exam-upload] 删除附件失败 {path}: {exc}", flush=True)
    except OSError:
        pass
    return len(removed)


# ---------------------------------------------------------------------------
# 考试授权撤销（H-2）与复核通知（H-9）
# ---------------------------------------------------------------------------

def _revoke_exam_pass(uid: int) -> dict:
    """撤销考试通过带来的授权：passed 清零、permission 2→1、移出白名单。

    仅当当前 profile 确实标记为已通过时才执行（H-2：管理员改分未达标 /
    删除答卷时回收授权）。返回执行结果，便于写操作日志。
    """
    profile = exam_db.get_profile(uid) or {}
    if not bool(profile.get("passed")):
        return {"revoked": False}
    player_name = str(profile.get("player_name") or "").strip()
    exam_db.clear_passed(uid)
    downgraded = False
    target = user_db.get_user(uid=uid)
    if target is not None and int(target.get("permission") or 0) == 2:
        user_db.set_permission(uid, 1)
        downgraded = True
    removed = False
    if player_name:
        result = remove_player_whitelist(player_name)
        removed = bool(result.get("success"))
        if not removed:
            print(
                f"[exam-revoke] 移除白名单失败 uid={uid} player={player_name}: {result}",
                flush=True,
            )
    print(
        f"[exam-revoke] 撤销考试通过 uid={uid} player={player_name} "
        f"permission_downgraded={downgraded} whitelist_removed={removed}",
        flush=True,
    )
    return {
        "revoked": True,
        "player_name": player_name,
        "permission_downgraded": downgraded,
        "whitelist_removed": removed,
    }


def _notify_admins_verification(user: dict, profile: dict) -> int:
    """进入待复核状态时，向所有 permission >= 3 的管理员发双语消息 + 邮件。

    只在状态从非 pending 变为 pending 时调用一次（H-9）。
    """
    player_name = str(profile.get("player_name") or "")
    is_premium = str(profile.get("is_premium") or "")
    premium_zh = "正版" if is_premium == "premium" else "离线"
    premium_en = "Premium" if is_premium == "premium" else "Offline"
    title = "游戏账号复核申请"
    title_en = "Game Account Verification Request"
    content = (
        f"用户 {user['username']}（UID {user['uid']}）提交了游戏账号复核申请。\n"
        f"游戏名称：{player_name}\n"
        f"正版状态：{premium_zh}\n"
        f"请前往「管理端 → 考试管理 → 账号复核」通过或拒绝。"
    )
    content_en = (
        f"User {user['username']} (UID {user['uid']}) submitted a game account verification request.\n"
        f"Game name: {player_name}\n"
        f"Account type: {premium_en}\n"
        f"Please approve or reject it in Admin → Exam Management → Account Verification."
    )
    sent = 0
    for admin in user_db.list_users():
        if int(admin.get("permission") or 0) < 3:
            continue
        try:
            message_db.create_message(
                title,
                content,
                user["uid"],
                scope="user",
                target_uid=admin["uid"],
                title_en=title_en,
                content_en=content_en,
            )
            sent += 1
        except Exception as exc:  # noqa: BLE001 - 单个管理员通知失败不影响其他管理员
            print(f"[exam-verify] 发送复核消息失败 admin={admin.get('uid')}: {exc}", flush=True)
            continue
        _send_email(
            admin["email"],
            f"[望海服务器] 游戏账号复核申请 - {user['username']}",
            content,
            "zh",
        )
    return sent


def _notify_user_verification(uid: int, approved: bool, note: str, admin_uid: int) -> None:
    """管理员复核后通知考生（双语定向消息 + 邮件，H-9）。"""
    target = user_db.get_user(uid=uid)
    if target is None:
        return
    profile = exam_db.get_profile(uid) or {}
    player_name = str(profile.get("player_name") or "")
    if approved:
        title = "游戏账号复核通过"
        title_en = "Game Account Verification Approved"
        content = (
            f"你对游戏名「{player_name}」的复核申请已通过，"
            f"现在可以继续完成入服考试。"
        )
        content_en = (
            f"Your verification request for the game name \"{player_name}\" has been approved. "
            f"You can now continue the exam."
        )
    else:
        title = "游戏账号复核未通过"
        title_en = "Game Account Verification Rejected"
        content = (
            f"你对游戏名「{player_name}」的复核申请未通过。"
            + (f"\n原因：{note}" if note else "")
            + "\n请回到入服考试页面修改游戏名或正版状态后重新提交。"
        )
        content_en = (
            f"Your verification request for the game name \"{player_name}\" was rejected."
            + (f"\nReason: {note}" if note else "")
            + "\nPlease return to the exam page, update your game name or account type, and submit again."
        )
    try:
        message_db.create_message(
            title,
            content,
            admin_uid,
            scope="user",
            target_uid=uid,
            title_en=title_en,
            content_en=content_en,
        )
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响复核结果
        print(f"[exam-verify] 发送复核结果消息失败 uid={uid}: {exc}", flush=True)
    _send_email(
        target["email"],
        f"[望海服务器] {title} - {target['username']}",
        content,
        "zh",
    )



@router.get("/api/exam")
def exam_config(user: dict | None = Depends(get_current_user)):
    """考试配置（不含标准答案，防止作弊）；需登录。"""
    if user is None:
        return _error_response("unauthorized", 401)
    cfg = _load_exam()
    if cfg is None:
        return _error_response("exam_config_error", 500)
    questions = [_exam_question_public(qid, q) for qid, q in cfg["questions"].items()]
    questions.sort(key=lambda x: x["id"])
    return {
        "total_score": cfg["total_score"],
        "tips": cfg.get("tips", ""),
        "tips_doc": cfg.get("tips_doc", ""),
        "questions": questions,
    }


@router.get("/api/exam/progress")
def exam_progress(user: dict | None = Depends(get_current_user)):
    """当前用户答题进度（每题的已答内容 / 附件 / 得分）。

    交卷（或已通过）前不返回每题得分，避免把进度接口变成答案预言机（H-1）。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    cfg = _load_exam()
    if cfg is None:
        return _error_response("exam_config_error", 500)
    profile = exam_db.get_profile(user["uid"]) or {}
    show_scores = bool(profile.get("submitted")) or bool(profile.get("passed"))
    records = exam_db.get_answers(user["uid"])
    effective = _effective_scores(cfg, records) if show_scores else {}
    answered = {}
    for qid, rec in records.items():
        item = {
            "answer": rec.get("answer"),
            "attachment": rec.get("attachment") or [],
            "answered_at": rec.get("answered_at"),
        }
        if show_scores:
            item["obtained_score"] = effective.get(qid, 0)
        answered[qid] = item
    all_ids = set(cfg["questions"].keys())
    return {
        "answered": answered,
        "answered_count": len(answered),
        "total_questions": len(all_ids),
        "all_answered": all_ids.issubset(answered.keys()),
        "submitted": bool(profile.get("submitted")),
        "attempts": int(profile.get("attempts", 0)),
        "passed": bool(profile.get("passed")),
        **_profile_status_fields(profile),
    }


@router.post("/api/exam/answer")
def exam_answer(payload: dict = Body(...), user: dict | None = Depends(get_current_user)):
    """提交某题答案（每答一题、锁存一题）；只返回保存结果，不返回分数（H-1）。"""
    if user is None:
        return _error_response("unauthorized", 401)
    cfg = _load_exam()
    if cfg is None:
        return _error_response("exam_config_error", 500)
    err = _answer_write_error(user["uid"])
    if err:
        return _error_response(err, ERROR_STATUS.get(err, 403))
    try:
        qid = int(payload.get("question_id"))
    except (TypeError, ValueError):
        return _error_response("exam_question_not_found", 404)
    q = cfg["questions"].get(qid)
    if q is None:
        return _error_response("exam_question_not_found", 404)
    # H-1：每题仅允许提交一次（先判锁，再做格式校验 / 判分）
    if exam_db.get_answer(user["uid"], qid) is not None:
        return _error_response("exam_answer_locked", 409)

    answer = payload.get("answer")
    # 附件：允许文件名列表（多附件）；兼容旧格式单个文件名
    attachment = payload.get("attachment") or None
    if isinstance(attachment, str):
        attachment = [attachment]
    elif not isinstance(attachment, list):
        attachment = None
    options = q.get("options") or {}

    # 按题型校验答案格式
    if q["type"] == "single_choice":
        if not isinstance(answer, str) or answer not in options:
            return _error_response("exam_answer_invalid", 400)
    elif q["type"] == "multiple_choice":
        # C-1：先拒绝重复选项（重复项会按元素个数重复计分），并限制长度；
        # 交给判分前再做一次 set() 去重，作为纵深防御。
        if not isinstance(answer, list) or not all(
            isinstance(x, str) and x in options for x in answer
        ):
            return _error_response("exam_answer_invalid", 400)
        if len(set(answer)) != len(answer):
            return _error_response("exam_answer_invalid", 400)
        if len(answer) > len(options):
            return _error_response("exam_answer_invalid", 400)
        answer = list(dict.fromkeys(answer))
    elif q["type"] == "fill_blank":
        # 单项填空：字符串；多项填空：每空一个字符串组成的列表；允许空答案（None/空串/空数组）
        if answer is not None and not isinstance(answer, str) and not (
            isinstance(answer, list) and all(isinstance(x, str) for x in answer)
        ):
            return _error_response("exam_answer_invalid", 400)
    else:  # subjective 主观题：文本作答，不计分；允许空答案
        if answer is not None and not isinstance(answer, str):
            return _error_response("exam_answer_invalid", 400)
    # 附件仅填空题 / 主观题且 allow_upload 时允许；严格校验文件名格式 / 归属 / 存在性（M-13）
    if attachment:
        if q["type"] not in ("fill_blank", "subjective") or not q.get("allow_upload"):
            return _error_response("exam_upload_not_allowed", 400)
        if len(attachment) > MAX_EXAM_ATTACHMENTS:
            return _error_response("exam_attachment_limit", 400)
        attachment = [str(name) for name in attachment]
        if len(set(attachment)) != len(attachment):
            return _error_response("exam_answer_invalid", 400)
        for name in attachment:
            if not _is_owned_attachment(name, user["uid"], qid):
                return _error_response("exam_answer_invalid", 400)
            if not (EXAM_UPLOAD_DIR / name).is_file():
                return _error_response("exam_attachment_not_found", 404)

    # H-1：每题仅允许提交一次。用 INSERT OR IGNORE 原子占位，避免并发请求互相覆盖。
    score, _correct = _grade_exam_question(q, answer)
    # C-1：入库前再按题目满分封顶（防历史脏数据 / 判分实现回归）
    score = max(0, min(int(score), int(q.get("score", 0))))
    saved = exam_db.save_answer_once(user["uid"], qid, answer, score, attachment)
    if not saved:
        return _error_response("exam_answer_locked", 409)
    return {"success": True, "saved": True}


@router.post("/api/exam/upload")
async def exam_upload(
    question_id: int = Form(...),
    file: UploadFile = File(...),
    user: dict | None = Depends(get_current_user),
):
    """上传答题附件（图片）；仅填空题 / 主观题且 allow_upload 的题目允许。

    M-13：上传前校验 can_answer / 考生信息完整性 / 复核状态，限制每题附件
    数量与单文件大小，并在落盘后登记上传台账（配额、级联删除都依赖它）。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    profile = exam_db.get_profile(user["uid"]) or {}
    err = _verification_error(profile)
    if err:
        return _error_response(err, ERROR_STATUS.get(err, 403))
    if not exam_db.can_answer(user["uid"]) or int(profile.get("submitted") or 0):
        return _error_response("exam_cannot_answer", 403)
    if not _profile_is_complete(profile):
        return _error_response("exam_profile_incomplete", 400)
    cfg = _load_exam()
    if cfg is None:
        return _error_response("exam_config_error", 500)
    q = cfg["questions"].get(question_id)
    if q is None:
        return _error_response("exam_question_not_found", 404)
    if q["type"] not in ("fill_blank", "subjective") or not q.get("allow_upload"):
        return _error_response("exam_upload_not_allowed", 400)
    if len(_question_attachment_names(user["uid"], question_id)) >= MAX_EXAM_ATTACHMENTS:
        return _error_response("exam_attachment_limit", 400)
    ext = EXAM_UPLOAD_CONTENT_TYPES.get(file.content_type)
    if ext is None:
        return _error_response("exam_upload_unsupported", 400)
    data = await file.read(MAX_EXAM_UPLOAD_SIZE + 1)
    if len(data) > MAX_EXAM_UPLOAD_SIZE:
        return _error_response("exam_upload_too_large", 413)
    # 配额在落盘前校验；超出抛 UploadError（main 的全局处理器翻译成双语响应）
    enforce_quota(user, len(data))
    filename = f"u{user['uid']}_q{question_id}_{uuid.uuid4().hex}{ext}"
    EXAM_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    path = EXAM_UPLOAD_DIR / filename
    try:
        path.write_bytes(data)
        register_upload(
            user,
            "exam_attachment",
            filename,
            len(data),
            original_name=file.filename or "",
            data=data,
        )
    except Exception:
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass
        raise
    return {"success": True, "attachment": filename}


@router.get("/api/exam/attachment/{filename}")
def exam_attachment(filename: str, user: dict | None = Depends(get_current_user)):
    """读取答题附件（图片）；仅本人或管理员。"""
    if user is None:
        return _error_response("unauthorized", 401)
    name = Path(filename).name
    parsed = _attachment_owner_and_question(name)
    if name != filename or parsed is None:
        return _error_response("exam_attachment_not_found", 404)
    owner = parsed[0]
    if owner != user["uid"] and (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    path = EXAM_UPLOAD_DIR / name
    if not path.is_file():
        return _error_response("exam_attachment_not_found", 404)
    return FileResponse(path)


@router.delete("/api/exam/attachment/{filename}")
def delete_exam_attachment(filename: str, user: dict | None = Depends(get_current_user)):
    """删除本人（或管理员）上传的答题附件：移除答题记录引用并删除文件。

    交卷后考生本人不可再删除附件（避免破坏管理员复审依据）；管理员不受限。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    name = Path(filename).name
    parsed = _attachment_owner_and_question(name)
    if name != filename or parsed is None:
        return _error_response("exam_attachment_not_found", 404)
    owner, question_id = parsed
    is_admin = (user.get("permission") or 0) >= 3
    if owner != user["uid"] and not is_admin:
        return _error_response("permission_denied", 403)
    if owner == user["uid"] and not is_admin:
        profile = exam_db.get_profile(owner) or {}
        if int(profile.get("submitted") or 0) or not exam_db.can_answer(owner):
            return _error_response("exam_cannot_answer", 403)
    # 从答题记录中移除引用（幂等）
    exam_db.remove_attachment(owner, question_id, name)
    # 删除磁盘文件与上传台账记录（释放配额）
    path = EXAM_UPLOAD_DIR / name
    if path.is_file():
        try:
            path.unlink()
        except OSError as exc:
            print(f"[exam-upload] 删除附件失败 {path}: {exc}", flush=True)
    row = upload_db.get_by_filename(name)
    if row is not None and int(row.get("uid") or 0) == owner:
        delete_upload(int(row["id"]))
    return {"success": True}


@router.post("/api/admin/exam/image")
async def admin_upload_exam_image(
    file: UploadFile = File(...),
    user: dict | None = Depends(get_current_user),
):
    """试卷管理：上传试卷附图（题目/选项图片），保存到 data/exam_image，仅管理员。

    M-13：登记上传台账；permission=4（owner）由 enforce_quota 自动不限。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    if (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    ext = EXAM_IMAGE_CONTENT_TYPES.get(file.content_type)
    if ext is None:
        return _error_response("exam_image_unsupported", 400)
    data = await file.read(MAX_EXAM_IMAGE_SIZE + 1)
    if len(data) > MAX_EXAM_IMAGE_SIZE:
        return _error_response("exam_image_too_large", 413)
    enforce_quota(user, len(data))
    filename = f"cfg_{uuid.uuid4().hex}{ext}"
    EXAM_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    path = EXAM_IMAGE_DIR / filename
    try:
        path.write_bytes(data)
        register_upload(
            user,
            "exam_image",
            filename,
            len(data),
            original_name=file.filename or "",
            data=data,
        )
    except Exception:
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass
        raise
    return {
        "success": True,
        "filename": filename,
        "url": f"/api/exam/image/{filename}",
    }


@router.get("/api/exam/image/{filename}")
def exam_image(filename: str):
    """读取试卷附图（公开，供考试页面显示题目/选项图片）。"""
    name = Path(filename).name
    if name != filename or not EXAM_IMAGE_RE.fullmatch(name):
        return _error_response("exam_image_not_found", 404)
    path = EXAM_IMAGE_DIR / name
    if not path.is_file():
        return _error_response("exam_image_not_found", 404)
    return FileResponse(path)


@router.post("/api/admin/exam/doc")
async def admin_upload_exam_doc(
    file: UploadFile = File(...),
    user: dict | None = Depends(get_current_user),
):
    """试卷管理：上传试卷说明文档（仅 .docx），与附图共用 data/exam_image，仅管理员。"""
    if user is None:
        return _error_response("unauthorized", 401)
    if (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    if file.content_type != "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        return _error_response("exam_doc_unsupported", 400)
    data = await file.read(MAX_EXAM_DOC_SIZE + 1)
    if len(data) > MAX_EXAM_DOC_SIZE:
        return _error_response("exam_doc_too_large", 413)
    enforce_quota(user, len(data))
    filename = f"cfg_doc_{uuid.uuid4().hex}.docx"
    EXAM_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    path = EXAM_IMAGE_DIR / filename
    try:
        path.write_bytes(data)
        register_upload(
            user,
            "exam_doc",
            filename,
            len(data),
            original_name=file.filename or "",
            data=data,
        )
    except Exception:
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass
        raise
    return {
        "success": True,
        "filename": filename,
        "url": f"/api/exam/doc/{filename}",
    }


@router.get("/api/exam/doc/{filename}")
def exam_doc(filename: str):
    """读取试卷说明文档（公开，供考生在线浏览/下载）。"""
    name = Path(filename).name
    if name != filename or not EXAM_DOC_RE.fullmatch(name):
        return _error_response("exam_doc_not_found", 404)
    path = EXAM_IMAGE_DIR / name
    if not path.is_file():
        return _error_response("exam_doc_not_found", 404)
    return FileResponse(path)


@router.post("/api/exam/submit")
def exam_submit(user: dict | None = Depends(get_current_user)):
    """交卷汇总：返回总分 / 已得分数 / 完成情况（前端未使用，保留接口）。

    交卷（或已通过）前不返回得分（H-1：避免成为答案预言机）。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    cfg = _load_exam()
    if cfg is None:
        return _error_response("exam_config_error", 500)
    profile = exam_db.get_profile(user["uid"]) or {}
    show_scores = bool(profile.get("submitted")) or bool(profile.get("passed"))
    records = exam_db.get_answers(user["uid"])
    all_ids = set(cfg["questions"].keys())
    answered_ids = set(records.keys())
    result = {
        "success": True,
        "total_score": cfg["total_score"],
        "answered_count": len(records),
        "total_questions": len(all_ids),
        # L-4：判断「已答题集合包含全部题目」，而不是反过来。
        "all_answered": all_ids.issubset(answered_ids),
        "submitted": bool(profile.get("submitted")),
        **_profile_status_fields(profile),
    }
    if show_scores:
        result["obtained_score"] = _exam_total(cfg, records)
    return result


@router.get("/api/exam/profile")
def exam_profile(user: dict | None = Depends(get_current_user)):
    """当前考生信息（游戏名 / 正版状态 / 复核状态 / 次数 / 是否及格 / 重审标记）。"""
    if user is None:
        return _error_response("unauthorized", 401)
    profile = exam_db.get_profile(user["uid"]) or {}
    return {
        "player_name": profile.get("player_name", ""),
        "is_premium": profile.get("is_premium", ""),
        "attempts": int(profile.get("attempts", 0)),
        "passed": bool(profile.get("passed")),
        "review_requested": bool(profile.get("review_requested")),
        "can_answer": exam_db.can_answer(user["uid"]),
        "submitted": bool(profile.get("submitted")),
        "verified_at": str(profile.get("verified_at") or ""),
        **_profile_status_fields(profile),
    }


@router.post("/api/exam/profile")
def exam_save_profile(payload: dict = Body(...), user: dict | None = Depends(get_current_user)):
    """保存个人信息（游戏名称 + 正版状态）并做玩家名归属复核（H-9）。

    - premium：调用 Mojang 校验名字是否存在；存在 → approved；不存在 → 400；
      网络失败 → pending（转人工复核）。
    - offline：pending（离线服无法自动证明归属，需管理员人工确认）。
    - 信息未变且已有人工结论（approved / rejected）时保留结论，避免老用户被重新打回；
    - 只有「非 pending → pending」的转变才向管理员发一次通知。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    # 考试结束后（已通过 / 次数用完）玩家名锁定：避免通过接口绕过 UI 修改
    profile = exam_db.get_profile(user["uid"]) or {}
    if bool(profile.get("passed")) or int(profile.get("attempts", 0)) >= 2:
        return _error_response("exam_profile_locked", 403)
    player_name = str(payload.get("player_name") or "").strip()[:64]
    is_premium = str(payload.get("is_premium") or "").strip()
    # Minecraft Java 官方玩家名：3–16 位，仅英文字母、数字、下划线
    if not MC_NAME_RE.fullmatch(player_name):
        return _error_response("player_name_invalid", 400)
    if is_premium not in ("premium", "offline"):
        return _error_response("premium_invalid", 400)
    # 全局查重（排除自身）
    if user_info_db.account_name_taken_by_other(user["uid"], player_name):
        return _error_response("player_name_exists", 409)

    old_status = str(profile.get("verify_status") or "")
    same_input = (
        str(profile.get("player_name") or "") == player_name
        and str(profile.get("is_premium") or "") == is_premium
    )
    if same_input and old_status in ("approved", "rejected"):
        # 信息没有变化：保留管理员已有结论（含拒绝原因），不重复触发验证 / 通知
        new_status = old_status
        note = str(profile.get("verify_note") or "")
        verified_at = str(profile.get("verified_at") or "")
    else:
        note = ""
        verified_at = ""
        if is_premium == "premium":
            exists = lookup_premium_name(player_name)
            if exists is False:
                return _error_response("player_name_not_premium", 400)
            if exists is None:
                # 网络重试后仍失败：转人工复核
                new_status = "pending"
            else:
                new_status = "approved"
                verified_at = datetime.datetime.now().isoformat(timespec="seconds")
        else:
            new_status = "pending"

    previous = exam_db.save_profile_verification(
        user["uid"], player_name, is_premium, new_status, note, verified_at
    )
    # 同步正版标签到 user_info（用户页"管理游戏账户"读取主账号标签）
    user_info_db.set_premium_flag(user["uid"], player_name, is_premium)
    notified = 0
    if new_status == "pending" and previous != "pending":
        # 进入待复核状态：只通知一次（H-9）；通知失败不应让已保存的资料回滚成 500
        try:
            notified = _notify_admins_verification(
                user, {"player_name": player_name, "is_premium": is_premium}
            )
        except Exception as exc:  # noqa: BLE001 - 通知失败仅记录日志
            print(f"[exam-verify] 通知管理员失败 uid={user['uid']}: {exc}", flush=True)
    return {
        "success": True,
        "verify_status": new_status,
        "verify_note": note,
        "notified": notified,
    }


@router.post("/api/exam/reset")
def exam_reset(user: dict | None = Depends(get_current_user)):
    """重新作答：清空本人的答题记录与附件（次数限制内允许）。

    重审标记不在这里清除（H-7）：同一答卷周期只允许申请一次，
    交卷（/api/exam/finish）进入下一答卷周期时才重置。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    if not exam_db.can_answer(user["uid"]):
        return _error_response("exam_cannot_answer", 403)
    exam_db.delete_answers(user["uid"])
    exam_db.reset_answer_sheet(user["uid"])
    removed = _delete_exam_attachments(user["uid"])
    return {"success": True, "attachments_deleted": removed}


@router.post("/api/exam/finish")
def exam_finish(user: dict | None = Depends(get_current_user)):
    """完成答卷：判分汇总、次数 +1；及格且复核通过则注入 player_name 并升级为 player(2)。"""
    if user is None:
        return _error_response("unauthorized", 401)
    profile = exam_db.get_profile(user["uid"]) or {}
    err = _verification_error(profile)
    if err:
        return _error_response(err, ERROR_STATUS.get(err, 403))
    if not exam_db.can_answer(user["uid"]):
        return _error_response("exam_cannot_answer", 403)
    cfg = _load_exam()
    if cfg is None:
        return _error_response("exam_config_error", 500)
    answers = exam_db.get_answers(user["uid"])
    # 允许空答案：未作答的题视为空答案（0 分），不再强制要求每题都有记录

    total = cfg["total_score"]
    # C-1 纵深防御：逐题按满分封顶后汇总，历史脏数据 / 判分回归都不能刷分
    obtained = _exam_total(cfg, answers)
    passed = obtained >= total * 0.6
    if passed:
        err = _apply_exam_pass(user["uid"])
        if err:
            return _error_response(err, ERROR_STATUS.get(err, 400))

    attempts = exam_db.increment_attempts(user["uid"])
    return {
        "success": True,
        "total_score": total,
        "obtained_score": obtained,
        "passed": passed,
        "attempts": attempts,
        "can_answer": exam_db.can_answer(user["uid"]),
        **_profile_status_fields(exam_db.get_profile(user["uid"]) or {}),
    }


@router.post("/api/exam/review")
def exam_review(user: dict | None = Depends(get_current_user)):
    """申请重审答题卡：向所有管理员推送定向消息并发送邮件。

    防连点（H-7）：先用数据库原子占位，再发送消息 / 邮件；本答卷周期只允许
    申请一次，交卷进入下一周期后可再次申请。重做（/api/exam/reset）不清除标记。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    profile = exam_db.get_profile(user["uid"]) or {}
    err = _verification_error(profile)
    if err:
        return _error_response(err, ERROR_STATUS.get(err, 403))
    cfg = _load_exam()
    if cfg is None:
        return _error_response("exam_config_error", 500)
    answers = exam_db.get_answers(user["uid"])
    if not answers:
        return _error_response("exam_answers_not_found", 404)
    obtained = _exam_total(cfg, answers)
    target = user_db.get_user(uid=user["uid"])
    if target is None:
        return _error_response("user_not_found", 404)
    # 原子「检查 + 置位」必须放在发消息 / 邮件之前（H-7）
    if not exam_db.try_claim_review(user["uid"]):
        return _error_response("exam_review_already_requested", 400)

    admins = [u for u in user_db.list_users() if (u.get("permission") or 0) >= 3]
    title = "答题卡重审申请"
    title_en = "Answer Sheet Review Request"
    content = (
        f"用户 {target['username']}（UID {user['uid']}）申请重审答题卡。\n"
        f"游戏名称：{profile.get('player_name', '')}\n"
        f"当前得分：{obtained} / {cfg['total_score']}\n"
        f"请管理员前往「考试管理」查看该用户的答题卡。"
    )
    content_en = (
        f"User {target['username']} (UID {user['uid']}) has requested a review of their answer sheet.\n"
        f"Game name: {profile.get('player_name', '')}\n"
        f"Current score: {obtained} / {cfg['total_score']}\n"
        f"Please open Exam Management to review this user's answer sheet."
    )
    sent = 0
    for admin in admins:
        try:
            message_db.create_message(
                title,
                content,
                user["uid"],
                scope="user",
                target_uid=admin["uid"],
                title_en=title_en,
                content_en=content_en,
            )
            sent += 1
        except Exception as exc:  # noqa: BLE001 - 单个管理员通知失败不影响其他管理员
            print(f"[exam-review] 发送重审消息失败 admin={admin.get('uid')}: {exc}", flush=True)
            continue
        _send_email(
            admin["email"],
            f"[望海服务器] 答题卡重审申请 - {target['username']}",
            content,
            "zh",
        )
    return {"success": True, "notified": sent}


@router.get("/api/exam/get_ip")
def exam_get_ip(user: dict | None = Depends(get_current_user)):
    if user is None:
        return _error_response("unauthorized", 401)
    profile = exam_db.get_profile(user["uid"]) or {}
    if bool(profile.get("passed")):
        return { "ip": f"{_config().get("server", {}).get("host", "")}:{_config().get("server", {}).get("port", "")}"}
    else:
        return _error_response("permission_denied", 403)


@router.get("/api/admin/exam/candidates")
def admin_exam_candidates(
    page: int = 1,
    page_size: int = 10,
    q: str = "",
    user: dict | None = Depends(get_current_user),
):
    """考试管理：有答卷的考生列表（分页 + 关键词搜索）。

    q 为空 / 空白不过滤；否则按 username / player_name 大小写不敏感子串匹配，
    q 为纯数字时额外按 uid 精确匹配。分页在过滤后的集合上做，total 为过滤后总数。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    if (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    uids = exam_db.list_answered_uids()
    q = (q or "").strip()
    if q:
        q_lower = q.lower()
        q_uid = int(q) if (q.isascii() and q.isdigit()) else None
        matched: list[int] = []
        for uid in uids:
            u = user_db.get_user(uid=uid)
            if u is None:
                continue
            prof = exam_db.get_profile(uid) or {}
            player_name = prof.get("player_name") or ""
            if (
                q_lower in (u.get("username") or "").lower()
                or q_lower in player_name.lower()
                or (q_uid is not None and uid == q_uid)
            ):
                matched.append(uid)
        uids = matched
    total = len(uids)
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    items = uids[(page - 1) * page_size : page * page_size]
    result = []
    for uid in items:
        u = user_db.get_user(uid=uid)
        if u is None:
            continue
        prof = exam_db.get_profile(uid) or {}
        result.append({
            "uid": uid,
            "username": u["username"],
            "avatar": u.get("avatar"),
            "player_name": prof.get("player_name") or "",
            "attempts": int(prof.get("attempts", 0)),
            "passed": bool(prof.get("passed")),
            "answered_count": len(exam_db.get_answers(uid)),
        })
    return {"total": total, "page": page, "page_size": page_size, "candidates": result}


# ---------------------------------------------------------------------------
# 管理端：账号复核（H-9）
# ---------------------------------------------------------------------------

@router.get("/api/admin/exam/verifications")
def admin_exam_verifications(
    page: int = 1,
    page_size: int = 20,
    user: dict | None = Depends(get_current_user),
):
    """考试管理：列出待复核 / 已拒绝的游戏账号（H-9）。"""
    if user is None:
        return _error_response("unauthorized", 401)
    if (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    rows = exam_db.list_verifications(("pending", "rejected"))
    total = len(rows)
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    items = rows[(page - 1) * page_size : page * page_size]
    result = []
    for prof in items:
        uid = int(prof["uid"])
        target = user_db.get_user(uid=uid)
        if target is None:
            continue
        result.append({
            "uid": uid,
            "username": target.get("username") or "",
            "player_name": prof.get("player_name") or "",
            "is_premium": prof.get("is_premium") or "",
            "verify_status": prof.get("verify_status") or "",
            "verify_note": prof.get("verify_note") or "",
            "verified_at": prof.get("verified_at") or "",
            # 台账没有单独的提交时间字段：用户提交复核时会刷新 updated_at
            "submitted_at": prof.get("updated_at") or "",
            "attempts": int(prof.get("attempts", 0)),
            "passed": bool(prof.get("passed")),
        })
    return {"total": total, "page": page, "page_size": page_size, "verifications": result}


@router.post("/api/admin/exam/verifications/{uid}")
def admin_exam_verification(
    uid: int,
    payload: dict = Body(...),
    user: dict | None = Depends(get_current_user),
):
    """考试管理：通过 / 拒绝某考生的游戏账号复核（仅 permission >= 3）。"""
    if user is None:
        return _error_response("unauthorized", 401)
    if (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    action = str(payload.get("action") or "").strip()
    if action not in ("approve", "reject"):
        return _error_response("exam_verification_invalid", 400)
    note_raw = payload.get("note")
    if note_raw is not None and not isinstance(note_raw, str):
        return _error_response("exam_verification_invalid", 400)
    note = (note_raw or "").strip()[:500]
    profile = exam_db.get_profile(uid)
    if profile is None or str(profile.get("verify_status") or "") not in ("pending", "rejected"):
        return _error_response("exam_verification_not_found", 404)
    target = user_db.get_user(uid=uid)
    if target is None:
        return _error_response("exam_verification_not_found", 404)
    approved = action == "approve"
    status = "approved" if approved else "rejected"
    if not exam_db.set_verification(uid, status, note):
        return _error_response("exam_verification_not_found", 404)
    # 通知考生（消息盒子定向消息 + 邮件）；失败不影响复核结果
    _notify_user_verification(uid, approved, note, user["uid"])
    return {"success": True, "verify_status": status}


@router.get("/api/admin/exam/config")
def admin_exam_config(user: dict | None = Depends(get_current_user)):
    """试卷管理：管理员获取完整试卷配置（含标准答案，用于在线编辑）。"""
    if user is None:
        return _error_response("unauthorized", 401)
    if (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    cfg = _load_exam()
    if cfg is None:
        return _error_response("exam_config_error", 500)
    return cfg


@router.put("/api/admin/exam/config")
def admin_save_exam_config(payload: dict = Body(...), user: dict | None = Depends(get_current_user)):
    """试卷管理：管理员保存试卷配置（校验通过后写回 exam.yml，即时生效）。"""
    if user is None:
        return _error_response("unauthorized", 401)
    if (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    try:
        validated = save_exam_config(payload)
    except ExamConfigError as exc:
        print(f"[exam-config] 保存失败: {exc}", flush=True)
        return _error_response("exam_config_invalid", 400)
    return {"success": True, "config": validated}


@router.get("/api/admin/exam/answers/{uid}")
def admin_exam_answers(uid: int, user: dict | None = Depends(get_current_user)):
    """查看某考生答题卡（题目 + 答案 + 得分）。"""
    if user is None:
        return _error_response("unauthorized", 401)
    if (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    cfg = _load_exam()
    if cfg is None:
        return _error_response("exam_config_error", 500)
    answers = exam_db.get_answers(uid)
    if not answers:
        return _error_response("exam_answers_not_found", 404)
    profile = exam_db.get_profile(uid) or {}
    effective = _effective_scores(cfg, answers)
    obtained = sum(effective.values())
    total = int(cfg["total_score"])
    per = {}
    for qid, q in cfg["questions"].items():
        rec = answers.get(qid)
        subjective = _is_subjective_question(q)
        effective_here = effective.get(qid, 0)
        # 主观题单题上限 = 总分 - 其它题已得分；保证所有题合计不超过总分。
        max_score = max(0, total - (obtained - effective_here))
        per[qid] = {
            "question": _exam_question_public(qid, q),
            "answer": rec.get("answer") if rec else None,
            "attachment": (rec.get("attachment") or []) if rec else [],
            "obtained_score": effective_here,
            "answered": rec is not None,
            # 复核改分规则（仅 type=subjective 可改；未作答不能改）
            "subjective": subjective,
            "gradable": subjective and _answer_present(rec),
            "max_score": max_score if subjective else int(q.get("score", 0) or 0),
        }
    return {
        "uid": uid,
        "profile": profile,
        "answers": per,
        "total_score": total,
        "obtained_score": obtained,
    }


@router.post("/api/admin/exam/score")
def admin_exam_score(payload: dict = Body(...), user: dict | None = Depends(get_current_user)):
    """管理员给主观题（type=subjective）人工改分。

    规则（用户确认）：
    - 客观题（含选择、填空等）由系统判分，**不允许人工改分**；
    - 主观题只有已作答（文字答案非空或带附件）才允许改分；
    - 主观题分数范围 0 ~ (总分 - 其它题已得分)，多道主观题合计不超过总分。

    改分后若总分跌破及格线：撤销 passed、permission 2→1、移出白名单（H-2）。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    if (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    try:
        uid = int(payload.get("uid"))
        question_id = int(payload.get("question_id"))
    except (TypeError, ValueError):
        return _error_response("exam_score_invalid", 400)
    score = payload.get("score")
    if not isinstance(score, (int, float)) or isinstance(score, bool) or score < 0:
        return _error_response("exam_score_invalid", 400)
    cfg = _load_exam()
    if cfg is None:
        return _error_response("exam_config_error", 500)
    q = cfg["questions"].get(question_id)
    if q is None:
        return _error_response("exam_question_not_found", 404)
    # 只有 type=subjective 可人工改分；subjective 标记的选择/填空仍按客观题锁定。
    if not _is_subjective_question(q):
        return _error_response("exam_objective_locked", 403)
    record = exam_db.get_answer(uid, question_id)
    if record is None:
        return _error_response("exam_answers_not_found", 404)
    if not _answer_present(record):
        return _error_response("exam_answer_required", 400)

    records = exam_db.get_answers(uid)
    effective = _effective_scores(cfg, records)
    total_obtained = sum(effective.values())
    # 单题上限 = 总分 - 其它题已得分（保证所有题合计不超过总分）
    max_score = max(0, int(cfg["total_score"]) - (total_obtained - effective.get(question_id, 0)))
    if int(score) > max_score:
        return _error_response("exam_score_out_of_range", 400)

    exam_db.set_score(uid, question_id, int(score))
    # 改分后重新汇总总分并判定及格状态（达标且未通过则应用及格处理）
    records = exam_db.get_answers(uid)
    obtained_total = _exam_total(cfg, records)
    passed_now = obtained_total >= cfg["total_score"] * 0.6
    passed_flag = bool((exam_db.get_profile(uid) or {}).get("passed"))
    revoked: dict = {"revoked": False}
    if passed_now and not passed_flag:
        err = _apply_exam_pass(uid)
        if err:
            return _error_response(err, ERROR_STATUS.get(err, 400))
        # 复审通过：通知考生（消息盒子定向消息 + 邮件）
        _notify_exam_passed(uid, user["uid"])
    elif not passed_now and passed_flag:
        # 改分跌破及格线：回收考试授权（H-2）
        revoked = _revoke_exam_pass(uid)
    return {
        "success": True,
        "obtained_score": int(score),
        "total_obtained_score": obtained_total,
        "max_score": max_score,
        "passed": passed_now,
        "revoked": revoked,
    }


@router.delete("/api/admin/exam/answers/{uid}")
def admin_exam_delete_answers(uid: int, user: dict | None = Depends(get_current_user)):
    """删除某考生答卷（重置：清空答题记录、次数与及格标记，允许重新作答）。

    与改分未达标一致：若该考生此前已通过，同时回收 passed / permission / 白名单，
    并级联删除其考试附件（H-2 / M-13）。
    """
    if user is None:
        return _error_response("unauthorized", 401)
    if (user.get("permission") or 0) < 3:
        return _error_response("permission_denied", 403)
    profile = exam_db.get_profile(uid) or {}
    revoked = _revoke_exam_pass(uid) if bool(profile.get("passed")) else {"revoked": False}
    exam_db.reset_candidate(uid)
    removed = _delete_exam_attachments(uid)
    return {"success": True, "revoked": revoked, "attachments_deleted": removed}
