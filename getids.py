#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
getids.py —— 抖音 ID 采集器
合集 / 用户主页 / 抖音号  ->  全部视频 ID（按顺序写入 "output/ids/<名字>.txt"）

支持的目标（自动识别，也可用 --type 强制指定）
------------------------------------------------
  1) 合集：19 位合集 ID 或合集链接
       python3 getids.py 7640686118442125375
       python3 getids.py https://www.douyin.com/collection/7640686118442125375

  2) 用户主页链接
       python3 getids.py https://www.douyin.com/user/MS4wLjABAAAA...

  3) 用户 sec_uid
       python3 getids.py MS4wLjABAAAAbDI_4eSNqMmPw4hnqd2A9Pyd_CkFJVF8wIMw4hCu2bHuuxjBvaoG7pZMbWdoQey_

  4) 抖音号（主页上显示的抖音号，纯数字/字母）
       python3 getids.py 49226450213

参数
----
  --type auto|mix|user   强制指定类型（纯数字既像合集 ID 又像抖音号时用）
  --headless             不弹浏览器、不等回车（登录态已保存时可直接跑）
  --total N              合集总集数（可选，脚本会先尝试自动读取）
  --out PATH             指定输出文件（默认 "output/ids/<合集ID 或 抖音号>.txt"）
  --limit N              最多取前 N 个（调试用）

输出
----
  一行、空格分隔的视频 ID，和旧版格式完全一致，可直接交给：
      python3 getvideos.py --from-file "output/ids/<文件名>.txt"

原理
----
  和 getvideos.py 共用登录态（~/.dy_downloader/chrome-profile），两个脚本不要同时跑。
  用本机 Chrome 打开目标页面后，在页面内直接请求抖音自己的接口拿 ID：
    - 合集：/aweme/v1/web/mix/aweme/         （缺集时再逐集打开 /collection/<id>/<n> 补齐）
    - 用户：/aweme/v1/web/aweme/post/        （按 max_cursor 翻页直到 has_more=0）
    - 抖音号：先用移动端用户信息接口把抖音号解析成 sec_uid，再走用户模式。
"""
import argparse
import asyncio
import json
import os
import re
import shutil
import sys
from pathlib import Path

# 本机 macOS 12 跑不了 Playwright 自带的 node，改用系统 node 做 driver（必须在启动 playwright 前设置）
if not os.environ.get("PLAYWRIGHT_NODEJS_PATH"):
    _cands = [shutil.which("node")] + [
        str(p) for p in Path.home().glob(".nvm/versions/node/*/bin/node")]
    for _n in _cands:
        if _n and os.path.exists(_n):
            os.environ["PLAYWRIGHT_NODEJS_PATH"] = _n
            break

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parent
IDS_DIR = ROOT / "output" / "ids"

# 与 getvideos.py 保持一致：同一份登录态、同一个 Chrome
PROFILE_DIR = Path.home() / ".dy_downloader" / "chrome-profile"
CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
)

MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")

API_HINT = "/aweme/v1/web/"
ID_RE = re.compile(r"(?:/video/|modal_id=|vid=)(\d{15,20})")
SEC_RE = re.compile(r"MS4wLjABAAAA[\w-]{10,}")
MIX_URL_RE = re.compile(r"(?:/collection/|/mix/detail/|[?&]mix_id=)(\d{15,20})")
USER_URL_RE = re.compile(r"/user/([^/?#\s]+)")


def chrome_path():
    env = os.environ.get("DY_CHROME")
    if env and os.path.exists(env):
        return env
    for c in CHROME_CANDIDATES:
        if os.path.exists(c):
            return c
    return None  # 交给 Playwright 自带的 Chromium


# ──────────────────────────────────────────────────────────────────
# 抖音号 -> sec_uid（不经过浏览器，走的移动端用户信息接口）
# ──────────────────────────────────────────────────────────────────
def _make_session():
    """环境变量代理不可达时自动改直连（和 getvideos.py 同样的处理）。"""
    import requests

    s = requests.Session()
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        v = (os.environ.get(k) or "").strip()
        if not v:
            continue
        from urllib.parse import urlparse
        u = urlparse(v if "://" in v else "http://" + v)
        try:
            import socket
            with socket.create_connection((u.hostname, u.port or 80), timeout=1):
                pass
        except OSError:
            s.trust_env = False
            s.proxies = {}
            break
    return s


def resolve_user(value):
    """抖音号 或 sec_uid -> (user_info, error)。user_info 至少含 sec_uid。
    抖音号查不到算错；sec_uid 查不到资料也还能继续抓作品，由调用方决定。"""
    try:
        import requests  # noqa: F401
    except ImportError:
        return None, "缺少依赖：pip3 install requests"
    params = {"sec_uid": value} if value.startswith("MS4w") else {"unique_id": value}
    try:
        r = _make_session().get(
            "https://www.iesdouyin.com/web/api/v2/user/info/",
            params=params,
            headers={"User-Agent": MOBILE_UA, "Referer": "https://www.douyin.com/"},
            timeout=20,
        )
        data = r.json()
    except Exception as e:  # noqa: BLE001
        return None, "查询用户信息失败：%s" % e
    info = data.get("user_info") or {}
    if not info.get("sec_uid"):
        return None, "没找到用户 %s（%s）" % (
            value, data.get("status_msg") or "status_code=%s" % data.get("status_code"))
    return info, None


# ──────────────────────────────────────────────────────────────────
# 目标识别
# ──────────────────────────────────────────────────────────────────
def _extract_user_value(t):
    m = USER_URL_RE.search(t)
    if m:
        return m.group(1)
    m = SEC_RE.search(t)
    if m:
        return m.group(0)
    return t


def classify(raw, force=None):
    """返回 (kind, value)；kind 为 'mix' 或 'user'，user 的 value 是 sec_uid 或抖音号。"""
    t = (raw or "").strip().strip('"').strip("'")
    if not t:
        raise ValueError("目标为空")

    if force == "mix":
        m = re.search(r"\d{15,20}", t)
        if not m:
            raise ValueError("不是合法的合集 ID：%s" % raw)
        return "mix", m.group(0)

    if force == "user":
        return "user", _extract_user_value(t)

    # 自动识别
    if "/user/" in t:
        return "user", _extract_user_value(t)
    if "collection" in t or "mix_id=" in t or "/mix/detail/" in t:
        m = MIX_URL_RE.search(t)
        if m:
            return "mix", m.group(1)
    if t.startswith("MS4w"):
        return "user", t
    if re.fullmatch(r"\d{15,20}", t):
        return "mix", t
    if re.fullmatch(r"[\w.\-]{2,60}", t):
        return "user", t            # 抖音号
    m = SEC_RE.search(t)
    if m:
        return "user", m.group(0)
    raise ValueError("无法识别目标：%s（可用 --type mix|user 强制指定）" % raw)


# ──────────────────────────────────────────────────────────────────
# 合集模式
# ──────────────────────────────────────────────────────────────────
FETCH_MIX_JS = """
async ({mixId, cursor}) => await new Promise(res => {
  const qs = new URLSearchParams({device_platform: 'webapp', aid: '6383', channel: 'channel_pc_web',
    mix_id: mixId, cursor: String(cursor), count: '20'});
  const x = new XMLHttpRequest();
  x.open('GET', '/aweme/v1/web/mix/aweme/?' + qs);
  x.withCredentials = true;
  x.timeout = 20000;
  x.onload = () => res(x.responseText);
  x.onerror = () => res('');
  x.ontimeout = () => res('');
  x.send();
})
"""


class MixCollector:
    def __init__(self, mix_id, total=None):
        self.mix_id = str(mix_id)
        self.total = total
        self.ep2id = {}  # 集数 -> 视频ID

    def add_aweme(self, it):
        if not isinstance(it, dict):
            return
        mi = it.get("mix_info") or {}
        if str(mi.get("mix_id")) != self.mix_id:
            return
        st = mi.get("statis") or {}
        if self.total is None and st.get("updated_to_episode"):
            self.total = int(st["updated_to_episode"])
        ep, aid = st.get("current_episode"), it.get("aweme_id")
        if ep and aid:
            self.ep2id[int(ep)] = str(aid)

    def feed(self, data):
        if not isinstance(data, dict):
            return
        for it in data.get("aweme_list") or []:
            self.add_aweme(it)
        self.add_aweme(data.get("aweme_detail"))


async def fetch_mix_ids(page, col):
    cursor = 0
    for _ in range(100):
        txt = await page.evaluate(FETCH_MIX_JS, {"mixId": col.mix_id, "cursor": cursor})
        try:
            data = json.loads(txt)
        except Exception:  # noqa: BLE001
            print("  接口返回非JSON（可能被风控拦截），转入逐集补齐")
            return
        before = len(col.ep2id)
        col.feed(data)
        print("  cursor=%s  累计 %d 集" % (cursor, len(col.ep2id)))
        if not data.get("has_more") or len(col.ep2id) == before:
            return
        cursor = data.get("cursor", cursor + 20)
        await asyncio.sleep(1)


async def fill_missing_episodes(page, col, total):
    for n in range(1, total + 1):
        if n in col.ep2id:
            continue
        await page.goto("https://www.douyin.com/collection/%s/%d" % (col.mix_id, n),
                        wait_until="domcontentloaded")
        for _ in range(30):  # 最多等 15 秒
            if n in col.ep2id:
                break
            m = ID_RE.search(page.url)
            if m:
                col.ep2id[n] = m.group(1)
                break
            await page.wait_for_timeout(500)
        print("  第 %d 集: %s" % (n, col.ep2id.get(n, "未获取")))
        await page.wait_for_timeout(800)


# ──────────────────────────────────────────────────────────────────
# 用户模式（主页 -> 全部作品 ID）
# ──────────────────────────────────────────────────────────────────
FETCH_POST_JS = """
async ({sec, cursor, count}) => await new Promise(res => {
  const qs = new URLSearchParams({device_platform: 'webapp', aid: '6383', channel: 'channel_pc_web',
    sec_user_id: sec, max_cursor: String(cursor), count: String(count),
    locate_query: 'false', pl: '0'});
  const x = new XMLHttpRequest();
  x.open('GET', '/aweme/v1/web/aweme/post/?' + qs);
  x.withCredentials = true;
  x.timeout = 20000;
  x.onload = () => res(x.responseText);
  x.onerror = () => res('');
  x.ontimeout = () => res('');
  x.send();
})
"""


class UserCollector:
    def __init__(self, sec_uid):
        self.sec_uid = sec_uid
        self.ids = []
        self._seen = set()
        self.unique_id = None
        self.nickname = None

    def add_items(self, items):
        added = 0
        for it in items or []:
            if not isinstance(it, dict):
                continue
            aid = str(it.get("aweme_id") or "")
            if not aid:
                continue
            a = it.get("author") or {}
            uid = str(a.get("unique_id") or "").strip()
            if uid and uid != "0" and not self.unique_id:
                self.unique_id = uid
            if a.get("nickname") and not self.nickname:
                self.nickname = a["nickname"]
            if aid in self._seen:
                continue
            self._seen.add(aid)
            self.ids.append(aid)
            added += 1
        return added


async def fetch_user_ids(page, col, limit=None):
    cursor = "0"
    for i in range(1000):
        txt = await page.evaluate(
            FETCH_POST_JS, {"sec": col.sec_uid, "cursor": cursor, "count": 18})
        if not txt:
            print("  接口无响应（可能被风控拦截或登录态失效），已有结果里能拿到多少算多少")
            break
        try:
            data = json.loads(txt)
        except Exception:  # noqa: BLE001
            print("  接口返回非JSON（可能被风控拦截）")
            break
        if data.get("status_code") not in (0, None):
            print("  接口返回异常：status_code=%s %s" % (
                data.get("status_code"), data.get("status_msg") or ""))
            break
        items = data.get("aweme_list") or []
        added = col.add_items(items)
        print("  第 %d 页：%d 条，累计 %d 条" % (i + 1, len(items), len(col.ids)))
        if limit and len(col.ids) >= limit:
            break
        if not data.get("has_more") or not items or not added:
            break
        nxt = str(data.get("max_cursor") or "")
        if not nxt or nxt == cursor:
            break
        cursor = nxt
        await asyncio.sleep(1)


# ──────────────────────────────────────────────────────────────────
# 主流程
# ──────────────────────────────────────────────────────────────────
def safe_stem(name):
    s = re.sub(r"[^\w.\-]+", "_", str(name)).strip("._")
    return s or "ids"


async def prompt_continue(kind):
    tip = ("合集页面正常打开（能播放）后" if kind == "mix" else "主页能正常看到作品后")
    await asyncio.to_thread(
        input, "浏览器已打开。如有登录/验证弹窗请手动处理，%s按回车继续..." % tip)


async def run(args):
    try:
        kind, value = classify(args.target, args.type)
    except ValueError as e:
        print("[✗] %s" % e)
        return 2

    user_info = None
    info = None
    if kind == "mix":
        col = MixCollector(value, args.total)
    else:
        if value.startswith("MS4w"):
            print("[*] 用户 sec_uid：%s" % value)
            info, warn = resolve_user(value)     # 查抖音号/昵称，只为命名和展示
            if not info:
                print("[!] %s（继续用 sec_uid 抓作品）" % warn)
        else:
            print("[*] 解析抖音号 %s ..." % value)
            info, e = resolve_user(value)
            if e:
                print("[✗] %s" % e)
                return 2
            print("[✓] 抖音号 %s -> %s（%s，作品 %s）" % (
                value, info.get("sec_uid"), info.get("nickname") or "?",
                info.get("aweme_count") or "?"))
        sec_uid = (info or {}).get("sec_uid") or value
        user_info = {"sec_uid": sec_uid,
                     "unique_id": (info or {}).get("unique_id"),
                     "nickname": (info or {}).get("nickname"),
                     "aweme_count": (info or {}).get("aweme_count")}
        col = UserCollector(sec_uid)

    async with async_playwright() as p:
        # 与 getvideos.py 共用登录态，登录一次两边复用
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        ctx = await p.chromium.launch_persistent_context(
            str(PROFILE_DIR), executable_path=chrome_path(),
            headless=args.headless,
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
            viewport={"width": 1280, "height": 900}, locale="zh-CN")
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()

        async def on_response(resp):
            # 只给合集模式兜底用；用户模式的翻页全部走下面的 XHR，
            # 避免监听器和我们自己的请求抢先入库、把「本页新增」算成 0
            if kind != "mix" or API_HINT not in resp.url:
                return
            try:
                data = await resp.json()
            except Exception:  # noqa: BLE001
                return
            col.feed(data)

        page.on("response", on_response)

        if kind == "mix":
            await page.goto("https://www.douyin.com/collection/%s/1" % value,
                            wait_until="domcontentloaded")
        else:
            await page.goto("https://www.douyin.com/user/%s" % col.sec_uid,
                            wait_until="domcontentloaded")
        await asyncio.sleep(1.5)

        if not args.headless:
            await prompt_continue(kind)

        if kind == "mix":
            print("[1] 接口批量拉取")
            await fetch_mix_ids(page, col)
            total = col.total or max(col.ep2id, default=0)
            if not total:
                print("[✗] 拿不到总集数，请加 --total 参数重试")
                await ctx.close()
                return 2
            missing = [n for n in range(1, total + 1) if n not in col.ep2id]
            if missing:
                print("[2] 还缺 %d 集，逐集打开补齐" % len(missing))
                await fill_missing_episodes(page, col, total)
        else:
            print("[1] 接口翻页拉取作品")
            await fetch_user_ids(page, col, args.limit)

        await ctx.close()

    # ── 写文件 ──
    if kind == "mix":
        ids = [col.ep2id[n] for n in sorted(col.ep2id) if n <= (col.total or max(col.ep2id, default=0))]
        out = Path(os.path.expanduser(args.out)) if args.out else IDS_DIR / ("%s.txt" % value)
        total = col.total or max(col.ep2id, default=0)
        missing = [n for n in range(1, total + 1) if n not in col.ep2id]
    else:
        ids = col.ids[:args.limit] if args.limit else col.ids
        show = user_info.get("unique_id") or col.unique_id
        stem = safe_stem(show) if show else safe_stem(col.sec_uid)
        out = Path(os.path.expanduser(args.out)) if args.out else IDS_DIR / ("%s.txt" % stem)
        total = len(ids)
        missing = []

    if not ids:
        print("[✗] 一个 ID 都没拿到，未写入文件")
        return 1

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(" ".join(ids), encoding="utf-8")

    if kind == "mix":
        print("\n完成：%d/%d 集，已写入 %s" % (len(ids), total, out))
        print("第1集: %s  第2集: %s" % (col.ep2id.get(1), col.ep2id.get(2)))
        if missing:
            print("缺失集数: %s（可重新运行补齐）" % missing)
    else:
        who = user_info.get("nickname") or col.nickname or "?"
        douyin_no = user_info.get("unique_id") or col.unique_id or "（未取到）"
        print("\n完成：用户「%s」抖音号 %s，共 %d 个视频 ID，已写入 %s"
              % (who, douyin_no, len(ids), out))
    return 0


def main():
    ap = argparse.ArgumentParser(
        description="抖音 ID 采集：合集 / 用户主页 / 抖音号 -> output/ids/<名字>.txt",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python3 getids.py 7640686118442125375          # 合集 ID\n"
            "  python3 getids.py 49226450213                   # 抖音号\n"
            "  python3 getids.py MS4wLjABAAAA...                # sec_uid\n"
            "  python3 getids.py https://www.douyin.com/user/MS4wLjABAAAA...\n"
            "  python3 getids.py 49226450213 --headless        # 不弹窗直接跑\n"))
    ap.add_argument("target", help="合集 ID / 合集链接 / 用户主页链接 / sec_uid / 抖音号")
    ap.add_argument("--type", choices=("auto", "mix", "user"), default="auto",
                    help="目标类型（默认 auto 自动识别）")
    ap.add_argument("--total", type=int, help="合集总集数（可选）")
    ap.add_argument("--out", help="输出文件（默认 output/ids/<合集ID 或 抖音号>.txt）")
    ap.add_argument("--limit", type=int, help="最多取前 N 个（调试用）")
    ap.add_argument("--headless", action="store_true",
                    help="不弹浏览器、不等回车（登录态已保存时可直接跑）")
    args = ap.parse_args()
    sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
