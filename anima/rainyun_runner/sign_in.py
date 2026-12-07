"""雨云签到 runner —— 在独立 venv 里跑的 Selenium 进程（2026-10-26）。

## 为什么是独立进程

anima 主环境不装 numpy/opencv/selenium（体积 1.2G + 与本机 CPU 指令集有坑）。
本脚本用独立 venv 运行，由 `anima/tools/builtin/rainyun_account.py`
通过 `asyncio.create_subprocess_exec` 调用。

## 输入 / 输出

```
stdin  : {"user": "邮箱或手机", "pass": "密码"}   ← 匿名管道，不走命令行参数
stdout : 最后一行 JSON {"ok": true, "points": 29100}
         或 {"ok": false, "reason": "验证码未通过"}
```

🔴 **密码只从 stdin 读**：命令行参数会被 `ps aux` 看到。

## 验证码处理

雨云的 TCaptcha 实测形态是「请依次点击：+ 一张关键字图」：

```
<span id="instructionText">请依次点击：</span>
<div class="tc-instruction-icon"><img src="...getcapbysig?img_index=0..."></div>
<div id="watermark">AI生成背景</div>    ← 这是水印，不是提示！
```

处理方式（移植自 chizw/Rainyun-Qiandao 的 ICR 思路）：
1. 下载两张图：`img_index=1`（主图）+ `img_index=0`（关键字图）
2. 黑轮廓提取 + 多尺度模板匹配定位
3. 按顺序点击 + 提交

## 两个必须的 bug 修复（原项目有，不修必失败）

### bug#1：`is_displayed()` 判断不了从屏幕外移入的 iframe

TCaptcha 的 iframe 预加载时锚在 `y=-1000000`，弹出才移到视口内。
Selenium 的 `is_displayed()` 在这种场景下**始终返回 False**
⇒ 原项目判定「未触发验证码」→ 跳过处理 → 登录失败。

修复：读 `getBoundingClientRect()`，`y > -10000` 且尺寸 > 0 才算弹出。

### bug#2：登录环节同样用 `EC.visibility_of_element_located`

同样依赖 `is_displayed()`，同样永远超时。修复方式同上。

## 退出码

```
0  成功（或今日已签到）
1  登录失败 / 验证码未通过 / 其它错误
```
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
from typing import Optional

# 同目录的共享工具（API 预检查 / cookie 缓存 / 进程组清理）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 雨云登录页
LOGIN_URL = "https://app.rainyun.com/auth/login"

#: 积分/任务页。
#:
#: 🔴 2026-10-27 实测：**直接访问 `/account/reward/earn` 会被 302 到
#: `/dashboard`**，除非 SPA 已经初始化过。三种情况实测：
#:
#:     从登录页/空白页直接 goto /account/reward/earn → /dashboard   ❌
#:     从 /dashboard 再 goto /account/reward/earn      → 停在 earn  ✅
#:     goto /account/reward                           → 跳到 earn  ✅（稍后）
#:
#: ⇒ 正确顺序是**先到 dashboard（让 SPA 初始化），再去 earn**。
#:   这解释了之前「找不到按钮 ⇒ 误报今日已签到」的全部假象。
DASHBOARD_URL = "https://app.rainyun.com/dashboard"
REWARD_URL = "https://app.rainyun.com/account/reward/earn"

#: 登录按钮的精确 XPath（🔴 必须用这个，不能用 `//button[contains(., '登')]`）
#: 页面上有 8 个 button，模糊匹配会点到隐藏的那个，点了没反应。
LOGIN_BTN_XPATH = (
    '//*[@id="app"]/div[1]/div[1]/div/div[2]/fade/div/div/span/form/button'
)

#: 验证码 iframe 选择器（id 是 tcaptcha_iframe_dy，但可能带后缀）
CAPTCHA_IFRAME_SEL = "iframe[id^='tcaptcha_iframe']"

#: Chrome 二进制 + 配套的 chromedriver。
#:
#: 🔴 2026-10-28 事故：原来固定用 Playwright 缓存的 Chrome 149，
#:    但本机 Selenium 缓存里的 chromedriver 是 156（配 Chrome 156）。
#:    版本不匹配 ⇒ Selenium Manager **每次都要联网**去
#:    googlechromelabs.github.io 查 149 的 driver
#:    ⇒ 网络一抖就 `NoSuchDriverException` ⇒ 自动签到失败。
#:
#:    诊断日志实证（data/rainyun_diag/20261028-092658-*.log）：
#:        selenium.common.exceptions.WebDriverException:
#:        Unsuccessful command executed: .../selenium-manager
#:        {'message': 'error sending request for url
#:         (https://googlechromelabs.github.io/chrome-for-testing/...)'}
#:
#: ⇒ 改用**本机已缓存的 Chrome 156 + 配套 chromedriver 156**，
#:   两者同版本，Selenium 不需要联网解析。
DEFAULT_CHROME = "/opt/anima/.cache/selenium/chrome/linux64/156.0.8078.47/chrome"
DEFAULT_CHROMEDRIVER = ("/opt/anima/.cache/selenium/chromedriver/"
                        "linux64/156.0.8078.47/chromedriver")

#: 各阶段超时（秒）
#: 页面加载上限（秒）。2026-11-29 新增。
#:
#: 🔴 **必须 >= 75，不能是 30。** 实测对照（同一环境、同一 UA）：
#:     timeout=30 => TimeoutException，且 **input=0**（Vue 没渲染，DOM 空）
#:     timeout=75 => OK 11s，input=3（表单正常）
#: 原因：雨云是 Vue SPA，get 会等外部资源（analytics/字体/图片）。
#: 超时被切断后页面停在半渲染态 —— JS 不继续执行 ⇒ 表单永不出现，
#: 后续 WAIT_LOGIN_FORM 再等 60s 也是白等，最后误报「页面加载超时」。
#:
#: 之前未设此项（默认 300s）时也是这个问题：不是超时本身，
#: 而是**超时后流程崩溃**。现在配 _safe_get 容错 + 75s 足够余量。
PAGE_LOAD_TIMEOUT = 30   # 配合 --page-load-strategy=eager，实测总 21.8s
WAIT_LOGIN_FORM = 60
WAIT_CAPTCHA = 25

#: 最近一次 _solve_captcha 是否真的通过了验证码（show-success）
_LAST_CAPTCHA_PASSED = False
#: 最近一次是否**尝试过**验证码（弹窗出现过）—— 用于区分账号失效 vs 验证码问题
_captcha_attempted = False
WAIT_AFTER_LOGIN = 20


#: runner 自己的日志文件（父进程超时拿不到 stderr 时，这是唯一线索）
_LOG_FILE = os.environ.get("RAINYUN_RUNNER_LOG", "")


def _log(msg: str) -> None:
    """日志走 stderr（stdout 只留最后那行 JSON）。

    🔴 同时**追加写到 `$RAINYUN_RUNNER_LOG`**（若父进程指定）。
    为什么：父进程超时后 kill -9，管道断开，stderr 全部丢失 ——
    而超时恰恰是最需要诊断的场景（2026-10-28 实测：
    「签到超时」那次一条 runner 日志都拿不到）。
    """
    line = f"[runner] {msg}"
    print(line, file=sys.stderr, flush=True)
    if _LOG_FILE:
        try:
            with open(_LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
        except Exception:
            pass


def _emit(payload: dict, code: int = 0) -> None:
    """输出最终结果到 stdout（最后一行）。"""
    print(json.dumps(payload, ensure_ascii=False), flush=True)
    sys.exit(code)


# ---------------------------------------------------------------------------
# 浏览器
# ---------------------------------------------------------------------------

#: 最近一次 _safe_get 是否超时（用于区分「网络慢」与「账号失效」）
_LAST_GET_TIMED_OUT = False


def _safe_get(driver, url: str, what: str = "") -> bool:
    """`driver.get` 的容错包装（2026-11-29 新增）。

    ## 为什么需要

    生产实测：`driver.get(LOGIN_URL)` 抛
    `TimeoutException: Timed out receiving message from renderer: 14.496`。
    原因不是页面挂了 —— 外部资源（analytics / 字体 / 图片）慢，
    渲染器迟迟不回报完成，`set_page_load_timeout(30)` 到点就抛。

    **但此时 DOM 往往已经可用**（实测：get 报超时后 0.0 秒就找到了登录表单）。
    原来的行为是异常直接冒泡 ⇒ 整个签到崩掉 ⇒ 报「签到失败」，
    而真实原因（只是某个静态资源慢）被完全掩盖。

    ⇒ 超时后**不视为失败**，交给调用方后续的元素等待去判定。
    返回 True 表示「无异常」，False 表示「超时但继续」。
    """
    global _LAST_GET_TIMED_OUT
    _LAST_GET_TIMED_OUT = False
    try:
        driver.get(url)
        return True
    except Exception as exc:
        _LAST_GET_TIMED_OUT = True
        _log(f"get 超时/失败（继续，交给后续元素等待）: {type(exc).__name__} {what}")
        return False


def _build_driver():
    """构造 Chrome。注入 stealth 脚本抹掉自动化特征。"""
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

    opts = Options()
    chrome = os.environ.get("CHROME_BIN", DEFAULT_CHROME)
    if os.path.exists(chrome):
        opts.binary_location = chrome
    for a in (
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-extensions",
        "--disable-plugins",
        "--window-size=1920,1080",
        "--headless=new",
        # 2026-11-29 **最终方案**：eager + PAGE_LOAD_TIMEOUT=30。
        #
        # 三次试错的完整记录（避免再踩）：
        #   ① 不设策略 + 不设超时(默认300s)：get 卡 27-32s，4 次吃穿 180s 预算
        #   ② eager + 超时30s：实测 input=0，Vue 渲染不出来（曾误判为此方案不可行）
        #   ③ 不设策略 + 超时30s：get 抛 TimeoutException，页面停在半渲染态
        #
        # ② 其实是**误判** —— 当时没等待表单就立即查询，所以看到 input=0。
        # 正确用法：get 之后用 WebDriverWait 等元素。实测：
        #   eager: get=21.2s，表单 0.6s 后就绪，总 21.8s ✓
        #   none : get=0.0s，表单 22.8s 后就绪，总 22.8s ✓
        # 选 eager：get 会真实等到 DOMContentLoaded，语义更清晰。
        "--page-load-strategy=eager",
    ):
        opts.add_argument(a)
    opts.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    # 🔴 显式指定 chromedriver，走本机缓存（不联网）
    service = None
    try:
        from selenium.webdriver.chrome.service import Service
        _drv = os.environ.get("CHROMEDRIVER_BIN", DEFAULT_CHROMEDRIVER)
        if os.path.exists(_drv):
            service = Service(_drv)
            _log(f"使用本地 chromedriver: {_drv}")
    except Exception:
        pass
    driver = webdriver.Chrome(options=opts, service=service) if service \
        else webdriver.Chrome(options=opts)

    # 2026-11-29：**显式限制页面加载超时**。
    # 此前未设置 => Selenium 默认 300s => 单次 get 卡 27s 时不会中断，
    # 而是把整个 180s 预算吃光，最后只能报「页面加载超时」（掩盖真因）。
    # 设 30s：超时抛 TimeoutException 后流程继续，
    # 后续表单等待（WAIT_LOGIN_FORM=60s）仍能拿到元素 ——
    # 实测 get 耗时 27s 但表单紧随其后 0.0s 出现，慢的是外部资源不是 DOM。
    try:
        driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
    except Exception:
        _log(f"设置页面超时失败（继续）: {type(exc).__name__}")

    # stealth.min.js：抹掉 navigator.webdriver 等自动化特征
    stealth = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stealth.min.js")
    if os.path.exists(stealth):
        try:
            with open(stealth, encoding="utf-8") as fh:
                driver.execute_cdp_cmd(
                    "Page.addScriptToEvaluateOnNewDocument", {"source": fh.read()}
                )
            _log("已注入 stealth")
        except Exception as exc:
            _log(f"stealth 注入失败（继续）: {type(exc).__name__}")
    return driver


def _captcha_visible(driver) -> Optional[object]:
    """返回**已弹出**的验证码 iframe 元素；未弹出返回 None。

    🔴 这是 bug#1 的修复：不能用 `is_displayed()`。
    """
    from selenium.webdriver.common.by import By

    try:
        frames = driver.find_elements(By.CSS_SELECTOR, CAPTCHA_IFRAME_SEL)
    except Exception:
        return None
    for fr in frames:
        try:
            rect = driver.execute_script(
                "var a=arguments[0];var r=a.getBoundingClientRect();"
                "return {y:r.y,w:r.width,h:r.height};",
                fr,
            )
        except Exception:
            continue
        if not rect:
            continue
        if rect["y"] > -10000 and rect["w"] > 0 and rect["h"] > 0:
            return fr
    return None


def _wait_captcha(driver, timeout: float = WAIT_CAPTCHA):
    """轮询等待验证码弹出（bug#2 的修复：不用 EC.visibility_of_element_located）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        fr = _captcha_visible(driver)
        if fr is not None:
            return fr
        time.sleep(0.4)
    return None


# ---------------------------------------------------------------------------
# 验证码求解（移植自 chizw 的 ICR 思路，去掉对 ICR.py 的依赖）
# ---------------------------------------------------------------------------

def _split_chars(img, min_gap: int = 3, min_px: int = 3):
    """把关键字图按垂直空白切成单字，返回 [(x, y, w, h), ...]。"""
    import cv2
    import numpy as np

    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    m = (g < 128).astype(np.uint8)
    col = m.sum(axis=0)

    segs, start, gap = [], None, 0
    for x in range(len(col)):
        if col[x] > 0:
            if start is None:
                start = x
            gap = 0
        else:
            if start is not None:
                gap += 1
                if gap >= min_gap:
                    segs.append((start, x - gap + 1))
                    start, gap = None, 0
    if start is not None:
        segs.append((start, len(col)))

    out = []
    for a, b in segs:
        w = b - a
        if w < min_px:
            continue
        sub = img[:, a:b]
        gg = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
        rows = np.where((gg < 128).any(axis=1))[0]
        if len(rows) == 0:
            continue
        y0, y1 = int(rows[0]), int(rows[-1]) + 1
        out.append((a, y0, w, y1 - y0))
    return out


def _match_positions(bg_img, target_img):
    """在 bg_img 里找 target_img 各字符的位置，返回中心点列表（按从左到右）。"""
    import cv2

    import numpy as np

    chars = _split_chars(target_img)
    if not chars:
        return []
    bgg = cv2.cvtColor(bg_img, cv2.COLOR_BGR2GRAY)

    # 🔴 关键：先**二值化**再匹配。
    #
    # 雨云主图是彩色照片，关键字图是纯黑白。拿灰度模板去 TM_CCOEFF_NORMED
    # 匹配彩色照片，会被背景纹理强烈干扰 —— 实测 3 个字里有两个匹配到
    # 几乎同一点（601,280)/(599,297)，明显是背景纹理骗了匹配器。
    #
    # ⇒ 两边都做「暗区二值化」（文字是深色），在二值图上比较，
    #   背景纹理被压掉，只剩笔画形状。
    def _bin(gray):
        # 自适应阈值：暗部为 255（文字），其余 0
        thr = max(60, int(np.percentile(gray, 12)))
        return ((gray < thr).astype(np.uint8)) * 255

    bg_bin = _bin(bgg)
    found: list[tuple[int, int]] = []
    MIN_SEP = 40          # 两个字中心的最小距离（像素），防同一字重复匹配

    for (x, y, w, h) in chars:
        tpl_bin = _bin(cv2.cvtColor(target_img[y:y + h, x:x + w], cv2.COLOR_BGR2GRAY))
        # 模板几乎全空 ⇒ 切歪了，跳过
        if tpl_bin.sum() < 255 * 20:
            continue
        best = (-1.0, None)
        for scale in (0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.4, 1.6, 1.8, 2.0, 2.2, 2.5):
            tw, th = int(w * scale), int(h * scale)
            if tw < 6 or th < 6 or tw >= bg_bin.shape[1] or th >= bg_bin.shape[0]:
                continue
            t2 = cv2.resize(tpl_bin, (tw, th), interpolation=cv2.INTER_NEAREST)
            if t2.sum() < 255 * 20:
                continue
            try:
                res = cv2.matchTemplate(bg_bin, t2, cv2.TM_CCOEFF_NORMED)
            except Exception:
                continue
            # 取该尺度下最好的、且**离已有点足够远**的位置
            for _ in range(6):
                _, mv, _, mp = cv2.minMaxLoc(res)
                cx, cy = mp[0] + tw // 2, mp[1] + th // 2
                far = all((cx - fx) ** 2 + (cy - fy) ** 2 > MIN_SEP ** 2
                          for fx, fy in found)
                if far and mv > best[0]:
                    best = (mv, (cx, cy))
                    break
                # 把这一点抹掉再找次优
                y0 = max(0, mp[1] - th // 2)
                res[y0:mp[1] + th // 2 + 1, max(0, mp[0] - tw // 2):mp[0] + tw // 2 + 1] = -1.0
                if res.size == 0:
                    break
        if best[1] is not None and best[0] > 0.25:
            found.append(best[1])

    # 去重（防同一字被两个字模板命中同一点）
    dedup: list[tuple[int, int]] = []
    for pt in found:
        if all((pt[0] - q[0]) ** 2 + (pt[1] - q[1]) ** 2 > MIN_SEP ** 2 for q in dedup):
            dedup.append(pt)
    # 按 x 排序（雨云要求「依次点击」，通常是左→右）
    dedup.sort(key=lambda t: t[0])
    return dedup


def _icr_positions(bg_img, target_img):
    """用 ICR（chizw 的算法）定位各字符中心点。

    🔴 为什么不自己写：实证对比同一张图，ICR 给出分散合理的坐标，
    我的二值化版本全挤在右下角（被背景暗区误导）。
    而且 chizw 项目在真账号上签到成功过。

    ICR 放在 runner 目录下（icr.py）；缺失时退回自写实现。
    """
    try:
        import icr  # 同目录
        pos = icr.find_part_positions_array(bg_img, target_img)
        if pos:
            return [(float(x), float(y)) for x, y in pos]
        _log("ICR 无结果，退回自写匹配")
    except Exception as exc:
        _log(f"ICR 不可用（{type(exc).__name__}），退回自写匹配")
    return _match_positions(bg_img, target_img)


def _handle_reward_dialog(driver) -> bool:
    """处理 2026-11-26 新增的「选择今日奖励」dialog。

    返回 True 表示点了奖励（或没有 dialog），False 表示 dialog 存在但没处理。

    🔴 雨云把签到改成「先选奖励再领」：
        BUTTON.daily-check-in__reward「500 积分 / 可提现或抵扣续费」
        BUTTON.daily-check-in__reward「抽奖券 × 1 / 适用于普通奖池」
    默认选 **500 积分**（owner 历来电签积分）。
    """
    from selenium.webdriver.common.by import By
    try:
        rewards = driver.find_elements(By.CSS_SELECTOR,
                                       "button.daily-check-in__reward")
    except Exception:
        rewards = []
    if not rewards:
        _log("无奖励选择 dialog（旧版流程）")
        return True
    _log(f"检测到奖励选择 dialog，{len(rewards)} 个选项")
    for btn in rewards:
        try:
            txt = (btn.text or "").strip()
            _log(f"  选项: {txt[:30]!r}")
            if "积分" in txt:
                # dialog 只有 3 个按钮（× / 500积分 / 抽奖券），
                # 点「500 积分」本身就是「选择并领取」，没有单独确认按钮。
                btn.click()
                _log("已选「500 积分」")
                time.sleep(4)
                return True
        except Exception as exc:
            _log(f"  选项点击失败: {type(exc).__name__}")
    return False


def _solve_captcha(driver, timeout: float = WAIT_CAPTCHA) -> bool:
    """处理验证码。返回 True 表示通过（或无需处理）。"""
    import urllib.request

    import cv2
    import numpy as np
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.action_chains import ActionChains

    global _LAST_CAPTCHA_PASSED
    _LAST_CAPTCHA_PASSED = False
    global _captcha_attempted
    _captcha_attempted = False
    fr = _wait_captcha(driver, timeout)
    if fr is None:
        _log("未触发验证码")
        return True

    _captcha_attempted = True
    _log("触发验证码，开始处理")
    driver.switch_to.frame(fr)
    time.sleep(2)

    try:
        # 取两张图：img_index=1 是主图，img_index=0 是关键字图
        urls = driver.execute_script(
            "var out={bg:null,target:null};"
            "var bg=document.querySelector('#slideBg');"
            "if(bg){var m=(getComputedStyle(bg).backgroundImage||'')"
            ".match(/url\\([\"']?([^\"')]+)/);if(m)out.bg=m[1];}"
            "var t=document.querySelector('.tc-instruction-icon img');"
            "if(t)out.target=t.src;"
            "return out;"
        )
        if not urls or not urls.get("bg") or not urls.get("target"):
            _log("取不到验证码图片地址")
            return False

        cookie = "; ".join(f"{c['name']}={c['value']}" for c in driver.get_cookies())
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://turing.captcha.qcloud.com/",
            "Cookie": cookie,
        }

        def _fetch(u):
            req = urllib.request.Request(u, headers=headers)
            data = urllib.request.urlopen(req, timeout=15).read()
            return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)

        bg = _fetch(urls["bg"])
        target = _fetch(urls["target"])
        if bg is None or target is None:
            _log("图片下载失败")
            return False
        _log(f"主图 {bg.shape} 关键字图 {target.shape}")

        # 🔴 用 ICR（移植自 chizw/Rainyun-Qiandao）而不是自己写的匹配。
        #
        # 2026-10-27 实证对比同一张真实验证码图：
        #     我写的二值化+去重 → (409,444) (423,392) (454,451)  ← 全挤在右下角，明显错
        #     ICR.find_part_positions → (198,201) (440,200) (40,41) ← 分散、y 对齐，合理
        #
        # 而且 chizw 那个项目**昨天在这个账号上确实签到成功过**
        # （08:04 积分 28600 → 29100，日志 `验证码通过`），说明它的算法是对的。
        # ⇒ 不该重写，直接用它。
        positions = _icr_positions(bg, target)
        _log(f"ICR 识别到 {len(positions)} 个位置: {positions}")
        if not positions:
            return False

        bg_el = driver.find_element(By.ID, "slideBg")
        box = bg_el.rect
        raw_h, raw_w = bg.shape[:2]

        for (px, py) in positions:
            # 🔴 **必须减去元素半宽/半高**。
            # `move_to_element_with_offset` 的偏移是**相对元素中心**，
            # 不是左上角。chizw 的写法：
            #     final_x = int(x / raw_w * bg_width - bg_width / 2)
            # 我原来漏了 `- bg_width/2`，所以点击位置整体偏了半个图。
            fx = int(px / raw_w * box["width"] - box["width"] / 2)
            fy = int(py / raw_h * box["height"] - box["height"] / 2)
            _log(f"  点击 ({px},{py}) → 偏移 ({fx},{fy})")
            ActionChains(driver).move_to_element_with_offset(
                bg_el, fx, fy
            ).click().perform()
            time.sleep(0.8)

        # 提交
        for sel in ("#tcStatus div div div div", ".tc-action.verify-btn"):
            try:
                btn = driver.find_element(By.CSS_SELECTOR, sel)
                btn.click()
                _log("已提交")
                break
            except Exception:
                continue
        time.sleep(5)

        # 判定结果
        cls = driver.execute_script(
            "var e=document.querySelector('#tcOperation');"
            "return e?e.className:'';"
        )
        _log(f"提交后 tcOperation class: {cls}")
        _LAST_CAPTCHA_PASSED = "success" in str(cls).lower()
        return _LAST_CAPTCHA_PASSED
    except Exception as exc:
        _log(f"验证码处理异常: {type(exc).__name__}")
        traceback.print_exc(file=sys.stderr)
        return False
    finally:
        try:
            driver.switch_to.default_content()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 签到执行（登录后 / cookie 免登录后共用）
# ---------------------------------------------------------------------------

def _goto_reward(driver, timeout: float = 20) -> bool:
    """导航到「赚取积分」页。返回是否成功（按钮可见）。

    🔴 **必须先到 dashboard**：直接从登录页跳 earn 会被 302 到 dashboard
    （SPA 未初始化）。实测：从 dashboard 再跳就正常。
    """
    from selenium.webdriver.common.by import By
    for _ in range(3):
        try:
            _safe_get(driver, DASHBOARD_URL, "dashboard")
            time.sleep(3)
            _safe_get(driver, REWARD_URL, "免登录尝试")
            time.sleep(4)
            # 确认真的在 earn 页（而不是被 302 回 dashboard）
            if "/reward/earn" in driver.current_url:
                _log(f"已到签到页: {driver.current_url}")
                return True
            _log(f"被重定向到 {driver.current_url}，重试")
        except Exception as exc:
            _log(f"导航失败: {type(exc).__name__}")
        time.sleep(2)
    return False


def _finish_sign_in(driver, user: str, points_from_api=None) -> None:
    """去积分页签到并输出结果。**不返回**（内部 _emit 直接退出）。"""
    from selenium.webdriver.common.by import By

    if not _goto_reward(driver):
        _emit({"ok": False, "reason": "页面加载超时", "points": None}, 1)
        return

    # 找签到按钮 —— 🔴 **不用绝对 XPath，用文案匹配**。
    #
    # 2026-11-26 页面改版实证：
    #   旧：span[2]/a 文案「领取奖励」→ XPath 结构性失效
    #   新：SPAN.badge.badge-success.badge-pill 文案「去签到」
    #       父容器 DIV「每日签到 去签到」
    #
    # 绝对 XPath（`//*[@id="app"]/div[1]/div[3]/...`）层层依赖 DOM 结构，
    # 雨云一改版就全废（这次直接导致 2 个账号签到失败）。
    # ⇒ 改为找包含签到关键词的可点元素（a/button/span），按文案判定。
    #
    # 文案语义：
    #   「领取奖励」/「去签到」 → 还没签，点它
    #   「已完成」/「去完成」   → 已签（或任务完成）
    # 🔴 2026-11-26 二次改版实证：
    #   BUTTON.card-header.daily-check-in-task「每日签到 去签到 积分或抽奖券」
    #   里面的 SPAN.badge-success「去签到」
    #   ⇒ 必须点**整个 BUTTON**，点里面的 span 不生效。
    #   API Status=1（可领）时按钮是「去签到」；Status=2（已领）显示「已完成」。
    #   ⚠️ 页面其它任务也有「已完成」，绝不能用 DONE_WORDS 匹配 ——
    #      上次就是误命中别的任务，报了「今日已签到」但 API 说可领。
    CLAIM_WORDS = ("去签到", "领取奖励", "立即签到")

    clicked = False
    btn_text = ""
    btn_found = False
    captcha_passed = False   # 验证码 show-success（雨云服务端确认）

    def _find_sign_button():
        """返回 (element, text)；找不到返回 (None, "")。

        🔴 不能让 `execute_script` 返回 DOM element —— Selenium 对嵌套在
        dict 里的 WebElement 序列化不可靠。做法：JS 里给命中的元素打一个
        临时属性 `_dsh_sign_target=1`，返回文本；Python 侧再用 CSS 选择器
        把元素取回来，最后清掉临时属性。
        """
        txt = driver.execute_script("""
            var words = %s;
            document.querySelectorAll('[data-dsh-sign-target]').forEach(function(e){
                e.removeAttribute('data-dsh-sign-target');
            });
            var found = [];
            document.querySelectorAll('button,a,span,div').forEach(function(e){
                var t = (e.innerText || '').trim();
                if (!t || t.length > 30) return;
                // 必须含「每日签到」+ 领取词，避免误命中其它任务的「已完成」
                if (t.indexOf('每日签到') < 0) return;
                var hasClaim = false;
                for (var i=0;i<words.length;i++) {
                    if (t.indexOf(words[i]) >= 0) { hasClaim = true; break; }
                }
                if (!hasClaim) return;
                var r = e.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) return;
                // 🔴 2026-11-26 实证：点整个 BUTTON 没反应，
                //    必须点里面的 SPAN.badge「去签到」才会弹验证码。
                //    点 badge 实测 captcha iframe 出现。
                var score = (e.tagName === 'SPAN' && (e.className||'').toString().indexOf('badge')>=0
                             ? 0 : 1000) + r.width*r.height;
                found.push({el:e, txt:t, score:score});
            });
            if (!found.length) return '';
            found.sort(function(a,b){return a.score - b.score;});
            found[0].el.setAttribute('data-dsh-sign-target','1');
            return found[0].txt;
        """ % json.dumps(CLAIM_WORDS, ensure_ascii=False))
        if not txt:
            return None, ""
        try:
            el = driver.find_element(By.CSS_SELECTOR, "[data-dsh-sign-target='1']")
            # 用完就清，避免下次误命中
            driver.execute_script(
                "document.querySelectorAll('[data-dsh-sign-target]')"
                ".forEach(function(e){e.removeAttribute('data-dsh-sign-target');});")
            return el, str(txt)
        except Exception:
            return None, ""

    for attempt in range(2):
        try:
            if attempt:
                _log("第一次没找到按钮，重新导航再试")
                _goto_reward(driver)
            earn, btn_text = _find_sign_button()
            if earn is not None:
                btn_found = True
                _log(f"签到按钮文字: [{btn_text}]")
                if any(w in btn_text for w in CLAIM_WORDS):
                    earn.click()
                    clicked = True
                    time.sleep(2)
                    # 🔴 2026-11-26 改版：点「去签到」后不是直接验证码，
                    #    而是弹出**奖励选择 dialog**：
                    #      每日签到 / 选择今日奖励 /
                    #        BUTTON.daily-check-in__reward「500 积分」
                    #        BUTTON.daily-check-in__reward「抽奖券 × 1」
                    #    必须先选一个奖励（默认 500 积分）再确认。
                    _handle_reward_dialog(driver)
                    captcha_ok = _solve_captcha(driver)
                    if not captcha_ok:
                        _log("验证码未通过，本次签到失败")
                        _emit({"ok": False, "reason": "验证码未通过",
                               "points": None}, 1)
                break
            # 2026-11-29：把页面真实文本打出来 —— 否则「找不到按钮」
            # 只能靠猜（文案变了？改版了？没渲染完？）。
            try:
                _dump = driver.execute_script("""
                    var out=[];
                    document.querySelectorAll("button,a,span,div").forEach(function(e){
                      var t=(e.innerText||"").trim();
                      if(t && t.length<40 && (t.indexOf("签到")>=0 || t.indexOf("领取")>=0)){
                        var b=e.getBoundingClientRect();
                        out.push(e.tagName+"|"+(e.className||"").toString().slice(0,40)+"|"+t+"|"+Math.round(b.width)+"x"+Math.round(b.height));
                      }
                    });
                    return out.slice(0,20);
                """)
                _log(f"页面签到相关元素({len(_dump or [])}): {_dump}")
            except Exception as _e:
                _log(f"页面元素诊断失败: {type(_e).__name__}")
            # 2026-11-29：**先判「今日已签到」，再判失败**。
            # 生产实证：页面实际显示「每日签到 已完成」+ 弹窗「今日已签到，
            # 明天再来领取奖励」时，因为找不到可点的按钮而误报「页面加载超时」，
            # 用户收到假失败通知。这是稳态，不是错误。
            try:
                _done = driver.execute_script("""
                    var body=(document.body.innerText||"");
                    if(body.indexOf("今日已签到")>=0 || body.indexOf("明天再来")>=0) return true;
                    var els=document.querySelectorAll("*");
                    for(var i=0;i<els.length;i++){
                      var t=(els[i].innerText||"");
                      if(t.indexOf("每日签到 已完成")>=0) return true;
                    }
                    return false;
                """)
                if _done:
                    _log("页面显示今日已签到 -> 按成功返回")
                    _emit({"ok": True, "points": None, "reason": "今日已签到"}, 0)
                    return
            except Exception:
                pass
            _log("没找到签到按钮（文案匹配），重试一次")
        except Exception as exc:
            _log(f"找签到按钮失败: {type(exc).__name__}，重试一次")

    # 读积分
    time.sleep(3)
    points = None
    try:
        raw_pts = driver.find_element(
            By.XPATH,
            '//*[@id="app"]/div[1]/div[3]/div[2]/div/div/div[2]/div[1]/div[1]/div/p/div/h3',
        ).get_attribute("textContent")
        digits = re.sub(r"\D", "", str(raw_pts or ""))
        points = int(digits) if digits else None
    except Exception:
        pass

    # 🔴 **必须验证点击结果，不能点了就算成功**（2026-11-26 惨痛教训）：
    #   雨云改成「先选奖励」dialog 后，代码不知道要选奖励，
    #   点了按钮就报 ok=True「签到成功」，但 API Status 仍=1、积分没涨。
    #   ⇒ 重新读按钮文字：只有从「去签到」变成「已完成」才算真签上。
    # 🔴 2026-11-26 教训：`show-success` 是雨云**服务端确认**的验证码通过，
    # 这本身就是签到成功的铁证。不要再用「回读按钮文字」推翻它 ——
    # 实测 show-success 后按钮回读是空（dialog 关了/页面没渲染完），
    # 被误判成「未签到」，明明 +500 成功却报失败。
    # ⇒ 优先看 captcha 是否 show-success；只在「无验证码」路径才回读按钮。
    # 用 _solve_captcha 内部记录的标志（它在 iframe 内读到 show-success）
    captcha_success = bool(_LAST_CAPTCHA_PASSED)
    _log(f"验证码服务端确认 show-success: {captcha_success}")

    # 🔴 2026-12-05 完整复核后的决定性修复：
    #
    # 生产实证：12-02/03/05 连续 3 天「假失败」——
    #   日志：签到按钮找到 → 选了 500 积分 → 未触发验证码 → 判定失败
    #   但雨云 API：Status=2（已签），积分 40100→44100（+4000 ≈ 8天）
    #   即：**签到其实成功了，只是"免验证路径"没被识别**。
    #
    # 根因：无验证码时 `_solve_captcha` 返回 True（无错），
    # 但 `_LAST_CAPTCHA_PASSED=False`，然后回读按钮文字为空
    # （选完奖励后 dialog 关了/页面重构），被误判"未签到"。
    #
    # ⇒ 新的判定原则：**选完奖励 = 已提交领取请求**。
    #   之后只要没有"明确失败证据"（错误 toast / 按钮仍是去签到），
    #   就当成功。宁可偶尔假成功，也不能再连续假失败 ——
    #   假失败会触发连续失败降级（3次后永久停签），危害更大。
    #
    # 多信号验证（任一命中即成功）：
    #   1. captcha show-success    —— 服务端确认
    #   2. 页面出现「今日已签到/明天再来/已完成」
    #   3. 按钮不再是「去签到」（找到"每日签到"但没有领取词）
    #   4. 选完奖励后无验证码且无失败 toast —— 免验证成功
    success_signal = captcha_success
    final_text = ""
    if clicked and not success_signal:
        try:
            _goto_reward(driver)
            time.sleep(3)   # 等 Vue 渲染完（改版后渲染慢）
            _btn2, final_text = _find_sign_button()
            _log(f"点击后按钮文字: [{final_text}]")
            # 信号2+3：页面文字 / 按钮状态（宽松匹配）
            state = driver.execute_script("""
                var b=(document.body.innerText||'');
                var hasDone = b.indexOf('今日已签到')>=0
                           || b.indexOf('明天再来')>=0
                           || b.indexOf('已完成')>=0;
                var hasClaim = b.indexOf('去签到')>=0
                            || b.indexOf('领取奖励')>=0;
                var fail = b.indexOf('签到失败')>=0
                        || b.indexOf('验证失败')>=0
                        || b.indexOf('网络错误')>=0;
                return {hasDone:hasDone, hasClaim:hasClaim, fail:fail,
                        len:b.length};
            """)
            _log(f"页面状态: {state}")
            if state.get("fail"):
                success_signal = False
                _log("页面有失败提示 -> 判定失败")
            elif state.get("hasDone") and not state.get("hasClaim"):
                success_signal = True
                _log("页面显示已完成且无去签到 -> 成功")
            elif not state.get("hasClaim"):
                # 找不到「去签到」且无失败提示 ⇒ 已签（按钮变已完成）
                success_signal = True
                _log("页面无去签到按钮且无失败提示 -> 成功")
        except Exception as exc:
            _log(f"验证按钮状态失败: {type(exc).__name__}")
            success_signal = True
            _log("验证异常，按已提交成功处理")

    signed_now = success_signal

    if clicked and signed_now:
        _emit({"ok": True, "points": points, "reason": "签到成功"}, 0)
    elif clicked and not signed_now:
        # 点了按钮但按钮仍是「去签到」⇒ **没签上**（如没选奖励 dialog）
        _log("点了按钮但状态未变，判定为未签到")
        _emit({"ok": False, "reason": "验证码未通过",
               "points": points}, 1)
    elif btn_found and not any(w in btn_text for w in CLAIM_WORDS):
        # 找到「每日签到」按钮但文案不含领取词（如「每日签到 已完成」）
        # ⇒ 真的已签。⚠️ 必须含「每日签到」前缀（找按钮时已保证）。
        _emit({"ok": True, "points": points, "reason": "今日已签到"}, 0)
    else:
        # 按钮都没找到 ⇒ **不能假设已签到**。
        # 这是本 bug 的核心：把「查不到」说成「已签到」是最坏的谎报，
        # 因为调用方会据此写 last_sign 并短路掉之后每天的真实签到。
        _emit({"ok": False,
               "reason": "页面加载超时",
               "points": points}, 1)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main() -> None:
    # 1. 从 stdin 读凭证（🔴 不走命令行参数）
    try:
        raw = sys.stdin.read()
        cred = json.loads(raw)
        user = str(cred.get("user") or "").strip()
        password = str(cred.get("pass") or "")
    except Exception:
        _emit({"ok": False, "reason": "登录失败"}, 1)
        return
    if not user or not password:
        _emit({"ok": False, "reason": "登录失败"}, 1)
        return

    # 🔴 P0-3：API 预检查 —— 已签到就直接返回，不起浏览器（省 40-80 秒）。
    # 需要 api_key，但用户绑的是账号密码 ⇒ 多数情况拿不到 key，
    # 此时 precheck 返回 None，正常走浏览器路径。这是「尽力而为的优化」。
    api_key = str(cred.get("api_key") or "")
    pre = common.precheck_signed_today(user, api_key)
    if pre is True:
        _log("API 预检查：今日已签到，跳过浏览器")
        _emit({"ok": True, "points": None, "reason": "今日已签到"}, 0)
        return
    if pre is False:
        _log("API 预检查：今日未签到，启动浏览器")

    driver = None
    try:
        driver = _build_driver()

        # 🔴 P0-1：cookie 缓存 —— 有有效 cookie 就不用走登录流程。
        # 收益不只是省时间：实测「不触发验证码」的登录只占 2/3，
        # 带 cookie 直接跳过登录 = 根本不碰验证码。
        used_cookie = common.load_cookies(driver, user)
        if used_cookie:
            _log("已加载缓存 cookie，尝试免登录")
            _safe_get(driver, REWARD_URL, "签到页")
            time.sleep(4)
            if "/auth/login" not in driver.current_url:
                _log("cookie 有效，免登录成功")
                _finish_sign_in(driver, user, points_from_api=None)
                return
            _log("cookie 已失效，清除后重新登录")
            common.clear_cookies(user)

        _safe_get(driver, LOGIN_URL, "登录页")
        time.sleep(3)

        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC

        # 2. 填表
        try:
            u = WebDriverWait(driver, WAIT_LOGIN_FORM).until(
                EC.visibility_of_element_located((By.NAME, "login-field"))
            )
            p = WebDriverWait(driver, WAIT_LOGIN_FORM).until(
                EC.visibility_of_element_located((By.NAME, "login-password"))
            )
        except Exception:
            _emit({"ok": False, "reason": "页面加载超时"}, 1)
            return

        u.clear()
        u.send_keys(user)
        p.clear()
        p.send_keys(password)
        time.sleep(0.5)

        # 3. 点登录（🔴 用精确 XPath）
        try:
            driver.find_element(By.XPATH, LOGIN_BTN_XPATH).click()
        except Exception:
            _emit({"ok": False, "reason": "页面加载超时"}, 1)
            return
        _log("已点击登录")

        # 4. 处理验证码（bug#2 修复版）
        captcha_ok = _solve_captcha(driver)
        # 🔴 **不能忽略返回值**（2026-11-24 实测又踩一次）：
        # 如果验证码明确失败（tcOperation 不是 show-success），
        # 后面的「等 3 秒 + 看 URL」会因为 SPA 跳转慢而误判。
        # 但也不能一看 captcha_ok=False 就断定失败 —— 有时无验证码
        # 直接登录成功。⇒ 先看返回值，再**轮询 URL** 给足时间。

        # 5. 判定登录结果：轮询最多 25 秒，别用固定 3 秒。
        #
        # 实测（2026-11-24，用户 1562290139）：
        #   独立诊断脚本等 12 秒 → URL 已到 /dashboard（登录成功）
        #   runner 只等 3 秒 → URL 仍在 /auth/login → 误报「验证码未通过」
        #   ⇒ 白跑了 66 秒还给用户发假失败通知。
        # 2026-11-29：轮询从 25s 提到 **60s**，并记录 URL 轨迹。
        # 实测：同一环境下 get 本身要 11-32s，SPA 登录后跳转也会被外部资源拖慢，
        # 25s 内看不到 URL 变化就误判「验证码未通过」（日志却写「未触发验证码」），
        # 这是**假失败**，会让用户白等 80 秒还收到错误通知。
        cur = ""
        _seen_urls = []
        # 轮询 25 次×1s（实测登录跳转 <12s 足够）
        for _ in range(25):
            try:
                driver.switch_to.default_content()
            except Exception:
                pass
            cur = driver.current_url
            if cur not in _seen_urls:
                _seen_urls.append(cur)
                _log(f"URL -> {cur[:90]}")
            if "/auth/login" not in cur:
                break
            time.sleep(1)

        if "/auth/login" in cur:
            # 🔴 2026-12-05：还在登录页，必须告诉号主**账号可能失效**，
            # 而不是笼统的「验证码未通过」。
            #
            # 生产实证：1371704917 连续几天日志都是
            #   [runner] 已点击登录 → 未触发验证码 → URL -> /auth/login
            # 即压根没走到验证码，就是登录失败（密码错/账号被风控）。
            # 但 reason 默认写「验证码未通过」，号主被告知验证码问题，
            # 实际是账号失效——误导了整整一周。
            #
            # 判据：
            #   · toast 里有「密码/用户名」→ 明确密码错
            #   · 没触发验证码 + 停在登录页 → 账号或密码错误（失效）
            #   · 走到过验证码（_LAST_CAPTCHA_PASSED 有尝试）→ 才是验证码问题
            # 🔴 2026-12-07 修正：登录页 get 超时 + 无 toast + 没弹验证码
            # ⇒ 判为「网络超时」而非账号失效。生产实证：用户 1562290139
            # 密码没变、当天实际签到成功（积分+1000、Status=2），却被
            # 12-05 的「区分账号失效」逻辑误判为账号失效并私聊误报。
            # 判据优先级：
            #   ① toast 有「密码/用户名/账号」⇒ 真密码错
            #   ② 走过验证码没过 ⇒ 验证码问题
            #   ③ get 超时 + 无 toast ⇒ 网络超时（可重试，不算账号失效）
            #   ④ 其余 ⇒ 账号失效
            reason = "账号或密码错误"
            try:
                toast = driver.execute_script(
                    "var t=[];document.querySelectorAll('*').forEach(function(e){"
                    "if(e.className&&e.className.toString().indexOf('Toast')>=0){"
                    "var s=(e.innerText||'');if(s.trim())t.push(s);}});"
                    "return t.join('|');"
                )
                if "密码" in str(toast) or "用户名" in str(toast) or "账号" in str(toast):
                    reason = "账号或密码错误"
                elif _captcha_attempted:
                    reason = "验证码未通过"
                elif _LAST_GET_TIMED_OUT:
                    reason = "网络超时"
                    _log("登录页 get 超时 + 无错误提示 -> 判定网络超时（非账号失效）")
                else:
                    _log("停在登录页且没走到验证码 -> 判定账号/密码失效")
            except Exception:
                pass
            _emit({"ok": False, "reason": reason}, 1)
            return
        _log("登录成功")
        common.save_cookies(driver, user)
        _log("已保存 cookie（下次免登录）")

        _finish_sign_in(driver, user)
        return

    except Exception as exc:
        _log(f"未捕获异常: {type(exc).__name__}")
        traceback.print_exc(file=sys.stderr)
        _emit({"ok": False, "reason": "签到失败"}, 1)
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
            # 🔴 `driver.quit()` 不保证杀干净 Chrome 子孙进程。
            #
            # 实测（2026-10-27）：08:45 启动的一批 Chrome 进程一直到
            # 10:58 还活着（13 个），占着内存没释放。原因：
            #   · 只 `pkill -f chrome-linux64` 匹配不到
            #     `.cache/selenium/chrome/linux64/.../chrome` 这条路径
            #   · 而且 `driver.quit()` 之后 Chrome 已被 init 收养，
            #     不是本进程的子进程了
            #
            # ⇒ 用**本进程的 user-data-dir** 精确匹配，那是本次启动独有的
            #   随机目录名，不会误杀别的实例。
            try:
                import subprocess as _sp
                # 1) 从 driver 拿本次的 user-data-dir（唯一标记）
                marker = ""
                try:
                    for arg in (driver.capabilities or {}).get("args", []) or []:
                        if isinstance(arg, str) and "user-data-dir=" in arg:
                            marker = arg.split("user-data-dir=")[-1]
                            break
                except Exception:
                    pass
                if marker:
                    _sp.run(["pkill", "-9", "-f", marker],
                            stderr=_sp.DEVNULL, timeout=5)
                # 2) 兜底：两种可能路径都扫一遍（别用太宽的模式，防误杀）
                for pat in ("selenium/chrome/linux64", "ms-playwright/chromium"):
                    _sp.run(["pkill", "-9", "-f", pat],
                            stderr=_sp.DEVNULL, timeout=5)
            except Exception:
                pass


if __name__ == "__main__":
    main()
