# RANGEDL · 多线程分段下载器

一个按 IDM 原理（HTTP Range 动态分段 + 连接复用 + 断点续传）实现的 Windows 桌面下载器，
界面全部用 tkinter Canvas 自绘成 8-bit 像素风格（像素字体、斜角按钮、分段彩色进度条）。

![RANGEDL 界面预览](assets/ui_preview.png)

真实引擎下载中的分段进度条（每段一种颜色）：

![下载中](assets/e2e_downloading.png)

## 特性

- **动态分段多线程下载**：初始 1 段，新连接可用时把最大未完成段对半切分（in-half division），
  连接下完后复用去帮慢段，不重新建连。
- **断点续传**：每 ~0.5s 保存每段位置到 `保存目录/.pixeldl/<文件名>.json`，
  退出/暂停/断电后重新添加同一 URL 会自动从断点继续。
- **分段彩色进度条**：每一段用不同颜色显示（IDM 风格），能直观看到每个连接的进度。
- **多任务列表**：暂停 / 继续 / 删除 / 错误重试，速度、ETA、进度实时刷新。
- **线程数可调**：1～32 并发连接，运行中即时生效，保存在 `config.json`。
- **零依赖运行**：只用 Python 标准库（tkinter + http.client），无需 pip 安装任何包。
- **像素字体**：随项目附带 Fusion Pixel 12px（中文，OFL）与 Press Start 2P（拉丁，OFL），
  运行时注册到进程，不用安装到系统。
- **支持 HTTP/HTTPS**：不支持 Range 的服务器退回单连接顺序下载，仍可完成。
- **系统代理兜底**：直连失败时自动改用 Windows 系统代理（如 Clash 的 127.0.0.1:7897）重试；本地地址始终直连；国内直连源不受影响。

## 运行

**推荐**：双击 `dist\RANGEDL.exe`（已打包好的单文件程序，约 13 MB，无需安装 Python）。
也可双击 `run.bat`（优先启动 exe，找不到时回退 `pythonw app.py`）。

开发模式（需要 Python 3.10+ 与 tkinter）：`python app.py`
演示模式（不联网，假数据）：`set RANGEDL_DEMO=1 && python app.py`

## 使用

1. 在 **URL** 栏粘贴下载链接（`http://` 或 `https://`），回车或点「开始下载」。
2. **DIR** 栏是保存目录，默认 `C:\Users\<你>\Downloads`，可点「选择目录」修改。
3. 顶部横幅右侧的 `- 08 +` 调整并发线程数（1～32）。
4. 每个任务行右下角：
   - `暂停` / `开始`：暂停当前任务或继续/重试；
   - `✕`：移除任务（未完成的任务会删除已下载的临时文件；已完成的任务只从列表移除）。
5. 底部状态栏显示任务统计；左下角显示单个任务速度，横幅右上角显示总速度。

## Chrome 下载接管

RANGEDL 运行后会在本机 `127.0.0.1:53996` 开一个只对回环地址开放的接收服务（界面底部状态栏显示「浏览器接管: 在线」）。配合随项目提供的 Chrome 扩展，Chrome 里点下载会自动转交给 RANGEDL。

### 安装扩展
1. 打开 `chrome://extensions`，打开右上角「开发者模式」。
2. 点「加载已解压的扩展程序」，选择项目里的 `extensions\chrome` 文件夹。
3. 不要同时启用其它下载接管类扩展（例如 IDM Integration Module），否则会被抢先拦截；RANGEDL 的扩展要独占“下载接管”。
4. 在 `chrome://settings/downloads` 关闭「下载前询问每个文件的保存位置」。

### 使用
- 保持 RANGEDL 运行，在 Chrome 下载任意 http/https 文件 → Chrome 的下载被取消并自动出现在 RANGEDL 任务列表（保存到界面 DIR 栏当前目录）。
- RANGEDL 没运行时：扩展会把下载还给 Chrome（扩展图标显示红色 `!` 徽标）。
- 不接管：`blob:` / `data:` 类下载（网页在线播放流）等。

### 原理
Chrome 扩展监听 `chrome.downloads.onCreated`：取消 Chrome 自己的下载 → `POST http://127.0.0.1:53996/add` → RANGEDL 界面线程从队列取任务交给下载引擎；端口不通时回退到 Chrome 原生下载。

## 下载原理（与 IDM 相同）

1. **探测**：先发一个 `Range: bytes=0-0` 请求探测总大小与是否支持分段（`206` + `Content-Range`）。
2. **动态分段**：初始只有一个覆盖全文件的段。启动 `N` 个 worker 线程后，每个 worker 发现
   最大未完成段的剩余量 >= 2×最小段（256KB）就对半切开，取后半段下载；否则接着下当前段。
3. **连接复用**：worker 下完自己那一段后不退出，继续回来帮其它慢段，不重新建立线程/连接。
4. **按偏移写盘**：提前 `truncate` 出完整大小，每个 worker 用独立文件句柄按自己的字节偏移写入。
5. **断点续传**：定期把每段的 `pos` 写进 `.pixeldl/<文件名>.json`；恢复时读回 segments 继续下。
6. **速度 / ETA**：按最近 1 秒窗口统计字节增量并平滑，ETA = 剩余字节 / 速度。

> 它不会突破你的总带宽上限。多线程提速的本质是：单条 TCP 连接受拥塞窗口 / RTT 限制跑不满带宽时，
> 多条连接并行聚合出更高吞吐。服务器不支持 Range 或总带宽已打满时不会更快。

## 目录结构

```
pixel-downloader/
├─ app.py              # 像素风 tkinter 界面（入口）
├─ engine.py           # 下载引擎（多线程 Range / 动态分段 / 断点续传）
├─ test_engine.py      # 引擎自测（本地 HTTP Range 服务器，9 个用例）
├─ run.bat             # 双击启动（优先 dist\RANGEDL.exe）
├─ version_info.txt    # 打包 exe 用的版本信息（名称 / 描述）
├─ dist/
│  └─ RANGEDL.exe      # 单文件可执行程序（约 13 MB）
├─ assets/
│  ├─ fonts/           # Fusion Pixel 12px (OFL) + Press Start 2P (OFL)
│  ├─ icon.ico
│  ├─ ui_preview.png   # 演示数据界面截图
│  ├─ ui_empty.png     # 空状态截图
│  └─ e2e_*.png        # 真实引擎下载中 / 暂停 / 完成截图
├─ bridge.py           # 本地接管服务（127.0.0.1:53996），接收 Chrome 扩展请求
├─ extensions/
│  └─ chrome/          # Chrome MV3 扩展（manifest.json + background.js + icons）
├─ tools/
│  ├─ shot_demo.py     # 渲染演示界面并截图（PIL）
│  ├─ shot_empty.py    # 空状态截图
│  ├─ e2e_local.py     # 本地 Range 服务器端到端下载验证
│  ├─ e2e_pause.py     # 界面层暂停/恢复/删除验证
│  ├─ e2e_bridge.py    # 本地接管服务端到端验证（模拟 Chrome 扩展调用）
│  ├─ e2e_chrome.py    # 真实浏览器接管联调（自动加载扩展，使用 Playwright Chromium）
│  └─ extension_selftest.mjs  # Chrome 扩展逻辑自测（node）
├─ config.json         # 运行后生成：线程数、上次保存目录
└─ README.md
```

## 重新打包 exe

```powershell
python -m pip install pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name RANGEDL --icon assets/icon.ico --add-data "assets/fonts;assets/fonts" --add-data "assets/icon.ico;assets" --version-file version_info.txt app.py
```

## 断点续传数据

- 位置：`<保存目录>/.pixeldl/<文件名>.json`，记录 `url`、`total`、`segments[start,end,pos]`。
- 任务正常完成或点「删除」后自动清除该元数据。
- 下次在同一个保存目录添加同一 URL，会自动发现断点并继续下载。

## 字体许可

- **Fusion Pixel Font 12px**（TakWolf）— SIL Open Font License 1.1，见 `assets/fonts/OFL-fusion-pixel.txt`
- **Press Start 2P**（CodeMan38）— SIL Open Font License 1.1

## 验证记录

- 引擎单元测试 `python -m unittest test_engine -v`：9/9 通过（多连接 SHA256、不支持 Range 退化、暂停续传、重启续传、404、重名文件、快照独立性、Content-Disposition、503 重试）。
- 本地端到端（`python tools/e2e_local.py`）：24MB 随机文件用 8 线程动态分段（9 → 11 段）下载完成，SHA256 一致。
- 界面层暂停/恢复/删除（`python tools/e2e_pause.py`）：7 项检查全部通过（含断点元数据生成与清理）。
- 公网 HTTPS 实测：阿里云镜像 41MB 文件，8 线程 12 段，约 11.8s 完成，大小一致。
- exe 打包验证：`dist\RANGEDL.exe` 运行正常；窗口标题、任务栏图标、任务栏右键菜单标题均为 RANGEDL（不再是 Python/IDLE 的图标与名称）。
- 系统代理兜底实测：直连被阻断的 URL 自动切换到系统代理后下载成功；国内直连源（阿里云镜像）仍走直连。
- 速度显示改为 2.5 秒窗口 + 0.5 平滑，避免瞬时低谷导致读数抖动。
- 本地接管服务（`python tools/e2e_bridge.py`）：8 项检查通过（/ping、/add、拒绝非法 URL、任务出现在列表并完成、SHA256 一致、多段下载）。
- Chrome 扩展逻辑自测（`node tools/extension_selftest.mjs`）：通过（取消 Chrome 下载并 POST 给 RANGEDL、RANGEDL 不可用时回退 Chrome、blob: 不接管）。
- 真实浏览器联调（`python tools/e2e_chrome.py`，Playwright Chromium 自动加载扩展）：Chrome 下载被取消并转交 RANGEDL，9 段完成，SHA256 一致（PASS）。注：正式版 Chrome 137+ 忽略命令行 `--load-extension`，仅影响自动化测试；手动在 chrome://extensions 加载扩展不受影响。

## 已知限制
- 仅支持 HTTP/HTTPS 直链，不支持 BT / 磁力链接 / 网页视频嗅探。
- 服务器不支持 Range（无 `Accept-Ranges`）时自动退回单连接下载。
- 关闭窗口时正在下载的任务会保存断点；再次启动后在列表里重新添加同一 URL 即可续传。
- 代理：https 链接直连失败时会自动尝试 Windows 系统代理（如 Clash 开启“系统代理”后的 127.0.0.1:7897）；http 链接与本地地址始终直连；系统代理未开启或不可达时保持直连。
- Chrome 下载接管需要手动在 chrome://extensions 加载扩展（开发者模式 → 加载已解压的扩展程序）；不要同时启用其它下载接管类扩展。
