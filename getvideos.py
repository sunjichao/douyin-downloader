#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
getvideos.py —— 抖音视频下载器（单文件版）

给视频 ID 或链接，稳定拿到「标题 - 作者 - 日期.mp4」。

和旧版的根本区别
----------------
旧版：redfox 接口拿播放地址 + Chrome 渲染后「猜页面文字」当标题。
      两条独立链路 → 名字会错、会和视频对不上；redfox key 一停就全断。
本版：只开一个浏览器，监听抖音自己发出的 aweme/detail 接口响应，
      标题 / 作者 / 发布时间 / 播放地址 **全部来自同一份 JSON**。
      → 名字不可能张冠李戴；不依赖任何第三方 API key。

拿不到权威标题时，一律存成 <视频ID>.mp4 并在清单里标记，**绝不猜名字**。

安装（只需一次）
----------------
    pip3 install playwright requests

    # 首次登录（会弹出一个独立的 Chrome 窗口，扫码登录抖音后关掉即可）
    # 用的是专属 profile，不影响、也不需要退出你日常用的 Chrome
    python3 getvideos.py --login

用法
----
    python3 getvideos.py 7631567792642622378
    python3 getvideos.py 7631567792642622378 https://www.douyin.com/video/7615163002702229369
    python3 getvideos.py --from-file "output/ids/7640686118442125375.txt"   # 换行或空格分隔均可
    python3 getvideos.py --retry-failed               # 只重跑上次失败的
    python3 getvideos.py 76315... --headful           # 显示窗口，排查风控用
    python3 getvideos.py 76315... --force             # 覆盖重下

输出目录默认 <项目根>/output/videos，下载记录 output/download_history.json。
"""

import argparse
import contextlib
import json
import os
import re
import socket
import sys
import time
from pathlib import Path

try:
    import requests
except ImportError:
    sys.exit("缺少依赖：pip3 install requests playwright")

# ══════════════════════════════════════════════════════════════════
# 常量
# ══════════════════════════════════════════════════════════════════
HOME = Path.home()
ROOT = Path(__file__).resolve().parent          # 项目根目录（脚本所在目录）
DATA_DIR = ROOT / "output"                      # 所有产物/数据都放在 output/
DEFAULT_OUT = DATA_DIR / "videos"                 # 视频默认下到 output/videos/
PROFILE_DIR = HOME / ".dy_downloader" / "chrome-profile"   # 专属登录态，不碰你日常 Chrome
MANIFEST_NAME = "download_history.json"          # 固定放在 output/ 下

CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
)

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

_C = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
G, Y, R, B, X = ((("\033[92m", "\033[93m", "\033[91m", "\033[1m", "\033[0m"))
                 if _C else ("", "", "", "", ""))


def info(m): print(f"{G}[✓]{X} {m}", flush=True)
def warn(m): print(f"{Y}[!]{X} {m}", flush=True)
def err(m):  print(f"{R}[✗]{X} {m}", flush=True)
def step(m): print(f"[→] {m}", flush=True)


# ══════════════════════════════════════════════════════════════════
# 输入归一化
# ══════════════════════════════════════════════════════════════════
_ID_RE = re.compile(r"^\d{15,30}$")
_ID_IN_URL = re.compile(r"(?:/video/|/note/|/slides/|modal_id=|aweme_id=)(\d{15,30})")
_ANY_ID = re.compile(r"\d{15,30}")
_SHORT = ("v.douyin.com", "iesdouyin.com")


def _proxy_reachable(proxy_url):
    """代理地址（如 http://127.0.0.1:7890）能否连上。"""
    from urllib.parse import urlparse
    u = urlparse(proxy_url if "://" in proxy_url else "http://" + proxy_url)
    host = u.hostname
    if not host:
        return True
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def make_session():
    """requests 会自动读 shell 的 http_proxy/https_proxy。若 ~/.zshrc 里配了
    127.0.0.1:7890 但 Clash 没开，所有请求都会 ProxyError(Connection refused)。
    这里先探测：代理不可达就直接忽略环境代理、走直连。"""
    s = requests.Session()
    raw = {}
    for k in ("http", "https"):
        v = os.environ.get(k + "_proxy") or os.environ.get(k.upper() + "_proxy")
        if v and v.strip():
            raw[k] = v.strip()
    dead = [v for v in raw.values() if not _proxy_reachable(v)]
    if dead:
        warn("环境变量里的代理连不上（%s），已自动改为直连下载" % ", ".join(sorted(set(dead))))
        s.trust_env = False
        s.proxies = {}
    return s


def resolve_ids(tokens):
    """裸 ID / 长链 / 短链 → aweme_id 列表（保序去重）。短链走一次 302 展开。"""
    out, seen = [], set()
    sess = make_session()
    for raw in tokens or []:
        t = str(raw).strip().strip('"').strip("'")
        if not t or t.startswith("#"):
            continue
        vid = t if _ID_RE.match(t) else None
        if not vid:
            m = _ID_IN_URL.search(t)
            vid = m.group(1) if m else None
        if not vid and any(h in t for h in _SHORT):
            step(f"展开短链 {t}")
            try:
                u = t if t.startswith("http") else "https://" + t
                final = sess.get(u, headers={"User-Agent": UA},
                                 allow_redirects=True, timeout=20).url
                m = _ID_IN_URL.search(final) or _ANY_ID.search(final)
                vid = m.group(1) if (m and m.lastindex) else (m.group(0) if m else None)
            except requests.RequestException as e:
                warn(f"短链展开失败：{e}")
        if not vid:
            warn(f"无法识别为抖音视频 ID/链接，跳过：{t}")
            continue
        if vid not in seen:
            seen.add(vid)
            out.append(vid)
    return out


# ══════════════════════════════════════════════════════════════════
# 文件名
# ══════════════════════════════════════════════════════════════════
def clean_title(t):
    """去掉 #话题 和结尾的「- 抖音」，其余保留创作者原文（含自带的「第X集」等）。"""
    if not t:
        return None
    t = re.sub(r"\s*#\S+", "", t)
    t = re.sub(r"\s*-\s*抖音\s*$", "", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip(" -　") or None


def safe_name(name, maxlen=120):
    if not name:
        return None
    name = name.replace("/", "／").replace("\\", "＼").replace(":", "：")
    name = "".join(ch for ch in name if ord(ch) >= 32)
    name = name.strip()[:maxlen].strip().rstrip(".")
    return name or None


def unique_path(p):
    p = str(p)
    if not os.path.exists(p):
        return p
    base, ext = os.path.splitext(p)
    i = 2
    while os.path.exists("%s_%d%s" % (base, i, ext)):
        i += 1
    return "%s_%d%s" % (base, i, ext)


# ══════════════════════════════════════════════════════════════════
# 浏览器
# ══════════════════════════════════════════════════════════════════
def chrome_path():
    env = os.environ.get("DY_CHROME")
    if env and os.path.exists(env):
        return env
    for c in CHROME_CANDIDATES:
        if os.path.exists(c):
            return c
    return None      # 交给 Playwright 自带的 Chromium


@contextlib.contextmanager
def browser(headless=True, block_media=True):
    """专属 profile 的持久化上下文；只开一个，整批复用。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sys.exit("缺少依赖：pip3 install playwright")

    # 本机 macOS 12 跑不了 Playwright 自带的 node，改用系统 node 做 driver
    if not os.environ.get("PLAYWRIGHT_NODEJS_PATH"):
        import shutil
        cands = [shutil.which("node")] + [
            str(p) for p in Path.home().glob(".nvm/versions/node/*/bin/node")]
        for n in cands:
            if n and os.path.exists(n):
                os.environ["PLAYWRIGHT_NODEJS_PATH"] = n
                break

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    pw = sync_playwright().start()
    ctx = None
    try:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            executable_path=chrome_path(),
            headless=headless,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-blink-features=AutomationControlled"],
            viewport={"width": 1280, "height": 900},
            user_agent=UA,
            locale="zh-CN",
        )
        ctx.set_default_timeout(45000)
        ctx.set_default_navigation_timeout(90000)
        if block_media:
            # 页面不需要真的播视频/加载图片，省内存也更快
            ctx.route("**/*", lambda r: (
                r.abort() if r.request.resource_type in ("media", "image", "font")
                else r.continue_()))
        yield ctx
    finally:
        with contextlib.suppress(Exception):
            if ctx:
                ctx.close()
        with contextlib.suppress(Exception):
            pw.stop()


# ══════════════════════════════════════════════════════════════════
# 抓取：监听抖音自己的接口响应
# ══════════════════════════════════════════════════════════════════
_INTERESTING = ("detail", "post", "feed", "related", "aweme")


def _candidates(payload):
    """从任意接口 JSON 里挑出可能的 aweme 条目。"""
    out = []
    if not isinstance(payload, dict):
        return out
    d = payload.get("aweme_detail")
    if isinstance(d, dict):
        out.append(d)
    for k in ("aweme_list", "item_list", "aweme_details", "data"):
        v = payload.get(k)
        if isinstance(v, list):
            out.extend(x for x in v if isinstance(x, dict))
        elif isinstance(v, dict) and v.get("aweme_id"):
            out.append(v)
    return out


class Grabber:
    """监听响应，捕获 aweme_id 匹配的那一条。"""

    def __init__(self, vid):
        self.vid = str(vid)
        self.item = None
        self.saw_any = False

    def on_response(self, resp):
        if self.item is not None:
            return
        url = resp.url
        if "/aweme/" not in url and "aweme" not in url:
            return
        if not any(k in url for k in _INTERESTING):
            return
        try:
            ctype = (resp.headers or {}).get("content-type", "")
            if "json" not in ctype:
                return
            payload = resp.json()
        except Exception:      # noqa: BLE001 —— 非 JSON / 已释放的响应直接忽略
            return
        for c in _candidates(payload):
            self.saw_any = True
            if str(c.get("aweme_id")) == self.vid:
                self.item = c
                return


def grab_item(ctx, vid, timeout=35):
    """打开视频页，等到接口里那条 aweme 出现为止。返回 dict 或 None。"""
    g = Grabber(vid)
    page = ctx.new_page()
    page.on("response", g.on_response)
    try:
        page.goto("https://www.douyin.com/video/%s" % vid,
                  wait_until="domcontentloaded", timeout=90000)
        deadline = time.time() + timeout
        while g.item is None and time.time() < deadline:
            page.wait_for_timeout(300)
        if g.item is None:
            html = ""
            with contextlib.suppress(Exception):
                html = page.content()[:4000]
            if "验证" in html or "captcha" in html.lower():
                return None, "触发风控验证页（试试 --headful 手动过一次，或稍后再跑）"
            if "登录" in html and not g.saw_any:
                return None, "疑似要求登录（先跑一次 python3 getvideos.py --login）"
            return None, "超时未捕获到 detail 接口响应"
        return g.item, None
    except Exception as e:      # noqa: BLE001
        return None, "页面加载失败：%s" % e
    finally:
        with contextlib.suppress(Exception):
            page.close()


# ══════════════════════════════════════════════════════════════════
# 从 aweme JSON 里取字段
# ══════════════════════════════════════════════════════════════════
def parse_item(item):
    """返回 dict：title/author/date/urls/images/kind。字段缺失就是 None，不猜。"""
    title = clean_title(item.get("desc"))
    author = ((item.get("author") or {}).get("nickname") or "").strip() or None

    date = None
    ts = item.get("create_time")
    if isinstance(ts, (int, float)) and ts > 0:
        date = time.strftime("%Y-%m-%d", time.localtime(ts))

    video = item.get("video") or {}
    urls = []
    # 优先高码率
    brs = video.get("bit_rate") or []
    if isinstance(brs, list):
        ranked = []
        for br in brs:
            if not isinstance(br, dict):
                continue
            pa = br.get("play_addr") or {}
            for u in (pa.get("url_list") or []):
                ranked.append((br.get("bit_rate") or 0, u))
        ranked.sort(key=lambda x: -x[0])
        urls.extend(u for _, u in ranked)
    for u in ((video.get("play_addr") or {}).get("url_list") or []):
        urls.append(u)
    urls = [u for u in dict.fromkeys(urls) if isinstance(u, str) and u.startswith("http")]

    images = []
    for im in (item.get("images") or []):
        lst = (im or {}).get("url_list") or []
        if lst:
            images.append(lst[-1])

    kind = "video" if urls else ("photo" if images else None)

    # 合集集数：网页标题「第N集丨xxx」里的 N 来自 mix_info，不在 desc 里
    episode = None
    st = (item.get("mix_info") or {}).get("statis") or {}
    with contextlib.suppress(TypeError, ValueError):
        episode = int(st.get("current_episode") or 0) or None

    return {"title": title, "author": author, "date": date, "episode": episode,
            "urls": urls, "images": images, "kind": kind}


def build_filename(meta, vid):
    """有权威标题才用标题命名；否则退回 <ID>.mp4，绝不用页面文字拼凑。"""
    if not meta["title"]:
        return "%s" % vid, False
    head = meta["title"]
    ep = meta.get("episode")
    # 属于合集就补「第N集丨」前缀，与网页标题一致；标题自己已以「第N集」开头则不重复加
    if ep and not re.match(r"^\s*第\s*%d\s*集" % ep, head):
        head = "第%d集丨%s" % (ep, head)
    parts = [head]
    if meta["author"]:
        parts.append(meta["author"])
    if meta["date"]:
        parts.append(meta["date"])
    return safe_name(" - ".join(parts)) or vid, True


# ══════════════════════════════════════════════════════════════════
# 下载
# ══════════════════════════════════════════════════════════════════
def looks_like_mp4(path):
    try:
        with open(path, "rb") as f:
            head = f.read(16)
        return b"ftyp" in head or head[:3] == b"\x00\x00\x00"
    except OSError:
        return False


def download(session, urls, filepath, min_bytes=100 * 1024):
    """按顺序试每个地址；写 .part 再改名；校验大小与 mp4 头。"""
    part = str(filepath) + ".part"
    last = "无可用地址"
    for i, url in enumerate(urls, 1):
        for attempt in (1, 2):
            try:
                with session.get(url, stream=True, timeout=(15, 120)) as r:
                    r.raise_for_status()
                    total = int(r.headers.get("content-length") or 0)
                    got = 0
                    with open(part, "wb") as f:
                        for chunk in r.iter_content(1 << 16):
                            if chunk:
                                f.write(chunk)
                                got += len(chunk)
                                if total:
                                    pct = int(got * 100 / total)
                                    bar = "█" * (pct // 5) + "░" * (20 - pct // 5)
                                    sys.stdout.write("\r    %s %d%%" % (bar, pct))
                                    sys.stdout.flush()
                    if total:
                        sys.stdout.write("\n")
                if total and got < total:
                    raise IOError("内容不完整 %d/%d" % (got, total))
                if got < min_bytes:
                    raise IOError("文件过小（%d 字节），疑似错误页" % got)
                if not looks_like_mp4(part):
                    raise IOError("不是有效的视频文件")
                os.replace(part, filepath)
                return True, None
            except Exception as e:     # noqa: BLE001
                last = str(e)
                with contextlib.suppress(OSError):
                    os.remove(part)
                if attempt == 1:
                    time.sleep(2)
        warn("地址 %d/%d 不可用：%s" % (i, len(urls), last))
    return False, last


def download_images(session, urls, out_dir, stem):
    ok = 0
    for i, u in enumerate(urls, 1):
        ext = os.path.splitext(u.split("?")[0])[1] or ".jpg"
        if len(ext) > 5:
            ext = ".jpg"
        fp = unique_path(out_dir / ("%s_%d%s" % (stem, i, ext)))
        try:
            with session.get(u, stream=True, timeout=(15, 60)) as r:
                r.raise_for_status()
                with open(fp, "wb") as f:
                    for c in r.iter_content(1 << 16):
                        if c:
                            f.write(c)
            ok += 1
        except Exception as e:      # noqa: BLE001
            warn("图片 %d 下载失败：%s" % (i, e))
    return ok


# ══════════════════════════════════════════════════════════════════
# 清单
# ══════════════════════════════════════════════════════════════════
def load_manifest(out_dir):
    p = out_dir / MANIFEST_NAME
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8")) or {}
        except (json.JSONDecodeError, OSError):
            warn("清单损坏，已重建")
    return {}


def save_manifest(out_dir, data):
    p = out_dir / MANIFEST_NAME
    try:
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)
    except OSError as e:
        warn("清单写入失败：%s" % e)


# ══════════════════════════════════════════════════════════════════
# 登录
# ══════════════════════════════════════════════════════════════════
def do_login():
    print("""
即将打开一个独立的 Chrome 窗口（专属 profile，不影响你日常用的 Chrome，
也不需要退出它）。请在窗口里扫码登录抖音，登录完成后直接关闭窗口即可。
登录态会保存在：%s
""" % PROFILE_DIR)
    with browser(headless=False, block_media=False) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=120000)
        info("窗口已打开。登录完成后关闭窗口，或在此按 Enter 结束。")
        with contextlib.suppress(Exception):
            input()
    info("登录态已保存，之后直接跑 python3 getvideos.py <视频ID> 即可。")


# ══════════════════════════════════════════════════════════════════
# 主流程
# ══════════════════════════════════════════════════════════════════
def build_parser():
    ap = argparse.ArgumentParser(
        description="抖音视频下载器（单文件版）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n  python3 getvideos.py --login\n  python3 getvideos.py 7631567792642622378\n"
               "  python3 getvideos.py --from-file ids.txt\n  python3 getvideos.py --retry-failed\n")
    ap.add_argument("videos", nargs="*", help="视频 ID 或链接，可多个")
    ap.add_argument("--login", action="store_true", help="打开窗口登录抖音（只需做一次）")
    ap.add_argument("--from-file", help="从文本文件读取 ID/链接，换行或空格分隔均可（# 之后为注释）")
    ap.add_argument("--retry-failed", action="store_true", help="只重跑清单里失败的条目")
    ap.add_argument("--retry-unnamed", action="store_true",
                    help="重跑那些当初没拿到标题、按 ID 命名的条目（拿到标题后自动改名）")
    ap.add_argument("-o", "--output-dir", default=str(DEFAULT_OUT), help="输出目录")
    ap.add_argument("--force", action="store_true", help="已存在也重新下载")
    ap.add_argument("--headful", action="store_true", help="显示浏览器窗口（排查风控）")
    ap.add_argument("--timeout", type=int, default=35, help="每个视频等接口响应的秒数（默认 35）")
    ap.add_argument("--delay", type=float, default=1.5, help="视频之间的间隔秒数（默认 1.5，防风控）")
    return ap


def main():
    args = build_parser().parse_args()

    if args.login:
        do_login()
        return 0

    out_dir = Path(os.path.expanduser(args.output_dir))
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_dir = DATA_DIR                  # 下载记录固定在 output/download_history.json
    manifest_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(manifest_dir)

    tokens = list(args.videos)
    if args.from_file:
        # 每行可放一个或多个 ID/链接（空格分隔均可）；# 之后为注释
        for line in Path(os.path.expanduser(args.from_file)).read_text(
                encoding="utf-8").splitlines():
            tokens += line.split("#", 1)[0].split()
    if args.retry_failed:
        tokens += [k for k, v in manifest.items() if v.get("status") != "ok"]
    if args.retry_unnamed:
        tokens += [k for k, v in manifest.items()
                   if v.get("status") == "ok" and not v.get("named")]

    ids = resolve_ids(tokens)
    if not ids:
        err("没有可下载的视频 ID。用法：python3 getvideos.py <视频ID>")
        return 2

    if not PROFILE_DIR.exists():
        warn("还没登录过。没登录也能试，但更容易触发风控 —— 建议先跑 python3 getvideos.py --login")

    info("待处理 %d 个 -> %s" % (len(ids), out_dir))

    session = make_session()
    session.headers.update({
        "User-Agent": UA,
        "Referer": "https://www.douyin.com/",
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })

    ok = skip = fail = 0
    unnamed = []

    with browser(headless=not args.headful) as ctx:
        # 把浏览器 cookie 带给下载请求，播放地址才认
        with contextlib.suppress(Exception):
            for c in ctx.cookies():
                session.cookies.set(c.get("name"), c.get("value"),
                                    domain=c.get("domain"), path=c.get("path") or "/")

        for idx, vid in enumerate(ids, 1):
            step("[%d/%d] %s" % (idx, len(ids), vid))

            rec = manifest.get(vid) or {}
            redo = args.retry_unnamed and rec.get("status") == "ok" and not rec.get("named")
            if (not args.force and not redo and rec.get("status") == "ok"
                    and rec.get("file") and (out_dir / rec["file"]).exists()):
                info("已存在，跳过：%s" % rec["file"])
                skip += 1
                continue

            item, reason = grab_item(ctx, vid, timeout=args.timeout)
            if item is None:
                err(reason)
                manifest[vid] = {"status": "fail", "error": reason}
                fail += 1
                continue

            meta = parse_item(item)
            stem, named = build_filename(meta, vid)
            if not named:
                unnamed.append(vid)
                warn("接口未返回标题，按 ID 命名（不猜）")

            print("    标题：%s" % (meta["title"] or "（无）"))
            print("    作者：%s    日期：%s" % (meta["author"] or "（无）", meta["date"] or "（无）"))

            if meta["kind"] == "photo":
                n = download_images(session, meta["images"], out_dir, stem)
                status = "ok" if n else "fail"
                manifest[vid] = {"status": status, "kind": "photo", "count": n,
                                 "title": meta["title"], "author": meta["author"],
                                 "date": meta["date"], "named": named}
                (info if n else err)("图文 %d 张" % n)
                ok += 1 if n else 0
                fail += 0 if n else 1
            elif meta["kind"] == "video":
                fp = out_dir / ("%s.mp4" % stem)
                if fp.exists() and not args.force:
                    fp = Path(unique_path(fp))
                elif fp.exists() and args.force:
                    with contextlib.suppress(OSError):
                        fp.unlink()
                print("    -> %s" % fp.name)
                good, why = download(session, meta["urls"], fp)
                if good:
                    # 补名成功：把当初按 ID 命名的旧文件删掉，避免留两份
                    old = rec.get("file")
                    if redo and named and old and old != fp.name:
                        with contextlib.suppress(OSError):
                            (out_dir / old).unlink()
                            info("已删除旧的按 ID 命名文件：%s" % old)
                    size = fp.stat().st_size / 1024 / 1024
                    info("完成 %.1fMB" % size)
                    manifest[vid] = {"status": "ok", "kind": "video", "file": fp.name,
                                     "title": meta["title"], "author": meta["author"],
                                     "date": meta["date"], "mb": round(size, 1),
                                     "named": named}
                    ok += 1
                else:
                    err("下载失败：%s" % why)
                    manifest[vid] = {"status": "fail", "error": why,
                                     "title": meta["title"]}
                    fail += 1
            else:
                err("接口里既没有视频也没有图片地址")
                manifest[vid] = {"status": "fail", "error": "无可用媒体地址"}
                fail += 1

            save_manifest(manifest_dir, manifest)
            if idx < len(ids) and args.delay > 0:
                time.sleep(args.delay)

    save_manifest(manifest_dir, manifest)

    print("\n%s完成：成功 %d，跳过 %d，失败 %d（共 %d）%s" % (B, ok, skip, fail, len(ids), X))
    if unnamed:
        warn("以下 %d 个没拿到标题、按 ID 命名了：%s" % (len(unnamed), ", ".join(unnamed)))
    if fail:
        print("失败明细见 %s，可用 python3 getvideos.py --retry-failed 只重跑失败的。"
              % (manifest_dir / MANIFEST_NAME))
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        warn("已取消")
        sys.exit(130)
