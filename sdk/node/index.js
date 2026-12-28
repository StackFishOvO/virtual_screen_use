// Lightweight Node.js SDK wrapping the vinput-agent IPC protocol.
// Supports POSIX Unix sockets and Windows named pipes.
const fs = require("fs");
const net = require("net");
const os = require("os");
const path = require("path");
const crypto = require("crypto");

const DEFAULT_SOCKET_PATH =
  process.platform === "win32" ? "\\\\.\\pipe\\vinput-agent" : "/tmp/vinput-agent.sock";
const DEFAULT_TOKEN_DIR = path.join(os.tmpdir(), "vinput-agent-tokens");

class VInputError extends Error {
  constructor(message, status = null, result = null) {
    super(message);
    this.name = "VInputError";
    this.status = status;
    this.result = result;
  }
}

class Client {
  constructor({
    socketPath = DEFAULT_SOCKET_PATH,
    tokenDir = DEFAULT_TOKEN_DIR,
    role = "script",
    token = null,
    timeout = 30000,
  } = {}) {
    this.socketPath = socketPath;
    this.token = token || fs.readFileSync(path.join(tokenDir, `${role}.token`), "utf8").trim();
    this.timeout = timeout;
  }

  static connect(opts) {
    return new Client(opts);
  }

  call(method, params = {}) {
    return new Promise((resolve, reject) => {
      const id = `sdk-${crypto.randomBytes(4).toString("hex")}`;
      const sock = net.createConnection(this.socketPath, () => {
        sock.write(JSON.stringify({ id, method, params, auth: this.token }) + "\n");
      });
      let buf = "";
      let settled = false;
      const finish = (err, value) => {
        if (settled) return;
        settled = true;
        sock.destroy();
        if (err) reject(err);
        else resolve(value);
      };
      sock.setTimeout(this.timeout, () => finish(new Error(`IPC request timed out: ${method}`)));
      sock.on("data", (chunk) => {
        buf += chunk.toString("utf8");
        const nl = buf.indexOf("\n");
        if (nl >= 0) {
          try {
            const resp = JSON.parse(buf.slice(0, nl));
            if (!resp.ok) {
              finish(
                new VInputError(resp.error || "IPC error", resp.status || null, resp.result || null)
              );
            } else {
              finish(null, resp.result);
            }
          } catch (err) {
            finish(err);
          }
        }
      });
      sock.on("error", (err) => finish(err));
    });
  }

  // -- display / platform ------------------------------------------------
  displayStatus() {
    return this.call("display.status");
  }

  inputStatus() {
    return this.call("input.status");
  }

  systemStatus() {
    return this.call("system.status");
  }

  // -- mouse -------------------------------------------------------------
  mouseMove(x, y, style = "bezier") {
    return this.call("mouse.move", { x, y, style });
  }

  mouseClick(x = null, y = null, button = "left") {
    const params = { button };
    if (x !== null && y !== null) {
      params.x = x;
      params.y = y;
    }
    return this.call("mouse.click", params);
  }

  mouseDrag(fromX, fromY, toX, toY) {
    return this.call("mouse.drag", {
      from_x: fromX,
      from_y: fromY,
      to_x: toX,
      to_y: toY,
    });
  }

  mouseWheel(deltaY = 1, deltaX = 0) {
    return this.call("mouse.wheel", { delta_y: deltaY, delta_x: deltaX });
  }

  mousePosition() {
    return this.call("mouse.position");
  }

  // -- keyboard ----------------------------------------------------------
  keyTypeText(text, ime = "auto") {
    return this.call("key.type_text", { text, ime });
  }

  keyPress(scanCode, down = true) {
    return this.call("key.press", { scan_code: scanCode, down });
  }

  keyCombo(keys) {
    return this.call("key.combo", { keys });
  }

  // -- IME ---------------------------------------------------------------
  imeSwitch(target = "english") {
    return this.call("ime.switch", { target });
  }

  // -- screen / OCR / RAG ------------------------------------------------
  screenScreenshot(out = null, virtual = false) {
    const params = {};
    if (out) params.out = out;
    if (virtual) params.virtual = true;
    return this.call("screen.screenshot", params);
  }

  screenKeyframes(limit = 10) {
    return this.call("screen.keyframes", { limit });
  }

  ocrLatest() {
    return this.call("ocr.latest");
  }

  ocrRun(imagePath = null) {
    return this.call("ocr.run", imagePath ? { image_path: imagePath } : {});
  }

  ragQuery(text, topk = 5) {
    return this.call("rag.query", { text, topk });
  }

  // -- macros / kinematics ----------------------------------------------
  macroRegister(name, steps) {
    return this.call("macro.register", { name, steps });
  }

  macroRun(name) {
    return this.call("macro.run", { name });
  }

  macroList() {
    return this.call("macro.list");
  }

  kinematicsGet() {
    return this.call("kinematics.get");
  }

  kinematicsImport(path) {
    return this.call("kinematics.import", { path });
  }

  kinematicsExport(path) {
    return this.call("kinematics.export", { path });
  }

  systemWait(ms) {
    return this.call("system.wait", { ms });
  }
}

module.exports = {
  Client,
  VInputError,
  DEFAULT_SOCKET_PATH,
  DEFAULT_TOKEN_DIR,
};
