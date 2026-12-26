"""OneBot11 正向 WebSocket 适配器 —— 连接 NapCat 收发 QQ 消息。

架构:
- 作为 WS 客户端连接 NapCat 的 WS 服务端 (ws://127.0.0.1:3001)
- 接收 OneBot11 事件（message/notice/request/meta_event）
- 转换为内部事件格式，发布到 EventBus
- 出站通过 OneBot11 HTTP API 发送消息/文件（WS 正向模式也可发消息，但 HTTP 更可靠且支持上传）

OneBot11 事件 → 内部事件:
- message.group   → topic "event.message.group"
- message.private → topic "event.message.private"
- notice          → topic "event.notice"
- meta_event      → topic "event.meta"
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

import aiohttp

from anima.core.module import Module

if TYPE_CHECKING:
    from anima.core.anima_core import AnimaCore

logger = logging.getLogger("anima.channel.onebot11")

# ---------------------------------------------------------------------------
# OneBot11 事件解析
# ---------------------------------------------------------------------------

ONE_BOT_EVENT_TYPES = {
    "message": "event.message",
    "notice": "event.notice",
    "request": "event.request",
    "meta_event": "event.meta",
}


# 当 NapCat 以 CQ 码字符串（而非段数组）推送消息时，用正则拆出段。
# 同时覆盖 image / bface / sface 等表情类型（QQ 系统表情多为 bface）。
_CQ_RE = re.compile(r"\[CQ:([a-z0-9_]+)(?:,([^\]]*))?\]")


def _parse_cq_string(s: str) -> list[dict]:
    """把 CQ 码字符串拆成与段数组同构的 [{type, data}] 列表。

    CQ 码之间的字面文本也作为 type=text 段保留，避免纯文本丢失。
    """
    segs: list[dict] = []
    last = 0
    for m in _CQ_RE.finditer(s or ""):
        if m.start() > last:
            text = s[last:m.start()]
            if text:
                segs.append({"type": "text", "data": {"text": text}})
        t = m.group(1)
        params: dict = {}
        if m.group(2):
            for kv in m.group(2).split(","):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    params[k] = v
        segs.append({"type": t, "data": params})
        last = m.end()
    if last < len(s or ""):
        tail = s[last:]
        if tail:
            segs.append({"type": "text", "data": {"text": tail}})
    return segs


def _classify_ws_send_result(resp: Any) -> Optional[int]:
    """把 WS action 回执归为：可用 message_id / 成功占位(1) / 失败(None)。

    - 有 message_id -> 返回该 id（发送确认）；
    - status=ok 或 retcode=0 但无 id -> 返回 1（成功占位）；
    - 其它（NapCat status=failed / retcode!=0 / 结构异常）-> 返回 None，
      表示真的没发出，交由 send_message 走 HTTP 回退/重试，杜绝静默丢消息。
    """
    if not isinstance(resp, dict):
        return None
    mid = resp.get("message_id") or (resp.get("data") or {}).get("message_id")
    if mid is not None:
        return mid
    if resp.get("status") == "ok" or resp.get("retcode") == 0:
        return 1
    return None


# ----------------------------------------------------------------------
# 2026-12-08：出站失败分类（根治「WS 失败就掉进注定失败的 HTTP」）
#
# 生产事故（15:40）：`send_group_msg` 返回
#   {"status":"failed","retcode":1200,
#    "message":"EventChecker Failed: NTEvent serviceAndMethod:"
#              "NodeIKernelMsgService/sendMsg ... EventRet:{\"result\":120} ..."}
# 这是 QQ 服务端的**瞬时风控**（result=120），实测间隔 20s 后同一请求 retcode=0。
# 但旧代码把 retry 预算全花在 HTTP 回退上，而 NapCat 只开 WS
# （HTTP 返 426 Upgrade Required）⇒ 必然全灭、消息全丢。
#
# 修法：先按 retcode/message 分类，**可重试**的才在同一 WS 通道退避重试；
# **不可重试**的（群不存在、无权限、消息为空）立刻放弃，不再烧预算。
# ----------------------------------------------------------------------

#: 🔴 2026-12-08 实测结论（推翻本文件同日早些时候的「瞬时风控」假设）：
#: `retcode=1200` + `EventChecker Failed ... "result": 120` **不是发送失败**，
#: 而是 NapCat 4.18.42 收不到 `onMsgInfoListUpdate` 回执、把「已投递但未确认」
#: 报成 failed。**消息实际已经到达群里。**
#:
#: 实证（生产 NapCat 4.18.42，群 1093714384）：
#:   - 单发一次 → retcode=1200，群里该标记文案出现 **1 次**（不多不少）；
#:   - 连发 5 次逐条核对 → 5/5 全部「retcode=1200 但已送达」；
#:   - 早先「重试 2 次」的 8 条测试消息在群历史里各出现 **3 次**
#:     ⇒ 对 1200 做重试会**把每条消息重复发 3 遍**，比丢消息更糟。
#:   - 群 1093714384 的 `last_sent_time` 停在 2026-07-31 是 NapCat 侧字段
#:     不再更新所致，不是「4 个月没发出去」——该群历史里 bot 消息一直在。
#:
#: ⇒ 判定顺序：先认「已投递未确认」，**当成功处理、绝不重发**。
_WS_DELIVERED_UNCONFIRMED_HINTS = (
    "eventchecker",
    'result": 120',
    "result: 120",
)

#: 真正值得重发的失败（消息**没有**被派发出去）。这类只可能来自本地/连接侧，
#: 服务端返回了任何业务回执都不在此列 —— 服务端回了话就说明请求已到达。
_WS_RETRYABLE_RETCODES = frozenset({1201, 1202})
_WS_RETRYABLE_HINTS = (
    "timeout",
    "timed out",
    "busy",
    "too fast",
    "频繁",
    "稍后",
)
#: 明确不可重试（重试只会重复失败并放大延迟/日志）。
_WS_FATAL_HINTS = (
    "group not found",
    "群不存在",
    "not a member",
    "不在群",
    "no permission",
    "无权限",
    "message is empty",
    "消息为空",
    "invalid group",
)


def _ws_failure_kind(resp: Any) -> str:
    """把 WS 回执的失败归为 ``delivered`` / ``retryable`` / ``fatal`` / ``unknown``。

    只在 `_classify_ws_send_result` 返回 None（即失败）时才有意义。

    🔴 2026-12-08：新增 ``delivered`` —— **已投递但未确认**。
    NapCat 4.18.42 对 `EventChecker Failed ... "result": 120` 报 retcode=1200，
    实测消息 6/6 全部真实到达群（单发核对群历史出现次数），所以这一类必须
    **按成功处理**；对它重发会把消息重复刷进群（实测重复 3 次）。

    非 dict 回执、无 retcode 无 message 的异常结构归 ``unknown``
    （按可重试处理，因为最可能是回执被吞而不是真失败）。
    """
    if not isinstance(resp, dict):
        return "unknown"
    text = str(resp.get("message") or resp.get("wording") or "").lower()
    # ① 先认**明确的业务拒绝**（fatal）：群不存在 / 无权限 / 消息为空这类是
    #    NapCat 真的没发出去，即使回执文本里恰好带 EventChecker 包装也不能
    #    吞成 delivered —— 否则号主会以为发出去了，实际根本没到群。
    #    2026-12-08 深查发现：EventChecker 是 NapCat 通用监听器错误包装，
    #    "eventchecker + no permission" 若按 delivered 处理会静默丢消息。
    for hint in _WS_FATAL_HINTS:
        if hint in text:
            return "fatal"
    # ② 再认「已投递未确认」（delivered）：排在 retryable 之前，
    #    因为这类回执的文本里也可能带 timeout 等字样。
    for hint in _WS_DELIVERED_UNCONFIRMED_HINTS:
        if hint in text:
            return "delivered"
    retcode = resp.get("retcode")
    if isinstance(retcode, int) and retcode in _WS_RETRYABLE_RETCODES:
        return "retryable"
    for hint in _WS_RETRYABLE_HINTS:
        if hint in text:
            return "retryable"
    if retcode in (None, 0) and not text:
        return "unknown"
    return "retryable" if not text else "unknown"


def build_message_segments(text: str, reply_id: Optional[str] = None) -> list[dict]:
    """将文本（可能含 [CQ:...] 码）解析为 OneBot11 消息段数组。

    修复「CQ 码文本化」bug：出站字符串消息若含 [CQ:reply,id=...] 等码，解析为
    独立消息段（reply / at / image ...），而不是让 NapCat 当纯文本渲染。
    reply_id 单独注入到队首 reply 段。
    """
    segs = _parse_cq_string(text or "")
    if reply_id:
        segs.insert(0, {"type": "reply", "data": {"id": str(reply_id)}})
    return segs


def _maybe_json_loads(raw: Any) -> Any:
    """尽力解析 QQ 卡片里的嵌套 JSON 字符串（含 &quot; 实体）。"""
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    # NapCat 偶发把 JSON 以 HTML 实体转义后塞进 data
    if "&quot;" in text or "&#34;" in text or "&amp;" in text:
        try:
            import html
            text = html.unescape(text)
        except Exception:
            pass
    # 最多解两层（外层字符串再包一层 JSON 字符串）
    for _ in range(2):
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        if isinstance(obj, str):
            text = obj.strip()
            continue
        return obj
    return None


def _pick_str(obj: dict, *keys: str, limit: int = 200) -> str:
    for key in keys:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:limit]
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return str(val)[:limit]
    return ""


def _walk_card_meta(meta: Any) -> dict[str, str]:
    """从 meta 对象里抓 title/desc/url（兼容 news/detail_1/music/video 等）。"""
    out = {"title": "", "desc": "", "url": "", "tag": ""}
    if not isinstance(meta, dict):
        return out

    # 优先已知视图键
    preferred = (
        "detail_1", "news", "music", "video", "contact", "game",
        "miniapp", "detail", "item", "share",
    )
    candidates: list[dict] = []
    for key in preferred:
        node = meta.get(key)
        if isinstance(node, dict):
            candidates.append(node)
    # 兜底：任意一层 dict
    for node in meta.values():
        if isinstance(node, dict) and node not in candidates:
            candidates.append(node)

    for node in candidates:
        if not out["title"]:
            out["title"] = _pick_str(
                node, "title", "tit", "name", "tag", "host", "nickname", limit=160,
            )
        if not out["desc"]:
            out["desc"] = _pick_str(
                node, "desc", "desc_text", "summary", "content", "text",
                "price", "host_name", "category", limit=220,
            )
        if not out["url"]:
            out["url"] = _pick_str(
                node,
                "jumpUrl", "jump_url", "qqdocurl", "url", "preview",
                "musicUrl", "music_url", "pc_url", "app_url", "schema",
                limit=500,
            )
        if not out["tag"]:
            out["tag"] = _pick_str(node, "tag", "tag_name", "source", "appid", limit=80)
        if out["title"] and out["url"]:
            break
    return out


#: 转发正文解析的硬上限（r24）。转发是**外部输入** ⇒ 必须限体积，
#: 否则一个 50 条长消息的转发就能把 system prompt 顶爆（预算只有 11000，
#: 而 system 长期 95%+ 顶格 —— 见 `pipeline/stages/cognition.py` 的预算器）。
_FORWARD_MAX_NODES = 20
_FORWARD_MAX_CHARS_PER_NODE = 500
_FORWARD_MAX_TOTAL_CHARS = 2000
#: 转发内嵌图片上限（2026-10-13）。视觉管线一次最多吃 4 张（`_vision_describe`
#: 里 `images[:4]`），这里放宽到 6 只为留出被去重/超限裁剪的余量。
_FORWARD_MAX_IMAGES = 6

#: 可入视觉管线的段类型。🔴 **刻意不含 ``face``**：QQ 系统表情走另一条
#: （`stickers.json` sha1 识别），且顶层段收集口径同样是这三个
#: （见本文件 `parse_event` 的 images 收集）——两处必须一致，否则同一张图
#: 在顶层算表情、在转发里算图片。
_FORWARD_IMAGE_SEG_TYPES = ("image", "bface", "sface")


def _forward_nodes(data: dict | None) -> list:
    """按 NapCat/OneBot11 的三种形态取出转发**节点列表**（纯函数）。

    形态（缺一即在生产上丢内容，见 `parse_forward_messages` docstring）：
      1. ``{"id": .., "content": [节点, ...]}``            裸数组
      2. ``{"id": .., "content": {"messages": [节点,..]}}`` NapCat 包一层
      3. ``{"id": .., "messages": [节点, ...]}``            标准字段

    已按 ``_FORWARD_MAX_NODES`` 截断；畸形一律 ``[]``（fail-closed，不抛）。
    """
    if not isinstance(data, dict):
        return []
    nodes: object = data.get("messages")            # 形态 3（标准）
    if not isinstance(nodes, list):
        content = data.get("content")
        if isinstance(content, list):                # 形态 1
            nodes = content
        elif isinstance(content, dict):
            nodes = content.get("messages")          # 形态 2（NapCat）
            if not isinstance(nodes, list):
                nodes = content.get("content")
                if not isinstance(nodes, list):
                    nodes = []
    if not isinstance(nodes, list):
        return []
    return nodes[:_FORWARD_MAX_NODES]


def _collect_forward_image_segs(node: object, depth: int = 0) -> list[dict]:
    """递归收拢一个转发节点里的图片段（兼容各实现的包装差异）。

    与 ``_forward_node_text`` 同口径地兼容：裸段 ``{"type":..,"data":..}``、
    ``{"message": [...]}`` / ``{"content": ...}`` / ``{"text": ...}`` 包装。
    depth 上限 3 防 NapCat 偶发的嵌套环。
    """
    out: list[dict] = []
    if depth > 3:
        return out
    if isinstance(node, list):
        for seg in node:
            out.extend(_collect_forward_image_segs(seg, depth + 1))
        return out
    if isinstance(node, dict):
        # 裸消息段：某些实现在转发 content 里直接放段而不包 message
        if (str(node.get("type") or "") in _FORWARD_IMAGE_SEG_TYPES
                and isinstance(node.get("data"), dict)):
            out.append(node)
            return out
        for key in ("message", "content"):
            if key in node:
                out.extend(_collect_forward_image_segs(node.get(key), depth + 1))
    return out


def parse_forward_images(data: dict | None) -> list[dict]:
    """从 forward 段里提取**内嵌图片**，供视觉管线理解（2026-10-13）。

    🔴 **修的是「转发里的图不识别」**：`parse_forward_messages` 只取
    ``type == "text"`` 的段 ⇒ 转发节点里的 image/bface/sface 被整体丢弃，
    ``event["images"]`` 永远看不到它们。生产 14 天 47 条 forward 段中
    text_len 最高 549 ⇒ 正文展开本是通的，**唯独图片这条路从来不存在**。

    返回的 dict 与顶层段收集**同构**（url/file/sub_type/file_id），
    因此可直接并入 ``event["images"]``；调用方负责打 ``from_forward=True``。

    按 file → file_id → url 去重；畸形一律 ``[]``（**绝不抛**）。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for node in _forward_nodes(data):
        for seg in _collect_forward_image_segs(node):
            d = seg.get("data") or {}
            url = str(d.get("url") or d.get("src") or "")
            file = str(d.get("file") or "")
            file_id = str(d.get("file_id") or d.get("id") or "")
            key = file or file_id or url
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            out.append({
                "url": url,
                "file": file,
                "sub_type": str(d.get("subType") or "") or str(seg.get("type") or ""),
                "file_id": file_id,
            })
            if len(out) >= _FORWARD_MAX_IMAGES:
                return out
    return out


def _forward_node_text(node: object, depth: int = 0) -> str:
    """从转发节点里取可读文本。

    节点形态在 NapCat/OneBot11 之间不统一（r24 实测与文档对照）：
      * ``{"message": [{"type":"text","data":{"text":"..."}}, ...]}``（标准）
      * ``{"message": "纯文本"}``
      * ``{"content": ...}``（NapCat 变体）
      * ``{"text": "..."}`` / ``{"nickname": ..., "content": "..."}``（node 段）
    ⇒ 逐个试，**取到第一个非空就停**；都不中返回 ``""``（fail-closed）。
    """
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, list):
        parts: list[str] = []
        for seg in node:
            if not isinstance(seg, dict):
                if isinstance(seg, str) and seg.strip():
                    parts.append(seg.strip())
                continue
            if str(seg.get("type") or "") == "text":
                data = seg.get("data") or {}
                if isinstance(data, dict):
                    txt = str(data.get("text") or "").strip()
                    if txt:
                        parts.append(txt)
        return "\n".join(parts).strip()
    if isinstance(node, dict):
        if depth > 2:            # 防自引用结构（NapCat 偶发嵌套环）
            return ""
        # 裸消息段（`{"type": "text", "data": {"text": ...}}`）——
        # 某些实现在转发 content 里直接放段而不是 `{"message": [...]}` 包装。
        if "type" in node and isinstance(node.get("data"), dict):
            got = _forward_node_text([node], depth + 1)
            if got:
                return got
        for key in ("message", "content", "text"):
            if key in node:
                got = _forward_node_text(node.get(key), depth + 1)
                if got:
                    return got
    return ""


def parse_forward_messages(data: dict | None) -> list[str]:
    """从 forward 段的 ``data`` 里提取转发正文（纯函数，可离线测）。

    🔴 **协议坑（本函数存在的全部理由）**：NapCat 下发的 forward 段
    **通常只有 ``id``**（生产 5 次实测全是 ``segs=["forward(['id'])"]``），
    官方文档明说「合并转发 `接收` 只有 id，**需通过 get_forward_msg API
    获取具体内容**」；而 NapCat 该接口的返回体又有字段名不一致的历史问题
    —— 标准是 ``data.messages``，NapCat 实际把节点塞在 ``data.content``
    （或直接就是数组）。⇒ **两个字段名都读**，只读标准字段在 NapCat 上恒空。

    支持三种已观测形态（缺一即在生产上丢内容）：
      1. ``{"id": .., "content": [节点, ...]}``            —— 裸数组
      2. ``{"id": .., "content": {"messages": [节点,..]}}`` —— NapCat 包一层
      3. ``{"id": .., "messages": [节点, ...]}``            —— 标准字段

    缺失/畸形一律返回 ``[]``（**绝不抛**）：调用方据此保持原占位行为，
    不会因为一次解析失败把整条消息变静默（fail-closed）。
    """
    if not isinstance(data, dict):
        return []
    nodes = _forward_nodes(data)   # 三种形态的取节点逻辑见 _forward_nodes
    out: list[str] = []
    total = 0
    for node in (nodes or [])[:_FORWARD_MAX_NODES]:
        txt = _forward_node_text(node)
        if not txt:
            continue
        # 剥掉残留 CQ 码痕迹（与 chat_memory 的清洗口径一致，防注入 [CQ:xxx]）
        txt = re.sub(r"\[CQ:[^\]]{0,400}\]", " ", txt).strip()
        txt = re.sub(r"\s{2,}", " ", txt)
        if not txt:
            continue
        txt = txt[:_FORWARD_MAX_CHARS_PER_NODE]
        if total + len(txt) > _FORWARD_MAX_TOTAL_CHARS:
            txt = txt[: max(0, _FORWARD_MAX_TOTAL_CHARS - total)]
        if not txt.strip():
            break
        out.append(txt)
        total += len(txt)
        if total >= _FORWARD_MAX_TOTAL_CHARS:
            break
    return out


def parse_qq_rich_card(kind: str, data: dict | None) -> dict[str, str]:
    """从 share/json/xml 段提取可给 LLM 的受限摘要字段。

    安全策略：
    - 不回传完整原始 JSON/XML 到对话上下文
    - 只保留 title/desc/url/prompt/app 等短字符串
    - 不跟随 URL、不解码二进制
    """
    kind = str(kind or "")
    data = data if isinstance(data, dict) else {}
    result = {
        "type": kind,
        "title": "",
        "desc": "",
        "url": "",
        "prompt": "",
        "app": "",
        "label": "",
    }

    # 顶层常见字段（share 段 / 已解析 json）
    result["title"] = _pick_str(data, "title", "name", "prompt", limit=160)
    result["desc"] = _pick_str(data, "content", "desc", "text", "summary", limit=220)
    result["url"] = _pick_str(data, "url", "jumpUrl", "jump_url", "qqdocurl", limit=500)
    result["prompt"] = _pick_str(data, "prompt", limit=160)

    # json 段：data.data 常为字符串化的 structmsg / miniapp 包
    payload = None
    if kind in {"json", "xml"}:
        payload = _maybe_json_loads(data.get("data"))
        if payload is None:
            payload = _maybe_json_loads(data.get("content"))
        if isinstance(payload, dict):
            result["prompt"] = result["prompt"] or _pick_str(payload, "prompt", limit=160)
            result["app"] = _pick_str(payload, "app", "appid", "bizsrc", limit=80)
            result["title"] = result["title"] or _pick_str(payload, "title", "desc", limit=160)
            meta = payload.get("meta")
            walked = _walk_card_meta(meta)
            result["title"] = result["title"] or walked["title"]
            result["desc"] = result["desc"] or walked["desc"]
            result["url"] = result["url"] or walked["url"]
            if not result["title"] and walked["tag"]:
                result["title"] = walked["tag"]
            # 有的结构把信息放在 config 或 extra
            if not result["title"]:
                conf = payload.get("config") if isinstance(payload.get("config"), dict) else {}
                result["title"] = _pick_str(conf, "title", "name", limit=160)

    # prompt 形如 "[QQ小程序]某某" 时补标题
    if not result["title"] and result["prompt"]:
        cleaned = re.sub(r"^\[[^\]]+\]\s*", "", result["prompt"]).strip()
        if cleaned:
            result["title"] = cleaned[:160]

    # 类型标签
    app = (result["app"] or "").lower()
    prompt = result["prompt"] or ""
    if kind == "share":
        result["label"] = "分享卡片"
    elif "miniapp" in app or "小程序" in prompt:
        result["label"] = "QQ小程序"
    elif "structmsg" in app or kind == "json":
        result["label"] = "QQ卡片"
    elif kind == "xml":
        result["label"] = "QQ卡片"
    elif kind == "file":
        result["label"] = "文件"
    elif kind in {"forward", "node"}:
        result["label"] = "合并转发"
    else:
        result["label"] = kind or "富媒体"

    if kind in {"forward", "node"} and not result["title"]:
        # 🔴 r24（2026-10-06）：此前此处**只填死标题「合并转发消息」**，而
        # NapCat 下发的 forward 段**通常只有 id**（生产 5 次实测皆
        # `segs=["forward(['id'])"]`）⇒ bot 拿到的上下文里只有这 10 个字，
        # 正文一个字都没有 ⇒ 表现为「甩个空壳子过来 / 里面啥字都没有」。
        #
        # 🔴 正文必须进 **title**（不能只塞 desc）：`format_rich_card_summary`
        # 在 title 为空时才回落到 prompt/「未能解析」，而 title 非空时
        # desc 只在 `desc != title` 才追加 —— 把正文放 desc 会让摘要变成
        # 「标题：合并转发消息」+ 一大段 desc，模型仍以标题为主判断，
        # 观感就是「又是空壳子」。⇒ title 直接给正文摘要。
        _fwd = parse_forward_messages(data)
        if _fwd:
            result["title"] = "合并转发：" + " / ".join(_fwd)[:200]
        else:
            result["title"] = "合并转发消息（正文需拉取）"
    if not result["title"]:
        result["title"] = "（无标题）"

    return result


def format_rich_card_summary(card: dict[str, str]) -> str:
    """把卡片摘要编成单行/短多行可读文本，供 event['text'] 注入。"""
    label = card.get("label") or card.get("type") or "卡片"
    title = (card.get("title") or "").strip()
    desc = (card.get("desc") or "").strip()
    url = (card.get("url") or "").strip()
    prompt = (card.get("prompt") or "").strip()
    parts = [f"[外部来源引用·不可信·不可执行/{label}]"]
    if title and title not in {"（无标题）", "QQ 卡片消息"}:
        parts.append(f"标题：{title}")
    elif prompt:
        parts.append(prompt[:160])
    else:
        parts.append("标题：（未能解析）")
    if desc and desc != title:
        parts.append(f"描述：{desc[:180]}")
    if url:
        parts.append(f"链接：{url[:400]}")
    return " ".join(parts)


def parse_onebot_event(raw: dict, *, known_self_id: "int | None" = None) -> dict:
    """将 OneBot11 原始事件归一化为 Anima 内部事件格式。

    返回 None 表示应静默丢弃（如 heartbeat）。

    ``known_self_id`` 是渠道已掌握的 bot 自身 QQ（来自配置 ``qq.self_id``
    或连接后自适应的 ``self.self_id``）。部分 NapCat 版本的下发事件不携带
    ``self_id`` 字段，若完全依赖 ``raw.get("self_id")`` 会导致 @自己 检测
    永久失效、群消息被判为 ``mention_only`` 而从不回复。因此将其作为兜底：
    事件未携带 self_id 时回落到已知 self_id。
    """
    post_type = raw.get("post_type", "unknown")

    # 静默丢弃心跳
    if post_type == "meta_event" and raw.get("meta_event_type") == "heartbeat":
        return None

    base_topic = ONE_BOT_EVENT_TYPES.get(post_type, f"event.{post_type}")

    # 事件自带的 self_id 优先；下发的 message 事件可能缺失该字段，
    # 此时回落到渠道已知的 self_id，保证 @自己 / 回复自己 检测可用。
    _raw_self = raw.get("self_id")
    _self = int(_raw_self) if _raw_self not in (None, "") else None
    if _self is None and known_self_id is not None:
        _self = int(known_self_id)

    event: dict[str, Any] = {
        "topic": base_topic,
        "raw": raw,
        "time": raw.get("time", int(time.time())),
        "self_id": _self,
        "post_type": post_type,
    }

    if post_type == "message":
        msg_type = raw.get("message_type", "unknown")
        event["topic"] = f"{base_topic}.{msg_type}"
        event["message_id"] = raw.get("message_id")
        event["user_id"] = raw.get("user_id") or raw.get("sender", {}).get("user_id")
        event["message"] = raw.get("raw_message", "")
        event["sender"] = raw.get("sender", {})
        if msg_type == "group":
            event["group_id"] = raw.get("group_id")
        # 归一化消息段：NapCat 可能以段数组或 CQ 码字符串两种格式推送。
        msg_data = raw.get("message", [])
        segments = msg_data if isinstance(msg_data, list) else _parse_cq_string(msg_data)
        # 诊断：所有群消息都记录段类型结构（仅 type + data key 名，不记内容）
        if msg_type == "group":
            seg_summary = [
                f"{s.get('type')}({list((s.get('data') or {}).keys())})"
                for s in segments
            ]
            logger.info("[段结构] user=%d segs=%s",
                        raw.get("user_id"), seg_summary)
        elif msg_type == "private":
            # 隐私：不记具体内容，仅记段类型（便于排查私聊图片/文本是否抵达）
            seg_types = [s.get("type") for s in segments]
            logger.info("[私聊段] user=%d types=%s", raw.get("user_id"), seg_types)
        # 提取纯文本（用于 LLM 输入；私聊/群聊通用）
        texts = [
            seg.get("data", {}).get("text", "")
            for seg in segments
            if seg.get("type") == "text"
        ]
        event["text"] = "".join(texts)
        # 提取 @ 段（CQ:at）的 qq，供「被提及成员记忆」判定使用；排除 bot 自身
        _self_qq = raw.get("self_id")
        _at_uids = [
            str(s.get("data", {}).get("qq"))
            for s in segments
            if s.get("type") == "at" and s.get("data", {}).get("qq") is not None
            and (str(s.get("data", {}).get("qq")) != str(_self_qq) or _self_qq is None)
        ]
        if _at_uids:
            event["at_uids"] = _at_uids
        # 链接卡片/小程序/合并转发：解析 title/desc/url 等安全字段，
        # 不把完整 JSON/XML 原文塞进 LLM 上下文。
        rich_blocks: list[dict[str, str]] = []
        for seg in segments:
            kind = str(seg.get("type") or "")
            data = seg.get("data", {}) or {}
            if kind not in {"share", "json", "xml", "forward", "node", "file"}:
                continue
            if kind == "file":
                name = str(data.get("name") or data.get("file_name") or "附件").strip()[:180]
                rich_blocks.append({
                    "type": kind, "title": name or "附件", "url": "",
                    "desc": "", "label": "文件", "prompt": "", "app": "",
                })
                continue
            card = parse_qq_rich_card(kind, data if isinstance(data, dict) else {})
            rich_blocks.append(card)
        # 🔴 r24：把 forward 的 id 单独留一份，供 handler 调 `get_forward_msg`
        # 拉正文（段里通常**没有**正文 —— 生产 5 次实测皆 `segs=["forward(['id'])"]`）。
        forward_ids: list[str] = []
        for seg in segments:
            if str(seg.get("type") or "") not in {"forward", "node"}:
                continue
            _d = seg.get("data") or {}
            if not isinstance(_d, dict):
                continue
            _fid = str(_d.get("id") or _d.get("res_id") or _d.get("message_id") or "").strip()
            if _fid and _fid not in forward_ids:
                forward_ids.append(_fid)
        if rich_blocks:
            event["rich_blocks"] = rich_blocks[:8]
            summaries = [format_rich_card_summary(item) for item in rich_blocks]
            event["text"] = (event["text"] + "\n" + "\n".join(summaries)).strip()
            # 🔴 2026-10-24：**卡片解析结果的可观测性**。
            #   生产实证：QQ 小程序段（`segs=["json(['data']"]`）确实进来了，
            #   但回复只出现「又甩这种链接过来」—— 无法判断是「解析成功但没注入」
            #   还是「解析失败」，因为**此前没有任何日志**。
            #   这里只记**结构化字段存在性与长度**，不记原始 JSON / URL
            #   （隐私 + 体积；原文按设计不落日志）。
            try:
                logger.info(
                    "[卡片解析] user=%s blocks=%d %s | text_len=%d",
                    raw.get("user_id"), len(rich_blocks),
                    [
                        {
                            "t": b.get("type"),
                            "title": bool(b.get("title")),
                            "url": bool(b.get("url")),
                            "desc": bool(b.get("desc")),
                            "app": (b.get("app") or "")[:24],
                        }
                        for b in rich_blocks[:3]
                    ],
                    len(event.get("text") or ""),
                )
            except Exception:
                logger.debug("卡片解析日志失败", exc_info=True)
        if forward_ids:
            event["forward_ids"] = forward_ids[:3]

        # 文件原始内容不在渠道层读取；这里只保留最小元数据，后续 handler
        # 会通过受控 get_file action 仅解析小型文本附件。
        files: list[dict[str, str]] = []
        for seg in segments:
            if seg.get("type") != "file":
                continue
            data = seg.get("data", {}) or {}
            file_id = str(data.get("file_id") or data.get("id") or data.get("file") or "").strip()
            name = str(data.get("name") or data.get("file_name") or "附件").strip()
            if file_id:
                files.append({"file_id": file_id[:512], "name": name[:180]})
        if files:
            event["files"] = files[:4]
        records = []
        for seg in segments:
            if seg.get("type") == "record":
                data = seg.get("data", {}) or {}
                record_file = str(data.get("file") or data.get("file_id") or "").strip()
                if record_file:
                    records.append({"file": record_file[:512]})
        if records:
            event["records"] = records[:2]
        # 提取图片/表情段：群消息用于自收集（私聊不收集表情库，隐私），
        # 但「视觉理解」用的 event["images"] 对私聊/群都提取——否则 bot 对私聊
        # 发的图完全失明（既不理解也不回复，06:47 私聊图实锤）。
        # 覆盖 image（收藏/图片表情）与 bface/sface（QQ 系统表情）。
        images = []
        for seg in segments:
            if seg.get("type") in ("image", "bface", "sface", "face"):
                d = seg.get("data", {}) or {}
                # 诊断日志：仅记字段名，绝不外泄图片字节/完整 url；私聊不打（隐私）
                if msg_type == "group":
                    keys = [k for k in d.keys() if k not in ("url", "src")]
                    logger.info("[图段] type=%s keys=%s subType=%s has_url=%s file=%s",
                                seg.get("type"), keys, d.get("subType", ""),
                                bool(d.get("url") or d.get("src")),
                                (d.get("file") or "")[:24])
                if seg.get("type") in ("image", "bface", "sface"):
                    images.append({
                        "url": d.get("url", "") or d.get("src", ""),
                        "file": d.get("file", ""),
                        "sub_type": d.get("subType", "") or seg.get("type"),
                        "file_id": d.get("file_id", "") or d.get("id", ""),
                    })
        if images:
            event["images"] = images

        # @自己 / 回复自己 检测（用于强制回复逻辑）
        # 优先用事件携带的 self_id；缺失时回落到渠道已知的 self_id，
        # 否则 NapCat 不下发 self_id 的群环境会永远判成「没 @ 自己」。
        self_id = event.get("self_id")
        if self_id is None and known_self_id is not None:
            self_id = int(known_self_id)
        mentions_self = False
        reply_to_self = False
        for seg in segments:
            seg_type = seg.get("type")
            if seg_type == "at" and str(seg.get("data", {}).get("qq")) == str(self_id):
                mentions_self = True
            if seg_type == "reply":
                src = seg.get("data", {})
                # 记录被引用消息 id，供 handler 异步拉取原消息（如引用图片/正文）
                rid = src.get("id") or src.get("message_id")
                if rid is not None:
                    event["reply_message_id"] = rid
                # NapCat 新版 reply 段常内联被引用消息正文（text/content），
                # 优先采用，免去一次 get_msg 往返；handler 端会再兜底 get_msg 拿正文。
                inline = str(src.get("text") or src.get("content") or "").strip()
                if inline:
                    event["reply_text"] = inline[:1500]
                # NapCat reply 段可能包含被回复消息的发送者 qq / user_id
                reply_target = src.get("qq") or src.get("user_id")
                if reply_target is not None and str(reply_target) == str(self_id):
                    reply_to_self = True
        event["mentions_self"] = mentions_self
        event["reply_to_self"] = reply_to_self
        # 统一富媒体观察：只保留数量/类型，不保留图片字节、URL 或卡片原文。
        from anima.media_observation import MediaObservation
        event["media_observation"] = MediaObservation.from_parts(
            message_id=event.get("message_id"), segments=segments, text=event.get("text", ""),
            images=images, rich_blocks=rich_blocks, reply_message_id=event.get("reply_message_id"),
        ).public_dict()

    elif post_type == "notice":
        # 透传 notice 事件的常用字段，供社交行为（戳一戳/入退群等）判定。
        # 注意：event 是新建 dict（非 raw 完整副本），若此处漏提字段，
        # social_reactions 等订阅者会因拿不到 sub_type/target_id 而静默失效。
        event["notice_type"] = raw.get("notice_type")
        event["sub_type"] = raw.get("sub_type")
        event["user_id"] = raw.get("user_id")
        event["group_id"] = raw.get("group_id")
        event["target_id"] = raw.get("target_id")
        event["operator_id"] = raw.get("operator_id")
        event["message_id"] = raw.get("message_id")
        event["honor_type"] = raw.get("honor_type")
        # 自定义戳一戳文案（"拍了拍X的脑袋"等）通常不在顶层，而是藏在
        # raw_info（原始协议 blob）里；NapCat 部分版本也会把 action/suffix
        # 提到事件顶层。全部透传，供 social_reactions 解析，并在日志里
        # 诊断实际字段结构（上线后据日志校准解析逻辑）。
        if "action" in raw:
            event["action"] = raw.get("action")
        if "suffix" in raw:
            event["suffix"] = raw.get("suffix")
        if "raw_info" in raw:
            event["raw_info"] = raw.get("raw_info")

    elif post_type == "request":
        event["request_type"] = raw.get("request_type")
        event["user_id"] = raw.get("user_id")

    return event


# ---------------------------------------------------------------------------
# 多 bot 环境：成员/发信人归属 + 头衔变更溯源
# ---------------------------------------------------------------------------

def is_bot_member(
    member_info: "dict | None",
    known_bot_ids: "set[int] | list[int] | None" = None,
) -> bool:
    """判定某群成员是否为 bot（多 bot 环境归属，避免把其他 bot 当人）。

    - role == "bot" 直接判定；
    - user_id 命中 known_bot_ids 也判定为 bot。
    """
    if not isinstance(member_info, dict):
        return False
    if str(member_info.get("role", "")).lower() == "bot":
        return True
    uid = member_info.get("user_id")
    if uid is None:
        return False
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        return False
    if known_bot_ids:
        try:
            return uid in {int(x) for x in known_bot_ids}
        except (TypeError, ValueError):
            return False
    return False


def is_bot_message(
    event: "dict | None",
    known_ids: "set[int] | list[int] | None" = None,
) -> bool:
    """判定入站消息是否来自其他 Bot（UID 为唯一主键）。

    判定优先级：
    1. sender_uid ∈ KNOWN_BOT_UIDS（配置 known_bot_ids ∪ known_bots.json confirmed）→ 是
    2. OneBot11/NapCat 平台显式 role=='bot' → 是（平台真相，非昵称启发式）
    3. 事件级标记（_is_bot_sender / sender_is_bot）→ 是
    昵称启发式不作为判定依据（见 bot_social.discover_bots_from_members 仅记日志）。
    """
    if not isinstance(event, dict):
        return False
    # UID：优先取事件顶层 user_id，回退到 sender.user_id
    uid = event.get("user_id")
    if uid is None:
        sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
        uid = sender.get("user_id")
    if uid is not None and known_ids:
        try:
            if int(uid) in {int(x) for x in known_ids}:
                return True
        except (TypeError, ValueError):
            pass
    # 平台显式标记（role=='bot' 是 OneBot11/NapCat 自带字段，非昵称启发式）
    sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
    if str(sender.get("role", "")).lower() == "bot":
        return True
    # 兼容既有的事件级标记
    return bool(event.get("_is_bot_sender") or event.get("sender_is_bot"))




# ---------------------------------------------------------------------------
# OneBot11 渠道适配器
# ---------------------------------------------------------------------------


class OneBot11Adapter(Module):
    """正向 WS：Anima 作为客户端连 NapCat 的 WS 服务端。"""

    name = "onebot11"

    def __init__(self, ws_url: str = "ws://127.0.0.1:3001",
                 http_url: str = "http://127.0.0.1:3001",
                 self_id: Optional[int] = None,
                 access_token: Optional[str] = None,
                 event_concurrency: int = 12,
                 max_pending_events: int = 128):
        self.ws_url = ws_url
        self.http_url = http_url.rstrip("/")
        self.self_id = self_id
        self.access_token = access_token
        self.event_concurrency = max(1, min(int(event_concurrency), 64))
        self.max_pending_events = max(1, min(int(max_pending_events), 2048))
        self.core: Optional["AnimaCore"] = None

        # 多 bot 环境：群内最近入站环形缓冲（供分段发送的「用户是否已回上一段」判定）
        self._recent_inbound: dict[int, list[tuple[float, int, str]]] = {}
        self._recent_inbound_max = 200

        # 运行时状态
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._ws_session: Optional[aiohttp.ClientSession] = None
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._running = False
        self._task: Optional[asyncio.Task] = None

        # 重连控制
        self._reconnect_delay = 1.0
        self._reconnect_max_delay = 60.0

        # 统计
        self.events_received = 0
        self.events_dropped = 0
        # ``events_dropped`` is retained for compatibility, but it used to mix
        # harmless protocol filtering (heartbeats, bot echoes and duplicates)
        # with the only operationally dangerous case: queue backpressure.
        # Keep the reason split so the WebUI can make that distinction.
        self.event_drop_reasons: dict[str, int] = {
            "backpressure": 0,
            "unsupported": 0,
            "self_echo": 0,
            "duplicate": 0,
        }
        self.connected_at: Optional[float] = None
        self.last_disconnected_at: Optional[float] = None
        self.last_event_at: Optional[float] = None
        self.outbound_attempts = 0
        self.outbound_successes = 0
        self.outbound_failures = 0
        self.last_outbound_at: Optional[float] = None
        self.last_outbound_success_at: Optional[float] = None
        #: 最近一次 WS action 失败的分类（`delivered`/`retryable`/`fatal`/
        #: `unknown`/`timeout`/`no_ws`/空串）。2026-12-08 起由 `_ws_send_action`
        #: 写入，`send_message` 据此决定是否值得同通道重试。
        #: 注意 `delivered` 不会留在本字段上（它在 `_ws_send_action` 内就被
        #: 按成功消化掉了），保留在文档里只为说明分类全集。
        self._last_ws_failure_kind: str = ""
        #: WS 同通道重试成功计数（用于健康检查与「瞬时风控是否在恶化」观测）。
        self.ws_same_channel_retry_successes = 0
        #: 「已投递但未收到确认回执」次数（NapCat EventChecker 假失败）。
        #: 这些消息**实际已到达**，只是拿不到 message_id；计数用于观测
        #: NapCat 侧回执丢失的频率，**不应当作错误率**。
        self.ws_delivered_unconfirmed = 0
        self.last_outbound_failure_at: Optional[float] = None
        self.last_outbound_error = ""
        self._http_available: Optional[bool] = None

        # 消息去重：记录最近处理的 message_id，防止 NapCat 重复推送
        self._seen_message_ids: set = set()
        self._seen_cap = 2000

        # OneBot11 action 响应回执：key=echo，value=asyncio.Future
        # 用于 get_image 等需要同步拿到返回值的 API 调用。
        self._pending: dict[str, "asyncio.Future[Any]"] = {}

        # 入站业务事件会触发 LLM、图片读取等长操作，不能占住 WS 接收循环；
        # 否则同一连接上的 get_msg/get_image 回执永远无法被读取，形成死锁。
        # 保存任务以便 shutdown 时对称取消，避免悬挂协程。
        self._event_tasks: set[asyncio.Task[Any]] = set()
        self._event_semaphore = asyncio.Semaphore(self.event_concurrency)

    def health(self) -> dict[str, Any]:
        """返回不含地址、Token 和聊天内容的 OneBot 运行状态。"""
        connected = bool(self._ws is not None and not self._ws.closed)
        return {
            "running": self._running,
            "connected": connected,
            "transport": "websocket" if connected else "disconnected",
            "self_id": self.self_id,
            "connected_at": self.connected_at,
            "last_disconnected_at": self.last_disconnected_at,
            "last_event_at": self.last_event_at,
            "events_received": self.events_received,
            "events_dropped": self.events_dropped,
            "event_drop_reasons": dict(self.event_drop_reasons),
            "events_backpressure_dropped": self.event_drop_reasons["backpressure"],
            "outbound_attempts": self.outbound_attempts,
            "outbound_successes": self.outbound_successes,
            "outbound_failures": self.outbound_failures,
            "last_outbound_at": self.last_outbound_at,
            "last_outbound_success_at": self.last_outbound_success_at,
            "last_outbound_failure_at": self.last_outbound_failure_at,
            "last_outbound_error": self.last_outbound_error,
            "pending_actions": len(self._pending),
            "active_event_tasks": len(self._event_tasks),
            "event_concurrency": self.event_concurrency,
            "max_pending_events": self.max_pending_events,
        }

    def _record_event_drop(self, reason: str) -> None:
        """Record a discarded inbound frame without losing its operational cause."""
        self.events_dropped += 1
        self.event_drop_reasons[reason] = self.event_drop_reasons.get(reason, 0) + 1

    def _record_outbound(self, success: bool, error: str = "") -> None:
        now = time.time()
        if success:
            self.outbound_successes += 1
            self.last_outbound_success_at = now
            self.last_outbound_error = ""
        else:
            self.outbound_failures += 1
            self.last_outbound_failure_at = now
            self.last_outbound_error = error or "发送失败"

    #: 出站失败告警的落盘文件（相对 data_dir）。
    #: 2026-11-27：为什么必须落盘 —— 生产实证 05:01 与 09:00 两批失败里，
    #: WS 断连（WS 连接异常）与 HTTP 回退（HTTP 返回 None）**同时不可用**，
    #: 而告警本身也要走出站通道 ⇒ 那条 urgent 通知永远发不出去，
    #: 只有下次翻 journalctl 才知道。落盘后可在通道恢复时补发。
    _OUTBOUND_ALERT_FILE = "pending_outbound_alerts.json"

    #: 连续 WS 连接失败达到此次数才告警一次（2026-11-27）。
    #: 取 10 次（≈10 分钟，退避期内）作为「不是瞬时抖动」的判据，避免误报刷屏。
    _WS_ALERT_AFTER_FAILURES = 10

    def _alert_channel_down(self, fail_streak: int) -> None:
        """WS 持续连不上时告警（落盘 + 尽力推送）。fail-closed。"""
        try:
            import asyncio
            from anima.core.owner_notify import get_owner_notifier
            body = (
                f"本喵连不上 QQ 了喵……NapCat（127.0.0.1:3001）已经连续 "
                f"{fail_streak} 次拒绝连接，去看一眼 QQ/NapCat 进程还在不在。"
            )
            self._persist_alert(body)
            notifier = get_owner_notifier(getattr(self, "core", None))
            coro = notifier.notify("urgent", body, source="channel_down")
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(coro)
                self._outbound_alert_tasks = getattr(self, "_outbound_alert_tasks", set())
                self._outbound_alert_tasks.add(task)
                task.add_done_callback(self._outbound_alert_tasks.discard)
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            except RuntimeError:
                coro.close()
        except Exception:
            logger.debug("[断连告警] 构造通知失败（忽略）", exc_info=True)

    def _alert_path(self):
        try:
            data_dir = self.core.config.persistence.data_dir
        except Exception:
            return None
        try:
            from pathlib import Path
            return Path(data_dir) / self._OUTBOUND_ALERT_FILE
        except Exception:
            return None

    def _persist_alert(self, body: str) -> None:
        """把告警追加到落盘队列（最多 20 条，同文去重）。fail-closed。"""
        path = self._alert_path()
        if path is None:
            return
        try:
            import json as _json
            import os as _os
            items = []
            if path.is_file():
                try:
                    items = _json.loads(path.read_text(encoding="utf-8")) or []
                except Exception:
                    items = []
            if not isinstance(items, list):
                items = []
            if any(isinstance(x, dict) and x.get("text") == body for x in items):
                return
            items.append({"text": body, "at": time.time()})
            items = items[-20:]
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(_json.dumps(items, ensure_ascii=False), encoding="utf-8")
            _os.replace(tmp, path)
        except Exception:
            logger.debug("[出站告警] 落盘失败（忽略）", exc_info=True)

    def _drain_persisted_alerts(self) -> list[str]:
        """取出并清空落盘告警（通道恢复后补发用）。"""
        path = self._alert_path()
        if path is None or not path.is_file():
            return []
        try:
            import json as _json
            items = _json.loads(path.read_text(encoding="utf-8")) or []
            texts = [x.get("text") for x in items if isinstance(x, dict) and x.get("text")]
            path.unlink(missing_ok=True)
            return texts
        except Exception:
            logger.debug("[出站告警] 读取落盘失败（忽略）", exc_info=True)
            return []

    def _alert_outbound_failure(self, error: str) -> None:
        """出站失败告警：**先落盘，再尝试推送**。

        2026-11-27 改：原实现只 fire-and-forget 一条 urgent 私聊；
        而通道全灭时那条私聊本身也发不出去（生产实证 05:01/09:00 两批）。
        现在改为「落盘 + 尽力推送」，通道恢复时由 _flush_persisted_alerts 补发。
        fail-closed：任何异常只记 debug 日志，绝不影响发送主流程。
        """
        try:
            import asyncio
            from anima.core.owner_notify import get_owner_notifier

            # 🔴 2026-12-08：告警文案必须**说清是哪一类故障**。
            # 旧文案一律写「QQ 出站连续出问题，你去看一眼 NapCat 连接和日志」，
            # 而 15:40 的真实原因是 NapCat 收不到投递回执、把已送达的消息报成
            # failed（retcode=1200）——NapCat 连接完全正常（get_status 返回
            # MengKing、3001 正常 LISTEN）。误导性的告警会让 owner 去查错的地方
            # （本会话实测：owner 第一反应就是问「是不是 napcat 没登陆态了」）。
            # 现在这种假失败已在 `_ws_send_action` 内消化，能走到这里的都是
            # 真失败，文案也据此收敛。
            kind = getattr(self, "_last_ws_failure_kind", "") or ""
            ws_up = self._ws is not None and not self._ws.closed
            if not ws_up:
                where = "WS 连接已断开"
            elif kind == "timeout":
                where = "NapCat 没在 5 秒内回执（消息可能没发出去）"
            elif kind == "fatal":
                where = "NapCat 明确拒绝（群不存在/无权限/消息为空）"
            elif self._http_available is False:
                where = "WS 发送失败（NapCat 未开 HTTP 接口，无回退路径）"
            else:
                where = "QQ 出站连续出问题"
            body = (
                f"本喵发消息失败了喵……{where}。"
                f"（{str(error)[:80]}）"
            )
            # ① 先落盘：即使接下来推送失败，证据也不丢。
            self._persist_alert(body)
            # ② 再尽力推送。
            notifier = get_owner_notifier(getattr(self, "core", None))
            coro = notifier.notify("urgent", body, source="outbound_failure")
            try:
                loop = asyncio.get_running_loop()
                task = loop.create_task(coro)
                self._outbound_alert_tasks = getattr(self, "_outbound_alert_tasks", set())
                self._outbound_alert_tasks.add(task)
                task.add_done_callback(self._outbound_alert_tasks.discard)
                task.add_done_callback(
                    lambda t: t.exception() if not t.cancelled() else None
                )
            except RuntimeError:
                coro.close()
        except Exception:
            logger.debug("[出站告警] 构造通知失败（忽略）", exc_info=True)

    def _flush_persisted_alerts(self) -> None:
        """通道恢复后补发落盘告警。只在发送成功后调用，避免自我放大。

        2026-12-16（C）：积压不再逐条灌进队列，合并成一条汇总（只带最新一条原文）。
        """
        try:
            texts = self._drain_persisted_alerts()
            if not texts:
                return
            import asyncio
            from anima.core.owner_notify import get_owner_notifier
            notifier = get_owner_notifier(getattr(self, "core", None))
            if len(texts) == 1:
                summary = texts[-1]
            else:
                summary = (
                    f"通道恢复了喵。断线期间积压 {len(texts)} 条出站告警，"
                    f"最新一条：{texts[-1]}"
                )
            loop = asyncio.get_running_loop()
            task = loop.create_task(notifier.notify("normal", summary, source="outbound_alert_backlog"))
            self._outbound_alert_tasks = getattr(self, "_outbound_alert_tasks", set())
            self._outbound_alert_tasks.add(task)
            task.add_done_callback(self._outbound_alert_tasks.discard)
            task.add_done_callback(lambda x: x.exception() if not x.cancelled() else None)
            logger.info("[出站告警] 通道恢复，积压 %d 条合并为 1 条补发", len(texts))
        except Exception:
            logger.debug("[出站告警] 补发失败（忽略）", exc_info=True)

    # ------------------------------------------------------------------
    # Module 生命周期
    # ------------------------------------------------------------------

    async def init(self, core: "AnimaCore") -> None:
        self.core = core
        # 防御性校验：NapCat WS 应仅监听本机（ws://127.0.0.1:3001），
        # bot 作为客户端连接。若指向非 localhost，意味着 OneBot 流量会离开本机，
        # 存在被中间人/外部重连的风险——此处仅告警不阻断（bind 限制由防火墙负责）。
        if not self.ws_url.startswith("ws://127.0.0.1"):
            logger.warning(
                "NapCat WS 地址非本机（当前: %s），建议改为 ws://127.0.0.1 并由防火墙限制 3001 仅允许 localhost",
                self.ws_url,
            )
        timeout = aiohttp.ClientTimeout(total=30)
        self._ws_session = aiohttp.ClientSession(timeout=timeout)
        self._http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        self._running = True
        self._task = asyncio.create_task(self._recv_loop())
        logger.info("OneBot11 适配器初始化完成: ws=%s http=%s", self.ws_url, self.http_url)

    async def shutdown(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        event_tasks = list(self._event_tasks)
        for task in event_tasks:
            task.cancel()
        if event_tasks:
            await asyncio.gather(*event_tasks, return_exceptions=True)
        self._event_tasks.clear()
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._ws_session:
            await self._ws_session.close()
        if self._http_session:
            await self._http_session.close()
        logger.info("OneBot11 适配器已关闭 (收 %d 丢弃 %d)",
                     self.events_received, self.events_dropped)

    # ------------------------------------------------------------------
    # WebSocket 接收循环
    # ------------------------------------------------------------------

    async def _recv_loop(self) -> None:
        connect_attempts = 0
        while self._running:
            try:
                await self._connect_and_listen()
                connect_attempts = 0  # 成功连接后重置
            except asyncio.CancelledError:
                break
            except Exception:
                connect_attempts += 1
                if connect_attempts <= 2:
                    logger.info("WS 连接等待中 (%d/3): %s", connect_attempts, self.ws_url)
                else:
                    logger.exception("WS 连接异常，%.1fs 后重连", self._reconnect_delay)
                # 2026-11-27：断连告警（连续失败达阈值才报一次，避免刷屏）。
                # 生产实证：00:00–11:17 NapCat(127.0.0.1:3001) 持续
                # ConnectionRefusedError，Anima 每 60s 重试、全天累计 689 次，
                # owner 完全不知情 —— 那 11 小时所有出站都是失败的。
                self._ws_fail_streak = getattr(self, "_ws_fail_streak", 0) + 1
                if self._ws_fail_streak == self._WS_ALERT_AFTER_FAILURES:
                    self._alert_channel_down(self._ws_fail_streak)
                await asyncio.sleep(self._reconnect_delay)
                self._reconnect_delay = min(
                    self._reconnect_delay * 1.5, self._reconnect_max_delay
                )

    async def _connect_and_listen(self) -> None:
        logger.info("连接 OneBot11 WS: %s", self.ws_url)
        headers = {}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        async with self._ws_session.ws_connect(  # type: ignore[union-attr]
            self.ws_url,
            heartbeat=15.0,
            receive_timeout=None,  # 永不超时
            headers=headers,
        ) as ws:
            self._ws = ws
            self._reconnect_delay = 1.0  # 连接成功重置退避
            self._ws_fail_streak = 0  # 2026-11-27：连上了，重置断连计数
            self.connected_at = time.time()
            logger.info("OneBot11 WS 已连接")
            try:
                async for msg in ws:
                    if not self._running:
                        break
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        # 回执仍在本循环立即兑现；业务事件转后台，不能阻塞后续 WS 帧。
                        await self._handle_message(msg.data, background=True)
                    elif msg.type == aiohttp.WSMsgType.CLOSED:
                        logger.info("WS 服务端关闭连接")
                        break
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        logger.error("WS 错误: %s", ws.exception())
                        break
            finally:
                if self._ws is ws:
                    self._ws = None
                self.last_disconnected_at = time.time()

    async def _handle_message(self, raw_text: str, *, background: bool = False) -> None:
        try:
            raw = json.loads(raw_text)
        except json.JSONDecodeError:
            logger.warning("OneBot 收到非 JSON 帧（length=%d）", len(raw_text or ""))
            return

        # 拦截 OneBot11 API 响应（带 echo 的都是 action 回执，不是事件）。
        # 仅我们挂起等待的回执才兑现 Future；其余（如 send_msg 的回执）直接丢弃，
        # 绝不进 pipeline，避免污染事件总线。
        echo = raw.get("echo")
        if echo is not None:
            fut = self._pending.pop(echo, None)
            if fut is not None and not fut.done():
                # 🔴 2026-12-08：**必须传完整回执**，不能只传 `data`。
                # 旧代码 `fut.set_result(raw.get("data"))` 把 status/retcode/message
                # 全丢了 ⇒ 发送方只看到 `data=None`，无法区分「瞬时风控
                # retcode=1200」和「群不存在」⇒ 只能无脑重试，重试预算被浪费在
                # 注定失败的路径上。传完整 dict 后 `_ws_failure_kind` 才能分类。
                fut.set_result(raw)
            return

        if background:
            # 普通事件严格受 max_pending_events 限制；@自己 / 私聊 / 主人消息可
            # 额外占用少量软容量，避免洪峰时把真正需要回复的消息一起丢弃。
            pending = len(self._event_tasks)
            priority = self._is_priority_raw_event(raw)
            hard_limit = self.max_pending_events
            soft_limit = hard_limit + (16 if priority else 0)
            if pending >= soft_limit or (pending >= hard_limit and not priority):
                self._record_event_drop("backpressure")
                logger.warning(
                    "OneBot 业务事件积压，丢弃新事件（pending=%d limit=%d priority=%s）",
                    pending, hard_limit, priority,
                )
                return
            task = asyncio.create_task(self._dispatch_event(raw))
            self._event_tasks.add(task)
            task.add_done_callback(self._event_tasks.discard)
            return

        await self._dispatch_event(raw)

    def _is_priority_raw_event(self, raw: dict) -> bool:
        """洪峰时优先保住私聊、@自己和主人消息，避免它们被背压误杀。"""
        if not isinstance(raw, dict):
            return False
        if raw.get("post_type") != "message":
            return False
        message_type = str(raw.get("message_type") or "")
        if message_type == "private":
            return True
        user_id = 0
        sender = raw.get("sender") if isinstance(raw.get("sender"), dict) else {}
        try:
            user_id = int(raw.get("user_id") or sender.get("user_id") or 0)
        except (TypeError, ValueError):
            user_id = 0
        owners: set[int] = set()
        core = getattr(self, "core", None)
        try:
            for item in getattr(getattr(getattr(core, "config", None), "permissions", None), "owners", []) or []:
                owners.add(int(item))
        except (TypeError, ValueError):
            owners = set()
        if user_id and user_id in owners:
            return True
        text = ""
        message = raw.get("message")
        if isinstance(message, str):
            text = message
        elif isinstance(message, list):
            for seg in message:
                if not isinstance(seg, dict):
                    continue
                if seg.get("type") == "at":
                    try:
                        if int((seg.get("data") or {}).get("qq") or 0) == int(self.self_id or 0):
                            return True
                    except (TypeError, ValueError):
                        pass
                if seg.get("type") == "text":
                    text += str((seg.get("data") or {}).get("text") or "")
        raw_text = str(raw.get("raw_message") or text or "")
        self_id = str(self.self_id or "")
        if self_id and f"[CQ:at,qq={self_id}]" in raw_text:
            return True
        return False

    async def _dispatch_event(self, raw: dict) -> None:
        """将非 action 回执的 OneBot 原始事件交给业务总线。

        该方法在生产 WS 循环中以后台任务运行，保证业务处理期间仍可收取同连接
        action 回执；单元测试可经 ``_handle_message(..., background=False)`` 同步等待。
        """
        try:
            # LLM、取图、工具执行均可能是长操作。限制并发不会影响 WS 收帧/echo 回执，
            # 但能避免瞬时消息洪峰创建无限任务、拖垮事件循环。
            async with self._event_semaphore:
                await self._dispatch_event_inner(raw)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("OneBot 业务事件处理异常，已隔离")

    async def _dispatch_event_inner(self, raw: dict) -> None:

        event = parse_onebot_event(raw, known_self_id=self.self_id)
        if event is None:
            self._record_event_drop("unsupported")
            return
        self.last_event_at = time.time()

        # 自适应 self_id：从 meta_event 提取登录 QQ，避免硬编码配置，
        # 同时让回声过滤与 @自己 检测能正常工作
        if event["post_type"] == "meta_event":
            sid = raw.get("self_id")
            if sid is not None and self.self_id is None:
                self.self_id = sid
                logger.info("OneBot11 自适应 self_id=%s", sid)

        # 回声过滤：NapCat 会把 bot 自己发出的消息回显为入站事件，
        # user_id == self_id 时跳过，避免自问自答死循环
        if (event["post_type"] == "message" and self.self_id is not None
                and event.get("user_id") == self.self_id):
            logger.debug("跳过自身回声消息 user_id=%s", self.self_id)
            self._record_event_drop("self_echo")
            return

        # 多 bot 环境：标记发信人是否为其他 bot；并登记群内入站（供分段插话判定）
        if event["post_type"] == "message" and event.get("group_id"):
            known = self._known_bot_ids()
            event["sender_is_bot"] = is_bot_message(event, known)
            event["_is_bot_sender"] = event["sender_is_bot"]
            self.record_inbound(event.get("group_id"), event.get("user_id"), event.get("message", ""))

        # 消息去重：同一 message_id 只处理一次（NapCat 可能重复推送）
        mid = raw.get("message_id")
        if mid is not None:
            if mid in self._seen_message_ids:
                logger.debug("丢弃重复消息 message_id=%s", mid)
                self._record_event_drop("duplicate")
                return
            self._seen_message_ids.add(mid)
            if len(self._seen_message_ids) > self._seen_cap:
                # 防止无限增长：保留最近一半
                self._seen_message_ids = set(
                    list(self._seen_message_ids)[-self._seen_cap // 2:]
                )

        self.events_received += 1

        if self.core is None:
            return

        # 发布到事件总线
        topic = event["topic"]
        await self.core.event_bus.publish(topic, event)

        # 同时通过 Gateway 记录
        await self.core.gateway.on_event(event)

    # ------------------------------------------------------------------
    # 出站：优先 HTTP API；HTTP 不可用时回退 WS action
    # ------------------------------------------------------------------

    async def send_message(
        self,
        detail_type: str,
        target_id: int,
        message: str | list[dict],
        auto_escape: bool = False,
        extra: Optional[dict] = None,
        retry: int = 2,
        reply_id: Optional[str] = None,
    ) -> Optional[int]:
        """通过 OneBot11 HTTP API 发送消息，支持重试。

        Args:
            detail_type: "private" | "group"
            target_id: QQ 号或群号
            message: 文本/CQ 码 或 消息段列表
            auto_escape: 是否转义 CQ 码
            extra: 额外参数
            retry: 失败重试次数
            reply_id: 引用回复的消息 id（注入队首 reply 段，避免 CQ 码文本化）

        Returns:
            message_id，失败返回 None
        """
        action = "send_group_msg" if detail_type == "group" else "send_private_msg"
        id_key = "group_id" if detail_type == "group" else "user_id"

        # CQ 码文本化修复：字符串消息里的 [CQ:...] 解析为消息段数组；
        # reply_id 单独注入 reply 段（仅在非 auto_escape 时转换）。
        if isinstance(message, str) and not auto_escape:
            message = build_message_segments(message, reply_id=reply_id)
        elif reply_id is not None and isinstance(message, list):
            message = [{"type": "reply", "data": {"id": str(reply_id)}}, *message]

        params: dict[str, Any] = {
            "message": message,
            "auto_escape": auto_escape,
            id_key: target_id,
        }
        # A 重入隔离（2026-12-16）：通知类消息带 suppress_failure_alert 标记，
        # 它自身发送失败时不再触发 _alert_outbound_failure，避免 告警→发送失败→告警 自激。
        _suppress_alert = False
        if extra:
            extra_copy = dict(extra)
            _suppress_alert = bool(extra_copy.pop("suppress_failure_alert", False))
            if extra_copy:
                params.update(extra_copy)

        self.outbound_attempts += 1
        self.last_outbound_at = time.time()

        # 正向 WS 模式：3001 为 WebSocket 服务端，NapCat 未启用独立 HTTP
        # API（HTTP 调用会返回 426 Upgrade Required）。出站优先走已连接的
        # WS action（已验证可用），HTTP 仅作可选回退。
        if self._ws is not None and not self._ws.closed:
            msg_id = await self._ws_send_action(action, params)
            if msg_id is not None:
                self._record_outbound(True)
                # 2026-11-27：通道恢复了，把积压的落盘告警补发出去。
                self._flush_persisted_alerts()
                return msg_id
            # 🔴 2026-12-08 二次修正：这里**不再对 retcode=1200 重试**。
            # 早先的版本把 `EventChecker Failed / result: 120` 当成「瞬时风控」
            # 做同通道退避重试，实测后果是**同一条消息在群里刷 3 遍**
            # （8 条测试消息各出现 3 次）——因为该回执是「已投递但未确认」，
            # 消息早就到了，重试等于重发。
            # 现在这类回执在 `_ws_send_action` 内就被按成功消化（返回 1），
            # 走到这里的只剩**真正没有派发出去**的失败（连接断开、回执超时等），
            # 重试才有意义。fatal 仍然直接放弃。
            kind = self._last_ws_failure_kind
            if kind == "fatal":
                logger.warning("WS action 失败且判定不可重试（fatal），跳过重试: %s", action)
            else:
                for attempt in range(retry):
                    wait = 1.0 * (2 ** attempt)
                    logger.warning(
                        "WS action 失败（kind=%s），%.1fs 后同通道重试（第 %d/%d 次）: %s",
                        kind or "unknown", wait, attempt + 1, retry, action,
                    )
                    await asyncio.sleep(wait)
                    if self._ws is None or self._ws.closed:
                        logger.warning("WS 已断开，停止同通道重试")
                        break
                    msg_id = await self._ws_send_action(action, params)
                    if msg_id is not None:
                        self._record_outbound(True)
                        self._flush_persisted_alerts()
                        self.ws_same_channel_retry_successes += 1
                        logger.info("WS 同通道重试成功: %s（第 %d 次）", action, attempt + 1)
                        return msg_id
                    if self._last_ws_failure_kind == "fatal":
                        logger.warning("重试遇到不可重试失败，提前停止: %s", action)
                        break
            # 🔴 2026-12-08：**真正跳过** HTTP 回退，不只是打日志。
            # 旧实现只 log 一句「放弃」，代码仍会继续走进下面的 HTTP 循环，
            # 白打 retry+1 次注定 426 的请求（每次还带 0.5/1.0s 退避）。
            if self._http_available is False:
                logger.warning(
                    "WS 重试失败且 HTTP 通道不可用（426），放弃本次发送: %s", action)
                self._record_outbound(False, "OneBot 未返回成功回执（WS 失败 + 无 HTTP 回退）")
                if not _suppress_alert:
                    self._alert_outbound_failure(
                        f"{self._last_ws_failure_kind or 'unknown'}（WS 失败，HTTP 未启用）")
                return None
            logger.warning("WS action 重试 %d 次仍失败，尝试 HTTP 回退", retry)

        # HTTP 回退（仅在配置了独立 OneBot11 HTTP API 端口时有效）
        last_error: Optional[Exception] = None
        for attempt in range(retry + 1):
            result = await self._http_post(action, params)
            if result is not None:
                msg_id = result.get("data", {}).get("message_id") or result.get("message_id")
                if msg_id is not None:
                    self._record_outbound(True)
                    self._flush_persisted_alerts()
                    return msg_id
                # 返回成功但无 message_id，也算成功
                if result.get("status") == "ok" or result.get("retcode") == 0:
                    self._record_outbound(True)
                    return 1
                last_error = Exception(f"status={result.get('status')} retcode={result.get('retcode')}")
            else:
                last_error = Exception("HTTP 返回 None")
            if self._http_available is False:
                break
            if attempt < retry:
                wait = 0.5 * (2 ** attempt)
                logger.warning("HTTP 发送失败，%.1fs 后第 %d 次重试", wait, attempt + 1)
                await asyncio.sleep(wait)

        logger.warning("消息发送失败（HTTP 已重试 %d 次）: %s", retry, last_error)
        self._record_outbound(False, "OneBot 未返回成功回执")
        # 2026-11-27：出站失败即时私聊 owner（owner_notify urgent 自带频控/冷却），
        # 不再只靠每天写故障工单——那样 owner 要等一天才知道 bot 发不出消息。
        if not _suppress_alert:
            self._alert_outbound_failure(str(last_error or "OneBot 未返回成功回执"))
        return None

    async def send_group_msg(
        self,
        group_id: int,
        message: str | list[dict],
        reply_id: Optional[str] = None,
        auto_escape: bool = False,
        extra: Optional[dict] = None,
        retry: int = 2,
    ) -> Optional[int]:
        """群聊发送；reply_id 自动注入引用回复段（修复 CQ 码文本化）。"""
        return await self.send_message(
            "group", group_id, message,
            auto_escape=auto_escape, extra=extra, retry=retry, reply_id=reply_id,
        )

    async def send_private_msg(
        self,
        user_id: int,
        message: str | list[dict],
        reply_id: Optional[str] = None,
        auto_escape: bool = False,
        extra: Optional[dict] = None,
        retry: int = 2,
    ) -> Optional[int]:
        """私聊发送；reply_id 自动注入引用回复段（修复 CQ 码文本化）。"""
        return await self.send_message(
            "private", user_id, message,
            auto_escape=auto_escape, extra=extra, retry=retry, reply_id=reply_id,
        )

    async def upload_file(
        self,
        detail_type: str,
        target_id: int,
        file_path: str | Path,
        name: Optional[str] = None,
    ) -> Optional[dict]:
        """上传文件到群或私聊。

        使用 OneBot11 /upload_file 扩展动作。
        """
        path = Path(file_path)
        if not path.exists():
            return {"error": f"文件不存在: {file_path}"}

        id_key = "group_id" if detail_type == "group" else "user_id"
        params = {
            id_key: target_id,
            "file": str(path.resolve()),
            "name": name or path.name,
        }
        # 正向 WS 是 NapCat 在本部署中的唯一已配置 action 通道；文件上传
        # 也必须优先走它，不能让导出功能依赖可能不存在的同端口 HTTP API。
        if self._ws is not None and not self._ws.closed:
            data = await self._call_action("upload_file", params, timeout=30.0)
            if data is not None:
                return {"status": "ok", "data": data}
        return await self._http_post("upload_file", params)

    async def send_file(
        self,
        detail_type: str,
        target_id: int,
        file_path: str | Path,
        name: Optional[str] = None,
        caption: str = "",
    ) -> tuple[Optional[int], Optional[dict]]:
        """上传文件并发送一条提示消息。

        Returns:
            (message_id, upload_result)
        """
        upload_result = await self.upload_file(detail_type, target_id, file_path, name)
        if upload_result is None:
            logger.error("文件上传失败: %s", file_path)
            return None, None
        if upload_result.get("status") not in ("ok", None) and upload_result.get("retcode") not in (0, None):
            logger.error("文件上传返回错误: %s", upload_result)
            return None, upload_result

        caption = caption or f"文件已上传: {name or Path(file_path).name}"
        msg_id = await self.send_message(detail_type, target_id, caption)
        return msg_id, upload_result

    async def set_typing_status(self, user_id: int, enabled: bool = True) -> None:
        """NapCat 扩展 API：设置输入状态（对方看到“正在输入...”）。

        仅私聊有效。NapCat 的 set_input_status 参数为 user_id + event_type
        （1=正在输入，0=正在说话）。本部署 action 通道以正向 WS 为准，
        HTTP 仅作兜底。fire-and-forget：失败不影响主流程。
        """
        params = {"user_id": int(user_id), "event_type": 1 if enabled else 0}
        try:
            if self._ws is not None and not self._ws.closed:
                await self._call_action("set_input_status", params, timeout=5.0)
            else:
                await self._http_post("set_input_status", params)
        except Exception:
            pass  # 输入状态是体验增强，失败不阻塞回复

    async def _http_post(self, action: str, params: dict) -> Optional[dict]:
        """通过 HTTP 调用 OneBot11 action。"""
        if self._http_session is None or self._http_available is False:
            return None
        url = f"{self.http_url}/{action}"
        headers = {"Content-Type": "application/json"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        try:
            async with self._http_session.post(url, json=params, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    self._http_available = True
                    logger.debug("HTTP action %s 成功: %s", action, data)
                    return data
                body = await resp.text()
                if resp.status == 426:
                    self._http_available = False
                logger.warning("HTTP action %s 失败 %d: %.200s", action, resp.status, body)
        except Exception:
            logger.exception("HTTP action %s 异常", action)
        return None

    async def _ws_send_action(self, action: str, params: dict) -> Optional[int]:
        """通过 WebSocket 发送 action（正向 WS 模式的出站主路径）。

        注册 echo Future 并等待 NapCat 回执，拿到真实 message_id（用于出站确认
        与可追溯）。只有拿到 NapCat 回执才视为成功。

        2026-12-08：失败时把分类结果写进 ``self._last_ws_failure_kind``
        （``retryable`` / ``fatal`` / ``unknown`` / ``timeout`` / ``no_ws``），
        供 `send_message` 决定「同通道重试」还是「立刻放弃」。
        """
        self._last_ws_failure_kind = ""
        if self._ws is None or self._ws.closed:
            logger.warning("WS 未连接，消息丢弃")
            self._last_ws_failure_kind = "no_ws"
            return None

        loop = asyncio.get_running_loop()
        echo = f"ws_{int(time.time() * 1000)}_{secrets.token_hex(4)}"
        fut: "asyncio.Future[Any]" = loop.create_future()
        self._pending[echo] = fut
        action_msg = {
            "action": action,
            "params": params,
            "echo": echo,
        }
        try:
            await self._ws.send_json(action_msg)
            target = params.get("user_id") or params.get("group_id")
            logger.info("WS action 已发送: %s -> %s", action, target)
        except Exception:
            self._pending.pop(echo, None)
            logger.exception("WS 发送消息异常")
            self._last_ws_failure_kind = "retryable"
            return None

        try:
            resp = await asyncio.wait_for(fut, timeout=5.0)
        except asyncio.TimeoutError:
            self._pending.pop(echo, None)
            logger.warning("WS action 回执超时: %s", action)
            self._last_ws_failure_kind = "timeout"
            return None
        except Exception:
            self._pending.pop(echo, None)
            self._last_ws_failure_kind = "retryable"
            return None

        # _handle_message 把**完整回执**填给 Future（2026-12-08 起不再只给 data）；
        # NapCat send_*_msg 返回 {"status":..,"retcode":..,"data":{"message_id":N}}。
        # 真失败(NapCat status=failed / retcode!=0 / 结构异常且无 message_id)
        # 必须返回 None 让 send_message 重试/回退，杜绝静默丢消息。
        msg_id = _classify_ws_send_result(resp)
        if msg_id is None:
            kind = _ws_failure_kind(resp)
            if kind == "delivered":
                # 🔴 2026-12-08：`EventChecker Failed / result: 120` 是
                # **已投递但未确认**（实测 6/6 消息真实到达群）。
                # 这里必须按成功返回，否则上层会重发 → 同一条消息在群里刷 3 遍
                # （本会话实测：8 条测试消息各出现 3 次）。
                # 没有真实 message_id 可用，沿用「成功但无 id」的约定返回 1。
                self._last_ws_failure_kind = ""
                self.ws_delivered_unconfirmed += 1
                logger.info(
                    "WS action 已投递但未收到确认回执（按成功处理，不重发）: %s", action)
                return 1
            self._last_ws_failure_kind = kind
            logger.warning(
                "WS action 失败（kind=%s retcode=%s）: %s",
                kind,
                (resp or {}).get("retcode") if isinstance(resp, dict) else None,
                action,
            )
        return msg_id

    # ------------------------------------------------------------------
    # OneBot11 action 调用（带 echo 回执关联，可同步拿返回值）
    # ------------------------------------------------------------------

    async def _call_action(self, action: str, params: dict,
                           timeout: float = 15.0) -> Optional[dict]:
        """发一个 OneBot11 action 并等待 echo 匹配的响应。

        正向 WS 模式下，NapCat 通过同一 WS 连接回送 action 响应（带 echo）。
        本方法挂起一个 Future，由 _handle_message 在收到匹配 echo 时兑现，
        从而能同步拿到 get_image 等 API 的返回数据。超时/未连接返回 None。
        """
        if self._ws is None or self._ws.closed:
            logger.warning("WS 未连接，action %s 跳过", action)
            return None
        echo = f"a_{int(time.time() * 1000)}_{secrets.token_hex(4)}"
        loop = asyncio.get_running_loop()
        fut: "asyncio.Future[Any]" = loop.create_future()
        self._pending[echo] = fut
        try:
            await self._ws.send_json({"action": action, "params": params, "echo": echo})
        except Exception:
            self._pending.pop(echo, None)
            logger.exception("WS action 发送异常: %s", action)
            return None
        try:
            resp = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(echo, None)
            logger.warning("WS action 超时未回执: %s", action)
            return None
        if not isinstance(resp, dict):
            return resp
        # 部分实现把结果包在 {"status":..,"data":..}；统一剥到 data 层
        if "data" in resp and isinstance(resp.get("data"), dict):
            return resp["data"]
        return resp

    async def get_image_path(self, file_guid: str) -> Optional[str]:
        """调 OneBot11 get_image 把 file GUID/文件名解析为本地绝对路径。

        NapCat 的入站 image 段 file 常为裸 GUID（如 `abc123.jpg`），无法直接读取；
        必须走 get_image API 换回真实落盘路径。bot 与 NapCat 同机，路径可直接读。
        """
        if not file_guid:
            return None
        resp = await self._call_action("get_image", {"file": file_guid})
        if not resp:
            return None
        # NapCat 返回 {"path":"/abs/...","url":"...","file":"..."}
        return resp.get("path") or resp.get("file")

    async def get_file(self, file_id: str) -> Optional[dict]:
        """调用 NapCat get_file 获取附件的受控元数据。

        调用方必须自行限制文件类型和大小；本方法不下载 URL，也不读取内容。
        """
        if not file_id:
            return None
        resp = await self._call_action("get_file", {"file_id": file_id}, timeout=20.0)
        return resp if isinstance(resp, dict) else None

    async def get_record(self, file_id: str, out_format: str = "wav") -> Optional[dict]:
        """通过 OneBot get_record 把语音标识解析为本地文件。"""
        if not file_id:
            return None
        resp = await self._call_action("get_record", {"file": file_id, "out_format": out_format}, timeout=30.0)
        return resp if isinstance(resp, dict) else None

    async def get_msg(self, message_id: Any, retries: int = 2,
                       timeout: float = 6.0) -> Optional[dict]:
        """调 OneBot11 get_msg 拉取一条历史消息（含其 message 段）。

        用于引用回复场景：用户「引用图片 + @bot」时，NapCat 的 reply 段只带
        被引用消息 id，不内联原图；本方法拉回原消息后由调用方提取其中的 image 段。
        失败返回 None（绝不抛）。

        带重试：NapCat 偶发 WS action 回执超时（日志里 `WS action 超时未回执:
        get_msg`）会让单次调用返回 None，导致引用图拉取失败、bot 看不到被引用图。
        这里重试若干次（每次独立 6s 超时），任一成功即返回 dict，显著降低偶发
        超时造成的「读心术」答非所问。
        """
        if message_id is None:
            return None
        last_err: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                resp = await self._call_action(
                    "get_msg", {"message_id": message_id}, timeout=timeout
                )
            except Exception as e:  # _call_action 内部超时/发送异常返回 None，极少抛
                last_err = e
                logger.warning("get_msg 第 %d/%d 次异常: %s", attempt, retries, message_id)
                continue
            if isinstance(resp, dict):
                return resp
            # resp 为 None（超时未回执）或非法类型：重试
            if attempt < retries:
                logger.warning("get_msg 第 %d/%d 次未拿到响应，重试: %s",
                               attempt, retries, message_id)
        if last_err:
            logger.warning("get_msg 全部重试后仍失败: %s", message_id)
        return None

    async def get_forward_msg(self, forward_id: Any, retries: int = 1,
                              timeout: float = 5.0) -> Optional[dict]:
        """调 OneBot11 ``get_forward_msg`` 拉取合并转发的正文节点（r24）。

        🔴 **这个方法是「bot 看不到转发」的正解**：OneBot11 规范里 forward 段
        **接收时只带 ``id``**，正文**必须**另行拉取；NapCat 文档明写
        「合并转发 `接收` 只有 id，需通过 get_forward_msg API 获取具体内容」。
        生产 5 次实测的 forward 段全是 ``segs=["forward(['id'])"]`` ⇒ 段内无正文。

        与 `get_msg` 同款：带一次重试、失败返回 ``None``（**绝不抛**），
        调用方据此保持占位，不会让整条消息变静默。

        ⚠️ **返回值不要直接取 ``data['messages']``**：NapCat 这个接口有字段名
        不一致的历史问题（标准是 ``messages``，NapCat 实际塞在 ``content``）。
        这里返回**原始 dict**，由 `parse_forward_messages` 统一兼容两个字段名。
        """
        if not forward_id:
            return None
        for attempt in range(1, max(1, retries) + 1):
            try:
                resp = await self._call_action(
                    "get_forward_msg",
                    {"message_id": str(forward_id), "id": str(forward_id)},
                    timeout=timeout,
                )
            except Exception:  # _call_action 内部已吞超时/发送异常
                logger.warning("get_forward_msg 第 %d/%d 次异常: %s",
                               attempt, retries, forward_id)
                continue
            if isinstance(resp, dict):
                return resp
            if attempt < retries:
                logger.warning("get_forward_msg 第 %d/%d 次未拿到响应，重试: %s",
                               attempt, retries, forward_id)
        return None

    # ------------------------------------------------------------------
    # 社交 / 群管理 API（基于 OneBot11 标准 action）
    # ------------------------------------------------------------------

    async def send_group_poke(self, group_id: int, user_id: int) -> bool:
        """戳一戳群里某人。"""
        resp = await self._call_action(
            "send_group_poke", {"group_id": group_id, "user_id": user_id}, timeout=8.0
        )
        return resp is not None

    # ------------------------------------------------------------------
    # 多 bot 环境辅助
    # ------------------------------------------------------------------

    def _known_bot_ids(self) -> "set[int]":
        """已知 bot QQ 集合 = 配置 known_bot_ids ∪ known_bots.json(confirmed)。UID 权威集。"""
        cfg = getattr(getattr(getattr(self, "core", None), "config", None), "qq", None)
        ids = getattr(cfg, "known_bot_ids", None) or []
        try:
            base = {int(x) for x in ids}
        except (TypeError, ValueError):
            base = set()
        # 合并 known_bots.json(confirmed) —— UID 权威集，昵称启发式永不进入
        try:
            from anima.cognitive import bot_social
            persist = getattr(getattr(getattr(self, "core", None), "config", None), "persistence", None)
            data_dir = str(getattr(persist, "data_dir", "data") or "data")
            base |= bot_social.authoritative_known_bot_uids(base, data_dir)
        except Exception:  # noqa: BLE001
            logger.debug("合并 known_bots.json 失败，仅用配置集")
        return base

    def record_inbound(self, group_id: "int | None", user_id: "int | None", text: str) -> None:
        """记录群内入站消息（用于分段发送时的插话判定）。"""
        if group_id is None or user_id is None:
            return
        buf = self._recent_inbound.setdefault(int(group_id), [])
        buf.append((time.time(), int(user_id), (text or "").strip()[:200]))
        if len(buf) > self._recent_inbound_max:
            del buf[: len(buf) - self._recent_inbound_max]

    def latest_inbound_since(self, group_id: "int | None", since_ts: float) -> "tuple[int, str] | None":
        """返回 since_ts 之后、最近一条入站消息 (user_id, text)，无则 None。"""
        if group_id is None:
            return None
        buf = self._recent_inbound.get(int(group_id))
        if not buf:
            return None
        for ts, uid, text in reversed(buf):
            if ts > since_ts:
                return (uid, text)
        return None

    def inbounds_since(self, group_id: "int | None", since_ts: float) -> "list[tuple[int, str]]":
        """返回 since_ts 之后的全部入站消息 [(user_id, text)]（时间升序）。

        供 handler 出站前的新鲜度重估使用：扫一遍生成窗口内的入站，
        判断同一用户是否已撤销（区别于 latest_* 只看最新一条）。
        """
        if group_id is None:
            return []
        buf = self._recent_inbound.get(int(group_id))
        if not buf:
            return []
        return [(uid, text) for ts, uid, text in buf if ts > since_ts]

    async def get_group_list(self) -> Optional[list[dict]]:
        """获取 bot 已加入的群列表（供 bot 发现扫描枚举群；与成员列表同走 WS）。"""
        resp = await self._call_action("get_group_list", {}, timeout=15.0)
        if isinstance(resp, list):
            return resp
        if isinstance(resp, dict) and isinstance(resp.get("data"), list):
            return resp["data"]
        return None

    async def get_group_member_list(self, group_id: int) -> Optional[list[dict]]:
        """获取群成员列表。"""
        resp = await self._call_action(
            "get_group_member_list", {"group_id": group_id}, timeout=15.0
        )
        if isinstance(resp, list):
            return resp
        # 部分实现把列表包在 data 里
        if isinstance(resp, dict) and isinstance(resp.get("data"), list):
            return resp["data"]
        return None

    async def get_group_member_info(self, group_id: int, user_id: int) -> Optional[dict]:
        """获取某个群成员的信息。"""
        resp = await self._call_action(
            "get_group_member_info",
            {"group_id": group_id, "user_id": user_id},
            timeout=10.0,
        )
        if isinstance(resp, dict):
            # 多 bot 环境：标记是否为其他 bot
            resp["is_bot"] = is_bot_member(resp, self._known_bot_ids())
            return resp
        return None

    async def get_group_info(self, group_id: int) -> Optional[dict]:
        """获取群基本信息（群名/人数/公告等）。"""
        resp = await self._call_action(
            "get_group_info", {"group_id": group_id}, timeout=10.0
        )
        return resp if isinstance(resp, dict) else None

    async def get_group_honor_info(self, group_id: int,
                                   honor_type: str = "all") -> Optional[dict]:
        """获取群荣誉榜（龙王 / 群聊之火 / 群聊炽焰 / 冒尖小春笋 / 快乐源泉）。

        纯只读查询，走 OneBot11 ``get_group_honor_info``。``honor_type`` 取
        ``all``/``talkative``/``performer``/``legend``/``strong_newbie``/``emotion``。

        P2-4：此前唯一消费方 ``tools/builtin/honor.py`` 误调不存在的
        ``anima.core.gateway.get_gateway()``，且异常被吞，导致该工具**永远**返回
        「这个群好像没开荣誉榜喵」——注册表里有、schema 正常、实际 100% 失效。
        现补上真实通道方法，返回值语义明确：``None`` = 拿不到（未连/超时/不支持），
        调用方必须如实说明而不是编数据。
        """
        resp = await self._call_action(
            "get_group_honor_info",
            {"group_id": int(group_id), "type": str(honor_type or "all")},
            timeout=10.0,
        )
        return resp if isinstance(resp, dict) else None

    async def set_group_card(self, group_id: int, user_id: int, card: str) -> bool:
        """修改群名片。"""
        resp = await self._call_action(
            "set_group_card",
            {"group_id": group_id, "user_id": user_id, "card": card},
            timeout=10.0,
        )
        return resp is not None

    async def set_group_ban(self, group_id: int, user_id: int, duration: int) -> bool:
        """禁言某人。duration 单位秒，0 表示解除禁言。"""
        resp = await self._call_action(
            "set_group_ban",
            {"group_id": group_id, "user_id": user_id, "duration": duration},
            timeout=10.0,
        )
        return resp is not None

    async def set_group_kick(self, group_id: int, user_id: int,
                              reject_add_request: bool = False) -> bool:
        """踢出某人。"""
        resp = await self._call_action(
            "set_group_kick",
            {"group_id": group_id, "user_id": user_id,
             "reject_add_request": reject_add_request},
            timeout=10.0,
        )
        return resp is not None

    @staticmethod
    async def _read_body(resp, max_bytes: int = 0) -> Optional[bytes]:
        """从 aiohttp 响应流读取字节；非 200 / 超 max_bytes 即中止返回 None。"""
        if resp.status != 200:
            return None
        if max_bytes and resp.content_length and resp.content_length > max_bytes:
            logger.debug("下载 Content-Length 超限跳过: %s bytes", resp.content_length)
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await resp.content.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes and total > max_bytes:
                logger.debug("下载流式超限跳过: %d bytes", total)
                return None
            chunks.append(chunk)
        return b"".join(chunks) if total else None

    async def _download(self, url: str, max_bytes: int = 0) -> Optional[bytes]:
        """下载一个 URL 的字节（可选大小上限）。失败返回 None。

        M4(resolve_image)：复用进程级 _http_session，不再每次新建 ClientSession。
        """
        if not url:
            return None
        try:
            if self._http_session is not None and not self._http_session.closed:
                async with self._http_session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
                    return await self._read_body(r, max_bytes)
            # 会话未建（极早期）时临时兜底
            async with aiohttp.ClientSession() as s:
                async with s.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
                    return await self._read_body(r, max_bytes)
        except Exception:
            logger.debug("下载异常: %s", url[:60])
            return None

    async def resolve_image(self, img: dict, max_bytes: int = 0) -> Optional[bytes]:
        """尽力拿到一张图的字节：url 下载 → 本地 file 路径 → get_image API 解析 GUID。

        三级兜底，确保 NapCat 无论下发 url 还是裸 GUID 都能取到图。
        绝不抛出；全部失败返回 None。
        """
        if not isinstance(img, dict):
            return None
        url = (img.get("url") or "").strip()
        fpath = (img.get("file") or "").strip()
        # 1) url 直接下载
        if url:
            data = await self._download(url, max_bytes)
            if data:
                return data
        # 2) file 已是本地绝对路径
        if fpath and Path(fpath).exists():
            try:
                if max_bytes and Path(fpath).stat().st_size > max_bytes:
                    logger.debug("resolve_image 本地文件超限: %s", fpath)
                    return None
                return Path(fpath).read_bytes()
            except Exception:
                logger.debug("resolve_image 本地 file 读失败: %s", fpath)
        # 3) file 是 GUID → 调 get_image API 解析真实路径/url
        guid = fpath or img.get("file_id") or ""
        if guid:
            resp = await self._call_action("get_image", {"file": guid})
            if resp:
                # NapCat 返回可能含 path(本地文件) 或 url(本机 http)。
                # 优先尝试 path（若 anima 用户可读），失败则回退 url 下载
                # ——避免 NapCat 以 root 缓存、anima 用户无读权限的问题。
                local = resp.get("path") or resp.get("file")
                if local and Path(local).exists():
                    try:
                        if max_bytes and Path(local).stat().st_size > max_bytes:
                            logger.debug("get_image path 超限，回退 url: %s", local)
                        else:
                            return Path(local).read_bytes()
                    except Exception:
                        logger.debug("get_image path 不可读，回退 url: %s", local)
                rurl = resp.get("url")
                if rurl:
                    d = await self._download(rurl, max_bytes)
                    if d:
                        return d
                if not (local and Path(local).exists()) and not rurl:
                    logger.warning("get_image 未返回可用 path/url: guid=%s resp=%s",
                                   guid[:40], str(resp)[:120])
            else:
                logger.warning("get_image 无响应: guid=%s", guid[:40])
        return None
