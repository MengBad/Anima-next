# -*- coding: utf-8 -*-
"""2026-12-16 出站告警自激修复（A/B/C）回归守卫。

A 重入隔离：通知类消息带 suppress_failure_alert 标记，发送失败不再触发告警。
B 入队去重：同文案只更新时间戳，不再堆 20 份。
C 恢复限流：队列收敛（同文案/告警类成组只留最新）+ 最小投递间隔；落盘告警合并成一条汇总。
"""
import asyncio

import pytest

from anima.channels.onebot11 import OneBot11Adapter
from anima.core.owner_notify import (
    FLUSH_MIN_INTERVAL_SEC,
    OwnerNotifier,
    reset_owner_notifier,
)


class _Persist:
    def __init__(self):
        self.store: dict = {}

    def read_json(self, path, default):
        return self.store.get(path, default)

    def write_json(self, path, obj):
        self.store[path] = obj


class _Gw:
    def __init__(self):
        self.sent = []

    async def send(self, msg):
        self.sent.append((msg.message, dict(msg.extra)))
        return "mid-1"


class _Core:
    def __init__(self, owners=(1562290139,)):
        self.gateway = _Gw()
        self.persistence = _Persist()
        self.config = type("C", (), {"permissions": type("P", (), {"owners": list(owners)})()})()


@pytest.fixture(autouse=True)
def _clean():
    reset_owner_notifier()
    yield
    reset_owner_notifier()


# ── A：重入隔离 ─────────────────────────────────────────────────────

def test_owner_notify_marks_suppress_flag():
    core = _Core()
    n = OwnerNotifier(core)
    asyncio.run(n.notify("urgent", "告警"))
    _text, extra = core.gateway.sent[0]
    assert extra.get("suppress_failure_alert") is True


def test_suppressed_send_failure_does_not_alert_again():
    adapter = OneBot11Adapter()
    adapter._ws = None
    adapter._http_available = False
    alerts = []
    adapter._alert_outbound_failure = lambda err: alerts.append(err)
    adapter._record_outbound = lambda *a, **k: None

    async def no_http(action, params):
        return None

    adapter._http_post = no_http

    async def run():
        await adapter.send_message(
            "private", 1, "通知", retry=0,
            extra={"suppress_failure_alert": True})
        assert alerts == [], "通知自身发送失败不得再触发告警"
        await adapter.send_message("private", 1, "正常消息", retry=0)
        assert len(alerts) == 1, "普通消息失败仍必须告警"

    asyncio.run(run())


def test_suppress_flag_is_not_leaked_to_channel_params():
    adapter = OneBot11Adapter()
    adapter._ws = type("WS", (), {"closed": False})()
    adapter._record_outbound = lambda *a, **k: None
    seen = []

    async def fake_ws_send(action, params):
        seen.append(params)
        return 1

    adapter._ws_send_action = fake_ws_send
    asyncio.run(adapter.send_message(
        "private", 1, "通知", extra={"suppress_failure_alert": True}))
    assert "suppress_failure_alert" not in seen[0]


# ── B：入队去重 ─────────────────────────────────────────────────────

def test_enqueue_dedupes_same_text():
    core = _Core()
    n = OwnerNotifier(core)
    for _ in range(25):
        n.enqueue("normal", "本喵发消息失败了喵……WS 连接已断开")
    assert n.status()["queue_len"] == 1


def test_urgent_cooldown_dedupes_backlog():
    core = _Core()
    n = OwnerNotifier(core)
    asyncio.run(n.notify("urgent", "告警", now=1000.0))
    for i in range(5):
        asyncio.run(n.notify("urgent", "告警", now=1001.0 + i))
    assert n.status()["queue_len"] == 1


def test_enqueue_urgent_dedupes():
    core = _Core()
    n = OwnerNotifier(core)
    n.enqueue("urgent", "同一句")
    n.enqueue("urgent", "同一句")
    assert n.status()["queue_len"] == 1


# ── C：恢复后限流汇总 ───────────────────────────────────────────────

def test_flush_collapses_alert_backlog_to_newest():
    core = _Core()
    n = OwnerNotifier(core)
    for i in range(5):
        n.enqueue("normal", f"告警{i}", source="outbound_failure")
    n.enqueue("normal", "别的通知", source="other")
    sent = asyncio.run(n.flush(now=2000.0))
    texts = [t for t, _e in core.gateway.sent]
    assert texts == ["告警4", "别的通知"], f"告警类积压应只留最新一条，实际 {texts}"
    assert sent == 2


def test_flush_respects_min_interval():
    core = _Core()
    n = OwnerNotifier(core)
    n.enqueue("normal", "第一条")
    n.enqueue("normal", "第二条")
    assert asyncio.run(n.flush(now=3000.0)) == 2
    n.enqueue("normal", "第三条")
    assert asyncio.run(n.flush(now=3000.0 + FLUSH_MIN_INTERVAL_SEC - 1)) == 0
    assert asyncio.run(n.flush(now=3000.0 + FLUSH_MIN_INTERVAL_SEC)) == 1


def test_persisted_alerts_collapsed_into_one_summary(monkeypatch):
    adapter = OneBot11Adapter()
    calls = []

    class _N:
        async def notify(self, kind, text, *, source=""):
            calls.append((kind, text, source))
            return True

    monkeypatch.setattr(
        "anima.core.owner_notify.get_owner_notifier", lambda core: _N())
    adapter._drain_persisted_alerts = lambda: ["旧的1", "旧的2", "最新的"]

    async def run():
        adapter._flush_persisted_alerts()
        await asyncio.sleep(0)

    asyncio.run(run())
    assert len(calls) == 1, f"积压必须合并为 1 条，实际 {calls}"
    kind, text, source = calls[0]
    assert kind == "normal" and source == "outbound_alert_backlog"
    assert "3 条" in text and "最新的" in text
