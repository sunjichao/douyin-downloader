# 抖音批量下载工具（个人自用）

两个脚本，分工明确：

| 脚本 | 作用 | 输出（都在 `output/` 下） |
| --- | --- | --- |
| `getids.py` | 采集视频 ID：**合集** / **用户主页** / **抖音号** | `output/ids/<名字>.txt`（空格分隔，一行） |
| `getvideos.py` | 按视频 ID / 链接下载 | `output/videos/标题 - 作者 - 日期.mp4` |

原理：用本机 Chrome 打开抖音页面，直接复用页面登录态调抖音自己的接口拿数据
（标题、作者、发布时间、播放地址来自同一份 JSON，不猜名字、不依赖第三方接口）。

## 目录结构

```
.
├── getids.py              # 取 ID：合集 / 用户主页 / 抖音号 -> output/ids/*.txt
├── getvideos.py           # 下载：ID / 链接 -> output/videos/
├── README.md
├── .gitignore
└── output/                # 本地数据目录（整个目录不进 git）
    ├── videos/            # 下载的视频（*.mp4）
    ├── ids/               # 所有 ID 清单（*.txt）
    └── download_history.json  # 下载记录/断点
```

## 安装（只需一次）

```bash
pip3 install playwright requests
# 需要本机已安装 Chrome（脚本会自动寻找系统 node 作为 Playwright driver）
```

首次使用先登录一次（专属 profile，不影响你日常用的 Chrome）：

```bash
python3 getvideos.py --login
```

登录态保存在 `~/.dy_downloader/chrome-profile`，`getids.py` 和 `getvideos.py` 共用。
**两个脚本不要同时跑**（同一份 profile 只能被一个浏览器占用）。

## 一、取 ID：`getids.py`

### 1. 合集

```bash
python3 getids.py 7640686118442125375
python3 getids.py https://www.douyin.com/collection/7640686118442125375
```

- 按集数顺序输出全部视频 ID 到 `output/ids/<合集ID>.txt`
- 默认弹出浏览器，如有登录/验证手动处理，页面正常后按回车
- 总集数自动读取，读不到时用 `--total 155` 指定；缺集会自动逐集补齐

### 2. 用户主页（全部作品）

以下写法都支持，输出到 `output/ids/<抖音号>.txt`：

```bash
python3 getids.py https://www.douyin.com/user/MS4wLjABAAAAbDI_4eSNqMmPw4hnqd2A9Pyd_CkFJVF8wIMw4hCu2bHuuxjBvaoG7pZMbWdoQey_
python3 getids.py MS4wLjABAAAAbDI_4eSNqMmPw4hnqd2A9Pyd_CkFJVF8wIMw4hCu2bHuuxjBvaoG7pZMbWdoQey_
python3 getids.py 49226450213
```

- **主页链接 / sec_uid**：直接抓作品列表（按 `max_cursor` 自动翻页，直到没有更多）
- **抖音号**（如 `49226450213`）：先解析成 sec_uid 再抓
- 自动识别规则：19 位纯数字 → 合集 ID；`MS4w` 开头 / 含 `/user/` → 用户；其他 → 抖音号
- 拿不准时用 `--type mix` 或 `--type user` 强制指定

### 3. 常用参数

```bash
--headless        不弹浏览器、不等回车（登录态有效时可直接跑）
--out PATH        指定输出文件（默认 output/ids/<合集ID 或 抖音号>.txt）
--limit N         最多取前 N 个（调试用）
--total N         合集总集数（可选）
--type mix|user   强制目标类型
```

## 二、下载：`getvideos.py`

```bash
python3 getvideos.py 7674323699599822114
python3 getvideos.py 7674323699599822114 7673854575161396532
python3 getvideos.py --from-file output/ids/7640686118442125375.txt
python3 getvideos.py --retry-failed      # 只重跑失败的
python3 getvideos.py --retry-unnamed     # 重跑没拿到标题、按 ID 命名的
python3 getvideos.py <ID> --headful      # 显示窗口，排查风控
python3 getvideos.py <ID> --force        # 覆盖重下
```

- 视频默认下到 `output/videos/`（也可 `-o` 指定别的目录），下载记录固定为 `output/download_history.json`
- 已下载的自动跳过；失败条目记在记录里，可 `--retry-failed`
- 接口没返回标题时存成 `<视频ID>.mp4`，**不猜名字**
- 环境变量里的代理连不上时自动改直连下载

## 典型流程

```bash
# 合集：先取 ID，再批量下载
python3 getids.py 7640686118442125375
python3 getvideos.py --from-file output/ids/7640686118442125375.txt

# 某个博主主页：抖音号或主页链接都行
python3 getids.py 49226450213
python3 getvideos.py --from-file output/ids/49226450213.txt
```

## 说明

- `output/ids/*.txt` 是一行空格分隔的视频 ID，换行分隔也能被 `--from-file` 识别（`#` 之后为注释）
- `output/` 整个目录已在 `.gitignore` 中排除，视频、ID 清单、下载记录都不会进仓库
- 非官方工具，仅供个人备份使用；频率过高会触发抖音风控，脚本默认带间隔
