const { spawn } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

function isExecutable(filePath) {
  try {
    fs.accessSync(filePath, fs.constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

function resolveLspBin(configuredPath, extensionDir) {
  if (configuredPath && configuredPath.trim()) {
    return configuredPath.trim();
  }
  const sibling = path.resolve(extensionDir, "..", "lsp", "out", "proto_lsp");
  if (isExecutable(sibling)) {
    return sibling;
  }
  const localBin = path.join(os.homedir(), ".local", "bin", "proto-lsp");
  if (isExecutable(localBin)) {
    return localBin;
  }
  return "proto-lsp";
}

function resolveProtoBin(configuredPath) {
  const raw = configuredPath ? configuredPath.trim() : "";
  if (raw && raw !== "proto") {
    return raw;
  }
  const localBin = path.join(os.homedir(), ".local", "bin", "proto");
  if (isExecutable(localBin)) {
    return localBin;
  }
  return raw || "proto";
}

function encodeFrame(payload) {
  const body = Buffer.from(JSON.stringify(payload), "utf8");
  const header = Buffer.from(`Content-Length: ${body.length}\r\n\r\n`, "ascii");
  return Buffer.concat([header, body]);
}

class LspClient {
  constructor({ bin, protoPath, onNotification, onError, onExit } = {}) {
    this.bin = bin;
    this.protoPath = protoPath || "proto";
    this.onNotification = onNotification || (() => {});
    this.onError = onError || (() => {});
    this.onExit = onExit || (() => {});

    this.proc = null;
    this.nextId = 1;
    this.pending = new Map();
    this.buffer = Buffer.alloc(0);
    this.ready = false;
    this.stopping = false;
    this.capabilities = null;
  }

  start() {
    if (this.proc) {
      return Promise.resolve(this.capabilities);
    }
    this.stopping = false;
    this.ready = false;
    this.buffer = Buffer.alloc(0);

    return new Promise((resolve, reject) => {
      let settled = false;
      const failStart = (err) => {
        if (!settled) {
          settled = true;
          reject(err);
        }
      };

      const child = spawn(this.bin, [], {
        stdio: ["pipe", "pipe", "pipe"],
      });
      this.proc = child;

      child.on("error", (err) => {
        this.ready = false;
        this.proc = null;
        this._rejectAllPending(err);
        failStart(err);
        this.onError(err);
      });

      child.stderr.on("data", (chunk) => {
        const text = chunk.toString("utf8").trim();
        if (text) {
          this.onError(new Error(text));
        }
      });

      child.stdout.on("data", (chunk) => {
        this.buffer = Buffer.concat([this.buffer, chunk]);
        this._drainBuffer();
      });

      child.on("exit", (code, signal) => {
        const wasStopping = this.stopping;
        this.ready = false;
        this.proc = null;
        const err = new Error(`proto-lsp exited (code=${code}, signal=${signal})`);
        this._rejectAllPending(err);
        failStart(err);
        if (!wasStopping) {
          this.onExit(code, signal);
        }
      });

      this.request("initialize", {
        processId: process.pid,
        rootUri: null,
        capabilities: {},
        initializationOptions: {
          protoPath: this.protoPath,
        },
      })
        .then((result) => {
          this.capabilities = (result && result.capabilities) || {};
          this.ready = true;
          this.notify("initialized", {});
          if (!settled) {
            settled = true;
            resolve(this.capabilities);
          }
        })
        .catch((err) => {
          failStart(err);
        });
    });
  }

  request(method, params, timeoutMs = 15000) {
    if (!this.proc || !this.proc.stdin || this.proc.stdin.destroyed) {
      return Promise.reject(new Error("proto-lsp is not running"));
    }
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error(`proto-lsp request timed out: ${method}`));
        }
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      try {
        this.proc.stdin.write(
          encodeFrame({ jsonrpc: "2.0", id, method, params })
        );
      } catch (err) {
        clearTimeout(timer);
        this.pending.delete(id);
        reject(err);
      }
    });
  }

  notify(method, params) {
    if (!this.proc || !this.proc.stdin || this.proc.stdin.destroyed) {
      return;
    }
    try {
      this.proc.stdin.write(encodeFrame({ jsonrpc: "2.0", method, params }));
    } catch {
      // Ignore broken pipe during shutdown.
    }
  }

  async stop() {
    const child = this.proc;
    if (!child) {
      return;
    }
    this.stopping = true;
    this.ready = false;
    try {
      await this.request("shutdown", null, 2000);
    } catch {
      // Best-effort shutdown.
    }
    this.notify("exit", null);
    this._rejectAllPending(new Error("proto-lsp stopped"));
    await new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (!done) {
          done = true;
          resolve();
        }
      };
      const killTimer = setTimeout(() => {
        try {
          child.kill();
        } catch {
          // Already exited.
        }
        finish();
      }, 1500);
      child.once("exit", () => {
        clearTimeout(killTimer);
        finish();
      });
    });
    this.proc = null;
  }

  _rejectAllPending(err) {
    for (const entry of this.pending.values()) {
      clearTimeout(entry.timer);
      entry.reject(err);
    }
    this.pending.clear();
  }

  _drainBuffer() {
    while (true) {
      let sepIdx = this.buffer.indexOf("\r\n\r\n");
      let sepLen = 4;
      if (sepIdx === -1) {
        sepIdx = this.buffer.indexOf("\n\n");
        sepLen = 2;
      }
      if (sepIdx === -1) {
        return;
      }

      const headerText = this.buffer.slice(0, sepIdx).toString("ascii");
      let contentLength = -1;
      for (const line of headerText.split(/\r?\n/)) {
        const colon = line.indexOf(":");
        if (colon === -1) continue;
        const name = line.slice(0, colon).trim().toLowerCase();
        if (name === "content-length") {
          contentLength = Number.parseInt(line.slice(colon + 1).trim(), 10);
        }
      }
      if (!Number.isFinite(contentLength) || contentLength < 0) {
        this.buffer = this.buffer.slice(sepIdx + sepLen);
        continue;
      }

      const bodyStart = sepIdx + sepLen;
      if (this.buffer.length < bodyStart + contentLength) {
        return;
      }

      const bodyBytes = this.buffer.slice(bodyStart, bodyStart + contentLength);
      this.buffer = this.buffer.slice(bodyStart + contentLength);

      let msg;
      try {
        msg = JSON.parse(bodyBytes.toString("utf8"));
      } catch {
        continue;
      }
      this._handleMessage(msg);
    }
  }

  _handleMessage(msg) {
    if (!msg || typeof msg !== "object") {
      return;
    }
    if (msg.id !== undefined && msg.method === undefined) {
      const entry = this.pending.get(msg.id);
      if (!entry) return;
      this.pending.delete(msg.id);
      clearTimeout(entry.timer);
      if (msg.error) {
        const err = new Error(msg.error.message || "LSP error");
        err.code = msg.error.code;
        entry.reject(err);
      } else {
        entry.resolve(msg.result);
      }
      return;
    }
    if (msg.method) {
      this.onNotification(msg.method, msg.params);
    }
  }
}

module.exports = {
  LspClient,
  encodeFrame,
  resolveLspBin,
  resolveProtoBin,
};
