# Gerber → STL Web 转换服务

`svg2stl.py` 的 Web 服务版本：浏览器上传 Gerber 文件 → 预览 → 转换为 STL 3D 模型
（用于光固化 3D 打印制作 PCB 曝光掩膜）。

## 启动

```bash
pip install -r requirements.txt
python app.py                # 默认 http://127.0.0.1:5000
python app.py --port 8080    # 自定义端口
```

绑定 `0.0.0.0`，局域网内其他设备可通过 `http://<本机IP>:5000` 访问。

## Ubuntu 部署（systemd 服务）

在项目根目录（含 `webapp/`）执行一键脚本：

```bash
sudo bash webapp/deploy/ubuntu_setup.sh
# 自定义安装目录与端口：
sudo APP_DIR=/srv/svg2stl PORT=8080 bash webapp/deploy/ubuntu_setup.sh
```

脚本自动完成：安装系统依赖（python3-venv、libcairo2）→ 复制到 `/opt/svg2stl`
→ 创建独立系统用户 `svg2stl`（无登录权限）→ venv 虚拟环境装依赖
→ 注册 systemd 服务 `svg2stl-web`（开机自启、崩溃 3 秒后自动重启）→ 启动。

部署完成后局域网访问 `http://<服务器IP>:5000`。管理命令：

```bash
systemctl status svg2stl-web      # 状态
systemctl restart svg2stl-web     # 重启（改代码后）
journalctl -u svg2stl-web -f      # 实时日志
sudo ufw allow 5000/tcp           # 如启用 ufw 需放行端口
```

卸载：

```bash
sudo systemctl disable --now svg2stl-web
sudo rm -f /etc/systemd/system/svg2stl-web.service
sudo rm -rf /opt/svg2stl && sudo userdel svg2stl
```

## 使用流程

1. **上传**：拖拽或选择 Gerber / SVG / ZIP 文件（支持多选；ZIP 会自动解压并列出其中的制造文件）
2. **预览**：选中文件后在右侧查看 Gerber 预览 —— 红色虚线框为 **LCD 曝光区（192 × 122.8 mm）**，
   图案自动居中显示；图案超出边框即超出曝光范围（转换时会报错）
3. **设置参数**：
   - **曝光材料（二选一，默认感光干膜）**——LCD 曝光原理：黑色凸起（树脂）挡光。
     映射经实际蚀刻验证：
     - **感光干膜（表现正性）**：图案遮挡保留 → 凸起=图案区（提取黑色）
     - **正性图层（表现负性）**：图案镂空透光 → 凸起=非图案区（提取白色，反相）
   - 厚度（mm）：STL 的 Z 向厚度（PWMB 固定单层 0.05mm，无需厚度）
   - **输出格式（二选一）**：
     - **STL 模型**：通用 3D 模型，栅格精度可选（0.0125/0.025/0.05/0.1），可再切片
     - **PWMB 直印**：Anycubic Photon M3 Plus 切片文件（5760×3600），下载后拷贝到 U 盘直接打印；
       **固定单层**（曝光掩膜只需一层树脂，打印时间 = 曝光时间 + 约 30s 动作）；
       曝光时间可选 10/60/100 秒或自定义（localStorage 记忆），全部层生效
   - 镜像：**默认开启**，STL 与掩膜预览左右翻转 —— 光固化打印机曝光 PCB 光膜的常用工艺；
     掩膜预览图与实际打印方向一致
4. **输出画布**：所有输出以 **LCD 曝光区 192 × 122.8 mm** 为画布，图案居中放置 ——
   - 感光干膜（负性）：整版填充、图案镂空透光，STL 即整块 LCD 尺寸的挡光版
   - 正性图层（正性）：仅图案凸起，坐标位于 LCD 画布中心
   - 更改 LCD 尺寸：修改 `converter.py` 顶部的 `LCD_WIDTH_MM / LCD_HEIGHT_MM`
4. **转换**：后台任务执行，实时显示进度；完成后可查看
   - **掩膜预览**：实际提取的二值图（STL 俯视图）
   - **3D 预览**：three.js 渲染的 STL（左键旋转 / 滚轮缩放 / 右键平移）
   - 下载 STL 文件

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/upload` | multipart 上传（字段 `files`，可多个）→ 文件列表 |
| GET | `/api/preview/<file_id>` | SVG 预览 |
| POST | `/api/convert` | `{file_id, thickness, pixel_size, inverted, mirror, format}` → `{job_id}`（mirror 默认 true；format: stl/pwmb） |
| GET | `/api/job/<job_id>` | 任务状态/进度/统计 |
| GET | `/api/download/<job_id>` | 下载 STL |
| GET | `/api/mask/<job_id>` | 二值掩膜 PNG |

## 结构

```
webapp/
├── app.py               # Flask 服务（路由、后台任务、定时清理）
├── converter.py         # 转换核心：Gerber→SVG→掩膜(LCD画布)→矩形合并→STL / PWMB
│                        #   （可独立运行: python converter.py in.gbr [--pwmb] [--mirror] [--inverted] [--exposure=60]）
├── pwmb.py              # Anycubic .pwmb 格式读写（逆向自 pcb.pwmb，与 uvtools 交叉验证）
│                        #   （可独立运行: python pwmb.py ../pcb.pwmb 解析样例）
├── templates/index.html # 单页界面
├── static/              # 样式 / 前端逻辑 / 本地化 three.js
├── deploy/
│   └── ubuntu_setup.sh  # Ubuntu 一键部署脚本（systemd 服务）
├── tests/               # pytest 回归测试 + 无头浏览器 E2E（node tests/e2e_browser.js）
├── uploads/  jobs/      # 运行时目录（自动清理 24h 前的数据）
```

## .pwmb 格式说明（逆向成果）

- v517 分区格式：`ANYCUBIC` magic + 9 段地址表 + HEADER/PREVIEW/LAYERDEF/EXTRA/MACHINE/Software/MODEL 段
- 层图像 RLE：黑/白 2 字节 `(color<<12)|count`（≤4095 像素），中间灰度 1 字节
- 打印参数：层厚 0.05mm、正常曝光 2s、底部 6 层 125s、抬升 6mm@6mm/s（取自 pcb.pwmb 样例）
- MACHINE 段写死 "Anycubic Photon M3 Plus"（5760×3600，显示区 197×122.8mm）；
  换打印机需改 `pwmb.py` 顶部常量与 MACHINE_RAW 模板

## 说明

- 核心矩形合并算法与根目录 `svg2stl.py` 相同，但修正了原版行扫描的差一位缺陷
  （原版最左像素列不被覆盖、单像素宽垂直线被整条丢弃；详见 tests/test_converter.py）；
  另针对 LCD 整版画布做了等价优化（平台分段、嵌套族收敛），输出与朴素实现完全一致
- 钻孔（Excellon）文件不支持转换为 STL（可在 ZIP 中一并上传，仅标注）
- STL 由矩形块拼接而成（与原版一致）， slicer 可正常切片
- 上传数据保存在本机 `uploads/`、`jobs/` 目录，24 小时后自动清理
- 参考耗时（样例小板）：0.025mm 负性整版约 1s；0.0125mm 约 4s；大板按面积线性增长
