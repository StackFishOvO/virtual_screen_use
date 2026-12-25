// Lightweight Node.js SDK wrapping the vinput-agent Unix socket IPC protocol.
const fs = require("fs");
const net = require("net");
const path = require("path");
const crypto = require("crypto");

class Client {
  constructor({
    socketPath = "/tmp/vinput-agent.sock",
    tokenDir = "/tmp/vinput-agent-tokens",
    role = "script",
    token = null,
  } = {}) {
    this.socketPath = socketPath;
    this.token = token || fs.readFileSync(path.join(tokenDir, `${role}.token`), "utf8").trim();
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
      sock.on("data", (chunk) => {
        buf += chunk.toString("utf8");
        const nl = buf.indexOf("\n");
        if (nl >= 0) {
          sock.end();
          const resp = JSON.parse(buf.slice(0, nl));
          if (!resp.ok) reject(new Error(resp.error || "IPC error"));
          else resolve(resp.result);
        }
      });
      sock.on("error", reject);
    });
  }

  mouseMove(x, y, style = "bezier") {
    return this.call("mouse.move", { x, y, style });
  }

  keyTypeText(text, ime = "auto") {
    return this.call("key.type_text", { text, ime });
  }

  screenScreenshot(out = null) {
    return this.call("screen.screenshot", out ? { out } : {});
  }
}

module.exports = { Client };
