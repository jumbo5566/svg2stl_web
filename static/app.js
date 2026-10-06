/* app.js - Gerber → STL 转换服务前端逻辑 */

// ---------------- 全局状态 ----------------
const state = {
  files: [],          // 上传的文件条目
  selectedId: null,   // 当前选中的文件 id
  jobId: null,        // 当前转换任务 id
  pollTimer: null,
  viewer: null,       // three.js viewer 实例
};

const $ = (sel) => document.querySelector(sel);

// ---------------- 上传 ----------------
const dropzone = $('#dropzone');
const fileInput = $('#file-input');
const uploadStatus = $('#upload-status');

dropzone.addEventListener('click', (e) => {
  if (e.target.tagName !== 'BUTTON') fileInput.click();
});
$('#browse-btn').addEventListener('click', (e) => {
  e.stopPropagation();
  fileInput.click();
});
['dragover', 'dragenter'].forEach(ev =>
  dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.add('dragover'); }));
['dragleave', 'drop'].forEach(ev =>
  dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.remove('dragover'); }));
dropzone.addEventListener('drop', (e) => {
  const files = [...e.dataTransfer.files];
  if (files.length) uploadFiles(files);
});
fileInput.addEventListener('change', () => {
  if (fileInput.files.length) uploadFiles([...fileInput.files]);
  fileInput.value = '';
});

async function uploadFiles(files) {
  showUploadStatus(`正在上传 ${files.length} 个文件…`);
  const fd = new FormData();
  files.forEach(f => fd.append('files', f));
  try {
    const resp = await fetch('/api/upload', { method: 'POST', body: fd });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || `上传失败 (${resp.status})`);
    // 展开zip子项，合并入列表
    const added = [];
    for (const entry of data.files) {
      if (entry.kind === 'zip' && Array.isArray(entry.children)) {
        entry.children.forEach(c => { addFile(c); added.push(c); });
        showUploadStatus(`ZIP 已解压：${entry.children.length} 个制造文件`);
      } else {
        addFile(entry);
        added.push(entry);
      }
    }
    const ok = data.files.filter(f => f.kind !== 'zip');
    if (ok) showUploadStatus(`已添加 ${ok.length} 个文件`);
    // 自动选中：优先本批上传的 .gtl（顶层铜箔，曝光最常用），否则首个可转换文件
    const convertible = e => (e.kind === 'gerber' || e.kind === 'svg') && !e.error;
    const gtl = [...added].reverse().find(e => convertible(e) && /\.gtl$/i.test(e.name));
    if (gtl) {
      selectFile(gtl.id);
    } else if (state.selectedId === null) {
      const first = state.files.find(convertible);
      if (first) selectFile(first.id);
    }
  } catch (err) {
    showUploadStatus(`上传失败: ${err.message}`, true);
  }
}

function showUploadStatus(msg, isErr = false) {
  uploadStatus.hidden = false;
  uploadStatus.textContent = msg;
  uploadStatus.classList.toggle('err', isErr);
}

// ---------------- 文件列表 ----------------
function addFile(entry) {
  state.files.unshift(entry);
  renderFileList();
}

function kindLabel(kind) {
  return { gerber: 'Gerber', svg: 'SVG', zip: 'ZIP', excellon: '钻孔', ipc356: '网表', unknown: '未知' }[kind] || kind;
}

function renderFileList() {
  const list = $('#file-list');
  list.innerHTML = '';
  if (!state.files.length) {
    list.innerHTML = '<li class="empty-placeholder">尚未上传文件</li>';
    updateConvertBtn();
    return;
  }
  for (const f of state.files) {
    const li = document.createElement('li');
    const convertible = (f.kind === 'gerber' || f.kind === 'svg') && !f.error;
    li.className = 'file-item' + (f.id === state.selectedId ? ' selected' : '') + (convertible ? '' : ' unsupported');

    const icon = document.createElement('div');
    icon.className = `f-icon ${f.kind}`;
    icon.textContent = kindLabel(f.kind);

    const main = document.createElement('div');
    main.className = 'f-main';
    const name = document.createElement('div');
    name.className = 'f-name';
    name.title = f.name;
    name.textContent = f.name;
    const meta = document.createElement('div');
    meta.className = 'f-meta' + (f.error ? ' err' : '');
    if (f.error) {
      meta.textContent = f.error;
    } else if (f.size_mm) {
      meta.textContent = `${f.size_mm[0]} × ${f.size_mm[1]} mm · ${f.objects ?? '?'} 个对象 · ${f.size_kb} KB`;
    } else {
      meta.textContent = `${f.size_kb} KB`;
    }
    main.append(name, meta);

    const radio = document.createElement('input');
    radio.type = 'radio';
    radio.name = 'selected-file';
    radio.className = 'f-radio';
    radio.checked = f.id === state.selectedId;
    radio.disabled = !convertible;

    li.append(icon, main, radio);
    li.addEventListener('click', () => {
      if (!convertible) return;
      selectFile(f.id);
    });
    list.appendChild(li);
  }
  updateConvertBtn();
}

function selectFile(id) {
  state.selectedId = id;
  renderFileList();
  loadGerberPreview(id);
}

function selectedFile() {
  return state.files.find(f => f.id === state.selectedId);
}

function updateConvertBtn() {
  const f = selectedFile();
  $('#convert-btn').disabled = !(f && (f.kind === 'gerber' || f.kind === 'svg') && !f.error);
}

// ---------------- Gerber 预览 ----------------
async function loadGerberPreview(id) {
  const view = $('#gerber-view');
  const empty = $('#gerber-empty');
  const info = $('#preview-info');
  empty.hidden = true;
  view.hidden = false;
  view.innerHTML = '<p style="color:#666;padding:20px;">正在加载预览…</p>';
  try {
    const resp = await fetch(`/api/preview/${id}`);
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      throw new Error(data.error || `预览失败 (${resp.status})`);
    }
    const svgText = await resp.text();
    view.innerHTML = svgText;
    // SVG 自带 mm 单位的 width/height（约 3.78px/mm，显示太小），
    // 有 viewBox 时改为铺满容器（preserveAspectRatio 自动保持比例）
    const svgEl = view.querySelector('svg');
    if (svgEl && svgEl.hasAttribute('viewBox')) {
      svgEl.removeAttribute('width');
      svgEl.removeAttribute('height');
      svgEl.style.width = '100%';
      svgEl.style.height = '100%';
    }
    const f = selectedFile();
    info.textContent = f ? `${f.name} · ${kindLabel(f.kind)}${f.size_mm ? ` · ${f.size_mm[0]} × ${f.size_mm[1]} mm` : ''}` : '';
  } catch (err) {
    view.innerHTML = '';
    view.hidden = true;
    empty.hidden = false;
    empty.querySelector('p').textContent = `预览加载失败: ${err.message}`;
    info.textContent = '';
  }
}

// 反相显示（仅视觉，对应反相转换模式）
$('#preview-invert').addEventListener('change', (e) => {
  $('#gerber-view').classList.toggle('inverted', e.target.checked);
  $('#mask-view').classList.toggle('inverted', e.target.checked);
});

// ---------------- 标签页切换 ----------------
document.querySelectorAll('.tab').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.tab-pane').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    $(`#tab-${btn.dataset.tab}`).classList.add('active');
    if (btn.dataset.tab === 'stl' && state.viewer) state.viewer.resize();
  });
});

// ---------------- 曝光材料（二选一，默认感光干膜） ----------------
// LCD 曝光原理：黑色凸起（树脂）挡光。以下映射经实际蚀刻验证（2026-09 实测纠正）：
//  感光干膜（表现正性）：图案需遮光 → 凸起=图案区（提取黑色）
//  正性图层（表现负性）：图案需透光 → 凸起=非图案区（提取白色，反相）
const MATERIALS = {
  dryfilm: { inverted: false, label: '感光干膜（正性）' },
  positive: { inverted: true, label: '正性图层（负性）' },
};
state.material = 'dryfilm';

// 曝光时间提示随材料联动（实测建议范围）
function updateExposureHint() {
  const hint = $('#exposure-hint');
  if (state.material === 'dryfilm') {
    hint.textContent = '所有层统一 · 干膜建议 20-30s';
  } else {
    hint.textContent = '所有层统一 · 正性图层建议 120-150s';
  }
}

document.querySelectorAll('.material').forEach(btn => {
  btn.addEventListener('click', () => {
    state.material = btn.dataset.material;
    document.querySelectorAll('.material').forEach(b =>
      b.classList.toggle('active', b === btn));
    updateExposureHint();
  });
});
updateExposureHint();

// ---------------- 输出格式（默认 PWMB 直印） ----------------
state.format = 'pwmb';

const exposureInput = $('#exposure');
const exposureField = $('#exposure-field');

function syncExposureButtons() {
  document.querySelectorAll('.btn.exp').forEach(b =>
    b.classList.toggle('active', parseFloat(b.dataset.exp) === parseFloat(exposureInput.value)));
}
document.querySelectorAll('.btn.exp').forEach(btn => {
  btn.addEventListener('click', () => {
    exposureInput.value = btn.dataset.exp;
    syncExposureButtons();
    localStorage.setItem('pwmb_exposure', btn.dataset.exp);
  });
});
exposureInput.addEventListener('input', () => {
  syncExposureButtons();
  // 自定义数值持久化（刷新后保留）
  localStorage.setItem('pwmb_exposure', exposureInput.value);
});
// 恢复上次保存的曝光时间
const savedExposure = localStorage.getItem('pwmb_exposure');
if (savedExposure !== null && !isNaN(parseFloat(savedExposure))) {
  exposureInput.value = savedExposure;
}
syncExposureButtons();

function updateFormatUI() {
  exposureField.hidden = state.format !== 'pwmb';
  // PWMB 固定单层（0.05mm），厚度输入无意义
  $('#thickness-field').hidden = state.format === 'pwmb';
  $('#convert-btn').textContent = state.format === 'pwmb' ? '转换为 PWMB' : '转换为 STL';
  const hint = $('#thickness-hint');
  if (state.format === 'pwmb') {
    hint.textContent = '单层 0.05mm';
  } else {
    hint.textContent = 'STL 的 Z 向厚度';
  }
}

document.querySelectorAll('.format-row .fmt').forEach(btn => {
  btn.addEventListener('click', () => {
    state.format = btn.dataset.fmt;
    document.querySelectorAll('.format-row .fmt').forEach(b =>
      b.classList.toggle('active', b === btn));
    updateFormatUI();
  });
});
updateFormatUI();

// ---------------- 精度快捷按钮 ----------------
const pixelSizeInput = $('#pixel-size');
function syncSizeButtons() {
  document.querySelectorAll('.quick-sizes .btn.size').forEach(b =>
    b.classList.toggle('active', parseFloat(b.dataset.size) === parseFloat(pixelSizeInput.value)));
}
document.querySelectorAll('.quick-sizes .btn.size').forEach(btn => {
  btn.addEventListener('click', () => {
    pixelSizeInput.value = btn.dataset.size;
    syncSizeButtons();
  });
});
pixelSizeInput.addEventListener('input', syncSizeButtons);
syncSizeButtons();

// ---------------- 可折叠卡片 ----------------
// 点击①②③标题可手动展开/收起；转换成功后自动收起以便直接看到④进度
document.querySelectorAll('.card.collapsible h2').forEach(h2 => {
  h2.addEventListener('click', () => h2.parentElement.classList.toggle('collapsed'));
});
function collapseCards(ids) {
  ids.forEach(id => document.getElementById(id)?.classList.add('collapsed'));
}

// ---------------- 转换 ----------------
$('#convert-btn').addEventListener('click', startConvert);

async function startConvert() {
  const f = selectedFile();
  if (!f) return;
  const body = {
    file_id: f.id,
    thickness: parseFloat($('#thickness').value),
    pixel_size: parseFloat($('#pixel-size').value),
    inverted: MATERIALS[state.material].inverted,
    mirror: $('#mirror').checked,
    format: state.format,
    exposure: parseFloat(exposureInput.value) || 2.0,
  };
  if (!Number.isFinite(body.thickness) || !Number.isFinite(body.pixel_size)) {
    showJobError('请输入有效的厚度和精度数值');
    return;
  }
  $('#job-card').hidden = false;
  $('#job-card').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  $('#job-error').hidden = true;
  $('#job-stats').hidden = true;
  $('#download-btn').hidden = true;
  setProgress(0, '提交任务…', 'running');

  try {
    const resp = await fetch('/api/convert', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || `提交失败 (${resp.status})`);
    state.jobId = data.job_id;
    pollJob();
  } catch (err) {
    showJobError(err.message);
  }
}

function setProgress(pct, stage, status) {
  $('#progress-fill').style.width = `${pct}%`;
  $('#progress-pct').textContent = `${Math.round(pct)}%`;
  $('#progress-stage').textContent = stage;
  const fill = $('#progress-fill');
  fill.classList.toggle('done', status === 'done');
  fill.classList.toggle('failed', status === 'error');
}

function showJobError(msg) {
  $('#job-error').hidden = false;
  $('#job-error').textContent = msg;
}

function pollJob() {
  clearInterval(state.pollTimer);
  state.pollTimer = setInterval(async () => {
    try {
      const resp = await fetch(`/api/job/${state.jobId}`);
      const job = await resp.json();
      if (!resp.ok) throw new Error(job.error || '查询任务状态失败');
      setProgress(job.progress, job.stage, job.status);
      if (job.status === 'done') {
        clearInterval(state.pollTimer);
        renderJobResult(job);
      } else if (job.status === 'error') {
        clearInterval(state.pollTimer);
        showJobError(job.error || '未知错误');
      }
    } catch (err) {
      clearInterval(state.pollTimer);
      showJobError(err.message);
    }
  }, 500);
}

function renderJobResult(job) {
  // 转换成功：收起①②③，④进度/统计/下载直接可见
  collapseCards(['card-upload', 'card-files', 'card-params']);
  const s = job.stats;
  const isPwmb = job.params.format === 'pwmb';
  const stats = $('#job-stats');
  stats.hidden = false;
  stats.innerHTML = '';
  const rows = isPwmb ? [
    ['打印机', s.printer],
    ['分辨率', s.resolution],
    ['层数', `${s.layers} 层 × ${s.layer_height_mm}mm`],
    ['曝光时间', `${s.exposure_s} 秒（单层）`],
    ['预计打印时长', `约 ${Math.ceil(s.exposure_s + 40)} 秒`],
    ['曝光面积', `${s.exposure_area_pct}%`],
    ['图案尺寸', `${s.pattern_mm[0]} × ${s.pattern_mm[1]} mm`],
    ['文件大小', `${s.pwmb_kb} KB`],
    ['耗时', `${s.elapsed_s} s`],
    ['曝光材料', MATERIALS[state.material].label],
    ['镜像', job.params.mirror ? '左右翻转' : '关闭'],
  ] : [
    ['实际尺寸', `${s.width_mm} × ${s.height_mm} × ${s.thickness_mm} mm`],
    ['矩形块数', s.rectangles.toLocaleString()],
    ['顶点 / 三角面', `${s.vertices.toLocaleString()} / ${s.faces.toLocaleString()}`],
    ['栅格精度', `${s.pixel_size_mm} mm（${s.mask_shape[0]}×${s.mask_shape[1]} px）`],
    ['文件大小', `${s.stl_kb} KB`],
    ['耗时', `${s.elapsed_s} s`],
    ['曝光材料', MATERIALS[state.material].label],
    ['提取', job.params.inverted ? '白色（非图案区凸起）' : '黑色（图案区凸起）'],
    ['镜像', job.params.mirror ? '左右翻转' : '关闭'],
  ];
  for (const [k, v] of rows) {
    stats.insertAdjacentHTML('beforeend', `<span>${k}</span><b>${v}</b>`);
  }
  const dl = $('#download-btn');
  dl.hidden = false;
  dl.href = job.stl_url;
  const now = new Date();
  const stamp = `${String(now.getHours()).padStart(2, '0')}_${String(now.getMinutes()).padStart(2, '0')}`;
  const baseName = job.file_name.replace(/\.[^.]+$/, '');
  dl.setAttribute('download', `${baseName}_${stamp}${isPwmb ? '.pwmb' : '.stl'}`);
  dl.textContent = isPwmb ? '⬇ 下载 PWMB（拷贝到U盘打印）' : '⬇ 下载 STL';

  // 掩膜预览
  const maskView = $('#mask-view');
  maskView.hidden = false;
  maskView.innerHTML = `<img src="${job.mask_url}?t=${Date.now()}" alt="二值掩膜预览">`;
  $('#tab-mask').querySelector('.preview-empty')?.remove();

  // 3D 预览（仅 STL）
  if (isPwmb) {
    const pane = $('#tab-stl');
    pane.querySelector('.preview-empty')?.remove();
    pane.insertAdjacentHTML('afterbegin',
      '<div class="preview-empty"><p>PWMB 为切片文件，无 3D 预览</p><p class="hint">掩膜预览即打印效果</p></div>');
    $('#stl-view').hidden = true;
  } else {
    loadStlViewer(job.stl_url);
  }
}

// ---------------- three.js STL 查看器 ----------------
async function loadStlViewer(url) {
  const container = $('#stl-view');
  try {
    if (!state.viewer) {
      // import() 返回模块命名空间对象：three 的命名空间本身即 THREE（具名导出集合）
      const [THREE, { STLLoader }, { OrbitControls }] = await Promise.all([
        import('three'),
        import('three/addons/loaders/STLLoader.js'),
        import('three/addons/controls/OrbitControls.js'),
      ]);
      state.viewer = createViewer(container, THREE, STLLoader, OrbitControls);
    }
    container.hidden = false;
    $('#tab-stl').querySelector('.preview-empty')?.remove();
    state.viewer.load(url);
  } catch (err) {
    // 确保错误可见（容器可能仍处于 hidden 状态）
    $('#tab-stl').querySelector('.preview-empty')?.remove();
    container.hidden = false;
    container.innerHTML = `<div class="preview-empty"><p>3D 预览初始化失败: ${err.message}</p></div>`;
  }
}

function createViewer(container, THREE, STLLoader, OrbitControls) {
  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0x171e26);

  const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 5000);
  const renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(window.devicePixelRatio);
  container.appendChild(renderer.domElement);

  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;

  scene.add(new THREE.AmbientLight(0xffffff, 0.55));
  const dir1 = new THREE.DirectionalLight(0xffffff, 1.1);
  dir1.position.set(1, 1, 2);
  scene.add(dir1);
  const dir2 = new THREE.DirectionalLight(0x88aaff, 0.45);
  dir2.position.set(-2, -1, -1);
  scene.add(dir2);

  // 网格辅助线
  const grid = new THREE.GridHelper(200, 40, 0x2a3644, 0x1d2630);
  grid.visible = false;
  scene.add(grid);

  let currentMesh = null;
  const loader = new STLLoader();

  function resize() {
    const w = container.clientWidth || 600;
    const h = container.clientHeight || 480;
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    renderer.setSize(w, h);
  }

  function animate() {
    requestAnimationFrame(animate);
    controls.update();
    renderer.render(scene, camera);
  }

  window.addEventListener('resize', resize);
  resize();
  animate();

  return {
    resize,
    load(url) {
      loader.load(url, (geometry) => {
        if (currentMesh) {
          scene.remove(currentMesh);
          currentMesh.geometry.dispose();
          currentMesh.material.dispose();
        }
        // STL 为 XY 平面 + Z 向厚度；旋转到 three.js 的水平面（Y 向上）
        geometry.rotateX(-Math.PI / 2);
        geometry.computeVertexNormals();
        const material = new THREE.MeshStandardMaterial({
          color: 0x4da3ff, metalness: 0.15, roughness: 0.55,
          flatShading: false,
        });
        currentMesh = new THREE.Mesh(geometry, material);
        scene.add(currentMesh);

        // 居中并适配视野
        geometry.computeBoundingBox();
        const box = geometry.boundingBox;
        const center = box.getCenter(new THREE.Vector3());
        const size = box.getSize(new THREE.Vector3());
        currentMesh.position.set(-center.x, -center.y, -center.z);
        const maxDim = Math.max(size.x, size.y, size.z);
        const dist = maxDim * 2.2;
        camera.position.set(dist * 0.5, dist * 0.7, dist * 0.8);
        camera.near = maxDim / 100;
        camera.far = maxDim * 50;
        camera.updateProjectionMatrix();
        controls.target.set(0, 0, 0);
        controls.update();

        // 网格铺在板子底面下方
        grid.scale.setScalar(Math.max(maxDim / 200, 0.001) * 4);
        grid.position.y = -size.y / 2 - maxDim * 0.01;
        grid.visible = true;
      }, undefined, (err) => {
        container.insertAdjacentHTML('afterbegin',
          `<div class="preview-empty"><p>STL 加载失败: ${err.message || err}</p></div>`);
      });
    },
  };
}
