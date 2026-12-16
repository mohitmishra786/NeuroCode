import { execFile, spawn } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import * as fs from "node:fs";
import * as http from "node:http";
import * as net from "node:net";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const EXT_DIR = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(EXT_DIR, "..", "..");
const BACKEND_DIR = path.join(REPO_ROOT, "backend");
const PYTHON_BIN = path.join(BACKEND_DIR, ".venv", "bin", "python");
const UVICORN_BIN = path.join(BACKEND_DIR, ".venv", "bin", "uvicorn");
const VSCODE_BIN =
  process.env.VSCODE_EXECUTABLE_PATH ||
  "/Applications/Visual Studio Code.app/Contents/MacOS/Code";

function runCmd(cmd, args, opts = {}) {
  return new Promise((resolve, reject) => {
    execFile(cmd, args, { maxBuffer: 20 * 1024 * 1024, ...opts }, (err, stdout, stderr) => {
      if (err) {
        err.stdout = stdout;
        err.stderr = stderr;
        reject(err);
        return;
      }
      resolve({ stdout, stderr });
    });
  });
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, "127.0.0.1", () => {
      const addr = srv.address();
      srv.close(() => {
        if (addr && typeof addr === "object") {
          resolve(addr.port);
        } else {
          reject(new Error("Could not allocate free port"));
        }
      });
    });
    srv.on("error", reject);
  });
}

function sha256File(filePath) {
  return createHash("sha256").update(fs.readFileSync(filePath)).digest("hex");
}

function writeFixtures(baseDir) {
  const projA = path.join(baseDir, "proj-a");
  const projB = path.join(baseDir, "proj-b");
  fs.mkdirSync(path.join(projA, "pkg"), { recursive: true });
  fs.mkdirSync(path.join(projA, "tests"), { recursive: true });
  fs.mkdirSync(path.join(projB, "pkg"), { recursive: true });
  fs.mkdirSync(path.join(projB, "tests"), { recursive: true });

  fs.writeFileSync(path.join(projA, "core.py"), "def compute(val: int) -> int:\n    return val + 1\n");
  fs.writeFileSync(path.join(projA, "pkg", "__init__.py"), "");
  fs.writeFileSync(
    path.join(projA, "pkg", "service.py"),
    [
      '"""Service 🚀 module."""',
      "from core import compute",
      "",
      "class Processor:",
      "    def café(self, amount: int) -> int:",
      '        tag = "🚀"',
      "        return compute(amount)",
      "",
    ].join("\n")
  );
  fs.writeFileSync(
    path.join(projA, "tests", "__init__.py"),
    ""
  );
  fs.writeFileSync(
    path.join(projA, "tests", "test_flow.py"),
    [
      "from pkg.service import Processor",
      "",
      "def test_processor_flow():",
      "    return Processor.café(Processor(), 2)",
      "",
    ].join("\n")
  );

  // Depth-1 incoming on core.compute:
  //   1 (aa_extra_caller.py::temporary_caller CALLS) + 1 (aa_extra_caller.py IMPORTS)
  // + 1 (pkg/service.py::Processor::café CALLS) + 1 (pkg/service.py IMPORTS)
  // + 119 (callers_batch.py: caller_000..caller_117 + caller_124 CALLS) + 1 (callers_batch.py IMPORTS)
  // + 1 (depth-2 tests/test_flow.py::test_processor_flow) = 125 total incoming.
  fs.writeFileSync(
    path.join(projA, "aa_extra_caller.py"),
    "from core import compute\n\ndef temporary_caller():\n    return compute(999)\n"
  );
  const batchLines = ["from core import compute", ""];
  for (let i = 0; i < 117; i += 1) {
    batchLines.push(`def caller_${String(i).padStart(3, "0")}():`, `    return compute(${i})`);
  }
  batchLines.push("def caller_124():", "    return compute(124)");
  fs.writeFileSync(path.join(projA, "callers_batch.py"), batchLines.join("\n") + "\n");

  // Second project with identical relative path pkg/service.py
  fs.writeFileSync(path.join(projB, "pkg", "__init__.py"), "");
  fs.writeFileSync(
    path.join(projB, "pkg", "service.py"),
    "def run_b() -> int:\n    return 202\n"
  );
  fs.writeFileSync(path.join(projB, "tests", "__init__.py"), "");
  fs.writeFileSync(
    path.join(projB, "tests", "test_b.py"),
    "from pkg.service import run_b\n\ndef test_run_b():\n    assert run_b() == 202\n"
  );

  const untouchedFiles = [
    path.join(projA, "core.py"),
    path.join(projA, "tests", "test_flow.py"),
    path.join(projA, "callers_batch.py"),
    path.join(projB, "pkg", "service.py"),
    path.join(projB, "tests", "test_b.py"),
  ];
  const untouchedHashes = {};
  for (const f of untouchedFiles) {
    untouchedHashes[f] = sha256File(f);
  }
  return { projA, projB, untouchedHashes };
}

async function waitForHealth(apiUrl, timeoutMs = 45000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const resp = await fetch(`${apiUrl}/health`);
      if (resp.ok) {
        const body = await resp.json();
        if (body.neo4j === "connected") {
          return;
        }
      }
    } catch {
      // retry until ready
    }
    await new Promise((r) => setTimeout(r, 300));
  }
  throw new Error(`Backend at ${apiUrl} did not become healthy in ${timeoutMs}ms`);
}

async function startBackend(env, port) {
  const child = spawn(
    UVICORN_BIN,
    ["api.main:app", "--host", "127.0.0.1", "--port", String(port)],
    { cwd: BACKEND_DIR, env, stdio: ["ignore", "pipe", "pipe"] }
  );
  const logs = [];
  child.stdout.on("data", (d) => logs.push(d.toString("utf8")));
  child.stderr.on("data", (d) => logs.push(d.toString("utf8")));
  try {
    await waitForHealth(`http://127.0.0.1:${port}`);
    return { child, logs };
  } catch (err) {
    child.kill("SIGKILL");
    throw new Error(`${err.message}\nBackend logs:\n${logs.join("")}`);
  }
}

async function stopChild(child) {
  if (!child || child.exitCode !== null) {
    return;
  }
  child.kill("SIGTERM");
  await new Promise((resolve) => {
    const t = setTimeout(() => {
      if (child.exitCode === null) {
        child.kill("SIGKILL");
      }
      resolve();
    }, 5000);
    child.once("exit", () => {
      clearTimeout(t);
      resolve();
    });
  });
}

async function waitForNeo4j(uri, password, containerName, timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  let lastError = "unknown";
  while (Date.now() < deadline) {
    try {
      await runCmd(
        PYTHON_BIN,
        [
          "-c",
          [
            "import asyncio, sys",
            `sys.path.insert(0, ${JSON.stringify(BACKEND_DIR)})`,
            "from graph_db.neo4j_client import Neo4jClient",
            "from utils.config import get_settings",
            "async def main():",
            "    s = get_settings()",
            `    s.neo4j.uri = ${JSON.stringify(uri)}`,
            '    s.neo4j.user = "neo4j"',
            `    s.neo4j.password = ${JSON.stringify(password)}`,
            "    c = Neo4jClient()",
            "    ok = await c.connect(timeout=3.0)",
            "    if ok:",
            "        await c.initialize_schema()",
            "        await c.close()",
            "    sys.exit(0 if ok else 1)",
            "asyncio.run(main())",
          ].join("\n"),
        ],
        {
          cwd: BACKEND_DIR,
          env: {
            ...process.env,
            NEO4J_URI: uri,
            NEO4J_USER: "neo4j",
            NEO4J_PASSWORD: password,
          },
        }
      );
      return;
    } catch (err) {
      lastError = err?.stderr || err?.stdout || err?.message || String(err);
      await new Promise((r) => setTimeout(r, 750));
    }
  }
  let logs = "";
  try {
    const res = await runCmd("docker", ["logs", "--tail", "40", containerName]);
    logs = res.stdout + res.stderr;
  } catch {
    // ignore
  }
  throw new Error(
    `Disposable Neo4j at ${uri} failed to become ready in ${timeoutMs}ms.\nLast error: ${lastError}\nContainer logs:\n${logs}`
  );
}

async function main() {
  if (!fs.existsSync(VSCODE_BIN)) {
    throw new Error(`VS Code binary not found at ${VSCODE_BIN}`);
  }

  const runId = randomUUID().slice(0, 8);
  // Keep user-data-dir short on macOS so VS Code's 1.15-main.sock stays under the 103-char IPC limit.
  const baseTmp = fs.existsSync("/tmp") ? "/tmp" : os.tmpdir();
  const workDir = fs.mkdtempSync(path.join(baseTmp, `nc-${runId}-`));
  const containerName = `neurocode-vscode-it-${runId}`;
  const neo4jPassword = "test-password-neo4j";

  let backendHandle = null;
  let controlServer = null;
  let containerStarted = false;

  try {
    const apiPort = await getFreePort();
    const controlPort = await getFreePort();

    const apiUrl = `http://127.0.0.1:${apiPort}`;

    await runCmd("docker", [
      "run",
      "-d",
      "--rm",
      "--name",
      containerName,
      "--memory",
      "2g",
      "-e",
      `NEO4J_AUTH=neo4j/${neo4jPassword}`,
      "-p",
      "127.0.0.1::7687",
      "neo4j:5.26-community",
    ]);
    containerStarted = true;
    const containerPortRes = await runCmd("docker", ["port", containerName, "7687/tcp"]);
    const portMatch = containerPortRes.stdout.trim().match(/:(\d+)$/);
    if (!portMatch) {
      throw new Error(`Failed to resolve mapped Neo4j port from: ${containerPortRes.stdout}`);
    }
    const neo4jUri = `bolt://127.0.0.1:${portMatch[1]}`;
    await waitForNeo4j(neo4jUri, neo4jPassword, containerName);

    const fixturesDir = path.join(workDir, "fixtures");
    const { projA, projB, untouchedHashes } = writeFixtures(fixturesDir);

    const backendEnv = {
      ...process.env,
      NEO4J_URI: neo4jUri,
      NEO4J_USER: "neo4j",
      NEO4J_PASSWORD: neo4jPassword,
      API_ALLOWED_PARSE_PATHS: fixturesDir,
      WATCHER_ENABLED: "true",
      WATCHER_DEBOUNCE_DELAY_MS: "100",
    };

    backendHandle = await startBackend(backendEnv, apiPort);

    // Index both projects via real REST API
    for (const [pPath, pKey] of [
      [projA, "proj-a"],
      [projB, "proj-b"],
    ]) {
      const resp = await fetch(`${apiUrl}/graph/parse`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: pPath, project: pKey }),
      });
      if (!resp.ok) {
        throw new Error(`Failed to parse ${pKey}: ${resp.status} ${await resp.text()}`);
      }
    }

    // Small loopback control server allowing the Mocha host test to trigger a real backend restart
    controlServer = http.createServer(async (req, res) => {
      if (req.method === "POST" && req.url === "/restart-backend") {
        try {
          await stopChild(backendHandle?.child);
          backendHandle = await startBackend(backendEnv, apiPort);
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "restarted" }));
        } catch (err) {
          console.error("Test backend restart failed", err);
          res.writeHead(500, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "restart_failed" }));
        }
        return;
      }
      res.writeHead(404);
      res.end();
    });
    await new Promise((resolve) => controlServer.listen(controlPort, "127.0.0.1", resolve));

    const userDataDir = path.join(workDir, "user-data");
    const extensionsDir = path.join(workDir, "extensions");
    fs.mkdirSync(path.join(userDataDir, "User"), { recursive: true });
    fs.mkdirSync(extensionsDir, { recursive: true });

    fs.writeFileSync(
      path.join(userDataDir, "User", "settings.json"),
      JSON.stringify(
        {
          "neurocode.apiBaseUrl": apiUrl,
          "neurocode.defaultDepth": 3,
          "neurocode.pageSize": 100,
          "security.workspace.trust.enabled": false,
          "telemetry.telemetryLevel": "off",
        },
        null,
        2
      )
    );

    const workspaceFile = path.join(workDir, "host.code-workspace");
    fs.writeFileSync(
      workspaceFile,
      JSON.stringify({
        folders: [
          { name: "proj-a", path: projA },
          { name: "proj-b", path: projB },
        ],
      })
    );

    const hostConfigPath = path.join(workDir, "host-config.json");
    fs.writeFileSync(
      hostConfigPath,
      JSON.stringify({
        apiBaseUrl: apiUrl,
        controlUrl: `http://127.0.0.1:${controlPort}`,
        projARoot: projA,
        projBRoot: projB,
        untouchedHashes,
      })
    );

    const testRunnerPath = path.join(EXT_DIR, "out-host-tests", "index.js");
    const hostProc = spawn(
      VSCODE_BIN,
      [
        workspaceFile,
        "--user-data-dir",
        userDataDir,
        "--extensions-dir",
        extensionsDir,
        "--disable-extensions",
        "--skip-release-notes",
        "--skip-welcome",
        "--disable-telemetry",
        `--extensionDevelopmentPath=${EXT_DIR}`,
        `--extensionTestsPath=${testRunnerPath}`,
      ],
      {
        env: {
          ...process.env,
          NEUROCODE_HOST_CONFIG: hostConfigPath,
        },
        stdio: ["ignore", "pipe", "pipe"],
      }
    );

    const hostLogs = [];
    hostProc.stdout.on("data", (d) => hostLogs.push(d.toString("utf8")));
    hostProc.stderr.on("data", (d) => hostLogs.push(d.toString("utf8")));

    const exitCode = await new Promise((resolve) => {
      const timer = setTimeout(() => {
        hostProc.kill("SIGKILL");
        resolve(124);
      }, 120000);
      hostProc.once("exit", (code) => {
        clearTimeout(timer);
        resolve(code ?? 1);
      });
    });

    process.stdout.write(hostLogs.join(""));
    if (exitCode !== 0) {
      throw new Error(`Extension Development Host tests failed with exit code ${exitCode}`);
    }
    console.log("EXTENSION DEVELOPMENT HOST SUITE: ALL CHECKS PASSED");
  } finally {
    if (controlServer) {
      await new Promise((resolve) => controlServer.close(() => resolve()));
    }
    await stopChild(backendHandle?.child);
    if (containerStarted) {
      try {
        await runCmd("docker", ["rm", "-f", containerName]);
      } catch {
        // ignore cleanup error if already removed
      }
    }
    fs.rmSync(workDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
