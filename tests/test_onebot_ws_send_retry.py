# -*- coding: utf-8 -*-
"""2026-12-08 出站事故：`retcode=1200` 是「已投递但未确认」，**不是失败**。

## 事故经过（两次假设都被推翻，最终以生产实测为准）

生产现象：`send_group_msg` 频繁返回

    {"status":"failed","retcode":1200,
     "message":"EventChecker Failed: NTEvent serviceAndMethod:"
               "NodeIKernelMsgService/sendMsg ListenerName:"
               "NodeIKernelMsgListener/onMsgInfoListUpdate EventRet:{\\"result\\": 120}"}

bot 据此发出「本喵发消息失败了喵……QQ 出站连续出问题」，owner 以为 NapCat 掉线。

**第一版假设（错）**：把它当「瞬时风控」，在 WS 通道上退避重试。
**第二版实测（对）**：NapCat 4.18.42 收不到 `onMsgInfoListUpdate` 投递回执，
把**已经投递成功**的消息报成 failed。逐条核对群历史：

  - 单发一次 → retcode=1200，群里该文案出现 **1 次**（不多不少）；
  - 连发 5 次逐条核对 → **5/5 全部「报失败但已送达」**；
  - 第一版的「重试 2 次」让 8 条测试消息在群历史里**各出现 3 次**
    ⇒ 对 1200 重试 = 把同一条消息刷 3 遍，**比丢消息更糟**。

顺带排除的两个误判：NapCat 登录态正常（`get_status` → MengKing、
`get_version_info` → `online:true`）；三个群都没有禁言
（`shut_up_timestamp` 为 0 或已过期、无全员禁言）。

## 本文件钉死的事

1. `retcode=1200` + EventChecker / `result: 120` → 归类 `delivered`，
   **按成功处理、绝不重发**（重复消息是本文件最重要的回归守卫）；
2. 真正没派发出去的失败（回执超时、连接断开）才值得同通道重试；
3. 不可重试的失败（群不存在 / 无权限 / 消息为空）不得浪费重试预算；
4. HTTP 已知不可用（426）时不再烧 HTTP 重试；
5. 回执必须把 status/retcode/message 传出来，否则无法分类。
"""
import asyncio

import pytest

from anima.channels.onebot11 import (
    OneBot11Adapter,
    _classify_ws_send_result,
    _ws_failure_kind,
)

# 生产原文（截断到关键片段）
EVENT_CHECKER_FAILED = {
    "status": "failed",
    "retcode": 1200,
    "data": None,
    "message": (
        "EventChecker Failed: NTEvent serviceAndMethod:"
        "NodeIKernelMsgService/sendMsg ListenerName:"
        "NodeIKernelMsgListener/onMsgInfoListUpdate EventRet:\n"
        '{\n    "result": 120,\n    "errMsg": ""\n}\n'
    ),
}
OK_REPLY = {"status": "ok", "retcode": 0, "data": {"message_id": 424242}}
#: 真正没有派发出去的失败（回执超时/连接异常），才应该重试。
REAL_FAILURE = {
    "status": "failed",
    "retcode": 1202,
    "data": None,
    "message": "send timeout",
}


# ---------------------------------------------------------------- 分类函数

def test_event_checker_1200_is_delivered_not_failure():
    """🔴 最重要的一条：生产原文是「已投递未确认」，不是失败。

    判成 retryable 会让每条消息在群里刷 3 遍（实测过）。
    """
    assert _ws_failure_kind(EVENT_CHECKER_FAILED) == "delivered"


def test_delivered_is_checked_before_retryable_timeout():
    """这类回执文本里可能带 timeout 等字样，必须先认 delivered 再判 timeout。"""
    mixed = {
        "status": "failed",
        "retcode": 1200,
        "message": "EventChecker Failed: timeout waiting onMsgInfoListUpdate "
                   'EventRet:{"result": 120}',
    }
    assert _ws_failure_kind(mixed) == "delivered"


def test_eventchecker_wrapper_with_fatal_hint_is_not_swallowed():
    """🔴 2026-12-08 深查：EventChecker 是通用包装，真失败也可能带它。

    "EventChecker Failed ... no permission" 必须判 fatal，不能吞成 delivered，
    否则号主以为发出去了、实际根本没到群（静默丢消息）。
    """
    for fatal_text in (
        "EventChecker Failed: ... no permission to send group message",
        "EventChecker Failed: ... group not found",
        "EventChecker Failed: ... 消息为空",
    ):
        resp = {"status": "failed", "retcode": 1200, "message": fatal_text}
        assert _ws_failure_kind(resp) == "fatal", fatal_text


def test_real_transport_failure_is_retryable():
    """回执超时/连接异常才是真没发出去，值得重试。"""
    assert _ws_failure_kind(REAL_FAILURE) == "retryable"
    assert _ws_failure_kind(
        {"status": "failed", "retcode": 1202, "message": "busy"}
    ) == "retryable"


def test_group_not_found_is_fatal():
    """群不存在/无权限重试没有意义，必须判 fatal 以免烧预算。"""
    assert _ws_failure_kind(
        {"status": "failed", "retcode": 1200, "message": "group not found"}
    ) == "fatal"
    assert _ws_failure_kind(
        {"status": "failed", "retcode": 1400, "message": "无权限操作"}
    ) == "fatal"
    assert _ws_failure_kind(
        {"status": "failed", "retcode": 1400, "message": "message is empty"}
    ) == "fatal"


def test_ok_reply_classifies_as_success():
    assert _classify_ws_send_result(OK_REPLY) == 424242
    assert _classify_ws_send_result({"status": "ok", "retcode": 0, "data": None}) == 1
    # 分类函数本身仍返回 None（它只认 message_id / status ok），
    # 「按成功处理」是 _ws_send_action 的事，见下方端到端测试。
    assert _classify_ws_send_result(EVENT_CHECKER_FAILED) is None


def test_unknown_shape_is_not_treated_as_fatal():
    """回执结构异常时宁可重试（最可能是回执被吞），不能直接判死。"""
    assert _ws_failure_kind(None) == "unknown"
    assert _ws_failure_kind({}) == "unknown"


# ---------------------------------------------------------------- 端到端

class _FakeWS:
    """假 WS：按预设脚本回放回执，并记录每次发送。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []
        self.closed = False

    async def send_json(self, payload):
        self.sent.append(payload)

    async def recv(self):
        raise NotImplementedError


def _make_adapter(replies, *, retry=2, http_available=False):
    """构造适配器，`_ws_send_action` 按脚本回放，**语义与生产一致**。

    关键：`delivered` 必须像生产那样直接返回 1（按成功消化），
    否则本文件的重复消息守卫测的就不是生产行为了。
    """
    adapter = OneBot11Adapter()
    adapter._ws = _FakeWS(replies)
    adapter._http_available = http_available
    scripted = list(replies)
    calls = []

    async def fake_send(action, params):
        calls.append(action)
        if not scripted:
            adapter._last_ws_failure_kind = "retryable"
            return None
        reply = scripted.pop(0)
        msg_id = _classify_ws_send_result(reply)
        if msg_id is None:
            kind = _ws_failure_kind(reply)
            if kind == "delivered":
                adapter._last_ws_failure_kind = ""
                adapter.ws_delivered_unconfirmed += 1
                return 1
            adapter._last_ws_failure_kind = kind
        else:
            adapter._last_ws_failure_kind = ""
        return msg_id

    adapter._ws_send_action = fake_send  # type: ignore[assignment]
    adapter._ws_send_calls = calls  # type: ignore[attr-defined]
    return adapter


@pytest.mark.asyncio
async def test_1200_is_sent_exactly_once_never_repeated(monkeypatch):
    """🔴 核心回归：`retcode=1200` 时消息只能发 **1 次**。

    第一版修复在这里重试了 2 次，导致群里同一条消息出现 3 遍
    （生产实测：8 条测试消息各 3 次）。此测试守住「绝不重发」。
    """
    adapter = _make_adapter([EVENT_CHECKER_FAILED], retry=2)

    async def no_http(action, params):
        raise AssertionError("delivered 之后不应走 HTTP（消息已经发出去了）")

    monkeypatch.setattr(adapter, "_http_post", no_http)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    msg_id = await adapter.send_message("group", 727631526, "测试")

    assert msg_id is not None, "已投递的消息必须按成功返回，不能报失败"
    assert adapter._ws_send_calls == ["send_group_msg"], (
        f"必须只发 1 次，实际发了 {len(adapter._ws_send_calls)} 次"
        "（对 1200 重试会让同一条消息在群里刷 3 遍）"
    )
    assert adapter.ws_delivered_unconfirmed == 1
    assert adapter.ws_same_channel_retry_successes == 0, "不应触发重试"
    assert adapter.outbound_failures == 0, "已送达不能计入失败"
    assert adapter.outbound_successes == 1


@pytest.mark.asyncio
async def test_1200_never_fires_owner_alert(monkeypatch):
    """假失败绝不能告警——否则 owner 被叫去查根本没坏的 NapCat。"""
    adapter = _make_adapter([EVENT_CHECKER_FAILED], retry=2)
    alerts = []
    monkeypatch.setattr(
        adapter, "_alert_outbound_failure", lambda err: alerts.append(err))
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    await adapter.send_message("group", 727631526, "测试")
    assert alerts == [], f"已送达的消息不该告警，实际 {alerts}"


@pytest.mark.asyncio
async def test_real_failure_retries_on_ws_then_succeeds(monkeypatch):
    """真没发出去（回执超时）才重试，且重试成功要记账。"""
    adapter = _make_adapter([REAL_FAILURE, OK_REPLY], retry=2)

    async def no_http(action, params):
        raise AssertionError("WS 重试已成功，不该再走 HTTP")

    monkeypatch.setattr(adapter, "_http_post", no_http)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    msg_id = await adapter.send_message("group", 727631526, "测试")
    assert msg_id == 424242
    assert len(adapter._ws_send_calls) == 2, "首次 + 1 次重试"
    assert adapter.ws_same_channel_retry_successes == 1
    assert adapter.outbound_failures == 0


@pytest.mark.asyncio
async def test_fatal_failure_does_not_waste_retries(monkeypatch):
    """群不存在这类 fatal 失败必须一次就放弃，不得重试 2 次 + 再打 HTTP。"""
    fatal = {"status": "failed", "retcode": 1200, "message": "group not found"}
    adapter = _make_adapter([fatal, fatal, fatal], retry=3)

    async def no_http(action, params):
        raise AssertionError("fatal 失败后不应尝试 HTTP")

    monkeypatch.setattr(adapter, "_http_post", no_http)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    assert await adapter.send_message("group", 727631526, "测试") is None
    assert len(adapter._ws_send_calls) == 1, (
        f"fatal 只应尝试 1 次，实际 {len(adapter._ws_send_calls)}")
    assert adapter.outbound_failures == 1


@pytest.mark.asyncio
async def test_http_426_skips_http_retries(monkeypatch):
    """HTTP 已确认 426（NapCat 只开 WS）时，不得再烧 HTTP 重试。"""
    http_calls = []
    adapter = _make_adapter([REAL_FAILURE] * 6, retry=1)
    adapter._http_available = False  # 等价于之前已收到 426

    async def counting_http(action, params):
        http_calls.append(action)
        return None

    monkeypatch.setattr(adapter, "_http_post", counting_http)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    assert await adapter.send_message("group", 727631526, "测试") is None
    assert http_calls == [], f"426 之后不应再调用 HTTP，实际 {http_calls}"


@pytest.mark.asyncio
async def test_all_ws_retries_exhausted_then_http_fallback_used(monkeypatch):
    """WS 重试耗尽且 HTTP 可用时，才允许走 HTTP 回退（保留原有能力）。"""
    http_calls = []
    adapter = _make_adapter([REAL_FAILURE] * 6, retry=1)
    adapter._http_available = True

    async def http_ok(action, params):
        http_calls.append(action)
        return {"status": "ok", "retcode": 0, "data": {"message_id": 999}}

    monkeypatch.setattr(adapter, "_http_post", http_ok)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    assert await adapter.send_message("group", 727631526, "测试") == 999
    assert http_calls, "HTTP 可用时应作为最后回退被调用"


# ---------------------------------------------------------------- 回执完整性

@pytest.mark.asyncio
async def test_echo_reply_delivers_full_payload_not_just_data():
    """`_handle_message` 必须把完整回执交给 Future，否则无法分类失败原因。"""
    adapter = OneBot11Adapter()
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    adapter._pending["e1"] = fut
    import json as _json
    await adapter._handle_message(
        _json.dumps({**EVENT_CHECKER_FAILED, "echo": "e1"})
    )
    assert fut.done()
    got = fut.result()
    assert isinstance(got, dict), f"必须传完整回执，实际 {type(got)}"
    assert got.get("retcode") == 1200, "retcode 必须可见（分类依据）"
    assert "EventChecker" in str(got.get("message")), "message 必须可见"


@pytest.mark.asyncio
async def test_call_action_still_unwraps_data_layer():
    """`_call_action` 依赖 data 层剥离，改传完整回执后仍须正确解包。"""
    adapter = OneBot11Adapter()
    adapter._ws = _FakeWS([OK_REPLY])
    loop = asyncio.get_running_loop()

    async def fake_send_json(payload):
        echo = payload["echo"]
        fut = adapter._pending.get(echo)
        if fut is not None and not fut.done():
            fut.set_result(OK_REPLY)

    adapter._ws.send_json = fake_send_json  # type: ignore[assignment]
    out = await adapter._call_action("get_image", {"file": "x"}, timeout=2)
    assert out == {"message_id": 424242}, f"应剥到 data 层，实际 {out}"


async def _no_sleep(_seconds):
    return None


# ------------------------------------------------- 用真实 _ws_send_action
# 上面的 _make_adapter 用假的 _ws_send_action 复刻生产语义，属于自证。
# 下面这条走**真实**的 _ws_send_action + _handle_message 回执链路，
# 只有它失败才说明「1200 按成功消化」真的落在生产代码里。

class _ScriptedWS:
    """假 WS：send_json 时同步把脚本回执塞进 echo Future（模拟 NapCat）。"""

    def __init__(self, adapter, reply):
        self.adapter = adapter
        self.reply = reply
        self.sent = []
        self.closed = False

    async def send_json(self, payload):
        self.sent.append(payload)
        echo = payload.get("echo")
        fut = self.adapter._pending.get(echo)
        if fut is not None and not fut.done():
            fut.set_result({**self.reply, "echo": echo})

    async def recv(self):
        raise NotImplementedError


@pytest.mark.asyncio
async def test_real_ws_send_action_treats_1200_as_delivered(monkeypatch):
    """真实 `_ws_send_action`：EventChecker 回执 → 返回成功值、不留在失败态。"""
    adapter = OneBot11Adapter()
    ws = _ScriptedWS(adapter, EVENT_CHECKER_FAILED)
    adapter._ws = ws
    adapter._http_available = False

    out = await adapter._ws_send_action(
        "send_group_msg", {"group_id": 1, "message": "x"})

    assert out is not None, "已投递的消息必须按成功返回（不能是 None）"
    assert adapter._last_ws_failure_kind == "", (
        "不能留下失败分类，否则上层会重发导致消息刷屏")
    assert adapter.ws_delivered_unconfirmed == 1
    assert len(ws.sent) == 1, f"只应发 1 次，实际 {len(ws.sent)}"


@pytest.mark.asyncio
async def test_real_end_to_end_1200_sends_group_msg_once(monkeypatch):
    """真实链路全走：send_message → _ws_send_action → _handle_message。"""
    adapter = OneBot11Adapter()
    ws = _ScriptedWS(adapter, EVENT_CHECKER_FAILED)
    adapter._ws = ws
    adapter._http_available = False

    async def no_http(action, params):
        raise AssertionError("已投递不应走 HTTP")

    monkeypatch.setattr(adapter, "_http_post", no_http)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    msg_id = await adapter.send_message("group", 727631526, "测试")

    assert msg_id is not None
    assert len(ws.sent) == 1, (
        f"🔴 必须只发 1 次，实际 {len(ws.sent)} 次"
        "（对 1200 重试会让同一条消息在群里刷 3 遍）")
    assert adapter.outbound_failures == 0
    assert adapter.outbound_successes == 1


@pytest.mark.asyncio
async def test_real_ws_send_action_still_fails_on_real_failure(monkeypatch):
    """真实失败仍必须返回 None 并留下分类，不能被 delivered 逻辑吞掉。"""
    adapter = OneBot11Adapter()
    ws = _ScriptedWS(adapter, REAL_FAILURE)
    adapter._ws = ws

    out = await adapter._ws_send_action(
        "send_group_msg", {"group_id": 1, "message": "x"})

    assert out is None
    assert adapter._last_ws_failure_kind == "retryable"
    assert adapter.ws_delivered_unconfirmed == 0
