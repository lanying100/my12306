# 蓝鹰换乘（my12306）

一个本地运行的 12306 城际换乘方案查询工具：输入出发地、到达地和日期，自动查询直达车次，并枚举中转城市/车站拼接出同站换乘、异站换乘、同车换乘方案；支持官网中转结果对比、实时票价与余票补查、排序筛选和手机扫码访问。

- 后端：Python + FastAPI + SQLite（本地时刻表/票价缓存）
- 前端：单页 HTML/CSS/JS（无框架，适配 PC 与手机浏览器）
- 客户端：PC 独立版（PyInstaller）与 Android 独立版（Chaquopy 内嵌 Python 服务 + WebView）

> 本项目为非官方出行辅助工具，数据来自 12306 公开查询接口，仅供个人出行参考，不提供购票、抢票或代购服务；列车时刻、票价与余票请以 12306 官方为准。

## 功能特性

- **直达 + 中转查询**：不选中转点时查询直达；选择中转点后枚举经由该城市/车站的换乘方案（同站换乘 / 异站换乘 / 同车换乘）
- **候选中转点**：默认使用 12306 官方中转候选站并按城市聚合，官方不可用时自动回退经纬度走廊候选；支持按城市或具体车站手动选择
- **地点搜索**：支持城市/车站中文、拼音全拼与首字母检索；不带“站”字按城市聚合，带“站”字只查具体车站
- **票价与余票**：按需查询实时票价与余票，全量补价时显示进度；票价统一按红色展示
- **排序与筛选**：按耗时、最早/最晚发车、等待时长、价格排序；支持高铁动车、只看有票、出发时段筛选
- **结果浏览**：全部 / 直达 / 同站换乘 / 异站换乘标签页，分页展示，展开明细可查看分段车次、时间、换乘等待与席别票价
- **手机端体验**：响应式卡片布局、智行风格席别余票、展开明细内“更换班次”
- **本地缓存与限流保护**：SQLite 持久化时刻表、票价与任务状态；自适应并发/限速与熔断，避免触发 12306 临时限流
- **局域网访问**：电脑端可监听局域网地址，手机扫码直接访问查询界面
- **版本检查**：启动后检查 GitHub Release 是否有新版本

## 下载安装

前往 [Releases](https://github.com/lanying100/my12306/releases) 下载最新安装包：

| 平台 | 文件 | 说明 |
|---|---|---|
| Windows | `LanyingTransfer-PC-v1.0.0.zip` | 解压后运行 `my12306.exe`，自动启动本地服务并打开浏览器 |
| Android | `LanyingTransfer-Android-v1.0.0.apk` | 安装后打开即用，应用内自带本地服务，无需电脑 |

## 本地运行（源码）

环境要求：Python 3.10 及以上（开发环境为 3.13）。

```bash
pip install -r requirements.txt
python -m app.main
```

启动后访问 <http://127.0.0.1:8765/>。

Windows 下也可以直接双击仓库根目录的 `启动服务.bat`：脚本会监听 `0.0.0.0:8765`、自动识别局域网 IP 并尝试放行防火墙端口，手机连接同一 Wi-Fi 后即可通过提示的地址访问。

## 环境变量配置

所有配置均支持环境变量（见 `app/config.py`），常用项：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MY12306_HOST` | `127.0.0.1` | 监听地址，设为 `0.0.0.0` 可供局域网设备访问 |
| `MY12306_PORT` | `8765` | 服务端口 |
| `MY12306_DATA_DIR` | `./data` | 本地数据目录（SQLite 数据库、站点缓存） |
| `MY12306_DB_PATH` | `<DATA_DIR>/my12306.db` | SQLite 数据库文件路径 |
| `MY12306_ADAPTIVE_RATE` | `true` | 是否启用自适应并发/限速 |
| `MY12306_OFFICIAL_HUBS` | `true` | 是否使用 12306 官方候选中转点 |
| `MY12306_MAX_ONLINE_REQUESTS_PER_SEARCH` | `800` | 单次查询最大在线请求数 |
| `MY12306_UPDATE_CHECK_URL` | 本仓库 releases/latest 接口 | 版本检查地址，可置空或自定义 |

## 项目结构

```text
.
├─ app/                 # FastAPI 后端与查询/拼接/限速核心逻辑
│  ├─ api.py            # HTTP 路由与静态页面服务
│  ├─ crawler.py        # 12306 接口抓取、会话轮换与自适应限速
│  ├─ db.py             # SQLite 建表与读写（时刻表/票价/任务缓存）
│  ├─ hubs.py           # 候选中转点解析与筛选
│  ├─ jobs.py           # 查询任务队列与进度
│  ├─ official.py       # 12306 官方中转结果抓取与对比
│  ├─ search.py         # 直达/中转方案拼接查询
│  ├─ stitch.py         # 中转方案拼接与约束校验
│  ├─ station.py        # 站点数据加载与索引
│  ├─ geo.py            # 经纬度距离与走廊计算
│  ├─ config.py         # 环境变量配置
│  └─ city_coords.json  # 城市经纬度数据
├─ web/                 # 前端单页应用（index.html、拼音数据、二维码库）
├─ scripts/
│  ├─ pc_app.py         # PC 独立版入口（自动选端口、打开浏览器）
│  └─ ingest.py         # 站点/基础数据导入脚本
├─ android/             # Android 独立版工程（Chaquopy + WebView）
├─ spike/               # 早期原型验证代码（不参与生产运行）
├─ tests/               # pytest 单元测试
└─ docs/                # 技术与方案文档
```

## 主要接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 查询界面 |
| GET | `/api/cities` | 城市/车站列表、预售期与版本信息 |
| GET | `/api/candidates` | 指定线路的候选中转点 |
| POST | `/api/search` | 提交查询任务，返回 `job_id` |
| GET | `/api/search/{job_id}` | 查询任务进度 |
| GET | `/api/search/{job_id}/result` | 获取查询结果 |
| POST | `/api/price` | 按车次区间补查实时票价与余票 |
| POST | `/api/cache/clear` | 清空本地时刻表、票价与候选缓存 |
| GET | `/api/lan-info` | 局域网访问地址（仅监听 `0.0.0.0` 时返回） |
| GET | `/api/health` | 健康检查 |

## 运行测试

```bash
python -m pytest
```

## 打包 PC 独立版（PyInstaller）

在仓库根目录执行（Windows）：

```bash
pip install pyinstaller
python -m PyInstaller --noconfirm --onedir --console --name my12306 ^
  --add-data "web;web" --add-data "icon.png;." --add-data "app/city_coords.json;app" ^
  --hidden-import uvicorn.logging ^
  --hidden-import uvicorn.loops.auto ^
  --hidden-import uvicorn.protocols.http.auto ^
  --hidden-import uvicorn.protocols.websockets.auto ^
  --hidden-import uvicorn.lifespan.on ^
  --hidden-import uvicorn.protocols.http.h11_impl ^
  --hidden-import uvicorn.loops.asyncio ^
  scripts/pc_app.py
```

产物位于 `dist/my12306/`，打包分享前将整个目录压缩为 zip 即可。独立版数据默认写入 `%LOCALAPPDATA%\my12306\data`。

## 构建 Android 独立版

`android/` 目录为 Gradle + Chaquopy 工程，构建前会自动把仓库的 `app/`、`web/`、`icon.png` 同步进 Python 资产，无需维护两份代码。

环境要求：JDK 17、Android SDK（compileSdk 35）、Gradle 8.9、Python 3.13（供 Chaquopy 拉取依赖）。

1. 按本机环境修改 `android/app/build.gradle` 中的 `buildPython` 路径；
2. 如需发布签名，在 `android/` 下新增 `keystore.properties`（已被 `.gitignore` 忽略，不会提交）并指向你的 keystore 文件；未配置时 Release 包使用调试签名；
3. 在 `android/` 目录执行：

```bash
gradle assembleDebug     # 调试包
gradle assembleRelease   # 发布包（需配置签名）
```

产物位于 `android/app/build/outputs/apk/`。应用启动后会在应用私有目录启动内嵌 FastAPI 服务（`127.0.0.1:8765`），并由 WebView 直接加载界面。

## 关于数据与隐私

- 所有查询请求由本机/本应用直接发往 12306 公开接口，项目不提供、也不经过任何第三方服务器；
- 不收集、不上传用户个人信息；查询历史与缓存仅保存在本机 `data/`（或应用私有目录）中的 SQLite 文件里；
- 仅用于个人出行参考，请合理控制查询频率，遵守 12306 相关规定。
