"""converter 核心逻辑回归测试。

运行: cd webapp && python -m pytest tests/ -v
"""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from converter import (ConversionError, convert_to_stl, crop_mask, extract_mask,
                       find_maximal_rectangles, gerber_bounds_mm, gerber_svg,
                       identify_kind, open_gerber)

SAMPLE = Path(__file__).parent / 'sample.gbr'


@pytest.fixture(scope='module')
def sample_svg():
    g = open_gerber(SAMPLE)
    return str(gerber_svg(g)).encode('utf-8')


# ---------------- 文件识别 ----------------

def test_identify_gerber():
    assert identify_kind(SAMPLE.read_text()) == 'gerber'


def test_identify_svg():
    assert identify_kind('<svg width="10mm" height="5mm"></svg>') == 'svg'


def test_identify_excellon():
    assert identify_kind('M48\nMETRIC\n') == 'excellon'


def test_identify_unknown():
    assert identify_kind('hello world') is None


# ---------------- Gerber 解析 ----------------

def test_gerber_bounds():
    g = open_gerber(SAMPLE)
    bounds = gerber_bounds_mm(g)
    assert bounds is not None
    (min_x, min_y), (max_x, max_y) = bounds
    # 内容 2..28mm，加上走线宽度 0.6mm（各延伸 0.3mm）→ 26.6mm
    assert max_x - min_x == pytest.approx(26.6, abs=0.1)
    assert max_y - min_y == pytest.approx(16.6, abs=0.1)


# ---------------- 矩形算法（与 svg2stl.py 一致性） ----------------

def test_find_rectangles_simple():
    mask = np.zeros((5, 5), dtype=bool)
    mask[1:4, 1:4] = True
    rects = find_maximal_rectangles(mask)
    assert len(rects) == 1
    x, y, w, h = rects[0]
    assert (w, h) == (3, 3)


def test_find_rectangles_l_shape():
    mask = np.zeros((4, 6), dtype=bool)
    mask[0, 0:6] = True   # 顶横条
    mask[0:4, 0] = True   # 左竖条
    rects = find_maximal_rectangles(mask)
    covered = np.zeros_like(mask)
    for x, y, w, h in rects:
        covered[y:y + h, x:x + w] = True
    # 矩形集合必须精确覆盖掩膜（算法正确性关键性质）
    assert np.array_equal(covered, mask)


def test_find_rectangles_diagonal():
    # 孤立单像素（面积 1 < min_rect_size=2）被过滤 —— 与 svg2stl.py 原版一致（滤除噪点）
    mask = np.eye(8, dtype=bool)
    assert find_maximal_rectangles(mask) == []
    # 2x2 对角块则每个块成为一个矩形
    mask2 = np.kron(np.eye(4, dtype=bool), np.ones((2, 2), dtype=bool))
    rects = find_maximal_rectangles(mask2)
    assert len(rects) == 4
    assert all(w * h == 4 for _, _, w, h in rects)


def test_find_rectangles_random_equivalence():
    """随机掩膜上的覆盖完整性不变量。

    注：原版 svg2stl.py 的行扫描存在差一位缺陷（``heights[y, x-1]`` 配
    ``start_pos = x`` 使最左像素列永不被覆盖、内容整体右移 1px，且单像素宽的
    垂直细线被整条丢弃）。本实现修正了该缺陷：矩形并集精确覆盖掩膜
    （孤立像素除外 —— 面积 1 < min_rect_size=2，与原版一致地被过滤）。
    """
    rng = np.random.default_rng(42)
    mask = rng.random((40, 60)) > 0.5

    # 滤除无 4 连接邻居的孤立像素（这些是唯一合法的丢弃项）
    m = mask.astype(np.uint8)
    padded = np.pad(m, 1)
    neighbors4 = (padded[:-2, 1:-1] + padded[2:, 1:-1]
                  + padded[1:-1, :-2] + padded[1:-1, 2:])
    isolated = mask & (neighbors4 == 0)
    assert isolated.any()  # 确认测试数据确实包含孤立像素场景
    mask = mask & ~isolated

    rects = find_maximal_rectangles(mask)
    covered = np.zeros_like(mask)
    for x, y, w, h in rects:
        covered[y:y + h, x:x + w] = True
    assert np.array_equal(covered, mask)


def test_vertical_thin_line_covered():
    """单像素宽的垂直细线必须被覆盖（原版 svg2stl.py 会整条丢弃）。"""
    mask = np.zeros((8, 6), dtype=bool)
    mask[:, 0] = True
    rects = find_maximal_rectangles(mask)
    assert rects == [(0, 0, 1, 8)]


# ---------------- 掩膜提取 ----------------

def test_extract_mask_black_white():
    from PIL import Image
    img = Image.new('RGBA', (4, 4), (255, 255, 255, 255))
    img.putpixel((1, 1), (0, 0, 0, 255))
    img.putpixel((2, 2), (0, 0, 0, 0))  # 透明
    normal = extract_mask(img, inverted=False)
    inv = extract_mask(img, inverted=True)
    assert normal[1, 1] and not normal[2, 2]      # 黑色被提取
    assert inv.sum() >= 13 and not inv[2, 2]      # 白色被提取，透明排除
    assert not normal[0, 0] and inv[0, 0]


def test_crop_mask_empty():
    mask = np.zeros((10, 10), dtype=bool)
    assert crop_mask(mask)[0] is None


# ---------------- 端到端转换（LCD 画布 192×122.8mm，图案居中） ----------------

def test_convert_normal(tmp_path, sample_svg):
    out = tmp_path / 'out.stl'
    stats = convert_to_stl(sample_svg, out, thickness=1.0, pixel_size=0.05)
    assert out.exists() and out.stat().st_size > 80
    assert stats['faces'] > 0 and stats['vertices'] > 0
    # LCD 画布与图案尺寸
    assert stats['lcd_mm'] == [192.0, 122.8]
    assert stats['pattern_mm'][0] == pytest.approx(26.6, abs=0.2)
    assert stats['pattern_mm'][1] == pytest.approx(16.6, abs=0.2)
    # 正性模式：凸起=图案本身，尺寸≈图案大小
    assert stats['width_mm'] == pytest.approx(26.6, abs=0.5)
    assert stats['height_mm'] == pytest.approx(16.6, abs=0.5)
    assert stats['thickness_mm'] == 1.0
    assert stats['mask_png'][:8] == b'\x89PNG\r\n\x1a\n'
    # STL 可被 numpy-stl 解析：图案在 LCD 画布中居中
    from stl import mesh
    m = mesh.Mesh.from_file(str(out))
    v = m.vectors.reshape(-1, 3)
    assert len(m) == stats['faces']
    assert v[:, 2].max() == pytest.approx(1.0)
    x_center = (v[:, 0].min() + v[:, 0].max()) / 2
    y_center = (v[:, 1].min() + v[:, 1].max()) / 2
    assert x_center == pytest.approx(192.0 / 2, abs=0.5)
    assert y_center == pytest.approx(122.8 / 2, abs=0.5)


def test_convert_inverted_fills_lcd(tmp_path, sample_svg):
    """负性（干膜）模式：LCD 整版填充、图案镂空。"""
    out = tmp_path / 'out_inv.stl'
    stats = convert_to_stl(sample_svg, out, thickness=1.0, pixel_size=0.1, inverted=True)
    assert out.exists() and stats['faces'] > 0
    # 凸起范围 = 整个 LCD 画布
    assert stats['width_mm'] == pytest.approx(192.0, abs=0.5)
    assert stats['height_mm'] == pytest.approx(122.8, abs=0.5)
    from stl import mesh
    m = mesh.Mesh.from_file(str(out))
    v = m.vectors.reshape(-1, 3)
    assert v[:, 0].min() == pytest.approx(0.0, abs=0.15)
    assert v[:, 0].max() == pytest.approx(192.0, abs=0.15)
    assert v[:, 1].min() == pytest.approx(0.0, abs=0.15)
    assert v[:, 1].max() == pytest.approx(122.8, abs=0.15)


def test_convert_pattern_exceeds_lcd(tmp_path):
    """图案超出 LCD 范围时报错。"""
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="250mm" height="200mm" '
           'viewBox="0 0 250 200">'
           '<rect x="0" y="0" width="250" height="200" fill="black"/></svg>').encode()
    with pytest.raises(ConversionError, match='超出 LCD'):
        convert_to_stl(svg, tmp_path / 'big.stl', pixel_size=0.2)


def test_convert_thickness(tmp_path, sample_svg):
    out = tmp_path / 'out2.stl'
    stats = convert_to_stl(sample_svg, out, thickness=2.5, pixel_size=0.1)
    assert stats['thickness_mm'] == 2.5
    from stl import mesh
    m = mesh.Mesh.from_file(str(out))
    assert m.vectors.reshape(-1, 3)[:, 2].max() == pytest.approx(2.5)


def test_convert_inverted(tmp_path, sample_svg):
    out = tmp_path / 'out3.stl'
    stats = convert_to_stl(sample_svg, out, thickness=1.0, pixel_size=0.1, inverted=True)
    assert out.exists() and stats['faces'] > 0
    # 负性整版填充的体积远大于正性仅图案：用三角面总量近似比较
    normal = convert_to_stl(sample_svg, tmp_path / 'n.stl', thickness=1.0, pixel_size=0.1)
    assert stats['width_mm'] > normal['width_mm'] + 100  # 192 vs ~26.6


def test_convert_mirror(tmp_path, sample_svg):
    """mirror=True 输出应在 LCD 画布内 X 轴镜像（x -> 192 - x），其余维度不变"""
    from stl import mesh as stl_mesh

    out_n = tmp_path / 'n.stl'
    out_m = tmp_path / 'm.stl'
    s_n = convert_to_stl(sample_svg, out_n, thickness=1.0, pixel_size=0.1, mirror=False)
    s_m = convert_to_stl(sample_svg, out_m, thickness=1.0, pixel_size=0.1, mirror=True)

    v_n = stl_mesh.Mesh.from_file(str(out_n)).vectors.reshape(-1, 3)
    v_m = stl_mesh.Mesh.from_file(str(out_m)).vectors.reshape(-1, 3)
    assert v_n.shape == v_m.shape
    W = s_n['lcd_mm'][0]  # 镜像以 LCD 画布为基准翻转
    # X 坐标集合满足 x' = W - x（镜像使同一矩形的左右顶点互换，故按排序后的集合对比）
    assert np.allclose(np.sort(v_m[:, 0]), np.sort(W - v_n[:, 0]))
    # 同行顶点的 Y/Z 完全一致
    assert np.allclose(v_m[:, 1], v_n[:, 1])
    assert np.allclose(v_m[:, 2], v_n[:, 2])

    # 掩膜预览图同步镜像（左右翻转）
    from PIL import Image
    import io as _io
    img_n = Image.open(_io.BytesIO(s_n['mask_png']))
    img_m = Image.open(_io.BytesIO(s_m['mask_png']))
    arr_n, arr_m = np.array(img_n), np.array(img_m)
    assert np.array_equal(arr_m, arr_n[:, ::-1])


def test_convert_bad_svg(tmp_path):
    with pytest.raises(ConversionError):
        convert_to_stl(b'<svg></svg>', tmp_path / 'bad.stl')
