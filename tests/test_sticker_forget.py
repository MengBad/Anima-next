"\"\"\"表情包自审查/自过审 + 自然遗忘 落地测试(隔离 tmp_path)。\"\"\""
import asyncio
import json
import time

from anima.cognitive.stickers import StickerManager


def _img(tmp_path, name, body):
    p = tmp_path / name
    p.write_bytes(body)
    return str(p)


def _seed(mgr, h, *, is_sticker=True, status="approved", labels=None,
          category="表情包", emotion="开心", ext=".jpg", size_bytes=1024,
          group="999", user="123", used=0, src_user=None, time_=None,
          ctx_text="测试上下文"):
    """直接写入一条表情元数据，绕过 collect 以精确控制字段。

    2026-12-01：collect 收紧为「视觉确认才入库」后，构造 is_sticker=None /
    指定 status 的测试数据不能再走 collect，改为直接落 meta + 落一张占位图
    （_eligible 会校验图片文件真实存在）。
    """
    t = time.time() if time_ is None else time_
    meta = mgr._read_meta()
    meta[h] = {
        "hash": h, "ext": ext, "phash": "",
        "src_user": src_user if src_user is not None else user,
        "src_group": group,
        "time": t, "size_bytes": size_bytes,
        "labels": list(labels or []), "category": category,
        "emotion": emotion, "scenes": [], "desc": "",
        "is_sticker": is_sticker, "ctx_text": ctx_text,
        "used": used, "status": status,
        "review_method": "", "reviewed_at": 0, "scope": "local",
    }
    mgr._dir.mkdir(parents=True, exist_ok=True)
    (mgr._dir / f"{h}{ext}").write_bytes(b"x" * 64)
    mgr._write_meta(meta)
    return h


def test_self_review_pass_helper():
    p = StickerManager._self_review_pass
    assert p(["开心"], "reaction", "开心", True) is True
    # 收紧：is_sticker=None（视觉含糊/未跑）+ 仅有分类 -> 不再自动过审，留给 Owner。
    assert p([], "reaction", "", None) is False
    assert p([], "unknown", "", None) is False
    assert p([], "unknown", "", True) is False
    assert p(["开心"], "reaction", "", False) is False
    # 收紧(对标 stealer)：is_sticker=None（视觉未确认）即使有标签/情绪证据也交 Owner，
    # 防止普通图片被当表情包；只有视觉确认 is_sticker=True 才自过审。
    assert p(["开心"], "unknown", "", None) is False
    assert p([], "unknown", "开心", None) is False


def test_self_review_keeps_ambiguous_pending(tmp_path):
    """视觉含糊(is_sticker=None)的条目保持 pending_review，不可发送。"""
    mgr = StickerManager(str(tmp_path), max_stickers=10, label_throttle_per_user=0,
                         self_review=True)
    _seed(mgr, "amb0001", is_sticker=None, status="pending_review",
          labels=[], category="unknown", emotion="")
    item = mgr._read_meta()["amb0001"]
    assert item["status"] == "pending_review"
    assert mgr.pick("任意") is None


def _label_llm():
    class L:
        def __init__(self):
            self.labels = ["开心"]
            self.calls = 0
        async def chat_structured(self, *a, **k):
            self.calls += 1
            return {"tool_calls": [{"function": {"name": "record_sticker_labels",
                                          "arguments": json.dumps({"labels": self.labels})}}]}
    return L()


def test_label_pending_auto_approves_with_self_review(tmp_path):
    mgr = StickerManager(str(tmp_path), max_stickers=10, label_throttle_per_user=0,
                         self_review=True)
    key = _seed(mgr, "pending01", is_sticker=None, status="pending_review",
                labels=[], category="unknown", emotion="")
    assert mgr._read_meta()[key]["status"] == "pending_review"
    n = asyncio.run(mgr.label_pending(_label_llm()))
    assert n == 1
    item = mgr._read_meta()[key]
    # label_pending 只有纯文本标签、无视觉判定(is_sticker None) → 不进可发送库，留给 Owner
    assert item["status"] == "pending_review"
    assert item.get("review_method") not in ("self",)
    assert mgr.random_one(group_id=999) is None


def test_eligible_never_releases_unconfirmed_sticker(tmp_path):
    """2026-11-27 守卫：is_sticker=None 的条目即使 status=approved、有标签，也绝不被发送。
    生产 11-07～11-12 那批视觉未跑的脏数据就是靠旧实现的『无 True 才回退 None』混进发送池的。"""
    mgr = StickerManager(str(tmp_path), label_throttle_per_user=0)
    # 直接构造「status=approved + 有标签，但视觉未确认」的历史脏数据
    _seed(mgr, "dirty001", is_sticker=None, status="approved", labels=["开心"])
    meta = mgr._read_meta()
    assert mgr._eligible(meta, group_id=999, allow_cross_group=True) == []
    assert mgr.random_one(group_id=999) is None


def test_natural_forget_removes_old_cold_only(tmp_path):
    mgr = StickerManager(str(tmp_path), max_stickers=50, label_throttle_per_user=0,
                         natural_forget=True, forget_age_days=1.0,
                         forget_used_max=0, forget_last_used_days=1.0)
    old = time.time() - 10 * 86400
    ha = _seed(mgr, "forget_a", time_=old)
    hb = _seed(mgr, "forget_b", src_user="owner_upload", time_=old)
    hc = _seed(mgr, "forget_c", time_=old)
    hd = _seed(mgr, "forget_d", time_=old)
    meta = mgr._read_meta()
    meta[ha]["time"] = old; meta[ha]["used"] = 0; meta[ha]["last_used"] = 0
    meta[hb]["src_user"] = "owner_upload"; meta[hb]["time"] = old
    meta[hc]["time"] = old; meta[hc]["used"] = 9
    meta[hd]["time"] = old; meta[hd]["used"] = 0; meta[hd]["last_used"] = time.time() - 3600
    mgr._write_meta(meta)

    forgotten = mgr.natural_forget()
    meta_now = mgr._read_meta()
    assert forgotten == 1
    assert ha not in meta_now
    assert hb in meta_now
    assert hc in meta_now
    assert hd in meta_now
    assert mgr.stats()["forgotten_total"] == 1
