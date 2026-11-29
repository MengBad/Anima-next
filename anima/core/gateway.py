"""Gateway —— 消息路由中枢：接收渠道事件 + 出站发送。"""

from __future__ import annotations
import logging
from typing import TYPE_CHECKING, Optional, Any

if TYPE_CHECKING:
    from anima.core.anima_core import AnimaCore
    from anima.channels.onebot11 import OneBot11Adapter

logger = logging.getLogger("anima.gateway")


# 出站消息结构
class OutboundMsg:
    __slots__ = ("detail_type", "target_id", "message", "auto_escape", "extra")
    def __init__(
        self,
        detail_type: str,
        target_id: int,
        message: str | list[dict[str, Any]],
        auto_escape: bool = False,
        extra: Optional[dict] = None,
    ):
        self.detail_type = detail_type
        self.target_id = target_id
        self.message = message
        self.auto_escape = auto_escape
        self.extra = extra or {}

    def is_rich(self) -> bool:
        return isinstance(self.message, list)


#: 2026-11-27 新增：出站**段类型白名单**。
#:
#: 背景（生产三连事故，均来自「网关直发」这条缺少净化的路径）：
#:   1. 正文带「（附带表情）」—— 模型自造占位符；
#:   2. 正文带 `<img src="file://D:\Tencent Files\...">` —— 泄漏本机目录，
#:      对方也打不开，且与真正的 image 段重复；
#:   3. 早前还有 `【步骤1】`/`[已交付 abc]` 这类内部脚手架。
#:
#: pipeline 路径有 guardrail 兜底，但 `gateway.send()` 是**直发**通道
#: （主动发言 / Agent 交付 / owner 通知），此前只过滤内心独白，没有内容净化。
#: 这里补两层：
#:   · **结构层**：只允许白名单段类型，未知段直接丢弃并记审计；
#:   · **内容层**：文本段过 `sanitize_outbound_text`（与 guardrail 同一套规则）。
_ALLOWED_SEG_TYPES = frozenset({
    "text", "image", "at", "face", "reply", "record", "video", "forward",
})


def _sanitize_seg_text(text: str) -> str:
    """文本段净化：复用 generation 的剥离器，避免两处规则漂移。

    剥离内容：方括号伪表情标记 / 圆括号伪表情括注 / `<img>` 标签 / 裸 file:// 路径。
    任何 import 或执行失败都原样返回（绝不因净化失败丢消息）。
    """
    if not text:
        return text
    try:
        from anima.pipeline.stages.generation import _strip_fake_sticker_mark
        cleaned, _n = _strip_fake_sticker_mark(text)
        return cleaned
    except Exception:
        logger.debug("出站文本净化失败（保持原样）", exc_info=True)
        return text


def _filter_outbound_message(message: "str | list[dict]") -> "str | list[dict]":
    """P0 纵深防御：出站前统一过滤内心独白 + 内容净化 + 结构约束。

    2026-11-27 扩展：原实现只过滤内心独白，覆盖不到「占位符 / 本地路径」
    这类内容泄漏（详见 `_ALLOWED_SEG_TYPES` 注释里的三起生产事故）。
    现在三层依次执行：
      1. `filter_inner_monologue` —— 内心独白（幂等）；
      2. `_sanitize_seg_text` —— 伪表情标记 / img 标签 / file:// 路径；
      3. 段类型白名单 —— 未知类型段丢弃（防止内部结构漏到 QQ）。
    """
    from anima.core.reply_splitter import filter_inner_monologue

    if isinstance(message, str):
        # 可能返回 None（整段都是独白）→ 调用方抑制发送
        filtered = filter_inner_monologue(message)
        if filtered is None:
            return None
        return _sanitize_seg_text(filtered)
    if isinstance(message, list):
        out: list[dict] = []
        for seg in message:
            if not isinstance(seg, dict):
                # 非 dict 段一律丢弃（结构异常，不该进 QQ）
                logger.warning("[出站] 丢弃非 dict 消息段: %s", type(seg).__name__)
                continue
            seg_type = seg.get("type")
            if seg_type not in _ALLOWED_SEG_TYPES:
                logger.warning("[出站] 丢弃未授权消息段类型: %s", seg_type)
                continue
            if seg_type == "text":
                # OneBot11 真实段结构是 {"type":"text","data":{"text":...}}；
                # 早期实现只认扁平 seg["text"]，导致 list 形态出站绕过内容净化
                # —— 2026-11-29 实测：上游轨迹标记 <!--sh:...--> 因此仍进 QQ。
                # 这里两种形态都净化，且只改副本、不动入参。
                if isinstance(seg.get("data"), dict) and isinstance(seg["data"].get("text"), str):
                    new_seg = dict(seg)
                    new_seg["data"] = dict(seg["data"])
                    raw_text = new_seg["data"]["text"]
                    holder, key = new_seg["data"], "text"
                elif isinstance(seg.get("text"), str):
                    new_seg = dict(seg)
                    raw_text = new_seg["text"]
                    holder, key = new_seg, "text"
                else:
                    out.append(seg)
                    continue
                filtered = filter_inner_monologue(raw_text)
                text = filtered if filtered is not None else ""
                holder[key] = _sanitize_seg_text(text)
                # 过滤后为空文本的段直接丢弃（独白段不发送）
                if holder[key].strip():
                    out.append(new_seg)
            else:
                out.append(seg)
        return out
    return message


class Gateway:
    """消息路由中枢。"""

    def __init__(self, core: "AnimaCore"):
        self.core = core
        self.channel: Optional["OneBot11Adapter"] = None

    def bind(self, channel: "OneBot11Adapter") -> None:
        """绑定渠道适配器。"""
        self.channel = channel
        logger.info("Gateway 绑定渠道: %s", channel.name)

    async def on_event(self, event: dict) -> None:
        """入站事件：已由渠道发布到 EventBus，Gateway 仅做日志/统计。"""
        topic = event.get("topic", "?")
        user_id = event.get("user_id", "?")
        # 聊天正文属于用户数据，不应在默认 systemd journal 中长期留存。
        # 链路定位使用 topic / user / 长度即可；需要正文时再临时提升调试级别。
        text_len = len(event.get("text", "") or "")
        logger.info("[入站] %s | user=%s | text_len=%d", topic, user_id, text_len)

    async def send(self, msg: OutboundMsg) -> Optional[int]:
        """出站消息：通过绑定的渠道发送。

        Returns:
            message_id 或 None（发送失败）
        """
        if self.channel is None:
            logger.warning("Gateway 未绑定渠道，消息丢弃")
            return None

        # P0 纵深防御：所有出站文本统一过滤内心独白（覆盖主动发言 / 生活模拟 /
        # 任何未显式过滤的路径）。filter_inner_monologue 幂等，重复调用安全。
        msg.message = _filter_outbound_message(msg.message)

        # 内心独白被整体过滤 → 抑制发送（不泄漏、不发送空消息）
        if not msg.message:
            logger.warning("出站消息被内心独白过滤整体剔除，已抑制发送")
            return None

        message_id = await self.channel.send_message(
            detail_type=msg.detail_type,
            target_id=msg.target_id,
            message=msg.message,
            auto_escape=msg.auto_escape,
            extra=msg.extra,
        )
        audit = getattr(self.core, "audit", None)
        if audit:
            if isinstance(msg.message, str):
                text_length = len(msg.message)
            elif isinstance(msg.message, list):
                text_length = sum(
                    len(seg.get("text", "")) for seg in msg.message
                    if isinstance(seg, dict)
                )
            else:
                text_length = 0
            audit.emit(
                "message_sent",
                detail_type=msg.detail_type,
                target_id=msg.target_id,
                message_id=message_id,
                ok=message_id is not None,
                text_length=text_length,
            )
        quality = getattr(self.core, "reply_quality", None)
        if quality:
            try:
                quality.record_outbound(msg.message, message_id is not None)
            except Exception:
                logger.exception("回复质量出站统计失败")
        return message_id

    async def send_file(
        self,
        msg: OutboundMsg,
    ) -> tuple[Optional[int], Optional[dict]]:
        """出站文件：上传文件并发送提示消息。

        msg.extra 中可包含:
            - file_path: 本地文件路径（必填）
            - name: 自定义文件名
            - caption: 上传后提示文字
        """
        if self.channel is None:
            logger.warning("Gateway 未绑定渠道，文件消息丢弃")
            return None, None

        extra = msg.extra or {}
        file_path = extra.get("file_path")
        if not file_path:
            logger.warning("send_file 缺少 file_path")
            return None, None

        # P0 纵深防御（P1-B）：caption 同 send() 一样过内心独白过滤；
        # 若被整体剔除则发文件但清空 caption（不泄漏文本），并留痕。
        caption = msg.message if isinstance(msg.message, str) else ""
        if caption:
            filt_caption = _filter_outbound_message(caption)
            if not filt_caption:
                logger.warning("出站文件 caption 被内心独白过滤整体剔除，已以空 caption 发送")
                caption = ""
            else:
                caption = filt_caption

        result = await self.channel.send_file(
            detail_type=msg.detail_type,
            target_id=msg.target_id,
            file_path=file_path,
            name=extra.get("name"),
            caption=caption,
        )
        audit = getattr(self.core, "audit", None)
        if audit:
            sent_id = result[0] if isinstance(result, tuple) else result
            audit.emit(
                "file_sent",
                detail_type=msg.detail_type,
                target_id=msg.target_id,
                file_path=file_path,
                ok=sent_id is not None,
                caption_length=len(caption),
            )
        return result
