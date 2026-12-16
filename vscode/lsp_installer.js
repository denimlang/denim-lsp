const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const https = require("https");
const os = require("os");
const path = require("path");

const DEFAULT_RELEASES_BASE_URL = "https://github.com/denimlang/denim-lsp/releases";
const DEFAULT_UPDATE_INTERVAL_MS = 24 * 60 * 60 * 1000;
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
    lastCheckPath: path.join(binDir, "last-check.txt"),
  };
}

function normalizeTagVersion(tag) {
  if (!tag) return "";
  return String(tag).trim().replace(/^[vV]/, "");
}

function parseSemver(v) {
  const clean = normalizeTagVersion(v);
  const match = clean.match(/^(\d+)\.(\d+)\.(\d+)(?:-(.+))?$/);
  if (!match) return null;
  return {
    major: parseInt(match[1], 10),
    minor: parseInt(match[2], 10),
    patch: parseInt(match[3], 10),
    pre: match[4] || "",
  };
}

function compareSemver(a, b) {
  const pa = parseSemver(a);
  const pb = parseSemver(b);
  if (!pa && !pb) return 0;
  if (!pa) return -1;
  if (!pb) return 1;
  if (pa.major !== pb.major) return pa.major > pb.major ? 1 : -1;
  if (pa.minor !== pb.minor) return pa.minor > pb.minor ? 1 : -1;
  if (pa.patch !== pb.patch) return pa.patch > pb.patch ? 1 : -1;
  if (!pa.pre && pb.pre) return 1;
  if (pa.pre && !pb.pre) return -1;
  if (pa.pre === pb.pre) return 0;
  return pa.pre > pb.pre ? 1 : -1;
}

function extractTagFromUrl(urlStr) {
  if (!urlStr) return null;
  const tagMatch = urlStr.match(/\/releases\/(?:tag|download)\/([^/?#]+)/);
  return tagMatch ? decodeURIComponent(tagMatch[1]) : null;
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
        onResponse(res, resolve, reject, urlStr);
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

function resolveLatestReleaseTag({
  releasesBaseUrl = DEFAULT_RELEASES_BASE_URL,
  userAgent = "denim-vscode",
  redirectsLeft = MAX_REDIRECTS,
} = {}) {
  const base = releasesBaseUrl.replace(/\/+$/, "");
  const startUrl = `${base}/latest`;

  function step(urlStr, left) {
    return new Promise((resolve, reject) => {
      let parsed;
      try {
        parsed = new URL(urlStr);
      } catch (err) {
        reject(new Error(`Invalid URL "${urlStr}": ${err.message}`));
        return;
      }

      const transport = parsed.protocol === "http:" ? http : https;
      const req = transport.request(
        parsed,
        {
          method: "HEAD",
          headers: {
            "User-Agent": userAgent,
          },
          timeout: REQUEST_TIMEOUT_MS,
        },
        (res) => {
          const status = res.statusCode || 0;
          res.resume();
          if (status >= 300 && status < 400 && res.headers.location) {
            const nextUrl = new URL(res.headers.location, parsed).toString();
            const tag = extractTagFromUrl(nextUrl);
            if (tag) {
              resolve({ tag, version: normalizeTagVersion(tag) });
              return;
            }
            if (left > 0) {
              step(nextUrl, left - 1).then(resolve, reject);
              return;
            }
          }
          const finalTag = extractTagFromUrl(urlStr);
          if (finalTag) {
            resolve({ tag: finalTag, version: normalizeTagVersion(finalTag) });
            return;
          }
          resolve(null);
        }
      );

      req.on("timeout", () => {
        req.destroy(new Error(`Request timed out after ${REQUEST_TIMEOUT_MS}ms`));
      });
      req.on("error", reject);
      req.end();
    });
  }

  return step(startUrl, redirectsLeft);
}

function shouldCheckForUpdate(
  storageDir,
  {
    nowMs = Date.now(),
    intervalMs = DEFAULT_UPDATE_INTERVAL_MS,
    platform = process.platform,
  } = {}
) {
  if (!storageDir) return false;
  const { lastCheckPath } = managedBinPaths(storageDir, platform);
  try {
    const raw = fs.readFileSync(lastCheckPath, "utf8").trim();
    const lastMs = parseInt(raw, 10);
    if (!Number.isFinite(lastMs) || lastMs <= 0) return true;
    return nowMs - lastMs >= intervalMs;
  } catch {
    return true;
  }
}

function recordUpdateCheck(
  storageDir,
  { nowMs = Date.now(), platform = process.platform } = {}
) {
  if (!storageDir) return;
  const { binDir, lastCheckPath } = managedBinPaths(storageDir, platform);
  try {
    fs.mkdirSync(binDir, { recursive: true });
    fs.writeFileSync(lastCheckPath, `${Math.floor(nowMs)}\n`, "utf8");
  } catch {
    // Non-fatal: ignore write errors for timestamp bookkeeping.
  }
}

function downloadFileTo(urlStr, destPath, { userAgent, onProgress } = {}) {
  return httpGetBufferOrStream(urlStr, {
    userAgent,
    onResponse(res, resolve, reject, finalUrl) {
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
        resolve({ bytes: downloadedBytes, sha256: hash.digest("hex"), finalUrl });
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
      const { bytes, sha256, finalUrl } = await downloadFileTo(candidate.assetUrl, tmpPath, {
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
      const redirectedTag = extractTagFromUrl(finalUrl);
      const installedVersion =
        candidate.tag === "latest" && redirectedTag
          ? normalizeTagVersion(redirectedTag)
          : normalizeTagVersion(extensionVersion);
      fs.writeFileSync(versionPath, `${installedVersion}\n`, "utf8");
      recordUpdateCheck(storageDir, { platform });

      if (onLog) {
        onLog(`[denim-lsp] installed ${asset} (${bytes} bytes) to ${binPath}`);
      }
      return {
        path: binPath,
        asset,
        tag: redirectedTag || candidate.tag,
        version: installedVersion,
        bytes,
        sha256,
      };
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

async function checkAndUpdateLspBinary({
  storageDir,
  extensionVersion = "0.0.0",
  releasesBaseUrl = DEFAULT_RELEASES_BASE_URL,
  platform = process.platform,
  arch = process.arch,
  intervalMs = DEFAULT_UPDATE_INTERVAL_MS,
  nowMs = Date.now(),
  force = false,
  onLog,
}) {
  if (!storageDir) {
    return { status: "skipped-no-storage" };
  }
  const cached = getCachedLspBin(storageDir, platform);
  if (!cached) {
    return { status: "skipped-no-cache" };
  }
  if (!force && !shouldCheckForUpdate(storageDir, { nowMs, intervalMs, platform })) {
    return { status: "skipped-recent" };
  }

  recordUpdateCheck(storageDir, { nowMs, platform });

  const userAgent = `denim-vscode/${extensionVersion}`;
  let latest;
  try {
    latest = await resolveLatestReleaseTag({ releasesBaseUrl, userAgent });
  } catch (err) {
    if (onLog) {
      onLog(`[denim-lsp] background update check failed: ${err.message}`);
    }
    return { status: "error", error: err };
  }

  if (!latest || !latest.version) {
    return { status: "unknown" };
  }

  const currentVersion = normalizeTagVersion(cached.version || extensionVersion);
  if (compareSemver(latest.version, currentVersion) <= 0) {
    if (onLog) {
      onLog(`[denim-lsp] up-to-date (${currentVersion}, latest ${latest.version})`);
    }
    return {
      status: "up-to-date",
      currentVersion,
      latestVersion: latest.version,
    };
  }

  if (onLog) {
    onLog(
      `[denim-lsp] newer release available (${currentVersion} -> ${latest.version}); updating in background`
    );
  }

  try {
    const res = await downloadLspBinary({
      storageDir,
      extensionVersion: latest.version,
      releasesBaseUrl,
      platform,
      arch,
      onLog,
    });
    return {
      status: "updated",
      previousVersion: currentVersion,
      latestVersion: latest.version,
      path: res.path,
      tag: res.tag,
      sha256: res.sha256,
    };
  } catch (err) {
    if (onLog) {
      onLog(`[denim-lsp] background update download failed: ${err.message}`);
    }
    return { status: "error", error: err };
  }
}

module.exports = {
  DEFAULT_RELEASES_BASE_URL,
  DEFAULT_UPDATE_INTERVAL_MS,
  platformAssetName,
  findLocalLspBin,
  managedBinPaths,
  getCachedLspBin,
  normalizeTagVersion,
  compareSemver,
  parseSha256Sums,
  resolveLatestReleaseTag,
  shouldCheckForUpdate,
  recordUpdateCheck,
  downloadLspBinary,
  checkAndUpdateLspBinary,
};
