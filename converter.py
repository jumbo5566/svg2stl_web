#!/usr/bin/env python3
"""
converter.py - Gerber/SVG → STL conversion core for the web service.

转换管线（核心算法复用自 svg2stl.py，保持矩形合并结果一致）：
    Gerber --(gerbonara)--> 单色 SVG(黑=dark极性, 白=clear极性, mm单位)
      --(cairosvg)--> RGBA PNG --(阈值提取)--> 二值掩膜
      --(裁剪到内容)--> 矩形合并优化 --> STL 网格

与原 svg2stl.py 的差异：
  * 输入为 Gerber（也兼容 SVG，跳过解析步骤）
  * tqdm/print 替换为进度回调 progress(pct, stage)
  * heights 矩阵用 numpy 向量化预计算，行扫描跳过空段（输出与原算法完全一致）
"""

import io
import re
import time
import numpy as np
from pathlib import Path
from PIL import Image
import cairosvg
from stl import mesh as stl_mesh

MM_PER_INCH = 25.4

# LCD 曝光屏尺寸（光固化打印机曝光 PCB 的有效范围）
LCD_WIDTH_MM = 192.0
LCD_HEIGHT_MM = 122.8

# 安全上限：栅格化后总像素数（100M 像素 ≈ 100mm x 100mm @ 0.01mm）
MAX_TOTAL_PIXELS = 100_000_000
# LCD 画布像素上限（192x122.8 @ 0.0125 = 151M，@ 0.01 = 235M 会超限）
MAX_LCD_PIXELS = 200_000_000

# 与 svg2stl.py 相同的阈值
COLOR_THRESHOLD = 50       # 亮度 < 50 视为黑色内容
ALPHA_THRESHOLD = 200      # alpha > 200 视为不透明
CROP_PADDING = 10          # 裁剪后四周保留的像素


class ConversionError(Exception):
    """用户可读的转换错误（前端直接展示）"""


def _noop_progress(pct, stage):
    pass


# ---------------------------------------------------------------------------
# Gerber 解析与 SVG 生成
# ---------------------------------------------------------------------------

def identify_kind(text):
    """根据文件内容判断类型：'gerber' / 'excellon' / 'ipc356' / 'svg' / None"""
    stripped = text.lstrip('\ufeff \t\r\n')
    if stripped.startswith('<'):
        if '<svg' in stripped[:2000]:
            return 'svg'
        return None
    from gerbonara.layers import identify_file
    return identify_file(text)


def open_gerber(path):
    """打开单个 Gerber 文件，返回 GerberFile 对象"""
    from gerbonara.rs274x import GerberFile
    return GerberFile.open(str(path))


def gerber_svg(gerber_obj, margin_mm=0.0):
    """GerberFile → 单色 SVG 字符串（黑=dark极性内容, 白=clear极性内容, 含 mm 尺寸）

    gerbonara 返回 Tag 对象，str() 序列化为 XML。
    """
    return str(gerber_obj.to_svg(margin=margin_mm, fg='black', bg='white'))


def gerber_bounds_mm(gerber_obj):
    """返回 ((min_x, min_y), (max_x, max_y))，单位 mm；无内容返回 None"""
    bounds = gerber_obj.bounding_box('mm', default=None)
    if bounds is None:
        return None
    (min_x, min_y), (max_x, max_y) = bounds
    min_x, min_y, max_x, max_y = float(min_x), float(min_y), float(max_x), float(max_y)
    if max_x <= min_x or max_y <= min_y:
        return None
    return (min_x, min_y), (max_x, max_y)


# ---------------------------------------------------------------------------
# 栅格化与掩膜提取（对应 svg2stl.py 的 svg_to_stl 前半部分）
# ---------------------------------------------------------------------------

_SVG_SIZE_RE = {
    'w': re.compile(r'\bwidth="([-\d.]+)\s*(mm|px)?"'),
    'h': re.compile(r'\bheight="([-\d.]+)\s*(mm|px)?"'),
}


def _svg_physical_size_mm(svg_bytes):
    """从 SVG 头部解析物理尺寸。px 按 96dpi 换算为 mm。"""
    head = svg_bytes[:4096].decode('utf-8', errors='ignore')
    sizes = {}
    for key, regex in _SVG_SIZE_RE.items():
        m = regex.search(head)
        if not m:
            return None
        value, unit = float(m.group(1)), (m.group(2) or 'px')
        if unit == 'px':
            value = value * MM_PER_INCH / 96.0
        sizes[key] = value
    if sizes['w'] <= 0 or sizes['h'] <= 0:
        return None
    return sizes['w'], sizes['h']


def rasterize_svg(svg_bytes, pixel_size):
    """SVG → RGBA PIL Image。

    以精确的 output_width/output_height 控制像素数，避免 DPI 换算歧义。
    返回 (img, effective_pixel_size)。
    """
    size = _svg_physical_size_mm(svg_bytes)
    if size is None:
        raise ConversionError('无法确定 SVG 物理尺寸（缺少 width/height）')
    width_mm, height_mm = size

    px_w = int(round(width_mm / pixel_size))
    px_h = int(round(height_mm / pixel_size))
    if px_w < 1 or px_h < 1:
        raise ConversionError(f'像素尺寸过小（{px_w}x{px_h}），请减小精度值（pixel_size）')
    total = px_w * px_h
    if total > MAX_TOTAL_PIXELS:
        raise ConversionError(
            f'栅格化后像素总数 {total:,} 超过上限 {MAX_TOTAL_PIXELS:,}。'
            f'请增大精度值（pixel_size，当前 {pixel_size}mm）')

    png = cairosvg.svg2png(bytestring=svg_bytes, output_width=px_w, output_height=px_h)
    img = Image.open(io.BytesIO(png)).convert('RGBA')

    # cairosvg 不渲染根元素 background-color，这里合成白底
    # （与原脚本处理 KiCad 导出的黑内容/白背景 SVG 行为一致）
    background = Image.new('RGBA', img.size, (255, 255, 255, 255))
    img = Image.alpha_composite(background, img)

    effective = width_mm / px_w
    return img, effective


def extract_mask(img, inverted=False):
    """RGBA → 二值掩膜（bool 数组，True=内容）。

    normal 模式提取黑色（正性感光曝光），inverted 模式提取白色（阻焊油曝光）。
    阈值与 svg2stl.py 保持一致。
    """
    r, g, b, a = img.split()
    r, g, b, a = np.array(r), np.array(g), np.array(b), np.array(a)
    opaque = a > ALPHA_THRESHOLD
    if inverted:
        mask = (
            (r > 255 - COLOR_THRESHOLD)
            & (g > 255 - COLOR_THRESHOLD)
            & (b > 255 - COLOR_THRESHOLD)
            & opaque
        )
    else:
        mask = (
            (r < COLOR_THRESHOLD)
            & (g < COLOR_THRESHOLD)
            & (b < COLOR_THRESHOLD)
            & opaque
        )
    return mask


def crop_mask(mask, padding=CROP_PADDING):
    """裁剪掩膜到内容区域并加 padding，返回 (cropped_mask, bbox)"""
    rows = np.any(mask, axis=1)
    cols = np.any(mask, axis=0)
    if not rows.any() or not cols.any():
        return None, None
    r_min, r_max = np.where(rows)[0][[0, -1]]
    c_min, c_max = np.where(cols)[0][[0, -1]]
    h, w = mask.shape
    r_min = max(0, r_min - padding)
    r_max = min(h - 1, r_max + padding)
    c_min = max(0, c_min - padding)
    c_max = min(w - 1, c_max + padding)
    return mask[r_min:r_max + 1, c_min:c_max + 1], (c_min, r_min, c_max, r_max)


def place_on_lcd(pattern_mask, pixel_size, inverted=False):
    """把图案掩膜居中放置到 LCD 曝光画布（192 × 122.8 mm）。

    inverted=True（感光干膜/负性）时返回整版补集：LCD 范围全部填充、图案镂空透光。
    返回 (画布掩膜, 图案左上角偏移(x0, y0))。
    """
    canvas_w = int(round(LCD_WIDTH_MM / pixel_size))
    canvas_h = int(round(LCD_HEIGHT_MM / pixel_size))
    if canvas_w * canvas_h > MAX_LCD_PIXELS:
        raise ConversionError(
            f'LCD 画布像素数 {canvas_w * canvas_h:,} 超过上限 {MAX_LCD_PIXELS:,}，'
            f'请增大精度值（当前 {pixel_size}mm）')
    h, w = pattern_mask.shape
    if w > canvas_w or h > canvas_h:
        raise ConversionError(
            f'图案尺寸 {w * pixel_size:.1f} × {h * pixel_size:.1f} mm 超出 LCD 曝光范围 '
            f'{LCD_WIDTH_MM} × {LCD_HEIGHT_MM} mm，无法放置')
    canvas = np.zeros((canvas_h, canvas_w), dtype=bool)
    x0 = (canvas_w - w) // 2
    y0 = (canvas_h - h) // 2
    canvas[y0:y0 + h, x0:x0 + w] = pattern_mask
    if inverted:
        return ~canvas, (x0, y0)
    return canvas, (x0, y0)


def gerber_svg_lcd(gerber_obj, margin_mm=2.0):
    """生成带 LCD 曝光区边框的预览 SVG：192 × 122.8 mm 画布，图案居中。

    偏移量直接由 gerber_bounds_mm 的精确 bbox 计算（SVG 的 viewBox 即该
    bbox，数值同源），不做字符串解析。
    """
    svg = gerber_svg(gerber_obj, margin_mm=0.0)
    bounds = gerber_bounds_mm(gerber_obj)
    if bounds is None:
        return svg  # 无内容则退回原始预览
    (min_x, min_y), (max_x, max_y) = bounds
    w, h = max_x - min_x, max_y - min_y
    open_m = re.search(r'<svg[^>]*>', svg)
    inner = svg[open_m.end():svg.rfind('</svg>')]

    off_x = (LCD_WIDTH_MM - w) / 2 - min_x
    off_y = (LCD_HEIGHT_MM - h) / 2 - min_y
    m = margin_mm
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{LCD_WIDTH_MM + 2 * m}mm" height="{LCD_HEIGHT_MM + 2 * m}mm" '
        f'viewBox="{-m} {-m} {LCD_WIDTH_MM + 2 * m} {LCD_HEIGHT_MM + 2 * m}">\n'
        f'  <rect x="0" y="0" width="{LCD_WIDTH_MM}" height="{LCD_HEIGHT_MM}" '
        f'fill="white" stroke="#e05252" stroke-width="0.25" stroke-dasharray="2 1"/>\n'
        f'  <g transform="translate({off_x:.4f} {off_y:.4f})">\n{inner}\n  </g>\n'
        f'</svg>'
    )


# ---------------------------------------------------------------------------
# 矩形合并（与 svg2stl.py 算法一致）
# ---------------------------------------------------------------------------

def find_maximal_rectangles(mask, min_rect_size=2, progress=None, p_start=0.0, p_end=100.0):
    """在二值掩膜中查找最大矩形（算法源自 svg2stl.py，直方图栈扫描）。

    逐行流式处理：只保留上一行的高度向量，避免大画布（LCD 整版）下
    O(W*H) 高度矩阵的内存占用。行扫描跳过全零行/全零列段（不影响输出）。
    注：原版存在差一位缺陷（最左像素列不被覆盖、单像素宽垂直线被丢弃），
    本实现已修正 —— 矩形并集精确覆盖掩膜（孤立单像素除外，与原版一致过滤）。
    返回 [(x, y, width, height), ...]
    """
    height, width = mask.shape
    rectangles = []
    prev = np.zeros(width, dtype=np.int32)
    report_every = max(1, height // 50)

    for y in range(height):
        row_mask = mask[y]
        if not row_mask.any():
            prev[:] = 0
            continue

        # 当前行高度：列上连续 True 计数（仅依赖上一行）
        cur = np.where(row_mask, prev + 1, 0).astype(np.int32)

        # 连续非零段（ends 为排他端点），逐段执行直方图最大矩形栈算法
        if row_mask.all():
            # 整行全 True（负性整版的实心区域）：单一整宽段，免段检测开销
            starts, ends = (0,), (width,)
        else:
            padded = np.concatenate(([False], cur > 0, [False]))
            edges = np.diff(padded.astype(np.int8))
            starts = np.where(edges == 1)[0]
            ends = np.where(edges == -1)[0]

        for s, e in zip(starts, ends):
            seg = cur[s:e]
            h0 = int(seg[0])
            # 均匀段快速通道：整段等高时只可能产生一个矩形（负性整版的
            # 大片实心区域即此情形），跳过逐列栈扫描（输出与完整扫描等价）
            if (seg == h0).all():
                if (e - s) * h0 >= min_rect_size:
                    rectangles.append((s, y - h0 + 1, e - s, h0))
                continue
            # 平台分段：把等高列折叠为单个栈操作，栈只在高度变化处工作
            # （与逐列扫描+等高不入栈的输出完全一致，大幅减少 Python 循环量）
            bounds = np.concatenate((
                [0], np.nonzero(np.diff(seg))[0] + 1, [e - s]))
            stack = []
            for bi in range(len(bounds) - 1):
                p0 = s + int(bounds[bi])
                h = int(seg[bounds[bi]])
                start_pos = p0
                while stack and stack[-1][1] > h:
                    pos, height_at_pos = stack.pop()
                    width_of_rect = p0 - pos
                    if width_of_rect * height_at_pos >= min_rect_size:
                        rectangles.append((pos, y - height_at_pos + 1, width_of_rect, height_at_pos))
                    # 锚点继承最左侧被弹出位置（与原版一致，保证覆盖完整）
                    start_pos = pos
                if h > 0 and (not stack or stack[-1][1] < h):
                    stack.append((start_pos, h))
            # 段末哨兵：关闭栈内所有矩形
            x = e
            while stack:
                pos, height_at_pos = stack.pop()
                width_of_rect = x - pos
                if width_of_rect * height_at_pos >= min_rect_size:
                    rectangles.append((pos, y - height_at_pos + 1, width_of_rect, height_at_pos))

        prev = cur
        if progress and y % report_every == 0:
            progress(p_start + (p_end - p_start) * y / height, '正在合并矩形')

    # 增长族收敛：逐行发射的矩形中存在大量同锚点 (x, y, w)、高度递增的嵌套项
    # （负性整版的图案阴影列等），仅保留最大高度即可 —— 覆盖不变，候选数骤减
    best = {}
    for x, y, w, h in rectangles:
        key = (x, y, w)
        if key not in best or h > best[key]:
            best[key] = h
    rectangles = [(x, y, w, h) for (x, y, w), h in best.items()]

    optimized = optimize_rectangles(rectangles, mask, min_rect_size * 2)
    return optimized


def optimize_rectangles(rectangles, mask, min_area=4):
    """合并矩形减少多边形数量（与 svg2stl.py 相同规则）。

    性能：np.all 无短路，大切片即使很快遇到未覆盖像素也要全扫。
    面积 >= min_area 的矩形"未完全覆盖即保留"，因此先做 1/64 成本的
    子采样否决（发现未覆盖像素 → 必然保留），仅子采样全真时才全量确认。
    """
    rectangles = sorted(rectangles, key=lambda r: r[2] * r[3], reverse=True)
    height, width = mask.shape
    covered = np.zeros((height, width), dtype=bool)
    optimal_rectangles = []
    # 已保留的大矩形：被其完全包含的候选矩形必然已覆盖，O(1) 判断即可跳过
    big_kept = []
    for rect in rectangles:
        x, y, w, h = rect
        if any(bx <= x and by <= y and bx + bw >= x + w and by + bh >= y + h
               for bx, by, bw, bh in big_kept):
            continue
        total_pixels = w * h
        area_mask = covered[y:y + h, x:x + w]
        if total_pixels >= min_area:
            # 大矩形：未完全覆盖即保留。子采样先做廉价否决
            if not area_mask[::8, ::8].all():
                optimal_rectangles.append(rect)
                covered[y:y + h, x:x + w] = True
                if total_pixels >= 4096 and len(big_kept) < 8:
                    big_kept.append(rect)
                continue
            if np.all(area_mask):
                continue  # 子采样全真，全量确认为完全覆盖 → 跳过
            optimal_rectangles.append(rect)
            covered[y:y + h, x:x + w] = True
            if total_pixels >= 4096 and len(big_kept) < 8:
                big_kept.append(rect)
            continue
        # 小矩形（面积 < min_area）：需要精确的未覆盖比例
        if np.all(area_mask):
            continue
        uncovered_pixels = np.count_nonzero(~area_mask)
        if uncovered_pixels / total_pixels > 0.2 or total_pixels >= min_area:
            optimal_rectangles.append(rect)
            covered[y:y + h, x:x + w] = True
    return optimal_rectangles


def create_optimized_mesh(mask, thickness, pixel_size, progress=None, p_start=0.0, p_end=100.0,
                          mirror=False):
    """掩膜 → (vertices, faces, rectangles)

    Y 轴翻转为 3D 坐标（与 svg2stl.py 相同）；mirror=True 时再左右翻转 X 轴
    （光固化打印机曝光 PCB 光膜通常需要镜像版图）。
    """
    height, width = mask.shape
    rectangles = find_maximal_rectangles(mask, progress=progress,
                                         p_start=p_start, p_end=p_start + (p_end - p_start) * 0.7)

    all_vertices = []
    all_faces = []
    vertex_count = 0
    total = len(rectangles)
    report_every = max(1, total // 50)

    for i, rect in enumerate(rectangles):
        x, y, w, h = rect
        if mirror:
            # 左右镜像：x -> width - x - w
            x_pos = (width - x - w) * pixel_size
        else:
            x_pos = x * pixel_size
        y_pos = (height - y - h) * pixel_size
        w_mm = w * pixel_size
        h_mm = h * pixel_size

        v0 = [x_pos, y_pos, 0]
        v1 = [x_pos + w_mm, y_pos, 0]
        v2 = [x_pos + w_mm, y_pos + h_mm, 0]
        v3 = [x_pos, y_pos + h_mm, 0]
        v4 = [x_pos, y_pos, thickness]
        v5 = [x_pos + w_mm, y_pos, thickness]
        v6 = [x_pos + w_mm, y_pos + h_mm, thickness]
        v7 = [x_pos, y_pos + h_mm, thickness]

        all_vertices.extend([v0, v1, v2, v3, v4, v5, v6, v7])

        c = vertex_count
        # 底面
        all_faces.append([c, c + 1, c + 2])
        all_faces.append([c, c + 2, c + 3])
        # 顶面
        all_faces.append([c + 4, c + 6, c + 5])
        all_faces.append([c + 4, c + 7, c + 6])
        # 前
        all_faces.append([c + 3, c + 2, c + 6])
        all_faces.append([c + 3, c + 6, c + 7])
        # 后
        all_faces.append([c + 0, c + 5, c + 1])
        all_faces.append([c + 0, c + 4, c + 5])
        # 右
        all_faces.append([c + 1, c + 5, c + 6])
        all_faces.append([c + 1, c + 6, c + 2])
        # 左
        all_faces.append([c + 0, c + 3, c + 7])
        all_faces.append([c + 0, c + 7, c + 4])

        vertex_count += 8
        if progress and i % report_every == 0:
            progress(p_start + (p_end - p_start) * (0.7 + 0.3 * i / max(1, total)), '正在生成网格')

    return np.array(all_vertices), np.array(all_faces), rectangles


# ---------------------------------------------------------------------------
# 掩膜可视化
# ---------------------------------------------------------------------------

def mask_to_png_bytes(mask, mirror=False):
    """bool 掩膜 → PNG bytes（黑=内容，白=空白）。

    mirror=True 时左右翻转，与 STL 镜像输出保持一致（预览即所得）。
    """
    from PIL import ImageOps
    arr = np.where(mask, 0, 255).astype(np.uint8)
    img = Image.fromarray(arr, mode='L')
    if mirror:
        img = ImageOps.mirror(img)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def build_lcd_mask(svg_bytes, pixel_size, inverted=False, progress=_noop_progress):
    """单色 SVG（mm 单位）→ LCD 画布掩膜（图案居中，负性取整版补集）。

    返回 (canvas_mask, eff_pixel_size, pattern_box)。STL 与 PWMB 两条
    输出路径共用此函数。
    """
    progress(8, '正在栅格化')
    img, eff_pixel_size = rasterize_svg(svg_bytes, pixel_size)

    progress(20, '正在提取图案')
    # 始终提取黑色（图案本体）；黑白取舍由 LCD 画布阶段的材料模式决定
    pattern = extract_mask(img, inverted=False)

    progress(28, '正在放置到 LCD 画布')
    cropped, _ = crop_mask(pattern, padding=0)
    if cropped is None:
        if inverted:
            # 无黑色图案的负性模式：LCD 整版填充
            cropped = np.zeros((1, 1), dtype=bool)
        else:
            raise ConversionError(
                '未找到黑色（图案）内容。该文件不包含黑色图形，'
                '请尝试切换另一种曝光材料。')
    canvas_mask, (px, py) = place_on_lcd(cropped, eff_pixel_size, inverted=inverted)
    # 图案在画布上的外接框 (x, y, w, h)，供标签锚定等使用
    pattern_box = (px, py, cropped.shape[1], cropped.shape[0])
    return canvas_mask, eff_pixel_size, pattern_box


def convert_to_stl(svg_bytes, output_path, thickness=1.0, pixel_size=0.025,
                   inverted=False, mirror=False, progress=_noop_progress):
    """单色 SVG（mm 单位）→ STL（LCD 画布 192×122.8mm，图案居中）。返回统计信息 dict。

    流程：栅格化 → 提取黑色图案 → 图案 bbox 裁剪 → 居中放置到 LCD 画布
    → inverted（感光干膜/负性）时取整版补集（图案镂空）→ 矩形合并 → STL。
    """
    start_time = time.time()
    canvas_mask, eff_pixel_size, pattern_box = build_lcd_mask(
        svg_bytes, pixel_size, inverted, progress)

    rows = np.any(canvas_mask, axis=1)
    cols = np.any(canvas_mask, axis=0)
    real_h = (np.where(rows)[0][-1] - np.where(rows)[0][0] + 1) * eff_pixel_size if rows.any() else 0
    real_w = (np.where(cols)[0][-1] - np.where(cols)[0][0] + 1) * eff_pixel_size if cols.any() else 0

    progress(30, '正在合并矩形')
    vertices, faces, rectangles = create_optimized_mesh(
        canvas_mask, thickness, eff_pixel_size, progress=progress, p_start=30, p_end=90,
        mirror=mirror)

    if len(vertices) == 0 or len(faces) == 0:
        raise ConversionError('网格生成失败：未产生任何三角形。')

    progress(92, '正在写入 STL')
    m = stl_mesh.Mesh(np.zeros(len(faces), dtype=stl_mesh.Mesh.dtype))
    for i, face in enumerate(faces):
        for j in range(3):
            m.vectors[i][j] = vertices[face[j]]
    m.save(str(output_path))

    progress(100, '完成')
    return {
        'elapsed_s': round(time.time() - start_time, 2),
        'format': 'stl',
        'rectangles': len(rectangles),
        'vertices': int(len(vertices)),
        'faces': int(len(faces)),
        'width_mm': round(real_w, 3),
        'height_mm': round(real_h, 3),
        'thickness_mm': float(thickness),
        'lcd_mm': [LCD_WIDTH_MM, LCD_HEIGHT_MM],
        'pattern_mm': [round(pattern_box[2] * eff_pixel_size, 3),
                       round(pattern_box[3] * eff_pixel_size, 3)],
        'mask_shape': [int(canvas_mask.shape[1]), int(canvas_mask.shape[0])],
        'pixel_size_mm': round(float(eff_pixel_size), 5),
        'mask_png': mask_to_png_bytes(canvas_mask, mirror=mirror),
    }


def _fit_resolution(mask, res_y, res_x):
    """掩膜居中适配到打印机精确分辨率。

    effective 像素间距经 SVG 视口舍入会有 ±1px 漂移，这里居中裁剪/填充
    归一化（偏移 < 半像素 ≈ 0.02mm，可忽略）。
    """
    h, w = mask.shape
    h2, w2 = min(h, res_y), min(w, res_x)
    out = np.zeros((res_y, res_x), dtype=bool)
    y0, x0 = (h - h2) // 2, (w - w2) // 2
    py0, px0 = (res_y - h2) // 2, (res_x - w2) // 2
    out[py0:py0 + h2, px0:px0 + w2] = mask[y0:y0 + h2, x0:x0 + w2]
    return out


def _load_font(size_px):
    """加载可用字体：系统字体 → Pillow 内置可缩放字体 → 位图字体"""
    from PIL import ImageFont
    for path in (r'C:\Windows\Fonts\arialbd.ttf', r'C:\Windows\Fonts\arial.ttf',
                 '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
                 '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
                 '/usr/share/fonts/dejavu/DejaVuSans.ttf'):
        try:
            return ImageFont.truetype(path, size_px)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size_px)  # Pillow >= 10.1
    except TypeError:
        return ImageFont.load_default()


def draw_exposure_label(mask, text, pixel_size_mm, anchor=None, side='left'):
    """绘制"黑字白底"的曝光时间标签（就地修改）。

    白底 = 强制清除为 False（透光），黑字 = True（挡光树脂）。
    anchor=(x, y)（像素）：图案的（左或右边缘, 底边缘）；
    side='left' 标签放在锚点左侧（锚点=图案左边缘），side='right' 放右侧
    （锚点=图案右边缘，配合镜像使用：翻转后落至图案左下角且数字反向，
    经物理曝光翻转即为正向）。anchor=None 时退化为画布左下角。
    空间不足时自动回退到图形下方或画布角落。
    """
    from PIL import Image, ImageDraw
    h, w = mask.shape
    text_h_px = max(6, int(round(3.0 / pixel_size_mm)))    # 字高约 3mm
    pad = max(1, int(round(0.6 / pixel_size_mm)))           # 白底内边距 0.6mm
    gap = max(1, int(round(1.0 / pixel_size_mm)))           # 与图形间距 1mm
    margin = max(1, int(round(1.0 / pixel_size_mm)))        # 距画布边缘 1mm

    img = Image.new('L', (w, h), 0)
    draw = ImageDraw.Draw(img)
    font = _load_font(text_h_px)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    box_w, box_h = tw + 2 * pad, th + 2 * pad
    if box_w >= w or box_h >= h:
        return  # 画布太小（异常参数），跳过标签

    if anchor is not None:
        ax, ay = int(anchor[0]), int(anchor[1])
        if side == 'right':
            # 锚点右侧、底边对齐（标签左缘 = 图案右缘 + 间距）
            x0 = ax + gap
            y0 = ay - box_h
            # 右侧空间不足 → 图形下方、右对齐
            if x0 + box_w > w - margin:
                x0 = min(max(ax - box_w, margin), max(margin, w - margin - box_w))
                y0 = ay + gap
        else:
            # 锚点左侧、底边对齐（标签右缘 = 图案左缘 − 间距）
            x0 = ax - gap - box_w
            y0 = ay - box_h
            # 左侧空间不足 → 图形下方、左对齐
            if x0 < margin:
                x0 = min(max(ax, margin), max(margin, w - margin - box_w))
                y0 = ay + gap
        # 仍越界 → 画布左下角
        if y0 < margin or y0 + box_h > h - margin:
            x0, y0 = margin, h - margin - box_h
    else:
        x0, y0 = margin, h - margin - box_h

    # 白底：清空标签区域（对负性整版填充同样成立）
    mask[y0:y0 + box_h, x0:x0 + box_w] = False
    # 黑字：仅文字像素为 True
    draw.text((x0 + pad - bbox[0], y0 + pad - bbox[1]), text, fill=255, font=font)
    mask |= np.array(img) > 127


def convert_to_pwmb(svg_bytes, output_path, thickness=1.0, inverted=False,
                    mirror=False, exposure=2.0, progress=_noop_progress):
    """单色 SVG → .pwmb 切片文件（Anycubic Photon M3 Plus，直连打印）。

    掩膜以打印机原生分辨率栅格化（像素间距 = LCD 画布高 / 3600），
    图案居中，水平方向 letterbox 到 5760px。
    exposure（秒）同时应用于普通层与底部层（光膜工艺均匀曝光）。
    """
    import pwmb as pwmb_mod

    start_time = time.time()
    pixel_size = LCD_HEIGHT_MM / pwmb_mod.RES_Y
    canvas_mask, eff_ps, pattern_box = build_lcd_mask(
        svg_bytes, pixel_size, inverted, progress)

    bx, by, bw2, bh2 = pattern_box
    if not inverted and mirror:
        # 感光干膜+镜像（实测：物理过程双重翻转）—— 标签以正向预绘制于图案
        # 右下角，随镜像翻转后，成品上位于图案左下角且数字正向
        progress(60, '正在绘制曝光时间标签')
        draw_exposure_label(canvas_mask, f'{exposure:g}s', eff_ps,
                            anchor=(bx + bw2, by + bh2), side='right')
        progress(62, '正在镜像')
        canvas_mask = canvas_mask[:, ::-1]
    elif not inverted:
        # 感光干膜+不镜像：正向标签直接绘制于图案左下角
        progress(60, '正在绘制曝光时间标签')
        draw_exposure_label(canvas_mask, f'{exposure:g}s', eff_ps,
                            anchor=(bx, by + bh2), side='left')
    else:
        # 正性图层（实测：物理过程仅一次翻转）—— 镜像后以正向绘制于图案左下角
        progress(62, '正在镜像')
        if mirror:
            canvas_mask = canvas_mask[:, ::-1]
            bx = canvas_mask.shape[1] - bx - bw2
        progress(60, '正在绘制曝光时间标签')
        draw_exposure_label(canvas_mask, f'{exposure:g}s', eff_ps,
                            anchor=(bx, by + bh2), side='left')

    progress(65, '正在适配打印机分辨率')
    ch, cw = canvas_mask.shape
    padded = _fit_resolution(canvas_mask, pwmb_mod.RES_Y, pwmb_mod.RES_X)

    progress(70, '正在编码层图像 (RLE)')
    # 曝光掩膜只需一层树脂（多层仅增加打印时间，无工艺意义）
    layer_height = 0.05
    layer_count = 1
    data = pwmb_mod.generate_pwmb(
        padded, thickness_mm=layer_height * layer_count,
        exposure=float(exposure), bottom_exposure=float(exposure),
        bottom_layers=layer_count)
    Path(output_path).write_bytes(data)

    nonzero = int(padded.sum())
    progress(100, '完成')
    return {
        'elapsed_s': round(time.time() - start_time, 2),
        'format': 'pwmb',
        'layers': layer_count,
        'layer_height_mm': layer_height,
        'exposure_s': float(exposure),
        'exposure_area_pct': round(100.0 * nonzero / padded.size, 2),
        'printer': 'Anycubic Photon M3 Plus',
        'resolution': f'{pwmb_mod.RES_X}x{pwmb_mod.RES_Y}',
        'thickness_mm': round(layer_height * layer_count, 2),
        'lcd_mm': [LCD_WIDTH_MM, LCD_HEIGHT_MM],
        'pattern_mm': [round(pattern_box[2] * eff_ps, 3),
                       round(pattern_box[3] * eff_ps, 3)],
        'mask_shape': [int(padded.shape[1]), int(padded.shape[0])],
        'pixel_size_mm': round(float(eff_ps), 5),
        'pwmb_kb': round(len(data) / 1024, 1),
        'mask_png': mask_to_png_bytes(padded),
    }


def gerber_to_stl(gerber_path, output_path, thickness=1.0, pixel_size=0.025,
                  inverted=False, mirror=False, progress=_noop_progress):
    """Gerber 文件 → STL（web 服务主入口）"""
    progress(2, '正在解析 Gerber')
    gerber = open_gerber(gerber_path)
    progress(5, '正在生成 SVG')
    svg_text = gerber_svg(gerber, margin_mm=0.0)
    svg_bytes = svg_text.encode('utf-8')
    return convert_to_stl(svg_bytes, output_path, thickness, pixel_size,
                          inverted, mirror, progress)


def gerber_to_pwmb(gerber_path, output_path, thickness=1.0, inverted=False,
                   mirror=False, exposure=2.0, progress=_noop_progress):
    """Gerber 文件 → .pwmb（直连 M3 Plus 打印）"""
    progress(2, '正在解析 Gerber')
    gerber = open_gerber(gerber_path)
    progress(5, '正在生成 SVG')
    svg_bytes = str(gerber_svg(gerber, margin_mm=0.0)).encode('utf-8')
    return convert_to_pwmb(svg_bytes, output_path, thickness, inverted,
                           mirror, exposure, progress)


def svg_file_to_pwmb(svg_path, output_path, thickness=1.0, inverted=False,
                     mirror=False, exposure=2.0, progress=_noop_progress):
    """SVG 文件 → .pwmb"""
    svg_bytes = Path(svg_path).read_bytes()
    return convert_to_pwmb(svg_bytes, output_path, thickness, inverted,
                           mirror, exposure, progress)


def svg_file_to_stl(svg_path, output_path, thickness=1.0, pixel_size=0.025,
                    inverted=False, mirror=False, progress=_noop_progress):
    """SVG 文件 → STL（保留原 svg2stl.py 的输入能力）"""
    svg_bytes = Path(svg_path).read_bytes()
    return convert_to_stl(svg_bytes, output_path, thickness, pixel_size,
                          inverted, mirror, progress)


if __name__ == '__main__':
    # 简易 CLI 调试入口:
    #   python converter.py input.gbr [output] [--mirror] [--inverted] [--pwmb]
    import sys

    def cli_progress(pct, stage):
        print(f'\r[{pct:5.1f}%] {stage}', end='', flush=True)

    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    flags = {a for a in sys.argv[1:] if a.startswith('--')}
    src = Path(args[0])
    use_pwmb = '--pwmb' in flags
    dst = Path(args[1]) if len(args) > 1 else src.with_suffix('.pwmb' if use_pwmb else '.stl')
    kw = dict(mirror='--mirror' in flags, inverted='--inverted' in flags,
              progress=cli_progress)
    exposure = 2.0
    for fl in flags:
        if fl.startswith('--exposure='):
            exposure = float(fl.split('=', 1)[1])
    if use_pwmb:
        kw['exposure'] = exposure
        fn = svg_file_to_pwmb if src.suffix.lower() == '.svg' else gerber_to_pwmb
    else:
        fn = svg_file_to_stl if src.suffix.lower() == '.svg' else gerber_to_stl
    stats = fn(src, dst, **kw)
    print()
    print(f'输出: {dst}')
    for k, v in stats.items():
        if k != 'mask_png':
            print(f'  {k}: {v}')
    dst.with_suffix('.mask.png').write_bytes(stats['mask_png'])
