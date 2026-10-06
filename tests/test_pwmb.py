"""pwmb 格式生成/解析回归测试。运行: python -m pytest tests/ -v"""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pwmb
from pwmb import (RES_X, RES_Y, decode_layer, decode_rle, encode_rle,
                  generate_pwmb, parse_pwmb)

SAMPLE = Path(__file__).resolve().parent.parent.parent / 'pcb.pwmb'


@pytest.fixture(scope='module')
def sample_mask():
    """样例 pcb.pwmb 第 0 层掩膜（真实打印数据）"""
    return decode_layer(SAMPLE.read_bytes(), 0) > 127


# ---------------- RLE 编解码 ----------------

def test_rle_roundtrip_random():
    rng = np.random.default_rng(42)
    for density in (0.1, 0.5, 0.9):
        m = rng.random((400, 600)) > density
        back = decode_rle(encode_rle(m), m.size).reshape(m.shape) > 127
        assert np.array_equal(back, m)


def test_rle_roundtrip_full_sizes():
    """全零 / 全白 / 长行程 边界"""
    for m in (np.zeros((100, 50), bool), np.ones((100, 50), bool)):
        back = decode_rle(encode_rle(m), m.size).reshape(m.shape) > 127
        assert np.array_equal(back, m)


def test_rle_long_run_split():
    """超过 4095 的行程会被拆分为多个编码字"""
    m = np.zeros(10000, bool)
    m[5000:] = True
    rle = encode_rle(m)
    back = decode_rle(rle, m.size) > 127
    assert np.array_equal(back, m)


def test_rle_sample_layer_roundtrip(sample_mask):
    """样例真实层（2 万像素级行程混合）roundtrip"""
    back = decode_rle(encode_rle(sample_mask), sample_mask.size).reshape(sample_mask.shape) > 127
    assert np.array_equal(back, sample_mask)


# ---------------- 解析样例 ----------------

def test_parse_sample():
    info = parse_pwmb(SAMPLE.read_bytes())
    assert info['version'] == 517
    assert info['n_layers'] == 20
    assert info['header']['res_x'] == RES_X == 5760
    assert info['header']['res_y'] == RES_Y == 3600
    assert info['header']['layer_height'] == pytest.approx(0.05)
    assert info['layers'][0]['nonzero'] == 1493018


# ---------------- 生成 → 回读 ----------------

def test_generate_roundtrip(sample_mask):
    out = generate_pwmb(sample_mask, thickness_mm=1.0)
    info = parse_pwmb(out)
    assert info['n_layers'] == 20
    assert info['layers'][0]['nonzero'] == int(sample_mask.sum())
    # 每层数据起点正确且逐像素一致
    for li in (0, 10, 19):
        assert np.array_equal(decode_layer(out, li) > 127, sample_mask)


def test_generate_addresses_match_sample(sample_mask):
    """段地址链与真实切片软件输出完全一致（同层数场景）"""
    out = generate_pwmb(sample_mask, thickness_mm=1.0)
    mine = parse_pwmb(out)['addrs']
    ref = parse_pwmb(SAMPLE.read_bytes())['addrs']
    assert mine == ref


def test_generate_layer_count(sample_mask):
    for thickness, layers in ((0.5, 10), (1.5, 30)):
        out = generate_pwmb(sample_mask, thickness_mm=thickness)
        assert parse_pwmb(out)['n_layers'] == layers


def test_generate_section_markers(sample_mask):
    out = generate_pwmb(sample_mask, thickness_mm=0.5)
    info = parse_pwmb(out)
    for addr, nm in zip(info['addrs'], [b'HEADER', None, b'PREVIEW', None,
                                         b'LAYERDEF', b'EXTRA', b'MACHINE', None, b'MODEL']):
        if nm:
            assert out[addr:addr + 8].rstrip(b'\0').startswith(nm.rstrip(b'\0'))


# ---------------- Gerber → pwmb 全链路 ----------------

def test_gerber_to_pwmb(tmp_path):
    import converter
    gbr = Path(__file__).parent / 'sample.gbr'
    out = tmp_path / 'out.pwmb'
    stats = converter.gerber_to_pwmb(gbr, out, thickness=1.0, inverted=True, mirror=True)
    assert stats['format'] == 'pwmb'
    assert stats['layers'] == 1  # 曝光掩膜固定单层
    assert stats['mask_shape'] == [RES_X, RES_Y]
    # 生成文件可解析且层可解码
    data = out.read_bytes()
    info = parse_pwmb(data)
    assert info['n_layers'] == 1
    img = decode_layer(data, 0)
    assert info['layers'][0]['nonzero'] == int((img > 0).sum())
    # 负性模式：曝光面积应接近整版（图案镂空）
    assert stats['exposure_area_pct'] > 90


def test_pwmb_exposure_setting(tmp_path):
    """曝光时间参数写入文件的普通层/底部层/HEADER 三处"""
    import converter
    from pwmb import generate_pwmb

    out = generate_pwmb(np.zeros((RES_Y, RES_X), bool), thickness_mm=0.05,
                        exposure=60.0, bottom_exposure=60.0, bottom_layers=1)
    info = parse_pwmb(out)
    assert info['header']['exposure'] == pytest.approx(60.0)
    assert info['header']['bottom_exposure'] == pytest.approx(60.0)
    assert all(l['exposure'] == pytest.approx(60.0) for l in info['layers'])

    gbr = Path(__file__).parent / 'sample.gbr'
    stats = converter.gerber_to_pwmb(gbr, tmp_path / 'e.pwmb',
                                     thickness=1.0, exposure=100.0)
    info = parse_pwmb((tmp_path / 'e.pwmb').read_bytes())
    assert info['header']['exposure'] == pytest.approx(100.0)
    assert info['n_layers'] == 1
    assert stats['exposure_s'] == 100.0


def test_preview_svg_centering():
    """LCD 边框预览：图案精确居中（translate 偏移由精确 bbox 计算）"""
    import re
    import converter
    from converter import LCD_WIDTH_MM, LCD_HEIGHT_MM
    g = converter.open_gerber(Path(__file__).parent / 'sample.gbr')
    svg = converter.gerber_svg_lcd(g)
    m = re.search(r'translate\(([-\d.]+) ([-\d.]+)\)', svg)
    assert m, '未找到平移变换'
    off_x, off_y = map(float, m.groups())
    (x0, y0), (x1, y1) = converter.gerber_bounds_mm(g)
    cx = off_x + x0 + (x1 - x0) / 2
    cy = off_y + y0 + (y1 - y0) / 2
    assert cx == pytest.approx(LCD_WIDTH_MM / 2, abs=0.01)
    assert cy == pytest.approx(LCD_HEIGHT_MM / 2, abs=0.01)
