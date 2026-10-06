#!/usr/bin/env python3
"""
pwmb.py - Anycubic Photon Workshop .pwmb 切片文件的读取与生成。

格式（v517，逆向自 pcb.pwmb 样例并与 uvtools AnycubicFile.cs 交叉验证）：

  FileMark (56B):  "ANYCUBIC\0\0\0\0" + Version(517) + NumTables(9) + 9 个段地址
  各段:            名字(12B, NUL 填充) + TableLength(u32) + 数据
  段布局:          HEADER | PREVIEW(224x168 RGB565) | 颜色表(28B) | LAYERDEF
                  | EXTRA | MACHINE | Software | MODEL | 逐层 RLE 图像

层图像 RLE（每像素 1 字节灰度，有效值在高 4 位，16 级）：
  - 黑(0)/白(15): 2 字节大端 (color<<12)|count，count ≤ 4095
  - 中间灰度 g:    1 字节 (count<<4)|g? 否——(g<<4)|count，count ≤ 15
  解码侧 code=byte>>4, repeat=byte&0xf；code 为 0/15 时 repeat=(repeat<<8)|下一字节
"""

import struct
import numpy as np

# ---------------------------------------------------------------------------
# 打印机参数（Anycubic Photon M3 Plus，取自样例 MACHINE 段）
# ---------------------------------------------------------------------------
RES_X, RES_Y = 5760, 3600
DISPLAY_W_MM, DISPLAY_H_MM = 197.0, 122.8
PIXEL_SIZE_UM = 34.4  # 样例 HEADER 中的元数据值

VERSION = 517  # 0x205
RLE4_LIMIT = 4095

# 模板段（提取自 pcb.pwmb，内容与打印参数无关的固定块）
EXTRA_RAW = bytes.fromhex(
    "4558545241000000000000001800000002000000000040400000803f0000803f00004040"
    "0000a0400000a04002000000000040400000803f0000803f000040400000a0400000a040"
)  # 72B：两段抬升参数（底部/普通，count/height/speed×3）
MACHINE_RAW = bytes.fromhex(
    "4d414348494e4500000000009c000000416e7963756269632050686f746f6e204d332050"
    "6c7573000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000000000"
    "00000000707730496d67000000000000000000001000000007000000000045439a99f542"
    "000075430502000001476300"
)  # 156B：机器名/图像格式/最大抗锯齿/显示尺寸197x122.8/Z高245/文件版本517
SOFTWARE_RAW = bytes.fromhex(
    "414e5943554249432d5043000000000000000000000000000000000000000000a4000000"
    "332e332e3200000000000000000000000000000000000000000000000000000077696e2d"
    "783634000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000332e332d436f726550726f66"
    "696c650000000000000000000000000000000000"
)  # 164B：切片软件标识（ANYCUBIC-PC 3.3.2 win-x64）
COLORTABLE_RAW = bytes.fromhex(
    "0000000010000000ffffffffffffffffffffffffffffffff00000000"
)  # 28B：全白灰度表

PREVIEW_W, PREVIEW_H = 224, 168


def _section(name: str, table_length: int, data: bytes) -> bytes:
    """段 = 名字(12B NUL 填充) + TableLength(u32) + 数据"""
    return name.encode('ascii').ljust(12, b'\0') + struct.pack('<I', table_length) + data


# ---------------------------------------------------------------------------
# RLE 编解码（与 uvtools EncodePW0/DecodePW0 等价）
# ---------------------------------------------------------------------------

def encode_rle(mask: np.ndarray) -> bytes:
    """二值掩膜（bool，任意形状）→ RLE 字节流。

    黑色(False→等级0)与白色(True→等级15)都以 2 字节 (color<<12)|count 编码，
    count ≤ 4095。纯二值图像不会产生中间灰度编码。
    """
    flat = np.ascontiguousarray(mask).ravel()
    if flat.size == 0:
        return b''
    change = np.flatnonzero(flat[1:] != flat[:-1]) + 1
    starts = np.concatenate(([0], change))
    ends = np.concatenate((change, [flat.size]))
    lengths = (ends - starts).tolist()

    out = bytearray()
    pos = 0
    for L in lengths:
        color = 15 if flat[pos] else 0
        pos += L
        while L > 0:
            c = L if L <= RLE4_LIMIT else RLE4_LIMIT
            word = (color << 12) | c
            out.append(word >> 8)
            out.append(word & 0xFF)
            L -= c
    return bytes(out)


def decode_rle(rle: bytes, pixel_count: int) -> np.ndarray:
    """RLE 字节流 → uint8 灰度数组（0/中间灰/255），长度精确为 pixel_count"""
    img = np.zeros(pixel_count, dtype=np.uint8)
    pos = 0
    i = 0
    n = len(rle)
    while i < n and pos < pixel_count:
        b = rle[i]
        code = b >> 4
        repeat = b & 0xF
        if code in (0, 0xF):
            i += 1
            repeat = (repeat << 8) | rle[i] if i < n else pixel_count - pos
            color = 0 if code == 0 else 255
        else:
            color = (code << 4) | code
        if repeat <= 0:
            break
        end = min(pos + repeat, pixel_count)
        img[pos:end] = color
        pos = end
        i += 1
    return img


# ---------------------------------------------------------------------------
# 预览图
# ---------------------------------------------------------------------------

def make_preview(mask: np.ndarray, width=PREVIEW_W, height=PREVIEW_H) -> bytes:
    """掩膜 → 224×168 RGB565 预览图字节（黑底 + 绿色图案）"""
    from PIL import Image
    img = Image.fromarray(np.where(mask, 0, 30).astype(np.uint8), mode='L').resize((width, height))
    arr = np.array(img)
    rgb = np.zeros((height, width, 3), dtype=np.uint8)
    rgb[..., 0] = arr // 4          # R 淡红背景分量
    rgb[..., 1] = 40 + arr * 2      # G
    rgb[..., 2] = 60 + arr          # B
    r5 = (rgb[..., 0] >> 3).astype(np.uint16) << 11
    g6 = (rgb[..., 1] >> 2).astype(np.uint16) << 5
    b5 = (rgb[..., 2] >> 3).astype(np.uint16)
    rgb565 = (r5 | g6 | b5).astype('>u2')  # 大端存储
    return rgb565.tobytes()


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------

def generate_pwmb(mask: np.ndarray, *, layer_height=0.05, exposure=2.0,
                  bottom_exposure=125.0, bottom_layers=6, wait_time=0.5,
                  lift_height=6.0, lift_speed=6.0, retract_speed=6.0,
                  thickness_mm=None, canvas_w_mm=192.0, canvas_h_mm=122.8) -> bytes:
    """二值掩膜（RES_Y×RES_X，True=曝光）→ .pwmb 文件字节。

    thickness_mm 决定层数（层数 = 厚度/层厚，向上取整）；掩膜所有层相同（棱柱体）。
    """
    assert mask.shape == (RES_Y, RES_X), f'掩膜形状需为 {RES_Y}x{RES_X}，实际 {mask.shape}'
    mask = np.ascontiguousarray(mask)

    layer_count = 1
    if thickness_mm is not None:
        layer_count = max(1, int(round(thickness_mm / layer_height)))

    rle = encode_rle(mask)
    nonzero = int(mask.sum())

    # ---- 预览 ----
    preview_data = struct.pack('<I', PREVIEW_W) + b'x\0\0\0' + struct.pack('<I', PREVIEW_H)
    preview_data += make_preview(mask)
    preview_section = _section('PREVIEW', 16 + len(preview_data), preview_data)

    # ---- LAYERDEF ----
    # 段总长 = 名字(12) + TableLength(4) + 数据(4 + 32N，数据含层数字段)
    layerdef_data_size = 4 + 32 * layer_count
    extra_machine_soft_size = len(EXTRA_RAW) + len(MACHINE_RAW) + len(SOFTWARE_RAW)
    model_data = struct.pack(
        '<8f', -canvas_w_mm / 2, -canvas_h_mm / 2, 0.0,
        canvas_w_mm / 2, canvas_h_mm / 2, layer_count * layer_height, 0.0, 0.0)
    model_section = _section('MODEL', 0, model_data)

    layerdef_addr = 0x38 + (12 + 4 + 92) + len(preview_section) + len(COLORTABLE_RAW)
    colortable_addr = 0x38 + (12 + 4 + 92) + len(preview_section)
    extra_addr = layerdef_addr + 16 + layerdef_data_size
    machine_addr = extra_addr + len(EXTRA_RAW)
    software_addr = machine_addr + len(MACHINE_RAW)
    model_addr = software_addr + len(SOFTWARE_RAW)
    layer_image_addr = model_addr + len(model_section)

    # ---- HEADER 数据（92B，字段布局见文件头注释）----
    pixel_mm2 = (DISPLAY_W_MM / RES_X) * (DISPLAY_H_MM / RES_Y)
    volume_ml = nonzero * pixel_mm2 * layer_height * layer_count / 1000.0
    print_time = int(bottom_layers * bottom_exposure
                     + max(0, layer_count - bottom_layers) * exposure
                     + layer_count * 30)
    # 92B 布局：10f | AA,resx,resy(3I) | weight,price(2f) | currency(4s)
    #          | perlayer,printtime,transcount,transtype,advanced(5I) | grey,blur(2H) | resin(I)
    header_data = struct.pack(
        '<10fIIIff4sIIIIIHHI',
        PIXEL_SIZE_UM, layer_height, exposure, wait_time, bottom_exposure,
        float(bottom_layers), lift_height, lift_speed, retract_speed, volume_ml,
        1, RES_X, RES_Y, 0.0, 0.0, b'$\0\0\0', 0,
        print_time, min(10, layer_count), 0, 0, 0, 0, 10)
    assert len(header_data) == 92, len(header_data)
    header_section = _section('HEADER', 92, header_data)

    # ---- 层记录 ----
    records = bytearray()
    for i in range(layer_count):
        exp = bottom_exposure if i < bottom_layers else exposure
        records += struct.pack('<IIffffII', layer_image_addr, len(rle),
                               lift_height, lift_speed, exp, layer_height,
                               nonzero, 0)
    layerdef_section = _section('LAYERDEF', layerdef_data_size,
                                struct.pack('<I', layer_count) + bytes(records))

    # ---- 文件头（56B）：magic + 版本 + 表数 + 9 个段地址 ----
    file_mark = (b'ANYCUBIC\0\0\0\0'
                 + struct.pack('<11I', VERSION, 9,
                               0x38,               # Header
                               software_addr,      # Software
                               0x38 + len(header_section),  # Preview
                               colortable_addr,    # ColorTable
                               layerdef_addr,      # LayerDef
                               extra_addr,         # Extra
                               machine_addr,       # Machine
                               layer_image_addr,   # LayerImage
                               model_addr))        # Model
    assert len(file_mark) == 56, len(file_mark)

    return bytes(file_mark) + header_section + preview_section + COLORTABLE_RAW \
        + layerdef_section + EXTRA_RAW + MACHINE_RAW + SOFTWARE_RAW + model_section \
        + rle * layer_count


# ---------------------------------------------------------------------------
# 解析（用于验证/调试）
# ---------------------------------------------------------------------------

def parse_pwmb(data: bytes) -> dict:
    """解析 .pwmb → dict（FileMark 地址 + HEADER 字段 + 层记录）"""
    def u32(o): return struct.unpack_from('<I', data, o)[0]
    def f32(o): return struct.unpack_from('<f', data, o)[0]

    mark = data[:8]
    assert mark == b'ANYCUBIC', f'非 pwmb 文件: {mark!r}'
    version, num_tables = u32(0x0c), u32(0x10)
    addrs = [u32(0x14 + 4 * i) for i in range(9)]
    (header_addr, software_addr, preview_addr, colortable_addr,
     layerdef_addr, extra_addr, machine_addr, layer_image_addr, model_addr) = addrs

    assert data[header_addr:header_addr + 6] == b'HEADER'
    header = dict(
        pixel_size_um=f32(header_addr + 16), layer_height=f32(header_addr + 20),
        exposure=f32(header_addr + 24), wait_time=f32(header_addr + 28),
        bottom_exposure=f32(header_addr + 32), bottom_layers=f32(header_addr + 36),
        lift_height=f32(header_addr + 40), lift_speed=f32(header_addr + 44),
        retract_speed=f32(header_addr + 48), volume_ml=f32(header_addr + 52),
        antialiasing=u32(header_addr + 56), res_x=u32(header_addr + 60),
        res_y=u32(header_addr + 64), print_time=u32(header_addr + 84),
    )

    assert data[layerdef_addr:layerdef_addr + 8] == b'LAYERDEF'
    n_layers = u32(layerdef_addr + 16)
    layers = []
    for i in range(n_layers):
        o = layerdef_addr + 20 + 32 * i
        layers.append(dict(
            data_address=u32(o), data_length=u32(o + 4),
            exposure=f32(o + 16), layer_height=f32(o + 20),
            nonzero=u32(o + 24)))

    return dict(version=version, num_tables=num_tables, addrs=addrs,
                header=header, n_layers=n_layers, layers=layers)


def decode_layer(data: bytes, layer_index: int) -> np.ndarray:
    """解码第 N 层 → (RES_Y, RES_X) uint8 图像"""
    info = parse_pwmb(data)
    rec = info['layers'][layer_index]
    rle = data[rec['data_address']:rec['data_address'] + rec['data_length']]
    img = decode_rle(rle, RES_X * RES_Y)
    return img.reshape(RES_Y, RES_X)


if __name__ == '__main__':
    # 自检：解析样例并解码第 1 层
    import sys
    from pathlib import Path
    src = Path(sys.argv[1] if len(sys.argv) > 1 else '../pcb.pwmb')
    info = parse_pwmb(src.read_bytes())
    print('版本:', info['version'], '| 层数:', info['n_layers'],
          '| 分辨率:', info['header']['res_x'], 'x', info['header']['res_y'])
    print('HEADER:', {k: round(v, 3) if isinstance(v, float) else v
                      for k, v in info['header'].items()})
    print('层0:', info['layers'][0])
    img = decode_layer(src.read_bytes(), 0)
    print('层0 解码: 形状', img.shape, '非零像素', int((img > 0).sum()))
