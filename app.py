#!/usr/bin/env python3
"""
app.py - Gerber → STL 转换 Web 服务

用法:
    python app.py [--port 5000] [--host 0.0.0.0]

浏览器访问 http://127.0.0.1:5000 上传 Gerber 文件、预览并转换为 STL。
"""

import argparse
import re
import threading
import time
import uuid
import zipfile
import shutil
import io
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template, Response
from werkzeug.utils import secure_filename

import converter
from converter import (ConversionError, gerber_svg_lcd, open_gerber,
                       gerber_bounds_mm, identify_kind)

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / 'uploads'
JOB_DIR = BASE_DIR / 'jobs'
for d in (UPLOAD_DIR, JOB_DIR):
    d.mkdir(exist_ok=True)

MAX_UPLOAD_MB = 50
MAX_PIXELS = 30_000_000  # 上传阶段栅格化探测用（转换阶段的硬上限在 converter 内）

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD_MB * 1024 * 1024
# 模板改动即时生效（本地开发工具，无需重启）
app.config['TEMPLATES_AUTO_RELOAD'] = True

# 内存中的文件与任务登记表（进程重启即失效，磁盘文件由清理线程回收）
FILES = {}   # file_id -> dict(path, name, kind, size_mm, objects, error)
JOBS = {}    # job_id -> dict(status, progress, stage, error, stats, file_id, params)
_lock = threading.Lock()

# 合法上传扩展名（大小写不敏感）
ALLOWED_EXTS = {'.gbr', '.gtl', '.gbl', '.gts', '.gbs', '.gto', '.gbo',
                '.gml', '.gm1', '.gko', '.gp1', '.gp2', '.gpi', '.gpt',
                '.svg', '.zip', '.txt', '.phd', '.art', '.ger'}


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def _safe_name(name):
    name = secure_filename(name) or 'file'
    # secure_filename 会丢弃中文字符，尽量保留原名；仅去掉路径分隔符
    cleaned = re.sub(r'[\\/:*?"<>|]', '_', name).strip()
    return cleaned[:120] or 'file'


def _cleanup_old_dirs():
    """删除超过 24 小时的上传/任务目录"""
    cutoff = time.time() - 24 * 3600
    for base in (UPLOAD_DIR, JOB_DIR):
        for child in base.iterdir():
            try:
                if child.is_dir() and child.stat().st_mtime < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
            except OSError:
                pass


def _cleanup_loop():
    while True:
        time.sleep(3600)
        _cleanup_old_dirs()


def _inspect_gerber(path):
    """解析 Gerber，返回 (info dict)。失败时 error 字段说明原因。"""
    info = {'kind': 'gerber'}
    try:
        g = open_gerber(path)
        bounds = gerber_bounds_mm(g)
        if bounds is None:
            info['error'] = '文件解析成功但未找到图形内容'
        else:
            (min_x, min_y), (max_x, max_y) = bounds
            info['size_mm'] = [round(max_x - min_x, 3), round(max_y - min_y, 3)]
            info['objects'] = len(list(g.objects))
    except Exception as e:
        info['error'] = f'Gerber 解析失败: {e}'
    return info


def _save_and_register(file_storage):
    """保存单个上传文件并登记。返回该文件的登记条目。"""
    file_id = uuid.uuid4().hex[:12]
    original_name = file_storage.filename or 'unnamed'
    target_dir = UPLOAD_DIR / file_id
    target_dir.mkdir(exist_ok=True)
    path = target_dir / _safe_name(original_name)

    file_storage.save(path)
    entry = {
        'id': file_id,
        'name': original_name,
        'path': str(path),
        'size_kb': round(path.stat().st_size / 1024, 1),
    }

    suffix = path.suffix.lower()
    if suffix == '.zip':
        entry.update(_extract_zip(path))
    else:
        # 按内容识别（比扩展名可靠）
        try:
            text = path.read_text(encoding='utf-8', errors='ignore')[:65536]
        except OSError:
            text = ''
        kind = identify_kind(text)
        if kind == 'gerber':
            entry.update(_inspect_gerber(path))
        elif kind == 'excellon':
            entry.update({'kind': 'excellon',
                          'error': '钻孔文件不支持转换为 STL（仅用于预览的配套文件）'})
        elif kind == 'ipc356':
            entry.update({'kind': 'ipc356', 'error': 'IPC-356 网表文件，不支持转换'})
        elif suffix == '.svg' or (kind == 'svg'):
            entry.update({'kind': 'svg'})
        else:
            entry.update({'kind': 'unknown',
                          'error': '无法识别文件类型（需要 RS-274X Gerber 或 SVG）'})
    FILES[file_id] = entry
    return entry


def _extract_zip(zip_path):
    """解压 ZIP，把里面的每个制造文件作为独立条目登记。返回占位条目（仅汇总）。"""
    entries = []
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            # 忽略隐藏文件与常见非制造文件
            base = Path(name).name
            if base.startswith('.') or base.lower().endswith(('.pdf', '.png', '.jpg', '.json', '.txt', '.md')):
                continue
            with zf.open(info) as fsrc:
                sub_dir = zip_path.parent / 'z'
                sub_dir.mkdir(exist_ok=True)
                sub_path = sub_dir / (_safe_name(base) or 'file')
                with open(sub_path, 'wb') as fdst:
                    shutil.copyfileobj(fsrc, fdst)
            sub_entry = _register_local_file(sub_path, base)
            entries.append(sub_entry)
    return {'kind': 'zip', 'children': [e['id'] for e in entries]}


def _register_local_file(path, display_name):
    """登记一个已在磁盘上的文件（ZIP 内部条目用）"""
    file_id = uuid.uuid4().hex[:12]
    entry = {
        'id': file_id,
        'name': display_name,
        'path': str(path),
        'size_kb': round(path.stat().st_size / 1024, 1),
    }
    try:
        text = path.read_text(encoding='utf-8', errors='ignore')[:65536]
    except OSError:
        text = ''
    kind = identify_kind(text)
    if kind == 'gerber':
        entry.update(_inspect_gerber(path))
    elif kind == 'excellon':
        entry.update({'kind': 'excellon',
                      'error': '钻孔文件不支持转换为 STL'})
    else:
        entry.update({'kind': 'unknown', 'error': '无法识别文件类型'})
    FILES[file_id] = entry
    return entry


def _public_file(entry):
    """序列化文件条目给前端（不暴露磁盘路径）"""
    out = {k: v for k, v in entry.items() if k not in ('path', 'children')}
    if entry.get('kind') == 'zip' and 'children' in entry:
        out['children'] = [_public_file(FILES[c])
                           for c in entry['children'] if c in FILES]
    return out


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/upload', methods=['POST'])
def api_upload():
    if 'files' not in request.files:
        return jsonify({'error': '未收到文件'}), 400
    results = []
    for f in request.files.getlist('files'):
        if not f.filename:
            continue
        try:
            entry = _save_and_register(f)
            results.append(entry)
        except zipfile.BadZipFile:
            results.append({'name': f.filename, 'kind': 'zip', 'error': '无效的 ZIP 文件'})
        except Exception as e:
            results.append({'name': f.filename, 'kind': 'unknown', 'error': f'处理失败: {e}'})
    if not results:
        return jsonify({'error': '未选择文件'}), 400
    return jsonify({'files': [_public_file(e) if 'id' in e else e for e in results]})


@app.route('/api/preview/<file_id>')
def api_preview(file_id):
    entry = FILES.get(file_id)
    if entry is None:
        return jsonify({'error': '文件不存在（可能服务已重启）'}), 404
    kind = entry.get('kind')
    try:
        if kind == 'gerber':
            g = open_gerber(entry['path'])
            # LCD 曝光区（192×122.8mm）边框 + 图案居中显示
            svg_text = gerber_svg_lcd(g)
            return Response(svg_text, mimetype='image/svg+xml')
        elif kind == 'svg':
            data = Path(entry['path']).read_bytes()
            return Response(data, mimetype='image/svg+xml')
        else:
            return jsonify({'error': f'该类型（{kind}）不支持预览'}), 400
    except Exception as e:
        return jsonify({'error': f'预览生成失败: {e}'}), 500


@app.route('/api/convert', methods=['POST'])
def api_convert():
    data = request.get_json(silent=True) or {}
    file_id = data.get('file_id')
    entry = FILES.get(file_id)
    if entry is None:
        return jsonify({'error': '文件不存在（可能服务已重启，请重新上传）'}), 404

    kind = entry.get('kind')
    if kind not in ('gerber', 'svg'):
        return jsonify({'error': f'该类型（{kind or "未知"}）不支持转换，仅支持 Gerber / SVG'}), 400

    try:
        thickness = float(data.get('thickness', 1.0))
        pixel_size = float(data.get('pixel_size', 0.025))
        inverted = bool(data.get('inverted', False))
        # 默认镜像：光固化打印机曝光 PCB 光膜的常用工艺（左右翻转）
        mirror = bool(data.get('mirror', True))
        fmt = str(data.get('format', 'stl'))
        exposure = float(data.get('exposure', 2.0))
    except (TypeError, ValueError):
        return jsonify({'error': '参数格式错误（thickness/pixel_size/exposure 需为数字）'}), 400
    if fmt not in ('stl', 'pwmb'):
        return jsonify({'error': 'format 仅支持 stl / pwmb'}), 400
    if not (0.1 <= exposure <= 600):
        return jsonify({'error': '曝光时间需在 0.1 ~ 600 秒之间'}), 400
    if not (0.05 <= thickness <= 50):
        return jsonify({'error': '厚度需在 0.05 ~ 50 mm 之间'}), 400
    if not (0.005 <= pixel_size <= 1.0):
        return jsonify({'error': '精度需在 0.005 ~ 1 mm 之间'}), 400

    job_id = uuid.uuid4().hex[:12]
    job_dir = JOB_DIR / job_id
    job_dir.mkdir(exist_ok=True)

    job = {
        'id': job_id,
        'status': 'queued',
        'progress': 0,
        'stage': '排队中',
        'error': None,
        'stats': None,
        'file_id': file_id,
        'file_name': entry['name'],
        'params': {'thickness': thickness, 'pixel_size': pixel_size,
                   'inverted': inverted, 'mirror': mirror, 'format': fmt,
                   'exposure': exposure},
        'dir': str(job_dir),
    }
    JOBS[job_id] = job

    t = threading.Thread(target=_run_job, args=(job,), daemon=True)
    t.start()
    return jsonify({'job_id': job_id})


def _run_job(job):
    """后台线程执行转换任务"""
    job_id = job['id']

    def progress(pct, stage):
        job['progress'] = round(float(pct), 1)
        job['stage'] = stage

    try:
        job['status'] = 'running'
        p = job['params']
        fmt = p.get('format', 'stl')
        ext = 'pwmb' if fmt == 'pwmb' else 'stl'
        out = Path(job['dir']) / f'output.{ext}'
        is_svg = FILES.get(job['file_id'], {}).get('kind') == 'svg'
        if fmt == 'pwmb':
            fn = converter.svg_file_to_pwmb if is_svg else converter.gerber_to_pwmb
            stats = fn(job_src_path(job), out,
                       thickness=p['thickness'], inverted=p['inverted'],
                       mirror=p.get('mirror', False),
                       exposure=p.get('exposure', 2.0), progress=progress)
        else:
            fn = converter.svg_file_to_stl if is_svg else converter.gerber_to_stl
            stats = fn(job_src_path(job), out,
                       thickness=p['thickness'], pixel_size=p['pixel_size'],
                       inverted=p['inverted'], mirror=p.get('mirror', False),
                       progress=progress)
        # 掩膜预览图单独存放
        (Path(job['dir']) / 'mask.png').write_bytes(stats.pop('mask_png'))
        stats[f'{ext}_kb'] = round(out.stat().st_size / 1024, 1)
        job['stats'] = stats
        job['status'] = 'done'
        job['stage'] = '完成'
    except ConversionError as e:
        job['status'] = 'error'
        job['error'] = str(e)
    except Exception as e:
        job['status'] = 'error'
        job['error'] = f'转换出错: {type(e).__name__}: {e}'


def job_src_path(job):
    return FILES[job['file_id']]['path']


@app.route('/api/job/<job_id>')
def api_job(job_id):
    job = JOBS.get(job_id)
    if job is None:
        return jsonify({'error': '任务不存在'}), 404
    out = {
        'id': job['id'],
        'status': job['status'],
        'progress': job['progress'],
        'stage': job['stage'],
        'error': job['error'],
        'file_name': job['file_name'],
        'params': job['params'],
    }
    if job['status'] == 'done':
        out['stats'] = job['stats']
        out['stl_url'] = f'/api/download/{job["id"]}'
        out['mask_url'] = f'/api/mask/{job["id"]}'
    return jsonify(out)


@app.route('/api/download/<job_id>')
def api_download(job_id):
    job = JOBS.get(job_id)
    if job is None or job['status'] != 'done':
        return jsonify({'error': '任务不存在或未完成'}), 404
    ext = 'pwmb' if job['params'].get('format') == 'pwmb' else 'stl'
    out_path = Path(job['dir']) / f'output.{ext}'
    # 文件名加 时_分 后缀，避免多次转换的同名文件互相覆盖
    # 显式用北京时间（服务器可能为 UTC，避免小时数差 8）
    from datetime import datetime, timezone, timedelta
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime('%H_%M')
    download_name = f'{Path(job["file_name"]).stem}_{stamp}.{ext}'
    mime = 'application/octet-stream' if ext == 'pwmb' else 'model/stl'
    return send_file(out_path, as_attachment=True, download_name=download_name,
                     mimetype=mime)


@app.route('/api/mask/<job_id>')
def api_mask(job_id):
    job = JOBS.get(job_id)
    if job is None or job['status'] != 'done':
        return jsonify({'error': '任务不存在或未完成'}), 404
    return send_file(Path(job['dir']) / 'mask.png', mimetype='image/png')


# ---------------------------------------------------------------------------

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Gerber → STL 转换 Web 服务')
    parser.add_argument('--port', type=int, default=5000)
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--debug', action='store_true')
    args = parser.parse_args()

    _cleanup_old_dirs()
    threading.Thread(target=_cleanup_loop, daemon=True).start()

    print(f'* Gerber→STL 转换服务: http://127.0.0.1:{args.port} （局域网: {args.host}:{args.port}）')
    app.run(host=args.host, port=args.port, debug=args.debug, threaded=True)
