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
  let realExtDir = extensionDir;
  try {
    realExtDir = fs.realpathSync(extensionDir);
  } catch {
    // Keep extensionDir as passed if it cannot be resolved.
  }
  const releaseSibling = path.resolve(realExtDir, "..", "lsp", "out", "release", "denim_lsp");
  if (isExecutable(releaseSibling)) {
    return releaseSibling;
  }
  const sibling = path.resolve(realExtDir, "..", "lsp", "out", "denim_lsp");
  if (isExecutable(sibling)) {
    return sibling;
  }
  const localBin = path.join(os.homedir(), ".local", "bin", "denim-lsp");
  if (isExecutable(localBin)) {
    return localBin;
  }
  return "denim-lsp";
}

function resolveDenimBin(configuredPath) {
  const raw = configuredPath ? configuredPath.trim() : "";
  if (raw && raw !== "denim") {
    return raw;
  }
  const localBin = path.join(os.homedir(), ".local", "bin", "denim");
  if (isExecutable(localBin)) {
    return localBin;
  }
  return raw || "denim";
}

function encodeFrame(payload) {
  const body = Buffer.from(JSON.stringify(payload), "utf8");
  const header = Buffer.from(`Content-Length: ${body.length}\r\n\r\n`, "ascii");
  return Buffer.concat([header, body]);
}

class LspClient {
  constructor({
    bin,
    denimPath,
    workspaceFolders = null,
    onNotification,
    onError,
    onExit,
    onLog,
    onRestart,
    autoRestart = false,
    maxRestartsPerMinute = 3,
    restartWindowMs = 60000,
    restartDelayMs = 100,
    maxStderrLines = 20,
    now = () => Date.now(),
  } = {}) {
    this.bin = bin;
    this.denimPath = denimPath || "denim";
    this.workspaceFolders = Array.isArray(workspaceFolders) ? workspaceFolders : null;
    this.onNotification = onNotification || (() => {});
    this.onError = onError || (() => {});
    this.onExit = onExit || (() => {});
    this.onLog = onLog || (() => {});
    this.onRestart = onRestart || (() => {});
    this.autoRestart = Boolean(autoRestart);
    this.maxRestartsPerMinute = maxRestartsPerMinute;
    this.restartWindowMs = restartWindowMs;
    this.restartDelayMs = restartDelayMs;
    this.maxStderrLines = maxStderrLines;
    this.now = now;

    this.proc = null;
    this.nextId = 1;
    this.pending = new Map();
    this.buffer = Buffer.alloc(0);
    this.ready = false;
    this.stopping = false;
    this.capabilities = null;
    this._hasStarted = false;
    this._stderrRemainder = "";
    this._stderrTail = [];
    this._restartTimes = [];
    this._restartTimer = null;
  }

  start() {
    if (this.proc) {
      return Promise.resolve(this.capabilities);
    }
    if (this._restartTimer) {
      clearTimeout(this._restartTimer);
      this._restartTimer = null;
    }
    this.stopping = false;
    this.ready = false;
    this.buffer = Buffer.alloc(0);
    this._stderrRemainder = "";
    this._stderrTail = [];

    return new Promise((resolve, reject) => {
      let settled = false;
      let spawnFailed = false;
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
        spawnFailed = true;
        this.ready = false;
        if (this.proc === child) {
          this.proc = null;
        }
        this._rejectAllPending(err);
        failStart(err);
        this.onError(err);
      });

      child.stderr.on("data", (chunk) => {
        const raw = chunk.toString("utf8");
        this._recordStderr(raw);
        const text = raw.trim();
        if (text) {
          this.onError(new Error(text));
        }
      });

      child.stdout.on("data", (chunk) => {
        this.buffer = Buffer.concat([this.buffer, chunk]);
        this._drainBuffer();
      });

      child.on("close", (code, signal) => {
        if (spawnFailed) {
          return;
        }
        const wasStopping = this.stopping;
        const canAutoRestart = this.autoRestart && this._hasStarted && !wasStopping;
        this.ready = false;
        if (this.proc === child) {
          this.proc = null;
        }
        const stderrLines = this._flushStderr();
        const err = new Error(`denim-lsp exited (code=${code}, signal=${signal})`);
        this._rejectAllPending(err);
        failStart(err);
        if (!wasStopping) {
          this._logUnexpectedExit(code, signal, stderrLines);
          this.onExit(code, signal, stderrLines);
          if (canAutoRestart) {
            this._scheduleRestart();
          }
        }
      });

      const rootUri =
        this.workspaceFolders && this.workspaceFolders.length > 0
          ? this.workspaceFolders[0].uri
          : null;
      this.request("initialize", {
        processId: process.pid,
        rootUri,
        workspaceFolders: this.workspaceFolders,
        capabilities: {
          textDocument: {
            completion: {
              completionItem: {
                snippetSupport: true,
              },
            },
            documentSymbol: {
              hierarchicalDocumentSymbolSupport: true,
            },
            rename: {
              prepareSupport: true,
            },
          },
        },
        initializationOptions: {
          denimPath: this.denimPath,
        },
      })
        .then((result) => {
          this.capabilities = (result && result.capabilities) || {};
          this._hasStarted = true;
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

  request(method, params, timeoutMs = 15000, cancellationToken = null) {
    if (!this.proc || !this.proc.stdin || this.proc.stdin.destroyed) {
      return Promise.reject(new Error("denim-lsp is not running"));
    }
    if (cancellationToken && cancellationToken.isCancellationRequested) {
      const err = new Error(`denim-lsp request cancelled: ${method}`);
      err.code = -32800;
      err.cancelled = true;
      return Promise.reject(err);
    }
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      let cancelSub = null;
      const cleanup = () => {
        clearTimeout(timer);
        if (cancelSub && typeof cancelSub.dispose === "function") {
          cancelSub.dispose();
        }
      };
      const timer = setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          if (cancelSub && typeof cancelSub.dispose === "function") {
            cancelSub.dispose();
          }
          reject(new Error(`denim-lsp request timed out: ${method}`));
        }
      }, timeoutMs);
      this.pending.set(id, {
        resolve: (val) => {
          cleanup();
          resolve(val);
        },
        reject: (err) => {
          cleanup();
          reject(err);
        },
        timer,
      });
      if (cancellationToken && typeof cancellationToken.onCancellationRequested === "function") {
        cancelSub = cancellationToken.onCancellationRequested(() => {
          this.notify("$/cancelRequest", { id });
          if (this.pending.has(id)) {
            this.pending.delete(id);
            cleanup();
            const err = new Error(`denim-lsp request cancelled: ${method}`);
            err.code = -32800;
            err.cancelled = true;
            reject(err);
          }
        });
      }
      try {
        this.proc.stdin.write(
          encodeFrame({ jsonrpc: "2.0", id, method, params })
        );
      } catch (err) {
        cleanup();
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
    this.stopping = true;
    this.ready = false;
    if (this._restartTimer) {
      clearTimeout(this._restartTimer);
      this._restartTimer = null;
    }
    const child = this.proc;
    if (!child) {
      return;
    }
    try {
      await this.request("shutdown", null, 2000);
    } catch {
      // Best-effort shutdown.
    }
    this.notify("exit", null);
    this._rejectAllPending(new Error("denim-lsp stopped"));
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

  _recordStderr(text) {
    this._stderrRemainder += text;
    const parts = this._stderrRemainder.split(/\r?\n/);
    this._stderrRemainder = parts.pop() || "";
    for (const part of parts) {
      const line = part.trimEnd();
      if (line) {
        this._pushStderrLine(line);
      }
    }
  }

  _flushStderr() {
    const tail = this._stderrRemainder.trimEnd();
    this._stderrRemainder = "";
    if (tail) {
      this._pushStderrLine(tail);
    }
    return this._stderrTail.slice();
  }

  _pushStderrLine(line) {
    this._stderrTail.push(line);
    if (this._stderrTail.length > this.maxStderrLines) {
      this._stderrTail.splice(0, this._stderrTail.length - this.maxStderrLines);
    }
  }

  _logUnexpectedExit(code, signal, stderrLines) {
    const exitDesc = signal ? `code=${code}, signal=${signal}` : `code=${code}`;
    this.onLog(`[denim-lsp] exited unexpectedly (${exitDesc})`);
    if (stderrLines.length > 0) {
      this.onLog(`[denim-lsp] last stderr lines:`);
      for (const line of stderrLines) {
        this.onLog(`[denim-lsp]   ${line}`);
      }
    }
  }

  _scheduleRestart() {
    if (this.stopping || this._restartTimer) {
      return;
    }
    const nowMs = this.now();
    this._restartTimes = this._restartTimes.filter(
      (t) => nowMs - t < this.restartWindowMs
    );
    if (this._restartTimes.length >= this.maxRestartsPerMinute) {
      this.onLog(
        `[denim-lsp] stopped restarting after ${this.maxRestartsPerMinute} exits in the last minute`
      );
      return;
    }
    this._restartTimes.push(nowMs);
    const attempt = this._restartTimes.length;
    this.onLog(
      `[denim-lsp] restarting (${attempt}/${this.maxRestartsPerMinute} in the last minute)...`
    );
    this._restartTimer = setTimeout(() => {
      this._restartTimer = null;
      if (this.stopping) {
        return;
      }
      this.start()
        .then((caps) => {
          this.onRestart(caps);
        })
        .catch((err) => {
          this.onLog(`[denim-lsp] restart failed: ${err.message}`);
        });
    }, this.restartDelayMs);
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
  resolveDenimBin,
};
