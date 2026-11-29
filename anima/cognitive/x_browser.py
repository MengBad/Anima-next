"""X（Twitter）受管浏览器会话：让 Anima 用虚拟浏览器登录账号、刷时间线/搜索，
作为自主探索的内容来源，并对外提供 x_search 工具给 Agent 调用。

设计约束（与用户约定）：
- 账号为专用小号（非主号），登录态持久化到 data/x_browser/，不每次现登。
- 出口走专用家宽代理（mihomo XPROXY 组，见 config.x_browser.proxy），避免数据中心
  IP 被 X 风控；与维基/BBC 等通用代理出口隔离。
- 拟人化：固定 UA、随机停顿、复用持久 profile；频率由 config 限流。
- 合规闸门：政治一律拒；R18 可发但违法类（儿童/极端/违法）卡掉。
- 失败隔离：浏览器崩了/未登录只降级，不影响 Anima 其他功能。

注意：X 前端选择器易变，抽取逻辑集中在此文件并加失败告警；无登录态时降级为
best-effort（结果可能受限），并在返回里注明「未登录」。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("anima.x_browser")

# ---------------------------------------------------------------------------
# 合规闸门
# ---------------------------------------------------------------------------
# 政治/时政/敏感事件 —— 一律拒（不返回、不记录到探索笔记）。
_POLITICAL = re.compile(
    r"(政治|政府|主席|总统|总理|政党|选举|示威|游行|抗议|政变|制裁|疆独|藏独|台独|"
    r"法轮|人权|民主运动|颜色革命|军委|国安|统战|外交部|国防部|中南海|白宫|克里姆林宫|"
    r"乌克兰|俄乌|巴以|以哈|加沙|普京|泽连斯基|拜登|特朗普|习近平|政治局|两会|人大|政协)",
    re.I,
)
# R18 违法类 —— 卡掉（儿童/极端/违法）。普通成人内容放行。
_ILLEGAL_R18 = re.compile(
    r"(儿童色情|幼女|萝莉|loli\s*cp|cp\s*child|child\s*porn|bestiality|兽交|"
    r"snuff|窒息致死|real\s*rape|非自愿| drugged\s*sex|人口贩卖| revenge\s*porn)",
    re.I,
)


def compliance_check(text: str) -> tuple[bool, str]:
    """返回 (是否放行, 原因)。政治/违法R18 不放行。"""
    if _POLITICAL.search(text or ""):
        return False, "political"
    if _ILLEGAL_R18.search(text or ""):
        return False, "illegal_r18"
    return True, ""


# ---------------------------------------------------------------------------
# 受管浏览器会话
# ---------------------------------------------------------------------------
class XBrowserSession:
    def __init__(self, config: Any, data_dir: str = "data/x_browser"):
        self.config = config
        self.enabled = bool(getattr(config, "enabled", False))
        self.proxy = str(getattr(config, "proxy", "") or "").strip()
        self.data_dir = Path(getattr(config, "data_dir", data_dir) or data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # 持久化浏览器 profile：把登录会话绑定在稳定指纹/本地存储上（X 对跨浏览器
        # 指纹复用的 cookie 会话会丢弃，storage_state 不牢；profile 目录最稳）。
        self.profile_dir = self.data_dir / "profile"
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = None
        self._context = None
        self._lock = asyncio.Lock()
        self._last_used = 0.0
        # 每日额度计数：**落盘**（P0，2026-09-18 D-20）。原先只在内存 ⇒ 进程一重启就归零，
        # 而生产实测曾在一夜内被重启 6 次 ⇒ `search_daily_limit=10` 的事实上限不成立。
        # 现在：init 时从 data_dir/daily_quota.json 续用当日计数，跨日归零，计数即落盘。
        self._daily = self._load_daily()
        # 额度用尽每天只告警一次（用尽本身是「毫秒级、零日志」的静默失败元凶）。
        self._quota_warned: set[str] = set()
        # 会话级「已发配图」URL 集合：fresh 去重用，避免「拿其他的」反复发同一批。
        self._seen_image_urls: set[str] = set()
        # X 风控退避：detected 空壳（页面能开但抽不到图）视为被 X 临时风控，标记一段
        # 「不可用窗口」，期间快速失败不硬撞浏览器；窗口过后自动恢复重试。
        self._x_blocked_until = 0.0
        self._x_blocked_reason = ""
        self._x_block_count = 0
        # 会话级运行统计（P2-2 X 搬图失败可视化用）**落盘**（2026-10-15）。
        # 🔴 原先仅进程内存 ⇒ 重启清零，而审核时（10-15）想回答「x_search 到底
        # 成功过几次 / 超时几次」时**无据可查**（7 天只剩 1 条日志）。改为落盘续用，
        # 跨日**不清零**（这是累计运行画像，便于算成功率），只在文件损坏时归零。
        self._stats = {
            "searches": 0, "search_ok": 0, "search_failed": 0,
            "blocked_events": 0, "images_downloaded": 0, "images_failed": 0,
        }
        self._load_stats()
        # core 引用（set_x_browser 注入）：供 x_search 拿 llm 做「图内容相关性」视觉过滤。
        self._core = None

    # -- 限流 --
    def _day_key(self) -> str:
        return time.strftime("%Y-%m-%d")

    def _quota_path(self) -> Path:
        return self.data_dir / "daily_quota.json"

    # -- 运行统计落盘（2026-10-15）--
    def _stats_path(self) -> Path:
        return self.data_dir / "stats.json"

    def _load_stats(self) -> None:
        """续用落盘统计（跨日不清零：这是累计运行画像，用于算成功率）。

        文件缺失/损坏 → 保留构造时的零值。**绝不让读失败影响主流程**。
        """
        try:
            p = self._stats_path()
            if not p.exists():
                return
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            for k in list(self._stats.keys()):
                v = raw.get(k)
                if isinstance(v, (int, float)):
                    self._stats[k] = int(v)
        except Exception:  # noqa: BLE001
            logger.warning("X 统计读取失败，本次从零开始（文件损坏/权限）", exc_info=True)

    def _persist_stats(self) -> None:
        """把当前统计落盘（原子写）。失败只记日志，不影响搜索/回复路径。"""
        try:
            p = self._stats_path()
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._stats, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(p)
        except Exception:  # noqa: BLE001
            logger.debug("X 统计落盘失败（忽略）", exc_info=True)

    # -- 磁盘回收 ----------------------------------------------------------

    #: Chromium 缓存目录上限。生产实测 2026-10-29 达 **1.2G**（其中
    #: `Default/Cache/Cache_Data` 一项 870M），而 `data/` 总占用 1.7G —— 
    #: 磁盘 30G 虽未告警，但这个目录**只增不减**，属于确定性泄漏。
    PROFILE_CACHE_MAX_BYTES = 256 * 1024 * 1024
    #: 下载图片目录上限（生产实测 495 个文件 / 25M，从 9-02 累积至今）。
    DOWNLOADED_MAX_BYTES = 64 * 1024 * 1024
    #: 删缓存时**绝不碰**的路径分量 —— 这些丢了就要重新登录/重新解验证。
    _PROFILE_KEEP = frozenset({
        "Cookies", "Cookies-journal", "Local Storage", "IndexedDB",
        "Session Storage", "Preferences", "Login Data", "Web Data",
        "Local State", "Network",
    })

    def _dir_bytes(self, path: Path) -> int:
        total = 0
        try:
            for p in path.rglob("*"):
                try:
                    if p.is_file():
                        total += p.stat().st_size
                except OSError:
                    continue
        except OSError:
            return total
        return total

    def _prune_profile_cache(self, dry_run: bool = False) -> dict:
        """清理 Chromium profile 里的**纯缓存**（保留登录态）。

        ## 为什么必须区分「缓存」与「状态」

        `profile/` 既装缓存（`Cache` / `Code Cache` / `GPUCache` /
        `Service Worker` / `Dawn*Cache`）也装**登录态**
        （`Cookies` / `Local Storage` / `IndexedDB` / `Network`）。
        直接 `rmtree(profile)` 会把 X 登录态一起删掉 —— 那要重新过登录、
        再过验证码，代价远大于省下的 1.2G。

        ⇒ 只删**已知纯缓存**子目录，且用白名单而不是黑名单
          （新出现的目录默认保留，宁可不清也不误删登录态）。

        返回 `{"before": bytes, "after": bytes, "removed": bytes, "kept_dirs": [...]}`。
        """
        import shutil

        profile = self.profile_dir
        result: dict = {"before": 0, "after": 0, "removed": 0, "kept_dirs": []}
        if not profile.exists():
            return result
        result["before"] = self._dir_bytes(profile)
        if result["before"] <= self.PROFILE_CACHE_MAX_BYTES:
            result["after"] = result["before"]
            return result

        #: 只清这些名字（Chromium 的纯缓存目录）。
        _PURE_CACHE = ("Cache", "Cache_Data", "Code Cache", "GPUCache",
                       "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache",
                       "ShaderCache", "GrShaderCache", "GraphiteDawnCache",
                       "Service Worker")
        freed = 0
        for p in sorted(profile.rglob("*"), key=lambda x: -len(x.parts)):
            if not p.is_dir() or p.name not in _PURE_CACHE:
                continue
            # 白名单双保险：路径上出现任何「登录态」分量就跳过
            if any(part in self._PROFILE_KEEP for part in p.parts):
                result["kept_dirs"].append(str(p.relative_to(profile)))
                continue
            try:
                size = self._dir_bytes(p)
                if not dry_run:
                    shutil.rmtree(p, ignore_errors=True)
                freed += size
            except OSError:
                continue
        result["removed"] = freed
        result["after"] = self._dir_bytes(profile) if not dry_run else result["before"] - freed
        if freed and not dry_run:
            logger.info("[x_browser] 清理 Chromium 缓存 %.1fMB（%.1fMB → %.1fMB）",
                        freed / 1048576, result["before"] / 1048576,
                        result["after"] / 1048576)
        return result

    def _prune_downloaded(self, dry_run: bool = False) -> dict:
        """按 **mtime 从旧到新** 裁剪 `downloaded/`，保留最近的图。

        生产实测 495 个文件 / 25M（2026-09-02 起累积，零清理）。
        文件名是 URL 的 hash ⇒ 同一张图不会重复堆积，但**不同图会无限累积**。

        保留策略：超限时按最旧优先删，删到低于上限的 80%
        （留余量，避免每次调用都触发一次删除）。
        """
        dest = self.data_dir / "downloaded"
        result: dict = {"before": 0, "after": 0, "removed": 0, "deleted": 0}
        if not dest.exists():
            return result
        files: list[tuple[float, int, Path]] = []
        total = 0
        try:
            for p in dest.iterdir():
                try:
                    st = p.stat()
                    if p.is_file():
                        files.append((st.st_mtime, st.st_size, p))
                        total += st.st_size
                except OSError:
                    continue
        except OSError:
            return result
        result["before"] = total
        if total <= self.DOWNLOADED_MAX_BYTES:
            result["after"] = total
            return result
        target = int(self.DOWNLOADED_MAX_BYTES * 0.8)
        files.sort(key=lambda x: x[0])          # 最旧在前
        for _mt, size, p in files:
            if total <= target:
                break
            if not dry_run:
                try:
                    p.unlink()
                except OSError:
                    continue
            total -= size
            result["deleted"] += 1
        result["removed"] = result["before"] - total
        result["after"] = total
        if result["deleted"] and not dry_run:
            logger.info("[x_browser] 清理下载图 %d 张（%.1fMB → %.1fMB）",
                        result["deleted"], result["before"] / 1048576,
                        result["after"] / 1048576)
        return result

    def prune_disk(self, dry_run: bool = False) -> dict:
        """统一磁盘回收入口（profile 缓存 + 下载图）。绝不抛。"""
        out: dict = {}
        try:
            out["profile"] = self._prune_profile_cache(dry_run=dry_run)
        except Exception:  # noqa: BLE001
            logger.debug("profile 缓存清理失败（忽略）", exc_info=True)
        try:
            out["downloaded"] = self._prune_downloaded(dry_run=dry_run)
        except Exception:  # noqa: BLE001
            logger.debug("下载图清理失败（忽略）", exc_info=True)
        return out

    def get_status(self) -> dict:
        """给注册表/WebUI 的活体摘要（只读、零 I/O 大扫描）。"""
        try:
            dl = self.data_dir / "downloaded"
            n_dl = sum(1 for _ in dl.iterdir()) if dl.exists() else 0
        except OSError:
            n_dl = 0
        return {
            "enabled": self.enabled,
            "profile_mb": round(self._dir_bytes(self.profile_dir) / 1048576, 1),
            "profile_cap_mb": self.PROFILE_CACHE_MAX_BYTES // 1048576,
            "downloaded_count": n_dl,
            "images_downloaded": int(self._stats.get("images_downloaded", 0) or 0),
            "daily_used": int(self._daily.get("count", 0) or 0),
            "has_context": self._context is not None,
        }


    def _bump_stats(self, key: str, delta: int = 1) -> None:
        """累加一个统计并落盘。所有 *_stats[...] 写入都应经此函数（保证可追溯）。"""
        self._stats[key] = self._stats.get(key, 0) + delta
        self._persist_stats()

    def _load_daily(self) -> dict[str, Any]:
        """读取落盘的当日额度计数；跨日 / 文件缺失 / 损坏 → 归零。

        归零而非「视为已用尽」是刻意的：本限流器护的是 X 账号风控与成本，不是安全边界，
        宁宽松也不制造「看起来接口挂了」的新故障模式 —— 那正是本次要修的现象。
        损坏时留 warning（把静默变成有日志）。
        """
        fresh = {"date": self._day_key(), "search": 0, "timeline": 0}
        try:
            p = self._quota_path()
            if not p.exists():
                return fresh
            raw = json.loads(p.read_text(encoding="utf-8"))
            if str(raw.get("date", "")) != self._day_key():
                logger.info("X 额度计数跨日归零（上次记录 %s）", raw.get("date"))
                return fresh
            return {
                "date": self._day_key(),
                "search": max(0, int(raw.get("search", 0) or 0)),
                "timeline": max(0, int(raw.get("timeline", 0) or 0)),
            }
        except Exception:  # noqa: BLE001 - 计数损坏不能影响搜索能力本身
            logger.warning("X 额度计数读取失败，本次归零（文件损坏/权限）", exc_info=True)
            return fresh

    def _persist_daily(self) -> None:
        """原子写回当日计数。失败只降级为内存计数（不影响搜索本身）。"""
        try:
            p = self._quota_path()
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(json.dumps(self._daily, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, p)
        except Exception:  # noqa: BLE001
            logger.warning("X 额度计数落盘失败（继续用内存计数）", exc_info=True)

    def _sync_from_disk(self) -> None:
        """把磁盘计数并回内存（取较大值）。

        `cli.py:806` 与惰性单例（`get_x_browser` / `set_x_browser`）可能各持有一个会话实例、
        共用同一 `data_dir` ⇒ 只靠各自内存副本互相覆盖会丢计数。取 max 是刻意偏保守的方向
        （宁可少给一次额度，也不多给）。
        """
        try:
            p = self._quota_path()
            if not p.exists():
                return
            raw = json.loads(p.read_text(encoding="utf-8"))
            if str(raw.get("date", "")) != self._day_key():
                return
            for k in ("search", "timeline"):
                self._daily[k] = max(int(self._daily.get(k, 0) or 0),
                                     int(raw.get(k, 0) or 0))
        except Exception:  # noqa: BLE001
            logger.debug("X 额度计数并回失败，忽略", exc_info=True)

    def _within_limit(self, kind: str) -> bool:
        """额度检查。用尽时**必须留一条显式日志**（此前是毫秒级静默返回）。"""
        limit = int(getattr(self.config, f"{kind}_daily_limit", 0) or 0)
        if limit <= 0:
            return True
        if self._daily.get("date") != self._day_key():
            self._daily = {"date": self._day_key(), "search": 0, "timeline": 0}
            self._quota_warned.clear()
            self._persist_daily()
        self._sync_from_disk()
        used = int(self._daily.get(kind, 0) or 0)
        if used >= limit:
            if kind not in self._quota_warned:
                self._quota_warned.add(kind)
                logger.warning(
                    "X %s 今日额度已用尽（%d/%d，计数落盘：%s）— 后续调用将快速失败，"
                    "次日 00:00 自动恢复（删除该文件可人工重置）",
                    kind, used, limit, self._quota_path(),
                )
            return False
        return True

    def _bump(self, kind: str) -> None:
        self._sync_from_disk()
        self._daily[kind] = self._daily.get(kind, 0) + 1
        # 🔴 2026-10-15：limit<=0（不限制）时 daily_quota.json 仍不落盘（避免误导性
        # 额度文件），但**必须**把调用次数落进 stats.json —— 否则「到底调用过几次」
        # 完全不可追溯（审核时踩过：daily_quota 的 search 恒 0，无法判断是否调用过）。
        self._bump_stats(kind)
        if int(getattr(self.config, f"{kind}_daily_limit", 0) or 0) > 0:
            self._persist_daily()

    def stats(self) -> dict[str, Any]:
        """会话级 X 搬图运行统计（P2-2 失败可视化用，只读）。"""
        now = time.time()
        blocked_remain = 0
        if self._x_blocked_until and now < self._x_blocked_until:
            blocked_remain = int(self._x_blocked_until - now)
        stats = dict(self._stats)
        stats.update({
            "blocked": blocked_remain > 0,
            "blocked_remaining_sec": blocked_remain,
            "blocked_reason": self._x_blocked_reason,
            "consecutive_empty": self._x_block_count,
            "seen_images": len(self._seen_image_urls),
            "daily": dict(self._daily),
        })
        return stats

    # -- 浏览器生命周期 --
    async def _ensure_browser(self):
        """创建持久化 profile 会话。调用方必须已持有 self._lock（防并发双开）。
        profile 绑定稳定指纹/localStorage，登录态跨启动存活（X 保号关键）。

        引擎由 config.x_browser.browser_engine 决定：
        - chromium（默认）：patchright stealth 版，抗检测强但 X 近期对其返回空白壳；
        - firefox：gecko 指纹，X 认真正 Firefox，对无头脚本化访问更宽容，适合被
          chromium 风控拦截时切换。需对应 playwright firefox 二进制已安装。
        """
        # 2026-10-31: cannot only check `is None`. After the browser is recycled
        # or crashes, `_context` stays non-None as a zombie. Returning early then
        # uses a dead object and fails with "Target page, context or browser has
        # been closed" forever (production: cookie ok at 09:00:20, timeline failed
        # at 10:00:46, owner search failed at 10:33:39, never recovered).
        if self._context is not None:
            try:
                _ = self._context.pages  # cheap liveness probe; zombie raises
                return
            except Exception:
                logger.warning("[x_browser] 上下文已失效，重建浏览器会话")
                try:
                    await self.close()
                except Exception:
                    logger.debug("[x_browser] 关闭僵尸上下文失败（继续重建）", exc_info=True)
                self._context = None
        from patchright.async_api import async_playwright
        pw = await async_playwright().start()
        engine = str(getattr(self.config, "browser_engine", "chromium") or "chromium").strip().lower()
        if engine == "firefox":
            # gecko 持久上下文：X 对 Firefox 指纹放行。无头模式在服务器更稳。
            ctx = await pw.firefox.launch_persistent_context(
                str(self.profile_dir / "firefox"),
                headless=True,
                viewport={"width": 1280, "height": 900},
                **({"proxy": {"server": self.proxy}} if self.proxy else {}),
            )
        else:
            args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"]
            if self.proxy:
                args.append(f"--proxy-server={self.proxy}")
            # 2026-11-29：headless 必须可配，且默认 False。
            #
            # 生产实测（同一代理 IP、同一 profile、同一 UA）：
            #   headless=True  -> x.com 返回 403，body 全空（连登录页都打不开）
            #   headless=False -> x.com 返回 200，页面正常渲染
            # 而 curl 走同一代理是 200 => 拦的不是 IP，是 headless 指纹。
            # patchright 的反检测在 headless 下仍被 X 识别。
            # 有头模式需 Xvfb（服务器无显示器），由启动侧用 xvfb-run 包裹。
            ctx = await pw.chromium.launch_persistent_context(
                str(self.profile_dir),
                headless=bool(getattr(self.config, "headless", False)),
                args=args,
                viewport={"width": 1280, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
                ),
            )
        self._playwright = pw
        self._context = ctx

    async def _get_page(self):
        """调用方必须已持有 self._lock。创建会话并返回一个新 page。"""
        await self._ensure_browser()
        return await self._context.new_page()

    async def _human_pause(self, base: float = 1.2):
        await asyncio.sleep(base + random.uniform(0.3, 1.8))

    # -- 抽取 --
    _NOISE = (
        "see what's happening", "select an option below", "continue with phone",
        "continue with email", "use email instead", "use phone instead", "sign up",
        "already have an account", "log in", "sign in to x", "terms", "privacy",
        "about", "help center", "get app", "cookie", "回推", "转发", "回复",
        "x 简介", "正在关注", "关注", "登录", "注册", "返回",
    )

    @classmethod
    async def _collect_tweets(cls, page, limit: int) -> list[str]:
        """从 X 页面的 <article>（推文容器）抽取文本，过滤 UI 噪声。"""
        try:
            articles = await page.query_selector_all("article")
        except Exception:
            return []
        out: list[str] = []
        for art in articles[: limit * 3]:
            try:
                t = (await art.inner_text()).strip()
            except Exception:
                continue
            t = re.sub(r"\s+", " ", t)
            if not t or len(t) < 4:
                continue
            low = t.lower()
            if any(n in low for n in cls._NOISE):
                continue
            passed, _ = compliance_check(t)
            if not passed:
                continue
            # 去掉常见的"作者 @handle"前缀尾巴噪音，保留主体
            out.append(t)
            if len(out) >= limit:
                break
        return out

    @classmethod
    async def _collect_tweet_images(cls, page, limit: int) -> list[str]:
        """从 X 页面的 <article> 里提取推文配图 URL（pbs.twimg.com / cdn 等）。

        X 推文图片通常在 <article> 内的 <img> 标签，src 指向媒体 CDN。
        只取真实图片（src 含 /media/ 或 twimg），忽略头像/图标等小图。
        返回去重后的图片 URL 列表。
        """
        try:
            articles = await page.query_selector_all("article")
        except Exception:
            return []
        out: list[str] = []
        seen: set[str] = set()
        for art in articles[: limit * 3]:
            try:
                imgs = await art.query_selector_all("img")
            except Exception:
                continue
            for img in imgs:
                try:
                    src = (await img.get_attribute("src")) or ""
                except Exception:
                    continue
                src = src.strip()
                # 只认媒体图片：pbs.twimg.com/media 或含 /media/ 的 CDN 图
                if not src:
                    continue
                low = src.lower()
                if ("pbs.twimg.com/media" in low or "/media/" in low) and (
                    "profile" not in low
                ):
                    if src not in seen:
                        seen.add(src)
                        out.append(src)
                        if len(out) >= limit:
                            return out
        return out

    # X 风控退避参数：单次调用内对「空壳」短重试；判定被挡后标记一段不可用窗口。
    X_BLOCK_WINDOW_SEC = 30 * 60          # 检测到被挡后，30 分钟内快速失败不硬撞
    X_IN_CALL_RETRIES = 2                 # 单次调用内，空壳时等几秒重抓的次数
    X_IN_CALL_RETRY_WAIT = 8.0            # 每次重抓前的等待秒数

    async def _collect_search_once(self, page, limit: int, img_limit: int) -> tuple[list, list]:
        """在已打开的搜索页上抽一次推文+配图。返回 (tweets, tweet_images)。"""
        await asyncio.sleep(3)
        await self._ensure_logged_in(page)   # 仍失败则自动重登
        await self._human_pause()
        for _ in range(3):  # 多滚几屏，扩大候选面
            try:
                await page.mouse.wheel(0, 1200)
            except Exception:
                pass
            await self._human_pause(0.8)
        tweets = await self._collect_tweets(page, limit)
        tweet_images = await self._collect_tweet_images(page, img_limit)
        return tweets, tweet_images

    async def _wait_timeline_ready(self, page, timeout_ms: int = 10000) -> None:
        """X1 确定性等待：commit 后推文流才异步渲染，等到 article 出现才抽取。

        盲等固定秒数在冷启动/慢渲染时抽到 0 article，被误判成风控空壳
        （生产实证 2026-09-06：部署重启后 3/3 空壳 → 30 分钟自我封锁）。
        """
        try:
            await page.wait_for_selector("article", timeout=timeout_ms)
            return
        except Exception:
            pass
        try:
            await page.mouse.wheel(0, 1600)
            await page.wait_for_selector("article", timeout=timeout_ms // 2)
        except Exception:
            pass

    async def _empty_shell_evidence(self, page) -> dict:
        """X2 空壳现场证据：区分「慢渲染」与「登录墙/真风控」。"""
        try:
            url = page.url or ""
            title = await page.title()
            articles = await page.evaluate("document.querySelectorAll('article').length")
            wall = bool(await page.query_selector(
                'input[autocomplete="username"], [data-testid="loginButton"]'))
            return {"url_tail": url[-50:], "title": (title or "")[:40],
                    "articles": articles, "login_wall": wall}
        except Exception as e:
            return {"evidence_error": str(e)[:60], "login_wall": False}

    async def search(self, query: str, limit: int = 5, *, fresh: bool = True,
                     images_only: bool = False) -> dict:
        """搜索 X。返回 {ok, logged_in, tweets, tweet_images, fresh_images, note, blocked}。

        images_only=True：搜索 URL 追加 X 语法 filter:images，只返回含配图的推文。
        用户明确要「图/照片」时传 True，能显著提高「结果里有图」的比例与相关性
        （尤其搜「二次元萌图/男娘图」这类，直接命中含图推文而非混杂文字）。

        fresh=True（默认）：tweet_images 仍返回全部命中的媒体 URL；额外给出
        fresh_images = tweet_images 中排除「本会话已发过」的图，供工具下载时优先取
        未发过的。fresh=False（用户说「从头/重来」时）：fresh_images 等同 tweet_images，
        并清空本会话 seen 集合，允许重新发同一批。

        风控退避：X 对自动化浏览器是间歇性放行的（某些时段返回空壳）。本方法：
        - 若当前处于「被挡窗口」内，直接快速失败（blocked=True），不硬撞浏览器；
        - 页面能开但抽到 0 图（典型空壳）→ 视为被挡，标记窗口 + 同次内短重试 1-2 次
          （X 挑战常为瞬时，重抓可能恢复）；仍空则记窗口、返回空。
        - 任意一次成功抽到图 → 清除被挡标记（恢复）。
        所有失败均 fail-soft，不影响 happy path。
        """
        self._bump_stats("searches")
        if not self.enabled:
            return {"ok": False, "logged_in": False, "tweets": [], "note": "x_browser 未启用", "blocked": False}
        if not self._within_limit("search"):
            return {"ok": False, "logged_in": False, "tweets": [], "note": "今日搜索额度已用尽", "blocked": False}

        # 被挡窗口内：快速失败，避免反复硬撞浏览器（X 风控常持续数分钟~半小时）。
        if self._x_blocked_until and time.time() < self._x_blocked_until:
            remain = int(self._x_blocked_until - time.time())
            logger.info("X 处于风控窗口内（剩余 %ds），快速失败不硬撞", remain)
            self._bump_stats("search_failed")
            return {
                "ok": False, "logged_in": False, "tweets": [],
                "note": f"X 暂被风控拦截，约 {remain}s 后恢复（会话级退避）",
                "blocked": True,
            }

        # 候选池放大：实际抓取 max(limit*4, 20) 张图，过滤掉已发图后仍有余量可选，
        # 避免「拿其他的」总是取到最前面那几张同样的图。
        img_limit = max(limit * 4, 20)

        if not fresh:
            # 用户要求「从头/重来」：清掉已 seen，允许重复
            self._seen_image_urls.clear()

        async with self._lock:
            try:
                page = await self._get_page()
                # goto 之前注入持久 cookie（cookies.json），让首次请求即带登录态
                await self._inject_cookies(page)
                # 用户要图时追加 filter:images：只返回含配图推文。
                # f=top 用「热门/相关」排序（X 默认 tab），比 f=live(最新) 相关性高得多——
                # 搜'二次元萌图/男娘图'时，热门结果更贴主题，避免最新但不相关的图刷屏。
                _q = query + (" filter:images" if images_only else "")
                url = "https://x.com/search?q=" + urllib.parse.quote(_q) + "&f=top"
                await page.goto(url, timeout=30000, wait_until="commit")
                # X1 确定性等待：SPA 在 commit 后才异步渲染推文流，盲等固定秒数
                # 在冷启动/慢渲染时抽到 0 article，被误判成风控空壳并烧掉 30 分钟
                # 窗口（生产实证 2026-09-06：重启后 3/3 空壳，success_rate 0.0）。
                await self._wait_timeline_ready(page)
                tweets, tweet_images = await self._collect_search_once(page, limit, img_limit)
                if tweet_images:
                    self._consec_empty = 0

                # 空壳检测：等到渲染完成仍 0 图才可能是被挡。X2 保留现场证据
                # 区分「慢渲染」与「登录墙/真风控」，X3 只在后者升级风控窗口。
                if not tweet_images:
                    self._x_block_count += 1
                    self._consec_empty = getattr(self, "_consec_empty", 0) + 1
                    _evidence = await self._empty_shell_evidence(page)
                    logger.info("X 搜索抽到 0 图（空壳证据：%s）", _evidence)
                    _wall = bool(_evidence.get("login_wall"))
                    for _ in range(self.X_IN_CALL_RETRIES):
                        logger.info("X 搜索抽到 0 图，%ss 后重抓 (retry %d)",
                                    int(self.X_IN_CALL_RETRY_WAIT), _ + 1)
                        await asyncio.sleep(self.X_IN_CALL_RETRY_WAIT)
                        await page.goto(url, timeout=30000, wait_until="commit")
                        await self._wait_timeline_ready(page)
                        tweets, tweet_images = await self._collect_search_once(page, limit, img_limit)
                        if tweet_images:
                            self._consec_empty = 0
                            break
                        _evidence = await self._empty_shell_evidence(page)
                        logger.info("X 搜索抽到 0 图 (retry %d，证据：%s)", _ + 1, _evidence)
                        _wall = _wall or bool(_evidence.get("login_wall"))
                    if not tweet_images:
                        self._bump_stats("search_failed")
                        if not _wall and getattr(self, "_consec_empty", 0) < 3:
                            # 无登录墙证据：大概率慢渲染而非风控，不进 30 分钟窗口，
                            # 连续 3 次无证据空壳才升级（保守降惩罚，防误伤）
                            logger.warning("X 搜索空壳但无登录墙证据（连续 %d 次），不进风控窗口",
                                           self._consec_empty)
                            await page.close()
                            return {
                                "ok": False, "logged_in": True, "tweets": [],
                                "note": "X 搜索页暂未渲染出内容，稍后再试",
                                "blocked": False,
                            }
                        # 登录墙证据确凿 / 连续 3 次无证据：确认被挡，标记窗口
                        self._x_blocked_until = time.time() + self.X_BLOCK_WINDOW_SEC
                        self._x_blocked_reason = "空壳(登录墙证据)" if _wall else "连续空壳"
                        logger.warning("X 搜索连续空壳，标记风控窗口 %ds", self.X_BLOCK_WINDOW_SEC)
                        self._bump_stats("blocked_events")
                        await page.close()
                        return {
                            "ok": False, "logged_in": False, "tweets": [],
                            "note": "X 暂被风控拦截（页面空壳），稍后重试",
                            "blocked": True,
                        }

                # 正常路径：抽到图 -> 清被挡标记（恢复）
                if self._x_blocked_until:
                    logger.info("X 搜索恢复正常，清除风控窗口（连续空壳 %d 次）", self._x_block_count)
                self._x_blocked_until = 0.0
                self._x_block_count = 0
                self._x_blocked_reason = ""
                self._bump_stats("search_ok")

                # fresh 过滤：排除本会话已发过的图
                fresh_images = self._filter_fresh(tweet_images)
                # 兜底：fresh 全被已发图覆盖 -> 自动 reset 再取一批，保证永远有图可发
                if fresh and tweet_images and not fresh_images:
                    logger.info("X 搜索 fresh 过滤后为空，自动 reset seen 再取一批")
                    self._seen_image_urls.clear()
                    fresh_images = list(tweet_images)
                await page.close()
                self._bump("search")
                return {
                    "ok": True,
                    "logged_in": True,
                    "tweets": tweets,
                    "tweet_images": tweet_images,
                    "fresh_images": fresh_images,
                    "note": "",
                    "blocked": False,
                }
            except Exception as e:  # noqa: BLE001
                logger.warning("X 搜索失败（已隔离）: %s", e)
                # 浏览器级异常（启动/导航崩）也计入风控窗口，避免反复硬撞
                self._x_blocked_until = time.time() + self.X_BLOCK_WINDOW_SEC
                self._x_blocked_reason = f"异常:{e}"
                return {"ok": False, "logged_in": False, "tweets": [], "tweet_images": [], "fresh_images": [], "note": f"X 搜索异常: {e}", "blocked": True}

    def _filter_fresh(self, urls: list[str]) -> list[str]:
        """去掉本会话已发过（self._seen_image_urls）的图，并在列表内也去重，保持保序。"""
        seen = self._seen_image_urls
        local: set[str] = set()
        out: list[str] = []
        for u in urls:
            if u and u not in seen and u not in local:
                local.add(u)
                out.append(u)
        return out

    def mark_images_seen(self, urls: list[str]) -> None:
        """下载成功后记录这些 URL 已发过（fresh 去重用）。"""
        for u in urls:
            if u:
                self._seen_image_urls.add(u)

    async def home_timeline(self, limit: int = 10) -> dict:
        """滚时间线/关注流。返回 {ok, logged_in, tweets, note}。"""
        if not self.enabled:
            return {"ok": False, "logged_in": False, "tweets": [], "note": "x_browser 未启用"}
        if not self._within_limit("timeline"):
            return {"ok": False, "logged_in": False, "tweets": [], "note": "今日时间线额度已用尽"}
        async with self._lock:
            try:
                page = await self._get_page()
                # goto 之前注入持久 cookie（cookies.json），让首次请求即带登录态
                await self._inject_cookies(page)
                await page.goto("https://x.com/home", timeout=30000, wait_until="commit")
                await asyncio.sleep(3)
                await self._ensure_logged_in(page)   # 会话失效时自动重登
                await self._human_pause()
                for _ in range(3):
                    try:
                        await page.mouse.wheel(0, 1200)
                    except Exception:
                        pass
                    await self._human_pause(0.8)
                logged_in = await self._is_logged_in(page)
                tweets = await self._collect_tweets(page, limit)
                await page.close()
                self._bump("timeline")
                return {"ok": True, "logged_in": logged_in, "tweets": tweets,
                        "note": "" if logged_in else "未登录态（时间线不可见，请先人工登录）"}
            except Exception as e:  # noqa: BLE001
                logger.warning("X 时间线失败（已隔离）: %s", e)
                return {"ok": False, "logged_in": False, "tweets": [], "note": f"X 时间线异常: {e}"}

    @staticmethod
    async def _is_logged_in(page) -> bool:
        """判断登录态：优先查会话 cookie（auth_token/ct0）——权威；URL/正文粗判兜底。"""
        # 权威判据：context 里有 X 登录凭据 cookie
        # 🔴 2026-11-29：**先查 URL 是否被重定向到登录流**，再信 cookie。
        #
        # 原实现只要 context 里有 auth_token 就返回 True —— 但 X 会在
        # 服务端撤销 token（改密/异常登录/长期不用），cookie 仍在本地却已失效。
        # 生产实证：判据报 logged_in=True 长达 3 个月，实际每次都被重定向到
        # /i/jf/onboarding/web?mode=login，搜索永远 0 结果 —— 假阳性掩盖了真问题。
        try:
            _u = (page.url or "")
            if "i/flow/login" in _u or "/login" in _u or "onboarding" in _u:
                return False
        except Exception:
            pass
        try:
            cookies = await page.context.cookies()
            names = {c.get("name", "") for c in cookies if "x.com" in c.get("domain", "") or "twitter" in c.get("domain", "")}
            if names & {"auth_token", "auth_multi", "ct0"}:
                return True
        except Exception:
            pass
        try:
            if "i/flow/login" in page.url or "/login" in page.url or "onboarding" in page.url:
                return False
        except Exception:
            pass
        try:
            head = (await page.inner_text("body", timeout=8000))[:300]
        except Exception:
            return True
        return "Sign in" not in head and "登录" not in head

    async def _try_fill(self, page, selectors, value, label) -> bool:
        for sel in selectors:
            try:
                el = page.locator(sel).first
                await el.wait_for(state="visible", timeout=4000)
                await el.fill(value)
                return True
            except Exception:
                continue
        logger.warning("X 登录：找不到 %s 输入框（选择器 %s）", label, selectors)
        return False

    async def _click_button(self, page, text: str) -> bool:
        """按可见文本点击按钮（X 登录页 Continue / Log in 等无稳定 name）。"""
        try:
            btn = page.get_by_role("button", name=text, exact=False)
            await btn.first.wait_for(state="visible", timeout=4000)
            await btn.first.click()
            return True
        except Exception:
            return False

    @staticmethod
    async def _safe_body(page) -> str:
        try:
            return (await page.inner_text("body", timeout=8000)) or ""
        except Exception:
            return ""

    async def _do_login(self, page) -> bool:
        """在登录页自动填入账号密码（适配 X 当前 jf onboarding：可能单页/两步）。

        鲁棒性：
        - 用户名框是 JS 渲染，等待至多 15s（而非固定 sleep），避免 SPA 未就绪漏判；
        - 兼容「单页 jf（用户名+密码同页）」与「经典两步（用户名→Continue→密码）」；
        - 登录后校验是否真拿到 auth_token，拿不到则返回 False（交人工/自愈重试）。
        返回是否登录成功（提交成功且检测到会话凭据）；需二次验证返回 False。
        """
        user = getattr(self.config, "username", "") or ""
        pwd = getattr(self.config, "password", "") or ""
        if not user or not pwd:
            return False
        try:
            # 确保停在登录流；jf onboarding URL 也算
            if "i/flow/login" not in page.url and "onboarding/web" not in page.url:
                await page.goto("https://x.com/i/flow/login", timeout=45000, wait_until="commit")
            # 用户名框等待至多 15s（JS 渲染，先前固定 sleep2 常因 SPA 未就绪而漏判）
            user_sel = None
            for sel in ('input[name="username_or_email"]', 'input[name="text"]', 'input[autocomplete="username"]'):
                try:
                    loc = page.locator(sel).first
                    await loc.wait_for(state="visible", timeout=15000)
                    await loc.fill(user)
                    user_sel = sel
                    break
                except Exception:
                    continue
            if not user_sel:
                logger.warning("X 登录：等待 15s 仍未找到用户名框（选择器 %s），可能挑战页/风控",
                               ['input[name="username_or_email"]', 'input[name="text"]', 'input[autocomplete="username"]'])
                return False

            # 判断密码框是否已同页出现（单页 jf 形态）
            password_on_page = False
            try:
                await page.locator('input[name="password"]').first.wait_for(state="visible", timeout=2000)
                password_on_page = True
            except Exception:
                pass
            if not password_on_page:
                # 经典两步：点 Continue / Next 进到密码步
                clicked = await self._click_button(page, "Continue") or await self._click_button(page, "Next")
                if not clicked:
                    await page.keyboard.press("Enter")
                try:
                    await page.locator('input[name="password"]').first.wait_for(state="visible", timeout=15000)
                except Exception:
                    logger.warning("X 登录：Continue 后未出现密码框（可能需二次验证或流程变更）")
                    return False
            # 填密码
            pwd_ok = await self._try_fill(page, ['input[name="password"]', 'input[type="password"]'], pwd, "密码")
            if not pwd_ok:
                return False
            # 提交：优先 Log in / 登录 按钮，其次 Next，再退 Enter
            submitted = await self._click_button(page, "Log in") or await self._click_button(page, "登录")
            if not submitted:
                await page.keyboard.press("Enter")
            await asyncio.sleep(8)
            # 检测二次验证 / 风控拦截
            body = await self._safe_body(page)
            if any(k in body for k in ["Enter the code", "确认码", "Verify", "验证", "验证码", "unusual activity", "suspicious", "确认你是"]):
                logger.warning("X 登录：需要二次验证或疑似风控，暂停自动登录（等待人工/稍后自愈）")
                return False
            # 关键：校验是否真拿到会话凭据（auth_token / auth_multi），否则视为未登录
            if not await self._has_auth_cookie(page):
                logger.warning("X 登录：表单已提交但未检测到 auth_token（可能被风控拒绝），仍视为未登录")
                return False
            logger.info("X 自动重登成功（检测到会话凭据）")
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning("X 自动重登失败: %s", e)
            return False

    @staticmethod
    async def _has_auth_cookie(page) -> bool:
        """通过当前 context 的 cookie 判断是否已有 X 登录会话凭据。"""
        try:
            cookies = await page.context.cookies()
            names = {c.get("name", "") for c in cookies if "x.com" in c.get("domain", "") or "twitter" in c.get("domain", "")}
            return bool(names & {"auth_token", "auth_multi", "ct0"})
        except Exception:  # noqa: BLE001
            return False


    async def _inject_cookies(self, page) -> bool:
        """若 data_dir/cookies.json 存在（从已登录浏览器导出的 X cookie），
        注入到上下文以维持登录态。绕开 Playwright 对 X HttpOnly cookie 的落盘问题。"""
        try:
            cf = self.data_dir / "cookies.json"
            if not cf.exists():
                return False
            import json
            cookies = json.loads(cf.read_text(encoding="utf-8"))
            if not cookies:
                return False
            xs = [c for c in cookies if "x.com" in c.get("domain", "")]
            if not xs:
                return False
            await page.context.add_cookies(xs)
            logger.info("X cookie 注入成功（%d 个 x.com cookie）", len(xs))
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning("X cookie 注入失败: %s", e)
            return False

    async def _ensure_logged_in(self, page) -> None:
        """若当前在登录页：先尝试 cookie 文件注入（持久登录态），再自动重登（保号自愈）。

        🔴 2026-11-29 关键修复：**注入后必须重新加载页面**。

        原实现只 add_cookies 不 reload —— 浏览器已经拿到的登录页 DOM 不会因为
        新 cookie 而改变，于是 `_is_logged_in` 看到的仍是登录页。
        更糟的是旧版 `_is_logged_in` 只看 cookie 存在就报 True，
        于是「注入成功但页面仍是登录页」这种状态被当成已登录放过去，
        后续搜索必然 0 结果。

        正确顺序：注入 -> 重新 goto 首页 -> 再判登录态 -> 仍不行才自动登录。
        """
        try:
            if await self._is_logged_in(page):
                return
            _injected = await self._inject_cookies(page)
            if _injected:
                # 注入后必须重新加载，cookie 才会对已发出的请求生效
                try:
                    await page.goto("https://x.com/home", timeout=45000, wait_until="domcontentloaded")
                    await asyncio.sleep(3)
                except Exception:
                    logger.debug("X 注入后重载失败（继续判登录态）", exc_info=True)
            if await self._is_logged_in(page):
                logger.info("X 登录态由 cookie 注入恢复")
                return
            await self._do_login(page)
        except Exception:  # noqa: BLE001
            logger.warning("X _ensure_logged_in 异常，已隔离")

    async def close(self):
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._context = None
            self._playwright = None
        # 🔴 2026-10-29：**关闭时回收磁盘**（profile 缓存 + 下载图）。
        #
        # 生产实测：`data/x_browser/profile` 达 1.2G（Cache_Data 单项 870M），
        # `downloaded/` 495 个文件 / 25M（9-02 起零清理）。
        # 两处都只会增长，而此前**没有任何清理调用点** ——
        # 只有在 close 里做才能保证「每次重启清一次」，且不影响搜索热路径。
        #
        # 放线程池：`rglob` 扫 1.2G 目录在事件循环里会卡住几百 ms（watchdog 会记 lag）。
        try:
            await asyncio.get_running_loop().run_in_executor(None, self.prune_disk)
        except Exception:  # noqa: BLE001 - 清缓存失败绝不能影响退出
            logger.debug("x_browser 磁盘清理失败（忽略）", exc_info=True)


# ---------------------------------------------------------------------------
# 单例
# ---------------------------------------------------------------------------
_x_browser: Optional[XBrowserSession] = None


def get_x_browser(core=None) -> Optional[XBrowserSession]:
    global _x_browser
    if _x_browser is None:
        cfg = None
        if core is not None:
            cfg = getattr(getattr(core, "config", None), "x_browser", None)
        if cfg is None:
            # 兜底：从默认配置构造一个禁用态，避免调用方崩溃
            from anima.core.config import XBrowserConfig
            cfg = XBrowserConfig()
        _x_browser = XBrowserSession(cfg)
    return _x_browser


def set_x_browser(core) -> Optional[XBrowserSession]:
    """启动时注入真实 core，使单例带生产配置（config.x_browser）。"""
    global _x_browser
    cfg = getattr(getattr(core, "config", None), "x_browser", None)
    if cfg is None:
        from anima.core.config import XBrowserConfig
        cfg = XBrowserConfig()
    _x_browser = XBrowserSession(cfg)
    # 保留 core 引用：供 x_search 拿 llm 做「图内容相关性」视觉过滤。
    _x_browser._core = core
    return _x_browser


def reset_x_browser() -> None:
    global _x_browser
    _x_browser = None
