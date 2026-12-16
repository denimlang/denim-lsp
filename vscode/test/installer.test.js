const assert = require("assert");
const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");
const {
  platformAssetName,
  findLocalLspBin,
  getCachedLspBin,
  compareSemver,
  parseSha256Sums,
  resolveLatestReleaseTag,
  shouldCheckForUpdate,
  downloadLspBinary,
  checkAndUpdateLspBinary,
} = require("../lsp_installer");

function startMockServer(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler);
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve({
        server,
        baseUrl: `http://127.0.0.1:${addr.port}/releases`,
      });
    });
  });
}

async function main() {
  // 1. Platform asset naming.
  assert.strictEqual(platformAssetName("darwin", "arm64"), "denim-lsp-darwin-arm64");
  assert.strictEqual(platformAssetName("darwin", "x64"), "denim-lsp-darwin-x64");
  assert.strictEqual(platformAssetName("linux", "x64"), "denim-lsp-linux-x64");
  assert.strictEqual(platformAssetName("win32", "x64"), "denim-lsp-win32-x64.exe");
  assert.strictEqual(platformAssetName("freebsd", "x64"), null);

  // 2. Semver & SHA256SUMS parsing.
  assert.strictEqual(compareSemver("0.3.8", "0.3.7"), 1);
  assert.strictEqual(compareSemver("v0.3.8", "0.3.8"), 0);
  assert.strictEqual(compareSemver("0.3.7", "0.3.8"), -1);
  assert.strictEqual(compareSemver("0.4.0", "0.3.99"), 1);
  assert.strictEqual(compareSemver("0.4.0", "0.4.0-rc1"), 1);

  const sampleSha = "a".repeat(64);
  assert.strictEqual(
    parseSha256Sums(`${sampleSha}  denim-lsp-darwin-arm64\n`, "denim-lsp-darwin-arm64"),
    sampleSha
  );
  assert.strictEqual(
    parseSha256Sums(`${sampleSha} *dist/denim-lsp-darwin-arm64\n`, "denim-lsp-darwin-arm64"),
    sampleSha
  );
  assert.strictEqual(
    parseSha256Sums(`${sampleSha}  other-file\n`, "denim-lsp-darwin-arm64"),
    null
  );

  // 3. findLocalLspBin precedence and null when absent.
  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "denim_installer_test_"));
  try {
    const fakeExt = path.join(tmpRoot, "ext");
    const fakeHome = path.join(tmpRoot, "home");
    const fakePathDir = path.join(tmpRoot, "bin");
    fs.mkdirSync(fakeExt, { recursive: true });
    fs.mkdirSync(path.join(fakeHome, ".local", "bin"), { recursive: true });
    fs.mkdirSync(fakePathDir, { recursive: true });

    assert.strictEqual(
      findLocalLspBin("", fakeExt, { envPath: fakePathDir, homeDir: fakeHome }),
      null
    );

    const pathBin = path.join(fakePathDir, "denim-lsp");
    fs.writeFileSync(pathBin, "#!/bin/sh\n");
    fs.chmodSync(pathBin, 0o755);
    assert.deepStrictEqual(
      findLocalLspBin("", fakeExt, { envPath: fakePathDir, homeDir: fakeHome }),
      { path: pathBin, source: "path" }
    );

    const localBin = path.join(fakeHome, ".local", "bin", "denim-lsp");
    fs.writeFileSync(localBin, "#!/bin/sh\n");
    fs.chmodSync(localBin, 0o755);
    assert.deepStrictEqual(
      findLocalLspBin("", fakeExt, { envPath: fakePathDir, homeDir: fakeHome }),
      { path: localBin, source: "local-bin" }
    );

    assert.deepStrictEqual(
      findLocalLspBin("/custom/denim-lsp", fakeExt, {
        envPath: fakePathDir,
        homeDir: fakeHome,
      }),
      { path: "/custom/denim-lsp", source: "config" }
    );

    // 4. Redirect + SHA256 verification + versioned cache + 24h auto-updater.
    const payload = Buffer.from("#!/bin/sh\necho denim-lsp-ok\n");
    const payloadSha = crypto.createHash("sha256").update(payload).digest("hex");
    const payloadNew = Buffer.from("#!/bin/sh\necho denim-lsp-v0.3.9\n");
    const payloadNewSha = crypto.createHash("sha256").update(payloadNew).digest("hex");
    let latestHeadHits = 0;

    const { server, baseUrl } = await startMockServer((req, res) => {
      if (req.url === "/releases/latest") {
        latestHeadHits += 1;
        res.writeHead(302, { Location: "/releases/tag/v0.3.9" });
        res.end();
        return;
      }
      if (req.url === "/releases/download/v0.2.1/denim-lsp-darwin-arm64") {
        res.writeHead(302, { Location: "/cdn/denim-lsp-darwin-arm64" });
        res.end();
        return;
      }
      if (req.url === "/cdn/denim-lsp-darwin-arm64") {
        res.writeHead(200, { "Content-Length": String(payload.length) });
        res.end(payload);
        return;
      }
      if (req.url === "/releases/download/v0.2.1/SHA256SUMS") {
        res.writeHead(200);
        res.end(`${payloadSha}  denim-lsp-darwin-arm64\n`);
        return;
      }
      if (req.url === "/releases/download/v0.3.9/denim-lsp-darwin-arm64") {
        res.writeHead(200, { "Content-Length": String(payloadNew.length) });
        res.end(payloadNew);
        return;
      }
      if (req.url === "/releases/download/v0.3.9/SHA256SUMS") {
        res.writeHead(200);
        res.end(`${payloadNewSha}  denim-lsp-darwin-arm64\n`);
        return;
      }
      if (req.url === "/releases/latest/download/denim-lsp-linux-x64") {
        res.writeHead(200, { "Content-Length": String(payload.length) });
        res.end(payload);
        return;
      }
      if (req.url === "/releases/download/v0.9.9/denim-lsp-darwin-x64") {
        res.writeHead(200, { "Content-Length": String(payload.length) });
        res.end(payload);
        return;
      }
      if (req.url === "/releases/download/v0.9.9/SHA256SUMS") {
        res.writeHead(200);
        res.end(`${"0".repeat(64)}  denim-lsp-darwin-x64\n`);
        return;
      }
      res.writeHead(404);
      res.end("not found");
    });

    try {
      const storage1 = path.join(tmpRoot, "storage1");
      let progressSeen = false;
      const res1 = await downloadLspBinary({
        storageDir: storage1,
        extensionVersion: "0.2.1",
        releasesBaseUrl: baseUrl,
        platform: "darwin",
        arch: "arm64",
        onProgress(dl, total) {
          if (dl === payload.length && total === payload.length) {
            progressSeen = true;
          }
        },
      });
      assert.strictEqual(progressSeen, true);
      assert.strictEqual(res1.tag, "v0.2.1");
      assert.strictEqual(res1.sha256, payloadSha);
      assert.deepStrictEqual(fs.readFileSync(res1.path), payload);
      const cached = getCachedLspBin(storage1, "darwin");
      assert.deepStrictEqual(cached, { path: res1.path, version: "0.2.1" });

      // 5. Fallback to latest when version tag 404s.
      const storage2 = path.join(tmpRoot, "storage2");
      const res2 = await downloadLspBinary({
        storageDir: storage2,
        extensionVersion: "0.2.2",
        releasesBaseUrl: baseUrl,
        platform: "linux",
        arch: "x64",
      });
      assert.strictEqual(res2.tag, "latest");
      assert.deepStrictEqual(fs.readFileSync(res2.path), payload);

      // 6. Reject SHA-256 mismatch and clean up temp file.
      const storage3 = path.join(tmpRoot, "storage3");
      await assert.rejects(
        () =>
          downloadLspBinary({
            storageDir: storage3,
            extensionVersion: "0.9.9",
            releasesBaseUrl: baseUrl,
            platform: "darwin",
            arch: "x64",
          }),
        /SHA-256 mismatch/
      );
      assert.strictEqual(getCachedLspBin(storage3, "darwin"), null);
      const leftover = fs.readdirSync(path.join(storage3, "bin"));
      assert.deepStrictEqual(leftover, []);

      // 7. Resolve latest release tag via redirect without hitting GitHub API.
      const latest = await resolveLatestReleaseTag({ releasesBaseUrl: baseUrl });
      assert.deepStrictEqual(latest, { tag: "v0.3.9", version: "0.3.9" });

      // 8. 24h background auto-update: throttled right after install, updates after 24h,
      //    then stays up-to-date after another 24h.
      const t0 = Date.now();
      assert.strictEqual(shouldCheckForUpdate(storage1, { nowMs: t0, platform: "darwin" }), false);
      const skipped = await checkAndUpdateLspBinary({
        storageDir: storage1,
        extensionVersion: "0.2.1",
        releasesBaseUrl: baseUrl,
        platform: "darwin",
        arch: "arm64",
        nowMs: t0 + 1000,
      });
      assert.strictEqual(skipped.status, "skipped-recent");

      const dayMs = 24 * 60 * 60 * 1000;
      const t1 = t0 + dayMs + 5000;
      assert.strictEqual(shouldCheckForUpdate(storage1, { nowMs: t1, platform: "darwin" }), true);
      const updated = await checkAndUpdateLspBinary({
        storageDir: storage1,
        extensionVersion: "0.2.1",
        releasesBaseUrl: baseUrl,
        platform: "darwin",
        arch: "arm64",
        nowMs: t1,
      });
      assert.strictEqual(updated.status, "updated");
      assert.strictEqual(updated.previousVersion, "0.2.1");
      assert.strictEqual(updated.latestVersion, "0.3.9");
      assert.strictEqual(updated.sha256, payloadNewSha);
      assert.deepStrictEqual(fs.readFileSync(updated.path), payloadNew);
      assert.deepStrictEqual(getCachedLspBin(storage1, "darwin"), {
        path: updated.path,
        version: "0.3.9",
      });

      // Another 24h later with the same latest tag -> up-to-date, no re-download.
      const hitsBefore = latestHeadHits;
      const upToDate = await checkAndUpdateLspBinary({
        storageDir: storage1,
        extensionVersion: "0.2.1",
        releasesBaseUrl: baseUrl,
        platform: "darwin",
        arch: "arm64",
        nowMs: t1 + dayMs + 5000,
      });
      assert.strictEqual(upToDate.status, "up-to-date");
      assert.strictEqual(upToDate.currentVersion, "0.3.9");
      assert.strictEqual(latestHeadHits, hitsBefore + 1);
    } finally {
      server.close();
    }
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }

  console.log("installer.test.js: ok");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
