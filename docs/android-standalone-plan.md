# my12306 安卓单机版技术方案（不依赖电脑）

> 目标：把当前 FastAPI + SQLite + 单页 HTML 的 Web 应用打包成 Android APK，后端随 App 在手机内运行，脱离电脑独立使用；保持桌面版与现有功能不受影响。
> 状态：方案文档，尚未开始编码。

---

## 1. 结论摘要

- 本项目不是纯静态网页：查询、候选中转点、时刻表缓存、票价补查都依赖 Python 后端代理 12306 接口，单靠 WebView 套壳（WebToApp）无法实现“手机独立运行”。
- “py2apk”没有能一键把 FastAPI/uvicorn 完整打进 APK 的通用工具；Android 上运行 Python 的成熟路线是可嵌入 CPython 解释器的 Gradle 插件 **Chaquopy**。
- 本方案推荐：**Chaquopy（Python 运行时 + 后端）+ 原生 Kotlin 壳（前台服务保活 + WebView 加载本机 127.0.0.1 服务）**，在 Windows 上用 Android Studio / Gradle 直接构建 APK，不需要 Linux 或 WSL。
- 业务代码基本不改，只新增 `android/` 工程与少量启动胶水代码；桌面版继续用 `python -m app.main`，两套入口共用同一份 `app/` 与 `web/`。

---

## 2. 现状梳理

### 2.1 技术栈与依赖

| 项目 | 现状 |
|---|---|
| 入口 | `app/main.py` → `build_app()` + `uvicorn.run(...)` |
| 后端依赖 | `requirements.txt` 仅 `fastapi>=0.115,<1`、`uvicorn>=0.30,<1`（当前环境实测 fastapi 0.168.1 / uvicorn 0.57.0 / pydantic 2.14.4 / starlette 1.10.0） |
| 网络请求 | 全部用标准库 `urllib.request` + `http.cookiejar`（`app/crawler.py`、`app/station.py`、`app/official.py`），无 requests/httpx |
| 并发 | `threading.Thread` + `ThreadPoolExecutor`（`app/jobs.py`、`app/search.py`），无多进程、无 uvloop 强依赖 |
| 数据库 | 标准库 `sqlite3`，WAL 模式，文件默认 `data/my12306.db` |
| 前端 | 单文件 `web/index.html`（约 140 KB） + `web/pinyin_data.js`（约 19 KB） |
| 其他资源 | `app/city_coords.json`（约 18 KB）；`data/station_name.js` 首次运行在线下载自 12306，并落盘缓存 |
| 配置 | 全部支持环境变量：`MY12306_DATA_DIR`、`MY12306_HOST`、`MY12306_PORT` 等（`app/config.py`） |
| 接口 | `/`、`/pinyin_data.js`、`/api/cities`、`/api/candidates`、`/api/search`（POST）、`/api/search/{id}`、`/api/search/{id}/result`、`/api/price`（POST）、`/api/cache/clear`（POST）、`/api/health` |
| 前端调用 | 全部相对路径 `/api/...`，与页面同源，WebView 指向本机服务即可无缝工作 |
| 测试 | `tests/` 下 5 个 pytest 文件，均为桌面端单元测试 |

### 2.2 关键约束

- `config.BASE_DIR`、`api.WEB_DIR`、`geo._COORDS_PATH` 都基于 `__file__` 定位，只要 APK 内保持 `app/`、`web/`、`app/city_coords.json` 的相对目录结构，无需改代码。
- 数据目录必须可写：Android 上改由环境变量 `MY12306_DATA_DIR` 指向应用私有目录（`context.filesDir/data`）。
- 长耗时查询（全量中转展开可能数十秒）在后台线程执行，锁屏/切后台时有被系统杀进程的风险，需要前台服务保活。
- 12306 对本机出口 IP 仍有限流，与桌面端策略无差异。

---

## 3. 可选方案对比

| 方案 | 思路 | 是否满足“脱离电脑” | 评价 |
|---|---|---|---|
| A. Chaquopy + 原生 WebView 壳（推荐） | Gradle 引入 Chaquopy 把 `app/`、`web/` 打进 APK；前台服务启动 uvicorn 于 127.0.0.1:8765；WebView 加载该地址 | 是 | Windows 可直接构建；纯 Python 依赖为主，兼容风险集中在 pydantic-core；APK 约 40–70 MB |
| B. BeeWare / Briefcase | 底层同样使用 Chaquopy，自动生成 Android 工程模板 | 是 | 上手快，但前台服务、WebView 下载、返回键等定制要改模板，可控性弱于 A |
| C. Kivy + python-for-android（Buildozer） | p4a 打包 Python + Kivy，pyjnius 调 WebView | 是 | 构建需 Linux/WSL/Docker，FastAPI/uvicorn 异步栈在 p4a 下适配麻烦，仅作备选 |
| D. WebToApp / WebView 壳 + 远程后端 | 壳 APK 加载电脑或服务器的 URL | 否 | 不满足本次“手机独立运行”前提，仅适合作为后续外网共享的补充形态 |
| E. 原生 Kotlin 重写 | 用 Kotlin 重写全部查询/拼接逻辑 | 是 | 成本最高、两套代码长期维护，排除 |
| F. Termux / proot | 手机装 Termux 跑 Python | 技术上可行 | 面向开发者自用，不是普通可安装使用的 APK，不纳入正式方案 |

### 3.1 关于“py2apk / python-for-android”的说明

“py2apk”不是某一个标准的官方工具名，市面上通常指以下两类东西，它们本质也都是“把 CPython 解释器打进 APK”，与 Chaquopy 属同一思路，不是没考虑，而是针对本项目的特点选了更稳的实现路径：

1. **python-for-android（p4a）/ Buildozer（最常被叫成 py2apk）**
   - 它是 Kivy 生态的官方打包工具，擅长把 Kivy/SDL 图形界面应用打成 APK。
   - 构建环境要求 Linux（或 WSL/Docker），Windows 上不能直接用。
   - 对 `fastapi`、`uvicorn`、`pydantic`（v2 依赖原生扩展 `pydantic-core`）这类纯后端异步/原生依赖，p4a 没有 Chaquopy 那样现成的 Android wheel 仓库，需要自己写 recipe 或降级、打补丁；而本项目没有 Kivy 界面，WebView 壳和前台服务仍要写原生 Android 代码，p4a 的图形栈优势用不上，只增加构建复杂度。
   - 因此列为方案 C（备选），若阶段 0 发现 Chaquopy 依赖确实不可用且偏好 p4a 路线，可切到 p4a + pyjnius 调 WebView。
2. **各类一键式“Python 转 APK”小工具/在线转换器**
   - 多数只适用于纯脚本、简单 GUI（Kivy/Tkinter）或 WebView 包装单文件脚本；不支持常驻 HTTP 服务（uvicorn 后台线程）+ 多线程 + 最新 pydantic 的组合。
   - 普遍无法定制：启动页、健康检查、前台服务保活、JS 弹窗/下载处理、返回键与安全区、应用私有数据目录等，而这些都是本项目“单机可用”的必要条件。
   - 部分工具版本陈旧（老 Python/老 Android SDK）、闭源或停止维护，出了问题难排错。

结论：如果“py2apk”指的是某个具体项目或工具（给出名称/链接），可以针对性验证它是否支持 FastAPI + 原生依赖；就目前通用认知，Chaquopy 在 Windows 上直接出包、可控原生的壳、现成 Android wheel 这三方面更匹配本项目。阶段 0 的依赖验证结果会决定是否启用方案 C 作为备选。

---

## 4. 推荐架构（方案 A）

### 4.1 运行结构

```
Android App 进程
├── MainActivity (Kotlin)
│   ├── 启动页（“正在启动本地服务…”）
│   ├── ForegroundService：启动/保活 Python 后端（常驻通知）
│   └── WebView（全屏）──加载──> http://127.0.0.1:8765/
│                                │ 同源 /api/...、/pinyin_data.js
├── Chaquopy Python 解释器
│   ├── bootstrap.py：设置环境变量 → build_app() → uvicorn.Server 后台线程
│   ├── app/（现有后端，原样打包）
│   └── web/（现有前端，原样打包）
└── 应用私有存储 filesDir/
    ├── data/my12306.db（SQLite，WAL）
    ├── data/station_name.js（首次联网下载，或首启从 APK 内置拷贝）
    └── export/（前端导出方案 JSON 的下载落盘目录）
```

### 4.2 后端启动方式

- Chaquopy 中新增一个轻量入口模块（例如 `android/python/bootstrap.py`），不修改现有 `app/main.py`：
  - 设置 `os.environ["MY12306_DATA_DIR"] = filesDir + "/data"`、`MY12306_HOST=127.0.0.1`、`MY12306_PORT=8765`（或由 Android 传入端口）。
  - 调用 `app.main.build_app()` 获取 `app` 对象。
  - 用 `uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))` 在后台线程中 `serve()`；显式禁用信号处理（`server.install_signal_handlers = lambda: None`），避免非主线程注册信号报错。
  - 暴露 `start_server()` / `stop_server()` 给 Kotlin 调用（Chaquopy 支持 Kotlin 直接调用 Python 模块函数）；`stop_server()` 置 `server.should_exit = True` 并 join 线程。
- 首启数据初始化：把项目当前 `data/station_name.js` 作为种子资源打进 APK，首次安装时拷贝到 `filesDir/data/`；之后仍按现有逻辑按 `station_refresh_days` 自动刷新，降低首启对 12306 的依赖。若不内置，现有“联网下载 + 失败回退数据库”逻辑也能工作，只是首启必须联网。

### 4.3 Android 壳实现要点

1. **Gradle / Chaquopy**
   - `minSdk` 建议 26（Android 8.0+），`targetSdk` 34/35；`abiFilters "arm64-v8a"`（只打主流 64 位，减小体积；如需兼容旧机再加 `armeabi-v7a`）。
   - `chaquopy { defaultConfig { pip { install("fastapi"); install("uvicorn") } } sourceSets { getByName("main") { setSrcDirs(listOf("python")) } } }`，`android/python/` 下放置 `app/`、`web/`、`bootstrap.py`（打包期复制，避免维护两份代码）。
   - Python 包版本以 Chaquopy 仓库实际可用版本为准，见第 5 节兼容性预案。
2. **权限与清单**
   - `INTERNET`、`ACCESS_NETWORK_STATE`、`FOREGROUND_SERVICE`、`FOREGROUND_SERVICE_SPECIAL_USE`（Android 14+）、`POST_NOTIFICATIONS`（Android 13+ 运行时申请）、`WAKE_LOCK`。
   - `android:usesCleartextTraffic` 不全局放开，使用 `network_security_config.xml` 仅允许 `127.0.0.1`/`localhost` 明文。
   - 声明 `MainActivity` 与 `BackendService`（foregroundServiceType）。
3. **前台服务与保活**
   - 打开 App 时启动前台服务，显示“my12306 本地服务运行中”常驻通知，防止查询过程中被系统回收。
   - 退出页面不立即杀服务（允许用户切回继续用），在通知里提供“退出并停止服务”动作；进程被杀后 SQLite 中任务可按现有 `mark_interrupted_jobs()` 恢复文案。
   - 设置页提供“忽略电池优化”跳转与 MIUI/EMUI/ColorOS 自启动提示（用可选引导页，不强制）。
4. **WebView 适配**
   - 全屏 + 状态栏颜色与页面顶栏一致；优先使用 `WindowInsets` 处理刘海屏安全区。
   - `WebChromeClient` 必须实现 `onJsAlert` / `onJsConfirm`：前端“更新缓存”用了 `confirm()`，导出失败用了 `alert()`，默认 WebView 不实现会无弹窗。
   - `WebView.setDownloadListener`：前端“导出方案”通过 `<a download>` 触发，需拦截并保存到应用目录（或调系统下载/分享）。
   - 物理返回键：若有打开的明细/弹层先由 WebView `goBack()` 或 JS 收起，再退出页面；首页再按返回则移到后台不杀服务。
   - 启动流程：先显示启动页，轮询 `http://127.0.0.1:8765/api/health` 成功后再 `loadUrl("/")`；失败给出重试按钮与错误摘要（可从 Python 取启动异常）。
   - `WebSettings`：开启 JS、DOM Storage（前端可能有本地偏好），禁用文件访问与混合内容之外的调试；`setSupportZoom(false)` 保持移动端缩放体验。
   - 前端已有 `no-cache` 响应头，避免 WebView 缓存旧 HTML；仍建议加载 URL 带版本号参数或清理缓存。
5. **数据与清理**
   - 应用内“更新缓存”沿用现有 `/api/cache/clear`；卸载即清空 `filesDir` 内数据。
   - SQLite 若长期使用过大，可在 App 设置里增加“清空本地缓存数据库”（复用后端接口或直接删库重建）。

### 4.4 Python 侧改动（尽量小）

| 文件 | 改动 |
|---|---|
| `app/*` | 业务逻辑原则上不改；仅在验证需要时修正 Chaquopy 下的路径/线程兼容 |
| 新增 `android/python/bootstrap.py` | 设置环境变量、启动/停止 uvicorn、返回启动状态 |
| 新增 `android/` 工程 | Gradle、Kotlin 壳、清单、资源、拷贝脚本（把 `app/`、`web/`、种子数据同步到 `android/python/` 或直接配置为源码目录） |
| `app/api.py`（可选） | `WEB_DIR` 已相对 `__file__`，若打包方式改变目录结构，则改为支持 `MY12306_WEB_DIR` 环境变量覆盖 |
| `app/main.py` | 不改，桌面入口继续可用 |

---

## 5. 依赖兼容性预案（最大风险点）

Chaquopy 自带 Android 平台的 pip 仓库与 wheel 构建能力，但版本不一定与桌面最新版一致：

1. **首选验证组合**：Chaquopy 仓库中可用的 `fastapi` + `uvicorn` + `pydantic` 版本（含 Android arm64 的 `pydantic-core` 原生 wheel）。
2. **若 pydantic-core 不可用**：
   - 降级到 FastAPI 0.99–0.115 + `pydantic<2`（v1 可纯 Python 运行，无需原生扩展），`app/api.py` 未使用 pydantic 模型，兼容风险低；
   - 或新增适配层，仅用 `starlette`（纯 Python）+ `uvicorn` 暴露现有 10 个路由（`api.py` 全是手写 JSON 解析，迁移量小，约百余行），桌面版可保留 FastAPI。
3. **若 uvicorn 标准版有原生依赖问题**：安装不带 `[standard]` 的纯 Python `uvicorn`（h11 纯 Python 路径），不使用 uvloop/httptools；必要时改用 `hypercorn`。
4. **Python 版本**：本地是 3.13，Chaquopy 支持的 Python 版本以所选插件版本为准；现有代码使用 `from __future__ import annotations`、dataclasses、标准库，兼容 3.8+，预计无需改语法。
5. **SSL / 12306 访问**：Chaquopy 自带 OpenSSL 与证书校验，`urllib.request` 走系统证书；需实测 `https://kyfw.12306.cn` 握手、Cookie 会话和 `station_name.js` 下载。
6. **线程与 GIL**：`ThreadPoolExecutor` 在 Android 上可用；SQLite 多线程沿用现有锁/连接策略。

---

## 6. 分阶段实施与验收

> 每一阶段结束都有可验证产物，优先用最小 spike 排除最大风险后再搭壳。

### 阶段 0：兼容性 spike（先做，决定路线细节）
- 建 Chaquopy 最小 Android 工程，安装目标版本的 fastapi/uvicorn/pydantic，检查 APK 内 Python 包可用。
- 在 logcat 中看到 uvicorn 在 127.0.0.1:8765 启动，`adb forward tcp:8765 tcp:8765` 后电脑浏览器能打开 `/api/health` 与 `/`。
- 在 App 内实测访问 `kyfw.12306.cn` 拉取 `station_name.js` 与查询接口。
- 验收：三件事（健康检查、首页 HTML、12306 联网）全部通过；若 pydantic/uvicorn 不通，立即切第 5 节预案。

### 阶段 1：后端完整跑通
- 把 `app/`、`web/`、`app/city_coords.json` 打包，设置 `MY12306_DATA_DIR` 指向 `filesDir/data`，实现 `bootstrap.py` 的 start/stop。
- 验收：手机浏览器或 adb 转发访问，`/api/cities`、`/api/candidates`、`/api/search` 完整流程可用，SQLite 文件落在应用私有目录。

### 阶段 2：WebView 壳与基础体验
- 启动页、健康检查轮询、加载首页；全屏、返回键、状态栏、刘海屏安全区；JS 弹窗（confirm/alert）与导出下载处理。
- 验收：手机端操作完整覆盖：搜索、候选中转点、分页、补票价、排序筛选、明细展开收起、更换班次、更新缓存、帮助弹窗、导出 JSON。

### 阶段 3：前台服务与生命周期
- 常驻通知、切后台/锁屏保持服务；通知内退出；重启 App 恢复未完成任务提示；电池优化引导。
- 验收：发起查询后立即锁屏/切后台，回来后查询继续完成；从最近任务划掉 App 后服务正确退出；再次打开无端口占用报错。

### 阶段 4：资源内置与离线韧性
- 内置种子 `station_name.js`、`city_coords.json`；无网络时首页可打开并给出明确提示；清空缓存后仍可用。
- 验收：飞行模式冷启动不崩溃；恢复网络后能正常查询。

### 阶段 5：打包发布
- `abiFilters`、R8 混淆（保留 Chaquopy 生成的反射类规则）、签名 keystore、应用名/图标/版本号。
- 可选 GitHub Actions 自动出 APK（Windows 本地 Gradle 也可直接构建）。
- 验收：把 release APK 安装到 1 台主力机 + 至少 1 台国产 ROM（小米/华为/OPPO/vivo 之一）走完查询与后台保活清单。

---

## 7. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| pydantic-core / uvicorn 在 Chaquopy 无可用 wheel | 后端无法启动 | 降级 pydantic v1/FastAPI 0.99，或改用纯 starlette 路由适配层（第 5 节） |
| 系统后台限制/杀进程（国产 ROM 更严格） | 查询中断、页面打不开 | 前台服务 + 电池优化白名单 + 引导自启动；任务落 SQLite 可恢复 |
| APK 体积偏大 | 安装包 40–70 MB | 仅 arm64-v8a、R8、去掉无用测试与缓存资源 |
| 12306 限流/接口变化 | 查询失败 | 沿用现有自适应限速、会话轮换与错误提示；失败可重试 |
| WebView 缓存旧页面 | 样式/功能不更新 | 已有 `no-cache` 响应头；必要时 URL 加版本参数 |
| 导出 JSON 下载无响应 | 导出失败 | 实现 `DownloadListener`，用系统下载或保存到应用目录后提示路径 |
| 12306 数据合规与分发 | 不能公开上架 | 自用侧载安装；不公开分发、不加广告和付费 |

---

## 8. 测试与验收清单

- 桌面端：现有 `pytest` 全部用例保持通过，`python -m app.main` 行为不变。
- Android 功能清单：
  - 冷启动：启动页 → 首页加载成功；
  - 城市/车站下拉（拼音搜索、热门排序、彩色标签）；
  - 候选中转点加载与手动选择；
  - 发起查询 → 进度更新 → 结果分页（20 条/页）、按需补票价、明细查询全部席位；
  - 排序筛选、直达/同站/异站标签、换乘方案来源标签；
  - 手机端明细：车次卡、换乘条、席别票价展开收起、更换班次；
  - 更新缓存（需 confirm 弹窗）、帮助与说明、导出 JSON（需下载处理）；
  - 锁屏/切后台/划掉任务；
  - 无网络/弱网提示；
  - 竖屏 + 刘海屏 + 深色状态栏可读性。
- 调试手段：`adb logcat` 查看 Python 日志；`adb forward tcp:8765 tcp:8765` 把手机内服务映射到电脑浏览器排查接口；Chaquopy logcat tag `python`。

---

## 9. 待确认的决策点

1. 应用名称、包名（如 `com.lanying.my12306`）与图标。
2. 最低支持 Android 版本：建议 Android 8.0（minSdk 26）；是否要兼容更低版本。
3. 是否只出 `arm64-v8a`（覆盖绝大多数在用手机，体积更小）。
4. 是否内置当前 `data/station_name.js` 作为首启种子（减少首次打开必须联网的要求）。
5. APK 仅自用侧载还是需要自动构建流水线（如 GitHub Actions）。

确认以上决策后，即可进入阶段 0 的兼容性 spike。

---

## 10. 阶段 0 依赖验证结果

> 执行环境：Windows + JDK 21（`D:\Program Files\Java\jdk-21`）+ 本地 Python 3.13.12；Gradle 8.9 与 Android cmdline-tools（platform 35 / build-tools 35.0.0 / platform-tools）临时安装在系统临时目录，工程在 `android/`。

### 10.1 构建结果

- 组合：AGP 8.7.3 + Chaquopy 17.2.0 + `version = "3.13"` + `abiFilters arm64-v8a, x86_64`，`compileSdk 35` / `minSdk 26`。
- `:app:assembleDebug` **BUILD SUCCESSFUL**，产物 `android/app/build/outputs/apk/debug/app-debug.apk` 大小约 38.2 MB（含 arm64-v8a 与 x86_64 两套 ABI，debug 未裁剪）。
- 打包方式：`android/app/build.gradle` 中 `syncPython` 任务在构建前把仓库根目录的 `app/`、`web/` 复制到 `app/build/generated/python`，Chaquopy sourceSets 同时引用 `src/main/python`（`spike.py`）和该生成目录，业务代码零改动、不维护第二份副本。

### 10.2 依赖解析结论（关键）

Chaquopy pip 在 `fastapi>=0.115,<1`、`uvicorn>=0.30,<1` 约束下自动回溯并完成安装：

| 包 | Android 实际解析结果 | 说明 |
|---|---|---|
| fastapi | 0.125.0 | 最新版 0.168.3 要求 `pydantic>=2.9.0`，回溯到仍支持 pydantic v1 的 0.125.0 |
| pydantic | 1.10.27（v1，纯 Python） | pydantic v2 依赖原生扩展 `pydantic-core`，Chaquopy 仓库无 Android wheel，pip 自动回退到 v1 |
| starlette | 0.50.0 | |
| uvicorn | 0.58.0 | 纯 Python 路径（h11），未使用 uvloop/httptools |
| 其他 | anyio 4.16.0、click 8.5.1、h11 0.16.0、idna 3.22、typing-extensions 4.16.0、annotated-doc 0.0.7 | |

结论：**不需要切 p4a（方案 C）**，也**不需要手工在 requirements 里降级 pydantic**，Chaquopy 的 pip 回溯已给出可用组合；如需版本完全可复现，可在 `chaquopy.defaultConfig.pip` 中写死 `fastapi==0.125.0`、`pydantic==1.10.27` 等版本。

### 10.3 APK 内容核对

- 两套 ABI 均包含：`libpython3.13.so`、`libssl*.so`、`libcrypto*.so`、`libsqlite3*.so`、`bootstrap-native` 标准库扩展。
- `assets/chaquopy/app.imy` 含全部后端模块（`app/*.pyc` 共 13 个）、`app/city_coords.json`、`web/index.html`、`web/pinyin_data.js`、`spike.pyc`。
- `requirements-common.imy` 内含 fastapi / pydantic / uvicorn / starlette，无 `pydantic_core`，与日志一致。
- `stdlib-*.imy` 与 `bootstrap.imy` 为 Chaquopy 自带 CPython 3.13 标准库；内置 `cacert.pem`（ca bundle 来源为 certifi，见文档说明）。

### 10.4 同版本桌面兼容性验证（代替真机前的运行验证）

用与 Android 解析结果完全一致的版本（fastapi 0.125.0 / pydantic 1.10.27 / starlette 0.50.0 / uvicorn 0.58.0）建临时 venv，直接运行 `spike.py` 的同一套流程：

- 版本打印正确，`fastapi`+`pydantic` v1 组合可导入；
- SQLite 读写正常；
- `https://kyfw.12306.cn/.../station_name.js` 下载成功（170,200 字节）；
- `app.main.build_app()` + uvicorn 后台线程启动成功，`/api/health` 200、`/api/cities` 200（244 KB）、`/` 200（140 KB）。

说明后端代码与 Chaquopy 解析出的版本组合兼容；`app/api.py` 只使用 FastAPI 路由/Request/JSONResponse/FileResponse/run_in_threadpool，未直接使用 pydantic 或 FastAPI 0.126+ 新特性。

### 10.5 尚未验证项（需要真机或可用模拟器）

本机没有已连接 Android 设备；`HypervisorPlatform`（WHPX）当前为 Disabled，模拟器无法硬件加速，因此以下与 Android 运行时直接相关的验证留到真机阶段：

1. APK 安装后 Python 启动、`import fastapi/uvicorn` 在 Android 上的实际运行；
2. `libpython3.13.so` 下 SQLite 读写与线程运行；
3. 设备侧访问 12306 的 TLS 握手（Chaquopy 使用内置 cacert，不走系统 CA）；
4. `app.main.build_app()` 在 Chaquopy 资产文件系统下读取 `web/index.html`（依赖 `__file__` 相对路径，数据文件会被 Chaquopy 解压）；
5. uvicorn 后台线程在 Android 上的启动与 `/api/health` 200。

真机验证步骤（APK 已就绪）：

```powershell
adb install -r d:\trae_project\my12306\android\app\build\outputs\apk\debug\app-debug.apk
adb logcat -s my12306spike python
adb forward tcp:8765 tcp:8765
# 手机打开 App 查看屏幕上的 SPIKE 结果；电脑访问 http://127.0.0.1:8765/api/health
```

### 10.6 其他发现

- Chaquopy 的 pip / pyc 编译要求构建机 Python 与 App 内 Python 次版本一致，本工程已配置 `buildPython "D:/Program Files/python3.13/python.exe"`；换机器构建时只需改这一行或放到 PATH。
- 桌面端继续使用 fastapi 0.168.1 / pydantic 2.14.4，Android 端使用 fastapi 0.125.0 / pydantic 1.10.27；因 `app/` 不直接依赖 pydantic API，两套版本可共存于同一份后端代码。
- 验证时临时 SDK 位于 `%TEMP%\my12306-android-spike\sdk`，`android/local.properties` 指向该路径且已加入 `android/.gitignore`，不入库；临时 Gradle 位于 `%TEMP%\my12306-android-spike\gradle-8.9`。
