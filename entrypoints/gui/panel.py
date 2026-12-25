"""Standalone GUI control panel.

Communicates strictly with the kernel over IPC using the `gui` role token;
never holds driver or hook handles directly. The panel is a zero-dependency
local HTTP server (stdlib only) so it runs on every platform without Electron
or Tauri toolchains; the page implements the main control areas:

- top status bar: intercept / virtual display / security / active entry
- recording area: start/stop, event|time mode, kinematics speed-curve preview
- AI control area: session state, recent command log, emergency stop
- security area: masked fingerprint, exit hotkey, password change, face toggle
- settings area: URL whitelist, rate limit, OCR languages, micro-model switch
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from typing import Any
from urllib.parse import urlparse

from core.ipc_server import send_ipc_request

PANEL_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>vinput-agent 控制面板</title>
<style>
  :root { color-scheme: dark; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; padding: 16px; background: #0f172a; color: #e2e8f0; }
  h1 { font-size: 18px; margin: 0 0 10px; }
  h2 { font-size: 14px; margin: 0 0 10px; color: #94a3b8; }
  .statusbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 12px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; }
  .card { background: #1e293b; border-radius: 10px; padding: 14px; border: 1px solid #334155; }
  .card.wide { grid-column: 1 / -1; }
  button { background: #2563eb; color: #fff; border: 0; border-radius: 6px; padding: 7px 12px; cursor: pointer; margin: 0 6px 6px 0; font-size: 13px; }
  button.secondary { background: #475569; }
  button.danger { background: #dc2626; font-weight: 600; }
  button:disabled { opacity: .5; cursor: default; }
  pre { background: #0b1220; padding: 10px; border-radius: 6px; overflow: auto; max-height: 200px; font-size: 12px; margin: 8px 0 0; }
  input, select, textarea { background: #0f172a; color: #e2e8f0; border: 1px solid #475569; border-radius: 6px; padding: 6px 8px; font-size: 13px; }
  input[type=number] { width: 90px; }
  input.short { width: 110px; }
  textarea { width: 100%; box-sizing: border-box; min-height: 54px; font-family: ui-monospace, monospace; }
  label { display: inline-flex; align-items: center; gap: 6px; margin: 0 10px 8px 0; font-size: 13px; color: #cbd5e1; }
  .row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 6px; }
  .badge { display: inline-block; padding: 3px 10px; border-radius: 999px; background: #334155; font-size: 12px; }
  .badge.ok { background: #166534; }
  .badge.warn { background: #92400e; }
  .badge.bad { background: #991b1b; }
  .muted { color: #94a3b8; font-size: 12px; }
  #toast { position: fixed; right: 16px; bottom: 16px; max-width: 420px; padding: 10px 14px; border-radius: 8px; background: #1e293b; border: 1px solid #475569; font-size: 13px; display: none; white-space: pre-wrap; }
  #toast.err { border-color: #dc2626; }
  canvas { background: #0b1220; border-radius: 6px; width: 100%; height: 96px; display: block; }
</style>
</head>
<body>
  <h1>vinput-agent 控制面板</h1>
  <div class="statusbar" id="status-bar" aria-label="顶部状态栏">
    <span class="badge">加载中…</span>
  </div>

  <div class="grid">
    <div class="card">
      <h2>录制区</h2>
      <div class="row">
        <button onclick="call('recording.start', {})">开始录制</button>
        <button class="secondary" onclick="call('recording.stop', {})">停止录制</button>
        <button class="secondary" onclick="call('recording.mode', {mode:'event'})">事件帧模式</button>
        <button class="secondary" onclick="call('recording.mode', {mode:'time'})">时间帧模式</button>
      </div>
      <div class="muted" id="rec-info">—</div>
      <canvas id="speed-curve" width="560" height="192"></canvas>
      <div class="muted">运动学速度曲线预览（由统计量生成，不含原始轨迹坐标）</div>
    </div>

    <div class="card">
      <h2>AI 控制区</h2>
      <div class="muted" id="ai-state">—</div>
      <div class="row" style="margin-top:8px">
        <input id="pwd" type="password" placeholder="退出密码（4 位）" value="" autocomplete="off" />
        <button class="danger" onclick="emergencyExit()">紧急停止</button>
      </div>
      <div class="muted">与全局热键等效：密码校验 → 卸载钩子 → 恢复物理输入</div>
      <pre id="sec-out">—</pre>
    </div>

    <div class="card">
      <h2>安全区</h2>
      <div class="row"><span class="muted">机器码指纹（脱敏）：</span><code id="fp">—</code></div>
      <div class="row">
        <label>强制退出热键 <input id="cfg-hotkey" class="short" type="text" /></label>
        <button class="secondary" onclick="applyHotkey()">应用</button>
      </div>
      <div class="muted">热键修改在下次启动守护进程时生效</div>
      <div class="row" style="margin-top:8px">
        <input id="old-pwd" type="password" class="short" placeholder="当前密码" autocomplete="off" />
        <input id="new-pwd" type="password" class="short" placeholder="新密码（4 位）" autocomplete="off" />
        <button class="secondary" onclick="changePassword()">修改密码</button>
      </div>
      <div class="row">
        <label><input id="cfg-face" type="checkbox" onchange="applySetting('face_verify_enabled', this.checked)" /> 摄像头校验（预留，当前恒返回 false）</label>
      </div>
    </div>

    <div class="card">
      <h2>设置区</h2>
      <div class="row">
        <label>白名单域名</label>
      </div>
      <textarea id="cfg-whitelist" placeholder="每行一个域名"></textarea>
      <div class="row" style="margin-top:8px">
        <label>限流 (req/s，0=不限) <input id="cfg-qps" type="number" min="0" step="0.5" /></label>
        <label>OCR 语言包 <input id="cfg-langs" class="short" type="text" placeholder="chi_sim,eng" /></label>
      </div>
      <div class="row">
        <label>采样率 Hz <input id="cfg-hz" type="number" min="1" max="30" /></label>
        <label>帧差阈值 <input id="cfg-diff" type="number" min="0" max="1" step="0.01" /></label>
        <label>最大间隔 ms <input id="cfg-maxint" type="number" min="100" step="100" /></label>
      </div>
      <div class="row">
        <label><input id="cfg-micro" type="checkbox" /> 微模型开关</label>
        <button onclick="saveSettings()">保存设置</button>
      </div>
      <div class="muted" id="cfg-path">—</div>
    </div>

    <div class="card">
      <h2>显示 &amp; 拦截</h2>
      <div class="row">
        <button onclick="call('display.create', {})">创建虚拟屏</button>
        <button onclick="call('display.set_primary', {})">设为主屏</button>
      </div>
      <div class="row">
        <select id="intercept-mode">
          <option value="both">both</option>
          <option value="mouse">mouse</option>
          <option value="keyboard">keyboard</option>
        </select>
        <button onclick="call('input.intercept_on', {mode: document.getElementById('intercept-mode').value})">开启拦截</button>
        <button class="secondary" onclick="call('input.intercept_off', {})">关闭拦截</button>
      </div>
      <div class="muted" id="disp-info">—</div>
    </div>

    <div class="card wide">
      <h2>最近指令日志</h2>
      <pre id="log-out">[]</pre>
    </div>
  </div>

  <div id="toast"></div>

<script>
let formLoaded = false;
let lastKin = null;

function toast(msg, isErr) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = isErr ? 'err' : '';
  el.style.display = 'block';
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => { el.style.display = 'none'; }, 4500);
}

async function rpc(method, params) {
  const res = await fetch('/api/rpc', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({method, params: params || {}})
  });
  return await res.json();
}

async function call(method, params) {
  try {
    const resp = await rpc(method, params);
    if (resp.ok) {
      toast('OK  ' + method);
    } else {
      const status = resp.status || (resp.result && resp.result.status) || 'error';
      toast('失败 [' + status + '] ' + method + '\\n' + (resp.error || ''), true);
    }
  } catch (e) {
    toast('请求失败: ' + e, true);
  }
  await refresh();
}

async function emergencyExit() {
  const password = document.getElementById('pwd').value;
  document.getElementById('pwd').value = '';
  await call('security.exit_request', {password});
}

async function changePassword() {
  const oldPwd = document.getElementById('old-pwd').value;
  const newPwd = document.getElementById('new-pwd').value;
  document.getElementById('old-pwd').value = '';
  document.getElementById('new-pwd').value = '';
  await call('security.change_password', {old_password: oldPwd, new_password: newPwd});
}

async function applyHotkey() {
  const spec = document.getElementById('cfg-hotkey').value.trim();
  await call('config.update', {exit_hotkey: spec});
}

async function applySetting(key, value) {
  await call('config.update', {[key]: value});
}

async function saveSettings() {
  const domains = document.getElementById('cfg-whitelist').value.split(/\\n|,/).map(s => s.trim()).filter(Boolean);
  const langs = document.getElementById('cfg-langs').value.split(/[,\\s]+/).map(s => s.trim()).filter(Boolean);
  const params = {
    url_whitelist: domains,
    ocr_languages: langs,
    rate_limit_qps: parseFloat(document.getElementById('cfg-qps').value || '0'),
    micro_model_enabled: document.getElementById('cfg-micro').checked,
    sample_rate_hz: parseInt(document.getElementById('cfg-hz').value || '2', 10),
    frame_diff_threshold: parseFloat(document.getElementById('cfg-diff').value || '0.05'),
    max_interval_ms: parseInt(document.getElementById('cfg-maxint').value || '5000', 10)
  };
  await call('config.update', params);
}

function badge(label, value, cls) {
  return `<span class="badge ${cls || ''}">${label}: ${value}</span>`;
}

function drawCurve(kin) {
  const canvas = document.getElementById('speed-curve');
  const ctx = canvas.getContext('2d');
  const W = canvas.width, H = canvas.height;
  ctx.clearRect(0, 0, W, H);
  const mouse = (kin && kin.mouse) || {};
  const mean = Number(mouse.speed_mean || 0);
  const std = Number(mouse.speed_std || 0);
  const profile = String(mouse.accel_profile || 'ease_out_cubic');
  const pad = 18;
  ctx.strokeStyle = '#334155';
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(pad, H - pad);
  ctx.lineTo(W - pad, H - pad);
  ctx.moveTo(pad, pad);
  ctx.lineTo(pad, H - pad);
  ctx.stroke();
  // Relative speed profile: ease_out_cubic position p(t)=1-(1-t)^3 → speed ∝ (1-t)^2.
  const speedAt = (t) => profile === 'ease_out_cubic' ? Math.pow(1 - t, 2) : 1.0;
  const maxV = Math.max(1, mean + 2 * std);
  const yOf = (v) => H - pad - (v / maxV) * (H - 2 * pad);
  ctx.strokeStyle = '#38bdf8';
  ctx.lineWidth = 2;
  ctx.beginPath();
  for (let i = 0; i <= 100; i++) {
    const t = i / 100;
    const x = pad + t * (W - 2 * pad);
    const y = yOf(mean * speedAt(t));
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  }
  ctx.stroke();
  // ±1σ band around the mean profile.
  ctx.fillStyle = 'rgba(56,189,248,0.18)';
  ctx.beginPath();
  for (let i = 0; i <= 100; i++) {
    const t = i / 100;
    const x = pad + t * (W - 2 * pad);
    const y = yOf(Math.max(0, mean * speedAt(t) + std * speedAt(t)));
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  }
  for (let i = 100; i >= 0; i--) {
    const t = i / 100;
    const x = pad + t * (W - 2 * pad);
    const y = yOf(Math.max(0, mean * speedAt(t) - std * speedAt(t)));
    ctx.lineTo(x, y);
  }
  ctx.closePath();
  ctx.fill();
  ctx.fillStyle = '#94a3b8';
  ctx.font = '20px sans-serif';
  ctx.fillText(`v_mean=${mean.toFixed(0)} px/s  σ=${std.toFixed(0)}  ${profile}`, pad + 8, pad + 18);
}

async function refresh() {
  try {
    const [st, sec, cfg, kin, rec] = await Promise.all([
      rpc('system.status', {}),
      rpc('security.status', {}),
      rpc('config.get', {}),
      rpc('kinematics.get', {}),
      rpc('recording.status', {})
    ]);
    const r = st.result || {};
    const s = sec.result || {};
    const c = cfg.result || {};
    const cfgData = c.config || {};
    const recData = rec.result || {};

    const interceptCls = r.intercept_active ? 'ok' : 'warn';
    const displayCls = r.virtual_display_ready ? 'ok' : 'warn';
    const secCls = r.fingerprint_ok ? 'ok' : 'bad';
    const stateCls = r.state === 'running' ? 'ok' : (r.state === 'idle' ? 'warn' : 'bad');
    document.getElementById('status-bar').innerHTML =
      badge('状态', r.state, stateCls) +
      badge('拦截', r.intercept_active ? '激活' : '未激活', interceptCls) +
      badge('虚拟屏', r.virtual_display_ready ? (r.virtual_is_primary ? '主屏' : '就绪') : '未就绪', displayCls) +
      badge('安全校验', r.fingerprint_ok ? '通过' : '未通过', secCls) +
      badge('活跃入口', r.entry || '—') +
      badge('模式', r.dry_run ? 'dry-run' : 'live', r.dry_run ? 'warn' : 'ok');

    document.getElementById('rec-info').textContent =
      `录制: ${recData.recording ? '进行中' : '已停止'} · 模式: ${recData.mode || r.recording_mode} · ` +
      `消费事件: ${(recData.worker || {}).consumed ?? 0} · 丢弃: ${(recData.worker || {}).dropped ?? 0}`;
    document.getElementById('ai-state').textContent =
      `内核状态: ${r.state} · 运行时长: ${r.uptime}s · 拦截事件: ${r.intercept_events ?? 0} · ` +
      `关键帧: ${((r.keyframe_pipeline || {}).keyframes ?? 0)} · 看门狗: ${((r.watchdog || {}).status) || '—'}`;
    document.getElementById('sec-out').textContent = JSON.stringify({
      state: s.state, locked: s.locked, failed_attempts: s.failed_attempts,
      hotkey_registered: s.hotkey_registered, hotkey_triggers: s.hotkey_triggers,
      exit_hotkey: s.exit_hotkey, hook_pid: s.hook_pid, hotkey_pid: s.hotkey_pid,
      watchdog: s.watchdog
    }, null, 2);
    document.getElementById('fp').textContent = s.fingerprint_prefix || '—';
    document.getElementById('disp-info').textContent =
      `虚拟屏: ${r.virtual_display_ready ? '就绪' : '未就绪'} · 主屏: ${r.virtual_is_primary ? '是' : '否'} · 当前 IME: ${r.current_ime || '—'}`;
    document.getElementById('log-out').textContent = JSON.stringify((r.recent_commands || []).slice().reverse(), null, 2);

    lastKin = kin.result || kin;
    drawCurve(lastKin);

    if (!formLoaded && cfg.ok) {
      formLoaded = true;
      document.getElementById('cfg-hotkey').value = cfgData.security ? cfgData.security.exit_hotkey : '';
      document.getElementById('cfg-face').checked = !!(cfgData.security && cfgData.security.face_verify_enabled);
      document.getElementById('cfg-whitelist').value = r.config ? (r.config.url_whitelist || []).join('\\n') : '';
      document.getElementById('cfg-qps').value = r.config ? r.config.rate_limit_qps : 0;
      document.getElementById('cfg-langs').value = r.config ? (r.config.ocr_languages || []).join(',') : '';
      document.getElementById('cfg-micro').checked = !!(r.config && r.config.micro_model_enabled);
      document.getElementById('cfg-hz').value = (cfgData.keyframe || {}).sample_rate_hz ?? 2;
      document.getElementById('cfg-diff').value = (cfgData.keyframe || {}).frame_diff_threshold ?? 0.05;
      document.getElementById('cfg-maxint').value = (cfgData.keyframe || {}).max_interval_ms ?? 5000;
      document.getElementById('cfg-path').textContent = c.config_path ? ('配置文件: ' + c.config_path) : '未指定配置文件（仅运行时生效）';
    }
  } catch (e) {
    document.getElementById('status-bar').innerHTML = badge('内核连接', '不可用', 'bad');
  }
}
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


def serve_gui(
    port: int = 8766,
    host: str = "127.0.0.1",
    socket_path: str = "/tmp/vinput-agent.sock",
    token_dir: str = "/tmp/vinput-agent-tokens",
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

        def do_GET(self) -> None:
            if urlparse(self.path).path in ("/", "/index.html"):
                body = PANEL_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if urlparse(self.path).path != "/api/rpc":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            try:
                req = json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))
            except ValueError:
                req = {}
            resp = send_ipc_request(
                str(req.get("method", "")),
                req.get("params") or {},
                role="gui",
                socket_path=socket_path,
                token_dir=token_dir,
            )
            body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    print(f"[gui] control panel running at http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
