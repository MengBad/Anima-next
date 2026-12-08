from anima.core.persistence import PersistenceProvider
from anima.memory.episodes import EpisodicMemory


def test_episodes_and_commitments_are_scope_isolated(tmp_path):
    memory = EpisodicMemory(PersistenceProvider(str(tmp_path)))
    memory.observe("group", 1, 10, "user", "我会在明天把测试结果发出来")
    memory.observe("group", 2, 10, "user", "这是另一个群的长问题，应该不会串过去。")
    assert "测试结果" in memory.context("group", 1, 10)
    assert "另一个群" not in memory.context("group", 1, 10)
    assert memory.summary()["commitments_open"] == 1


def test_short_casual_message_is_not_an_episode(tmp_path):
    memory = EpisodicMemory(PersistenceProvider(str(tmp_path)))
    assert memory.observe("private", None, 10, "user", "在吗") is None


def test_group_commitment_can_schedule_followup_agenda(tmp_path):
    created = []

    def agenda_factory(group_id, text, **kwargs):
        created.append((group_id, text, kwargs))
        return type("Agenda", (), {"id": "ag_1"})()

    memory = EpisodicMemory(PersistenceProvider(str(tmp_path)))
    memory.observe(
        "group", 42, 7, "user", "提醒我今晚检查部署日志",
        agenda_factory=agenda_factory,
    )
    assert created and created[0][0] == 42
    assert "提醒我今晚检查部署日志" in created[0][1]
    open_items = memory.open_commitments()
    assert open_items and open_items[0].agenda_id == "ag_1"


def test_bot_promise_creates_commitment_and_agenda(tmp_path):
    created = []

    def agenda_factory(group_id, text, **kwargs):
        created.append((group_id, text, kwargs))
        return type("Agenda", (), {"id": "ag_bot"})()

    memory = EpisodicMemory(PersistenceProvider(str(tmp_path)))
    memory.observe(
        "group", 42, 7, "assistant", "行，本喵会帮你盯着部署结果，到时候告诉你",
        agenda_factory=agenda_factory,
    )
    assert created and "本喵会帮你盯着部署结果" in created[0][1]
    assert memory.summary()["commitments_open"] == 1


def test_stale_open_commitment_is_not_injected_into_context(tmp_path):
    """🔴 2026-12-08：超期 open 承诺不得再注入 prompt。

    生产 19 条承诺全 open、最老 75 天，`context()` 每轮把最近 3 条原文喂给 LLM
    ⇒ bot 一直觉得"欠着事"。议程 18h 后会 expired，但 resolve() 零调用 ⇒
    承诺永远 open。这里钉住：超期的不再注入，但**存储/统计不动**（仍可人工复核）。
    """
    import time as _time
    from anima.memory.episodes import Commitment

    memory = EpisodicMemory(PersistenceProvider(str(tmp_path)))
    old_ts = _time.time() - 40 * 86400  # 40 天前
    stale = Commitment(
        "private:1562290139", 1562290139, "40天前的旧话术，本喵会去办",
        "ep_old", created_at=old_ts, due_at=old_ts + 6 * 3600,
    )
    fresh = Commitment(
        "private:1562290139", 1562290139, "今天的承诺，本喵会去查",
        "ep_new", created_at=_time.time(), due_at=_time.time() + 6 * 3600,
    )
    memory.commitments.extend([stale, fresh])

    ctx = memory.context("private", None, 1562290139)
    assert "今天的承诺" in ctx
    assert "40天前的旧话术" not in ctx
    # 存储与统计不动：两条都还在，且都仍计为 open
    assert len(memory.commitments) == 2
    assert memory.summary()["commitments_open"] == 2
    # open_commitments() 同样过滤超期项
    assert [c.id for c in memory.open_commitments()] == [fresh.id]
