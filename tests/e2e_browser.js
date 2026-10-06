/* 无头浏览器端到端测试：上传 → 预览 → 转换 → 3D 预览
   运行: node tests/e2e_browser.js  （需服务已在 127.0.0.1:5000 运行） */
const puppeteer = require('puppeteer-core');
const path = require('path');

const CHROME = 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const BASE = 'http://127.0.0.1:5000';

(async () => {
  const browser = await puppeteer.launch({
    executablePath: CHROME,
    headless: 'new',
    args: ['--no-sandbox', '--disable-gpu', '--window-size=1440,900'],
  });
  const page = await browser.newPage();
  await page.setViewport({ width: 1440, height: 900 });

  const errors = [];
  page.on('console', msg => {
    if (msg.type() === 'error') errors.push(`[console.error] ${msg.text()}`);
  });
  page.on('pageerror', err => errors.push(`[pageerror] ${err.message}`));
  page.on('requestfailed', req =>
    errors.push(`[requestfailed] ${req.url()} ${req.failure()?.errorText}`));

  const shot = (name) => page.screenshot({ path: path.join(__dirname, `e2e_${name}.png`) });

  // 1. 打开页面
  await page.goto(BASE, { waitUntil: 'networkidle0' });
  await shot('1_loaded');

  // 2. 上传文件
  const input = await page.$('#file-input');
  await input.uploadFile(path.join(__dirname, 'sample.gbr'));
  await page.waitForFunction(() =>
    document.querySelectorAll('#file-list .file-item').length > 0, { timeout: 15000 });
  // 等预览 SVG 注入
  await page.waitForFunction(() =>
    document.querySelector('#gerber-view svg') !== null, { timeout: 15000 });
  await shot('2_uploaded_preview');

  const svgVisible = await page.evaluate(() => {
    const el = document.querySelector('#gerber-view svg');
    const r = el.getBoundingClientRect();
    return r.width > 100 && r.height > 50;
  });
  console.log('Gerber SVG 预览可见且尺寸正常:', svgVisible);

  // 1b. 上传 .gtl 后应自动选中（优先于已选中的 .gbr）
  const input2 = await page.$('#file-input');
  await input2.uploadFile(path.join(__dirname, 'top.gtl'));
  await page.waitForFunction(() =>
    document.querySelector('#file-list .file-item.selected .f-name')
      ?.textContent.trim() === 'top.gtl', { timeout: 15000 });
  console.log('.gtl 上传后自动选中: true');

  // 3. 转换（默认 PWMB 直印）
  await page.click('#convert-btn');
  await page.waitForFunction(() =>
    document.querySelector('#download-btn')?.hidden === false, { timeout: 60000 });
  await shot('3_converted_pwmb');

  const pwmbOk = await page.evaluate(() => {
    const dl = document.querySelector('#download-btn');
    return dl.textContent.includes('PWMB') && dl.getAttribute('download').endsWith('.pwmb');
  });
  console.log('PWMB 默认流程（下载按钮/文件名）:', pwmbOk);

  // 转换成功后 ①②③ 自动折叠
  const collapsed = await page.evaluate(() =>
    ['card-upload', 'card-files', 'card-params'].every(id =>
      document.getElementById(id)?.classList.contains('collapsed')));
  console.log('转换成功后①②③自动折叠:', collapsed);
  await shot('3c_collapsed');

  // 4. 切换到 STL 格式再转换，测 3D 预览（③已自动折叠，先点标题展开）
  await page.click('#card-params h2');
  await page.click('.format-row .fmt[data-fmt="stl"]');
  await page.click('#convert-btn');
  await page.waitForFunction(() =>
    document.querySelector('#download-btn')?.textContent.includes('STL'), { timeout: 60000 });
  await new Promise(r => setTimeout(r, 1500));
  await shot('3b_converted_stl');

  // 切到 3D 预览
  await page.click('.tab[data-tab="stl"]');
  // 等 STL 加载并渲染出 mesh
  await page.waitForFunction(() =>
    document.querySelector('#stl-view canvas') !== null, { timeout: 20000 });
  await new Promise(r => setTimeout(r, 2500)); // 等渲染循环画几帧
  await shot('4_stl_3d');

  const stlInfo = await page.evaluate(() => {
    const canvas = document.querySelector('#stl-view canvas');
    if (!canvas) return { ok: false, why: 'no canvas' };
    const r = canvas.getBoundingClientRect();
    // 采样画布中心像素，确认画了东西（非纯背景色）
    const ctx = document.createElement('canvas').getContext('2d');
    return { ok: r.width > 200 && r.height > 200, w: r.width, h: r.height };
  });
  console.log('3D canvas 尺寸:', JSON.stringify(stlInfo));

  // 读取 WebGL 像素判断是否真的渲染了模型（画布有非背景内容）
  const painted = await page.evaluate(() => {
    const canvas = document.querySelector('#stl-view canvas');
    const gl = canvas.getContext('webgl2') || canvas.getContext('webgl');
    if (!gl) return false;
    const px = new Uint8Array(4 * 100);
    gl.readPixels(
      Math.floor(canvas.width / 2) - 5, Math.floor(canvas.height / 2) - 5, 10, 10,
      gl.RGBA, gl.UNSIGNED_BYTE, px);
    // 背景色 0x171e26 = (23,30,38)，若采样区全是背景则认为没画模型
    let diff = 0;
    for (let i = 0; i < 400; i += 4) {
      diff += Math.abs(px[i] - 23) + Math.abs(px[i + 1] - 30) + Math.abs(px[i + 2] - 38);
    }
    return diff > 200;
  });
  console.log('3D 模型已渲染(中心区域非纯背景):', painted);

  // 5. 掩膜预览
  await page.click('.tab[data-tab="mask"]');
  await page.waitForFunction(() =>
    document.querySelector('#mask-view img') !== null, { timeout: 10000 });
  await shot('5_mask');

  console.log('---');
  console.log(errors.length ? `发现 ${errors.length} 个前端错误:` : '无前端错误');
  errors.forEach(e => console.log('  ' + e));
  await browser.close();
  process.exit(errors.length ? 1 : 0);
})().catch(e => { console.error('E2E 失败:', e); process.exit(2); });
