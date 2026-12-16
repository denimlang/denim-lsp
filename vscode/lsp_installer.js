const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const https = require("https");
const os = require("os");
const path = require("path");

const DEFAULT_RELEASES_BASE_URL = "https://github.com/denimlang/denim-lsp/releases";
const MAX_REDIRECTS = 8;
const REQUEST_TIMEOUT_MS = 30000;

const ASSET_MAP = {
  "darwin-arm64": "denim-lsp-darwin-arm64",
  "darwin-x64": "denim-lsp-darwin-x64",
  "linux-x64": "denim-lsp-linux-x64",
  "linux-arm64": "denim-lsp-linux-arm64",
  "win32-x64": "denim-lsp-win32-x64.exe",
  "win32-arm64": "denim-lsp-win32-arm64.exe",
};

function isExecutable(filePath, platform = process.platform) {
  try {
    const stat = fs.statSync(filePath);
    if (!stat.isFile()) return false;
    const mode = platform === "win32" ? fs.constants.F_OK : fs.constants.X_OK;
    fs.accessSync(filePath, mode);
    return true;
  } catch {
    return false;
  }
}

function platformAssetName(platform = process.platform, arch = process.arch) {
  return ASSET_MAP[`${platform}-${arch}`] || null;
}

function findInPath(binName, envPath = process.env.PATH || "", platform = process.platform) {
  if (!envPath) return null;
  const sep = platform === "win32" ? ";" : ":";
  const dirs = envPath.split(sep).filter(Boolean);
  for (const dir of dirs) {
    const candidate = path.join(dir, binName);
    if (isExecutable(candidate, platform)) {
      return candidate;
    }
  }
  return null;
}

function findLocalLspBin(
  configuredPath,
  extensionDir,
  {
    envPath = process.env.PATH || "",
    homeDir = os.homedir(),
    platform = process.platform,
  } = {}
) {
  if (configuredPath && configuredPath.trim()) {
    return { path: configuredPath.trim(), source: "config" };
  }

  let realExtDir = extensionDir;
  try {
    realExtDir = fs.realpathSync(extensionDir);
  } catch {
    // Keep extensionDir as passed if it cannot be resolved.
  }

  const exeSuffix = platform === "win32" ? ".exe" : "";
  const releaseSibling = path.resolve(
    realExtDir,
    "..",
    "lsp",
    "out",
    "release",
    `denim_lsp${exeSuffix}`
  );
  if (isExecutable(releaseSibling, platform)) {
    return { path: releaseSibling, source: "sibling" };
  }
  const sibling = path.resolve(realExtDir, "..", "lsp", "out", `denim_lsp${exeSuffix}`);
  if (isExecutable(sibling, platform)) {
    return { path: sibling, source: "sibling" };
  }

  const localBin = path.join(homeDir, ".local", "bin", `denim-lsp${exeSuffix}`);
  if (isExecutable(localBin, platform)) {
    return { path: localBin, source: "local-bin" };
  }

  const onPath = findInPath(`denim-lsp${exeSuffix}`, envPath, platform);
  if (onPath) {
    return { path: onPath, source: "path" };
  }

  return null;
}

function managedBinPaths(storageDir, platform = process.platform) {
  const binDir = path.join(storageDir, "bin");
  const binName = platform === "win32" ? "denim-lsp.exe" : "denim-lsp";
  return {
    binDir,
    binPath: path.join(binDir, binName),
    versionPath: path.join(binDir, "version.txt"),
  };
}

function getCachedLspBin(storageDir, platform = process.platform) {
  if (!storageDir) return null;
  const { binPath, versionPath } = managedBinPaths(storageDir, platform);
  if (!isExecutable(binPath, platform)) {
    return null;
  }
  let version = "";
  try {
    version = fs.readFileSync(versionPath, "utf8").trim();
  } catch {
    // Version file may not exist; still usable as fallback.
  }
  return { path: binPath, version };
}

function httpGetBufferOrStream(urlStr, { userAgent, onResponse, redirectsLeft = MAX_REDIRECTS }) {
  return new Promise((resolve, reject) => {
    let parsed;
    try {
      parsed = new URL(urlStr);
    } catch (err) {
      reject(new Error(`Invalid URL "${urlStr}": ${err.message}`));
      return;
    }

    const transport = parsed.protocol === "http:" ? http : https;
    const req = transport.get(
      parsed,
      {
        headers: {
          "User-Agent": userAgent || "denim-vscode",
          Accept: "application/octet-stream",
        },
        timeout: REQUEST_TIMEOUT_MS,
      },
      (res) => {
        const status = res.statusCode || 0;
        if (
          status >= 300 &&
          status < 400 &&
          res.headers.location &&
          redirectsLeft > 0
        ) {
          res.resume();
          const nextUrl = new URL(res.headers.location, parsed).toString();
          httpGetBufferOrStream(nextUrl, {
            userAgent,
            onResponse,
            redirectsLeft: redirectsLeft - 1,
          }).then(resolve, reject);
          return;
        }
        onResponse(res, resolve, reject);
      }
    );

    req.on("timeout", () => {
      req.destroy(new Error(`Request timed out after ${REQUEST_TIMEOUT_MS}ms`));
    });
    req.on("error", reject);
  });
}

function fetchText(urlStr, { userAgent } = {}) {
  return httpGetBufferOrStream(urlStr, {
    userAgent,
    onResponse(res, resolve, reject) {
      const status = res.statusCode || 0;
      if (status !== 200) {
        res.resume();
        const err = new Error(`HTTP ${status} fetching ${urlStr}`);
        err.statusCode = status;
        reject(err);
        return;
      }
      const chunks = [];
      res.on("data", (chunk) => chunks.push(chunk));
      res.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
      res.on("error", reject);
    },
  });
}

function downloadFileTo(urlStr, destPath, { userAgent, onProgress } = {}) {
  return httpGetBufferOrStream(urlStr, {
    userAgent,
    onResponse(res, resolve, reject) {
      const status = res.statusCode || 0;
      if (status !== 200) {
        res.resume();
        const err = new Error(`HTTP ${status} downloading ${urlStr}`);
        err.statusCode = status;
        reject(err);
        return;
      }

      const totalBytes = parseInt(res.headers["content-length"] || "0", 10) || 0;
      let downloadedBytes = 0;
      const hash = crypto.createHash("sha256");
      const out = fs.createWriteStream(destPath);

      const fail = (err) => {
        res.destroy();
        out.destroy();
        reject(err);
      };

      res.on("data", (chunk) => {
        downloadedBytes += chunk.length;
        hash.update(chunk);
        if (onProgress) {
          onProgress(downloadedBytes, totalBytes);
        }
      });
      res.on("error", fail);
      out.on("error", fail);
      out.on("finish", () => {
        if (downloadedBytes === 0) {
          reject(new Error(`Downloaded empty file from ${urlStr}`));
          return;
        }
        resolve({ bytes: downloadedBytes, sha256: hash.digest("hex") });
      });

      res.pipe(out);
    },
  });
}

function parseSha256Sums(text, assetName) {
  const lines = text.split(/\r?\n/);
  for (const raw of lines) {
    const line = raw.trim();
    if (!line) continue;
    const match = line.match(/^([a-fA-F0-9]{64})\s+\*?(.+)$/);
    if (match && path.basename(match[2].trim()) === assetName) {
      return match[1].toLowerCase();
    }
  }
  return null;
}

async function downloadLspBinary({
  storageDir,
  extensionVersion = "0.0.0",
  releasesBaseUrl = DEFAULT_RELEASES_BASE_URL,
  platform = process.platform,
  arch = process.arch,
  onProgress,
  onLog,
}) {
  if (!storageDir) {
    throw new Error("No extension storage directory available for denim-lsp download.");
  }

  const asset = platformAssetName(platform, arch);
  if (!asset) {
    throw new Error(
      `No prebuilt denim-lsp release is available for ${platform}-${arch}.`
    );
  }

  const base = releasesBaseUrl.replace(/\/+$/, "");
  const candidates = [];
  if (extensionVersion) {
    const tag = extensionVersion.startsWith("v")
      ? extensionVersion
      : `v${extensionVersion}`;
    candidates.push({
      tag,
      assetUrl: `${base}/download/${tag}/${asset}`,
      sumsUrl: `${base}/download/${tag}/SHA256SUMS`,
    });
  }
  candidates.push({
    tag: "latest",
    assetUrl: `${base}/latest/download/${asset}`,
    sumsUrl: `${base}/latest/download/SHA256SUMS`,
  });

  const { binDir, binPath, versionPath } = managedBinPaths(storageDir, platform);
  fs.mkdirSync(binDir, { recursive: true });
  const tmpPath = path.join(
    binDir,
    `.denim-lsp.tmp.${process.pid}.${Date.now()}.${Math.random().toString(16).slice(2)}`
  );
  const userAgent = `denim-vscode/${extensionVersion}`;

  let lastErr = null;
  for (const candidate of candidates) {
    try {
      if (onLog) {
        onLog(`[denim-lsp] downloading ${candidate.assetUrl}`);
      }
      const { bytes, sha256 } = await downloadFileTo(candidate.assetUrl, tmpPath, {
        userAgent,
        onProgress,
      });

      // Verify SHA256SUMS if present on the release; ignore 404 if not published.
      try {
        const sumsText = await fetchText(candidate.sumsUrl, { userAgent });
        const expected = parseSha256Sums(sumsText, asset);
        if (expected && expected !== sha256) {
          throw new Error(
            `SHA-256 mismatch for ${asset}: expected ${expected}, got ${sha256}`
          );
        }
        if (expected && onLog) {
          onLog(`[denim-lsp] verified SHA-256 (${sha256.slice(0, 12)}...)`);
        }
      } catch (sumErr) {
        if (sumErr && sumErr.message && sumErr.message.startsWith("SHA-256 mismatch")) {
          throw sumErr;
        }
        // SHA256SUMS optional if missing or unreachable separately.
      }

      if (platform !== "win32") {
        fs.chmodSync(tmpPath, 0o755);
      }
      fs.renameSync(tmpPath, binPath);
      fs.writeFileSync(versionPath, `${extensionVersion}\n`, "utf8");

      if (onLog) {
        onLog(`[denim-lsp] installed ${asset} (${bytes} bytes) to ${binPath}`);
      }
      return { path: binPath, asset, tag: candidate.tag, bytes, sha256 };
    } catch (err) {
      lastErr = err;
      try {
        if (fs.existsSync(tmpPath)) {
          fs.unlinkSync(tmpPath);
        }
      } catch {
        // Ignore temp file cleanup errors.
      }
      if (err && err.statusCode === 404) {
        if (onLog) {
          onLog(`[denim-lsp] not found at ${candidate.assetUrl}, trying fallback`);
        }
        continue;
      }
      throw err;
    }
  }

  throw lastErr || new Error(`Could not download ${asset} from ${base}.`);
}

module.exports = {
  DEFAULT_RELEASES_BASE_URL,
  platformAssetName,
  findLocalLspBin,
  managedBinPaths,
  getCachedLspBin,
  parseSha256Sums,
  downloadLspBinary,
};
