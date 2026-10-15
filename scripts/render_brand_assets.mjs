/** Render exact-size Causeway brand assets. Run: node scripts/render_brand_assets.mjs */
import { createRequire } from 'node:module';
import { copyFile, mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const require = createRequire(path.join(root, 'frontend/package.json'));
const { chromium } = require('playwright');
const output = path.join(root, 'docs/branding');
await mkdir(output, { recursive: true });

const mark = `<defs>
  <filter id="glow" x="-100%" y="-100%" width="300%" height="300%">
    <feGaussianBlur stdDeviation="9"/>
  </filter>
</defs>
<circle cx="140" cy="158" r="38" fill="#DC2626" opacity=".28" filter="url(#glow)"/>
<g fill="none" stroke="#F8FAFC" stroke-width="10" stroke-linecap="round" stroke-linejoin="round">
  <path d="M198 158H300M285 143L300 158L285 173"/>
  <path d="M356 214V296M341 281L356 296L371 281"/>
</g>
<circle cx="140" cy="158" r="36" fill="#DC2626"/>
<g fill="#0F172A" stroke="#3B82F6" stroke-width="10">
  <circle cx="356" cy="158" r="36"/>
  <circle cx="356" cy="352" r="36"/>
</g>`;
const icon = `<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 512 512">
<rect width="512" height="512" rx="100" fill="#0F172A"/>${mark}</svg>`;
const favicon = `<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="0 0 32 32">
<rect width="32" height="32" rx="6" fill="#0F172A"/>
<g fill="none" stroke="#F8FAFC" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
<path d="M12 9H18M16 7L18 9L16 11"/>
<path d="M24 14V19M22 17L24 19L26 17"/>
</g>
<circle cx="7" cy="9" r="3" fill="#DC2626"/>
<g fill="#0F172A" stroke="#3B82F6" stroke-width="2">
<circle cx="24" cy="9" r="3"/><circle cx="24" cy="25" r="3"/>
</g></svg>`;
const social = `<!doctype html><meta charset="utf-8"><title>Causeway social preview</title>
<style>
*{box-sizing:border-box}html,body{margin:0;width:1200px;height:630px;background:#0F172A}
body{display:flex;align-items:center;padding:0 76px;gap:52px;font-family:"Segoe UI",Arial,sans-serif}
.icon{width:292px;height:292px;flex-shrink:0}.icon svg{width:100%;height:100%}
h1{margin:0 0 25px;color:#F8FAFC;font-size:78px;line-height:1.1;font-weight:700;letter-spacing:-2.8px}
p{margin:0;color:#94A3B8;font-size:27px;line-height:1.6;font-weight:400;letter-spacing:-.2px}
</style><div class="icon">${icon}</div><div><h1>Causeway</h1>
<p>Datadog shows you what broke.<br>Causeway shows you why.</p></div>`;

const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL ?? 'chromium' });
try {
  for (const [name, content, width, height, extension] of [
    ['causeway-icon', icon, 512, 512, 'svg'],
    ['favicon-32', favicon, 32, 32, 'svg'],
    ['social-preview', social, 1200, 630, 'html'],
  ]) {
    await writeFile(path.join(output, `${name}.${extension}`), content);
    const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 1 });
    await page.setContent(extension === 'svg'
      ? `<style>html,body{margin:0;background:transparent}svg{display:block}</style>${content}` : content);
    await page.evaluate(() => document.fonts.ready);
    const destination = path.join(output, `${name}.png`);
    await page.screenshot({ path: destination, omitBackground: extension === 'svg' });
    console.log(destination);
    await page.close();
  }
} finally {
  await browser.close();
}

// Copy the web-facing assets into the dashboard's public folder (served at the site root).
const publicDir = path.join(root, 'frontend/public');
await mkdir(publicDir, { recursive: true });
for (const [source, target] of [
  ['favicon-32.svg', 'favicon.svg'],
  ['favicon-32.png', 'favicon-32.png'],
  ['causeway-icon.svg', 'icon.svg'],
  ['causeway-icon.png', 'apple-touch-icon.png'],
  ['social-preview.png', 'social-preview.png'],
]) {
  await copyFile(path.join(output, source), path.join(publicDir, target));
}
