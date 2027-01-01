#!/usr/bin/env node
/**
 * edinet-pipeline 提供層 API (workers/serving_api.js) のローカル検証ハーネス。
 *
 * Node.js 22/24 の組み込みモジュールのみ (node:http, node:sqlite 等) で動作し、
 * workers/serving_api.js を改変せずそのまま読み込んで 127.0.0.1 の一時ポートで
 * 待ち受ける。D1 バインディング env.DB は使い捨て SQLite ファイルで模擬する。
 *
 * 既定の起動モードは実データモード。公開 Hugging Face データセット
 * Yoshi-Dai/financial-lakehouse-v2 の実 Gold/マスタ (10 ファイル) を
 * tokenless HTTPS で取得 (キャッシュ可) し、helpers/prepare_real_db.py が
 * pipeline.serving_sync と同じスキーマ・インデックスで serving.sqlite を
 * 作る。serve はその実 DB をそのまま読み取り専用で使う。
 * 従来の架空 4 社シードは --synthetic を明示したときだけ使う。
 *
 * サブコマンド:
 *   launch   --run-id ID [--state-dir DIR] [--artifacts-dir DIR] [--port 0]
 *            [--real-data | --synthetic] [--cache-dir DIR] [--input-dir DIR]
 *            [--python BIN]
 *   doctor   --run-id ID [--state-dir DIR]
 *   capture  --run-id ID --name NAME --path /v1/... [--method GET]
 *            [--header "Key: Value"]... [--state-dir DIR] [--artifacts-dir DIR]
 *   cleanup  --run-id ID [--state-dir DIR]
 *   serve    (launch が内部的に起動するプロセス用)
 */
import { spawn, spawnSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import {
  closeSync,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  readdirSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { fileURLToPath, pathToFileURL } from "node:url";

const SCRIPT_PATH = fileURLToPath(import.meta.url);
const SCRIPT_DIR = path.dirname(SCRIPT_PATH);
const REPO_ROOT = path.resolve(SCRIPT_DIR, "../../../..");
const WORKER_SRC = path.join(REPO_ROOT, "workers", "serving_api.js");
const SNAPSHOT_DATE = "2026-11-20";
const GOLD_GENERATED_AT = "2026-11-20T00:00:00+00:00";
const SYNCED_AT = "2026-11-20T00:05:00+00:00";
const TABLE_ORDER = [
  "companies",
  "securities",
  "gold_annual",
  "gold_annual_latest",
  "gold_quarterly",
  "gold_dividends",
  "relationships",
  "events",
];

function parseArgs(argv) {
  const command = argv[0];
  const flags = { headers: [] };
  for (let i = 1; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--header") {
      flags.headers.push(argv[++i]);
    } else if (["--real-data", "--synthetic", "--help"].includes(arg)) {
      flags[arg.slice(2)] = true;
    } else if (arg.startsWith("--")) {
      const key = arg.slice(2);
      const next = argv[i + 1];
      if (next !== undefined && !next.startsWith("--")) {
        flags[key] = next;
        i += 1;
      } else {
        flags[key] = true;
      }
    } else {
      throw new Error(`想定外の引数: ${arg}`);
    }
  }
  return { command, flags };
}

function defaultStateDir(runId) {
  return path.join(os.tmpdir(), `edinet-pipeline-verify-${runId}`);
}

function defaultArtifactsDir(runId) {
  const base = process.env.EDINET_VERIFY_ARTIFACTS_DIR
    || path.join(
      process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state"),
      "edinet-pipeline-verify",
      "artifacts",
    );
  return path.join(base, runId);
}

function defaultCacheDir() {
  const base = process.env.EDINET_VERIFY_CACHE_DIR
    || path.join(
      process.env.XDG_CACHE_HOME || path.join(os.homedir(), ".cache"),
      "edinet-pipeline-verify",
    );
  return path.join(base, "hf-inputs");
}

function findPython(flags) {
  const candidates = [];
  if (flags.python) candidates.push(String(flags.python));
  if (process.env.EDINET_VERIFY_PYTHON) {
    candidates.push(process.env.EDINET_VERIFY_PYTHON);
  }
  candidates.push(path.join(os.tmpdir(), "edinet-verify-venv", "bin", "python"));
  candidates.push("/tmp/edinet-verify-venv/bin/python");
  candidates.push(path.join(REPO_ROOT, ".venv", "bin", "python"));
  candidates.push("python3");
  const seen = new Set();
  for (const candidate of candidates) {
    if (!candidate || seen.has(candidate)) continue;
    seen.add(candidate);
    if (candidate.includes(path.sep) && !existsSync(candidate)) continue;
    const probe = spawnSync(
      candidate,
      ["-c", "import pyarrow, lxml"],
      { encoding: "utf8" },
    );
    if (probe.status === 0) return candidate;
  }
  throw new Error(
    "実データモード用の Python (pyarrow/lxml 入り venv) が見つかりません。"
      + " python3 -m venv \"${TMPDIR:-/tmp}/edinet-verify-venv\" と "
      + "pip install -r requirements.txt を実行するか、"
      + " --python または EDINET_VERIFY_PYTHON で指定してください",
  );
}

function prepareRealDb(flags, stateDir) {
  const pythonBin = findPython(flags);
  const script = path.join(SCRIPT_DIR, "prepare_real_db.py");
  const args = [script, "--state-dir", stateDir];
  if (flags["input-dir"]) {
    args.push("--input-dir", path.resolve(flags["input-dir"]));
  }
  if (flags["cache-dir"]) {
    args.push("--cache-dir", path.resolve(flags["cache-dir"]));
  } else if (!flags["input-dir"] && process.env.EDINET_VERIFY_CACHE_DIR) {
    args.push("--cache-dir", path.resolve(defaultCacheDir()));
  }
  const res = spawnSync(pythonBin, args, {
    encoding: "utf8",
    env: { ...process.env, PYTHONDONTWRITEBYTECODE: "1" },
    timeout: 900000,
    maxBuffer: 16 * 1024 * 1024,
  });
  if (res.error) {
    throw new Error(`prepare_real_db.py の起動に失敗: ${res.error.message}`);
  }
  if (res.status !== 0) {
    throw new Error(
      `prepare_real_db.py が失敗しました (status=${res.status}):\n`
        + `${res.stderr || ""}\n${res.stdout || ""}`,
    );
  }
  let summary = null;
  const lines = (res.stdout || "").trim().split("\n").filter(Boolean);
  if (lines.length) {
    try {
      summary = JSON.parse(lines[lines.length - 1]);
    } catch {
      summary = null;
    }
  }
  const cacheDir = summary?.cache_dir
    || (flags["input-dir"]
      ? path.resolve(flags["input-dir"])
      : path.resolve(flags["cache-dir"] || defaultCacheDir()));
  return { python: pythonBin, cache_dir: cacheDir };
}

function sameCounts(a, b) {
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  const keysA = Object.keys(a);
  const keysB = Object.keys(b);
  if (keysA.length !== keysB.length) return false;
  for (const key of keysA) {
    if (!Object.prototype.hasOwnProperty.call(b, key)) return false;
    if (Number(a[key]) !== Number(b[key])) return false;
  }
  return true;
}

function requireRunId(flags) {
  const runId = flags["run-id"];
  if (!runId || typeof runId !== "string" || !/^[A-Za-z0-9._-]+$/.test(runId)) {
    throw new Error("--run-id は英数字と . _ - のみで指定してください");
  }
  return runId;
}

function sha256File(filePath) {
  const hash = createHash("sha256");
  hash.update(readFileSync(filePath));
  return hash.digest("hex");
}

function createSchemaAndSeed(dbPath) {
  const db = new DatabaseSync(dbPath);
  db.exec("PRAGMA journal_mode = WAL;");
  db.exec(`
    CREATE TABLE "serving_meta" (
      "key" TEXT PRIMARY KEY,
      "value" TEXT
    );
    CREATE TABLE "companies" (
      "internal_id" INTEGER PRIMARY KEY,
      "edinet_code" TEXT,
      "name" TEXT,
      "status" TEXT,
      "primary_securities_code" TEXT,
      "security_kind" TEXT
    );
    CREATE INDEX "idx_companies_edinet_code" ON "companies" ("edinet_code");

    CREATE TABLE "securities" (
      "internal_id" INTEGER,
      "securities_code" TEXT,
      "security_kind" TEXT,
      "is_primary" INTEGER,
      PRIMARY KEY ("internal_id", "securities_code")
    );
    CREATE INDEX "idx_securities_code" ON "securities" ("securities_code");

    CREATE TABLE "gold_annual" (
      "internal_id" INTEGER,
      "edinet_code" TEXT,
      "period_start" TEXT,
      "period_end" TEXT,
      "period_months" INTEGER,
      "is_irregular" INTEGER,
      "accounting_standard" TEXT,
      "net_sales" REAL,
      "operating_income" REAL,
      "ordinary_income" REAL,
      "net_income" REAL,
      "eps" REAL,
      "bps" REAL,
      "roe" REAL,
      "net_sales_cagr5" REAL,
      "operating_margin" REAL,
      "equity_ratio" REAL,
      "total_assets" REAL,
      "net_assets" REAL,
      "operating_cf" REAL,
      "capex_acquisition" REAL,
      "free_cf" REAL,
      "dividend_per_share" REAL,
      "dividend_increase_years" INTEGER,
      "shares_outstanding" REAL,
      "shares_average" REAL,
      "source_doc_id" TEXT,
      PRIMARY KEY ("internal_id", "period_start", "period_end")
    );

    CREATE TABLE "gold_annual_latest" (
      "internal_id" INTEGER,
      "edinet_code" TEXT,
      "period_start" TEXT,
      "period_end" TEXT,
      "period_months" INTEGER,
      "is_irregular" INTEGER,
      "accounting_standard" TEXT,
      "net_sales" REAL,
      "operating_income" REAL,
      "ordinary_income" REAL,
      "net_income" REAL,
      "eps" REAL,
      "bps" REAL,
      "roe" REAL,
      "net_sales_cagr5" REAL,
      "operating_margin" REAL,
      "equity_ratio" REAL,
      "total_assets" REAL,
      "net_assets" REAL,
      "operating_cf" REAL,
      "capex_acquisition" REAL,
      "free_cf" REAL,
      "dividend_per_share" REAL,
      "dividend_increase_years" INTEGER,
      "shares_outstanding" REAL,
      "shares_average" REAL,
      "source_doc_id" TEXT,
      PRIMARY KEY ("internal_id", "period_start", "period_end")
    );

    CREATE TABLE "gold_quarterly" (
      "internal_id" INTEGER,
      "edinet_code" TEXT,
      "period_start" TEXT,
      "period_end" TEXT,
      "doc_type" TEXT,
      "net_sales" REAL,
      "operating_income" REAL,
      PRIMARY KEY ("internal_id", "period_start", "period_end", "doc_type")
    );

    CREATE TABLE "gold_dividends" (
      "internal_id" INTEGER,
      "edinet_code" TEXT,
      "period_start" TEXT,
      "period_end" TEXT,
      "securities_code" TEXT,
      "term_kind" TEXT,
      "amount_per_share" REAL,
      PRIMARY KEY ("internal_id", "period_start", "period_end", "securities_code", "term_kind")
    );

    CREATE TABLE "events" (
      "event_id" TEXT PRIMARY KEY,
      "internal_id" INTEGER,
      "edinet_code" TEXT,
      "event_kind" TEXT,
      "disclosed_at" TEXT,
      "related_internal_id" INTEGER
    );
    CREATE INDEX "idx_events_company" ON "events" ("internal_id", "disclosed_at");
    CREATE INDEX "idx_events_related" ON "events" ("related_internal_id");

    CREATE TABLE "relationships" (
      "parent_internal_id" INTEGER,
      "parent_edinet_code" TEXT,
      "subsidiary_internal_id" INTEGER,
      "subsidiary_edinet_code" TEXT,
      "relation_kind" TEXT,
      PRIMARY KEY ("parent_edinet_code", "subsidiary_edinet_code", "relation_kind")
    );
    CREATE INDEX "idx_relationships_parent" ON "relationships" ("parent_internal_id");
    CREATE INDEX "idx_relationships_subsidiary" ON "relationships" ("subsidiary_internal_id");
  `);

  const companies = [
    [1, "E00001", "株式会社アルファ", "active", "11110", "普通株式"],
    [2, "E00002", "株式会社ベータ", "active", "22220", "普通株式"],
    [3, "E00003", "株式会社ガンマ", "absent", null, null],
    [4, "E00004", "株式会社テスト100%_x\\y", "active", "44440", "普通株式"],
  ];
  const insertCompany = db.prepare(
    'INSERT INTO "companies" VALUES (?, ?, ?, ?, ?, ?)',
  );
  for (const row of companies) insertCompany.run(...row);

  const insertSec = db.prepare(
    'INSERT INTO "securities" VALUES (?, ?, ?, ?)',
  );
  insertSec.run(1, "11110", "普通株式", 1);
  insertSec.run(1, "11111", "優先株式", 0);
  insertSec.run(2, "22220", "普通株式", 1);
  insertSec.run(4, "44440", "普通株式", 1);

  const annualRows = [
    [
      1, "E00001", "2023-04-01", "2024-03-31", 12, 0, "JP",
      1000.0, 120.0, 125.0, 80.0, 80.0, 900.0, 11.5, 0.08, 0.12, 0.55,
      2000.0, 1100.0, 150.0, 40.0, 110.0, 30.0, 3, 1000000.0, 995000.0, "S100A001",
    ],
    [
      1, "E00001", "2024-04-01", "2025-03-31", 12, 0, "JP",
      1200.0, 180.0, 185.0, 120.0, 120.0, 1000.0, 15.2, 0.10, 0.15, 0.60,
      2400.0, 1440.0, 220.0, 50.0, 170.0, 40.0, 4, 1000000.0, 998000.0, "S100A002",
    ],
    [
      2, "E00002", "2024-04-01", "2025-03-31", 12, 0, "IFRS",
      800.0, 64.0, 60.0, 40.0, 40.0, 500.0, 8.4, 0.05, 0.08, 0.45,
      1500.0, 675.0, 90.0, 30.0, 60.0, 20.0, 1, 1000000.0, 1000000.0, "S100B001",
    ],
    [
      4, "E00004", "2024-04-01", "2025-03-31", 12, 0, "JP",
      500.0, 110.0, 112.0, 75.0, 75.0, 400.0, null, null, 0.22, 0.70,
      900.0, 630.0, 100.0, 10.0, 90.0, 15.0, 0, 1000000.0, 1000000.0, "S100D001",
    ],
  ];
  const insertAnnual = db.prepare(
    `INSERT INTO "gold_annual" VALUES (${annualRows[0].map(() => "?").join(", ")})`,
  );
  const insertLatest = db.prepare(
    `INSERT INTO "gold_annual_latest" VALUES (${annualRows[0].map(() => "?").join(", ")})`,
  );
  for (const row of annualRows) insertAnnual.run(...row);
  for (const row of [annualRows[1], annualRows[2], annualRows[3]]) {
    insertLatest.run(...row);
  }

  db.prepare('INSERT INTO "gold_quarterly" VALUES (?, ?, ?, ?, ?, ?, ?)').run(
    1, "E00001", "2024-04-01", "2024-06-30", "140", 300.0, 45.0,
  );
  db.prepare('INSERT INTO "gold_dividends" VALUES (?, ?, ?, ?, ?, ?, ?)').run(
    1, "E00001", "2024-04-01", "2025-03-31", "11110", "annual", 40.0,
  );
  const insertEvent = db.prepare(
    'INSERT INTO "events" VALUES (?, ?, ?, ?, ?, ?)',
  );
  insertEvent.run(
    "ev1", 1, "E00001", "representative_change", "2025-05-15T06:00:00+00:00", null,
  );
  insertEvent.run(
    "ev2", 1, "E00001", "tob", "2025-07-01T09:00:00+00:00", 2,
  );
  insertEvent.run(
    "ev3", 2, "E00002", "representative_change", "2025-06-01T00:00:00+00:00", null,
  );
  db.prepare('INSERT INTO "relationships" VALUES (?, ?, ?, ?, ?)').run(
    1, "E00001", 2, "E00002", "large_holding",
  );

  const counts = {};
  for (const table of TABLE_ORDER) {
    counts[table] = db.prepare(`SELECT COUNT(*) AS n FROM "${table}"`).get().n;
  }

  const insertMeta = db.prepare(
    'INSERT INTO "serving_meta" ("key", "value") VALUES (?, ?)',
  );
  insertMeta.run("snapshot_date", SNAPSHOT_DATE);
  insertMeta.run("gold_generated_at", GOLD_GENERATED_AT);
  insertMeta.run("synced_at", SYNCED_AT);
  insertMeta.run("table_counts", JSON.stringify(counts));
  db.close();
  return counts;
}

function makeD1Adapter(dbPath) {
  const db = new DatabaseSync(dbPath, { readOnly: true });
  return {
    db,
    prepare(sql) {
      let bound = [];
      const stmt = {
        bind(...args) {
          bound = args;
          return stmt;
        },
        async all() {
          const rows = db.prepare(sql).all(...bound).map((r) => ({ ...r }));
          return { results: rows };
        },
        async first() {
          const row = db.prepare(sql).get(...bound);
          return row ? { ...row } : null;
        },
      };
      return stmt;
    },
  };
}

function readDbMetadata(dbPath) {
  const db = new DatabaseSync(dbPath, { readOnly: true });
  try {
    const meta = {};
    for (const row of db.prepare('SELECT "key", "value" FROM "serving_meta"').all()) {
      meta[row.key] = row.value;
    }
    const counts = {};
    for (const table of TABLE_ORDER) {
      counts[table] = db.prepare(`SELECT COUNT(*) AS n FROM "${table}"`).get().n;
    }
    return { meta, counts };
  } finally {
    db.close();
  }
}

function readDbTableCounts(dbPath) {
  return readDbMetadata(dbPath).counts;
}

function isPidAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

function verifyProcessOwnership(pid, stateDir) {
  const cmdlinePath = `/proc/${pid}/cmdline`;
  if (!existsSync(cmdlinePath)) return false;
  const cmdline = readFileSync(cmdlinePath, "utf8").replaceAll("\0", " ");
  return cmdline.includes(SCRIPT_PATH) && cmdline.includes(stateDir);
}

async function cmdServe(flags) {
  const runId = requireRunId(flags);
  const stateDir = path.resolve(flags["state-dir"] || defaultStateDir(runId));
  const artifactsDir = path.resolve(
    flags["artifacts-dir"] || defaultArtifactsDir(runId),
  );
  const requestedPort = Number(flags.port ?? 0);
  const nonce = flags.nonce || randomUUID();
  const dbPath = path.join(stateDir, "serving.sqlite");
  const workerCopyPath = path.join(stateDir, "serving_api_loaded.mjs");

  mkdirSync(stateDir, { recursive: true });
  const workerSha = sha256File(WORKER_SRC);
  writeFileSync(workerCopyPath, readFileSync(WORKER_SRC));
  const worker = (await import(pathToFileURL(workerCopyPath).href)).default;
  const dataMode = flags.synthetic ? "synthetic" : "real";
  let expectedCounts;
  let snapshotDate;
  let goldGeneratedAt;
  let syncedAt;
  let cacheDir = null;
  if (dataMode === "synthetic") {
    expectedCounts = createSchemaAndSeed(dbPath);
    snapshotDate = SNAPSHOT_DATE;
    goldGeneratedAt = GOLD_GENERATED_AT;
    syncedAt = SYNCED_AT;
  } else {
    if (!existsSync(dbPath)) {
      throw new Error(
        `実データ DB がありません: ${dbPath} (先に launch か prepare_real_db.py を実行してください)`,
      );
    }
    const { meta, counts } = readDbMetadata(dbPath);
    expectedCounts = counts;
    snapshotDate = meta.snapshot_date ?? null;
    goldGeneratedAt = meta.gold_generated_at ?? null;
    syncedAt = meta.synced_at ?? null;
    if (!snapshotDate) {
      throw new Error(
        `実データ DB の serving_meta に snapshot_date がありません: ${dbPath}`,
      );
    }
    cacheDir = path.resolve(flags["cache-dir"] || defaultCacheDir());
  }
  const d1 = makeD1Adapter(dbPath);

  const server = http.createServer(async (req, res) => {
    try {
      const address = server.address();
      const url = `http://127.0.0.1:${address.port}${req.url || "/"}`;
      const headers = new Headers();
      for (const [k, v] of Object.entries(req.headers)) {
        if (Array.isArray(v)) {
          for (const item of v) headers.append(k, item);
        } else if (v !== undefined) {
          headers.set(k, v);
        }
      }
      const chunks = [];
      if (req.method !== "GET" && req.method !== "HEAD" && req.method !== "OPTIONS") {
        for await (const chunk of req) chunks.push(chunk);
      }
      const init = { method: req.method, headers };
      if (chunks.length) init.body = Buffer.concat(chunks);
      const response = await worker.fetch(new Request(url, init), { DB: d1 });
      const body = Buffer.from(await response.arrayBuffer());
      const outHeaders = {};
      response.headers.forEach((v, k) => {
        outHeaders[k] = v;
      });
      res.writeHead(response.status, outHeaders);
      res.end(body);
    } catch (err) {
      res.writeHead(500, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ error: String(err?.message || err) }));
    }
  });

  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(requestedPort, "127.0.0.1", resolve);
  });
  const port = server.address().port;
  const state = {
    run_id: runId,
    nonce,
    pid: process.pid,
    host: "127.0.0.1",
    port,
    url: `http://127.0.0.1:${port}`,
    state_dir: stateDir,
    db_path: dbPath,
    artifacts_dir: artifactsDir,
    worker_src: WORKER_SRC,
    worker_sha256: workerSha,
    data_mode: dataMode,
    snapshot_date: snapshotDate,
    gold_generated_at: goldGeneratedAt,
    synced_at: syncedAt,
    expected_tables: expectedCounts,
    cache_dir: cacheDir,
    input_dir: flags["input-dir"] ? path.resolve(flags["input-dir"]) : null,
    started_at: new Date().toISOString(),
  };
  writeFileSync(path.join(stateDir, "state.json"), JSON.stringify(state, null, 2));

  const shutdown = () => {
    server.close(() => {
      try {
        d1.db.close();
      } catch {
        // already closed
      }
      process.exit(0);
    });
    setTimeout(() => process.exit(0), 2000).unref();
  };
  process.on("SIGTERM", shutdown);
  process.on("SIGINT", shutdown);
}

async function waitForReady(statePath, timeoutMs = 10000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (existsSync(statePath)) {
      const state = JSON.parse(readFileSync(statePath, "utf8"));
      try {
        const resp = await fetch(`${state.url}/v1/meta`);
        if (resp.status === 200) {
          const body = await resp.json();
          if (
            body.snapshot_date === state.snapshot_date
            && sameCounts(body.tables, state.expected_tables)
          ) {
            return state;
          }
        }
      } catch {
        // server still starting
      }
    }
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error(`起動確認がタイムアウトしました (${timeoutMs}ms): ${statePath}`);
}

async function cmdLaunch(flags) {
  const runId = requireRunId(flags);
  if (flags.synthetic && flags["real-data"]) {
    throw new Error("--real-data と --synthetic は同時に指定できません");
  }
  const synthetic = Boolean(flags.synthetic);
  const stateDir = path.resolve(flags["state-dir"] || defaultStateDir(runId));
  const artifactsDir = path.resolve(
    flags["artifacts-dir"] || defaultArtifactsDir(runId),
  );
  const port = String(flags.port ?? 0);
  const statePath = path.join(stateDir, "state.json");
  if (existsSync(statePath)) {
    throw new Error(
      `既存の state.json があります (${statePath})。先に cleanup を実行するか別の --run-id を指定してください`,
    );
  }
  mkdirSync(stateDir, { recursive: true });
  mkdirSync(artifactsDir, { recursive: true });
  let prepared = null;
  if (!synthetic) {
    prepared = prepareRealDb(flags, stateDir);
  }
  const logPath = path.join(stateDir, "server.log");
  const logFd = openSync(logPath, "a");
  const nonce = randomUUID();
  const childArgs = [
    SCRIPT_PATH,
    "serve",
    "--run-id", runId,
    "--state-dir", stateDir,
    "--artifacts-dir", artifactsDir,
    "--port", port,
    "--nonce", nonce,
  ];
  if (synthetic) {
    childArgs.push("--synthetic");
  } else {
    childArgs.push("--cache-dir", prepared.cache_dir);
    if (flags["input-dir"]) {
      childArgs.push("--input-dir", path.resolve(flags["input-dir"]));
    }
  }
  const child = spawn(
    process.execPath,
    childArgs,
    {
      detached: true,
      stdio: ["ignore", logFd, logFd],
    },
  );
  child.unref();
  closeSync(logFd);

  const state = await waitForReady(statePath);
  console.log(JSON.stringify({
    status: "ready",
    ...state,
    ...(prepared ? { python: prepared.python } : {}),
  }, null, 2));
}

async function cmdDoctor(flags) {
  const runId = requireRunId(flags);
  const stateDir = path.resolve(flags["state-dir"] || defaultStateDir(runId));
  const statePath = path.join(stateDir, "state.json");
  const checks = [];
  const fail = (name, detail) => {
    checks.push({ name, ok: false, detail });
    console.log(JSON.stringify({ status: "unhealthy", checks }, null, 2));
    process.exitCode = 1;
  };

  if (!existsSync(statePath)) {
    fail("state_file", `missing: ${statePath}`);
    return;
  }
  const state = JSON.parse(readFileSync(statePath, "utf8"));
  checks.push({ name: "state_file", ok: true, detail: statePath });

  if (!isPidAlive(state.pid)) {
    fail("pid_alive", `pid ${state.pid} is not running`);
    return;
  }
  checks.push({ name: "pid_alive", ok: true, detail: state.pid });

  if (!verifyProcessOwnership(state.pid, stateDir)) {
    fail("process_ownership", `pid ${state.pid} does not match ${SCRIPT_PATH} and ${stateDir}`);
    return;
  }
  checks.push({ name: "process_ownership", ok: true, detail: state.pid });

  const currentWorkerSha = sha256File(WORKER_SRC);
  if (currentWorkerSha !== state.worker_sha256) {
    fail(
      "worker_sha256",
      `stale instance: running=${state.worker_sha256} disk=${currentWorkerSha}`,
    );
    return;
  }
  checks.push({ name: "worker_sha256", ok: true, detail: currentWorkerSha });

  if (!existsSync(state.db_path)) {
    fail("sqlite_db", `missing: ${state.db_path}`);
    return;
  }
  const dbCounts = readDbTableCounts(state.db_path);
  checks.push({
    name: "sqlite_db",
    ok: true,
    detail: { path: state.db_path, tables: dbCounts },
  });

  const resp = await fetch(`${state.url}/v1/meta`);
  if (resp.status !== 200) {
    fail("http_meta", `status=${resp.status}`);
    return;
  }
  const cors = resp.headers.get("access-control-allow-origin");
  const body = await resp.json();
  const countsMatch = sameCounts(body.tables, dbCounts)
    && sameCounts(body.tables, state.expected_tables);
  if (body.snapshot_date !== state.snapshot_date || !countsMatch || cors !== "*") {
    fail(
      "meta_payload",
      JSON.stringify({ snapshot_date: body.snapshot_date, tables: body.tables, dbCounts, cors }),
    );
    return;
  }
  checks.push({
    name: "http_meta",
    ok: true,
    detail: { url: state.url, snapshot_date: body.snapshot_date, cors, tables: body.tables },
  });
  console.log(JSON.stringify({
    status: "healthy",
    run_id: runId,
    url: state.url,
    data_mode: state.data_mode || "synthetic",
    checks,
  }, null, 2));
}

async function cmdCapture(flags) {
  const runId = requireRunId(flags);
  const stateDir = path.resolve(flags["state-dir"] || defaultStateDir(runId));
  const statePath = path.join(stateDir, "state.json");
  if (!existsSync(statePath)) {
    throw new Error(`state.json がありません: ${statePath}`);
  }
  const state = JSON.parse(readFileSync(statePath, "utf8"));
  const artifactsDir = path.resolve(flags["artifacts-dir"] || state.artifacts_dir);
  const name = flags.name;
  const reqPath = flags.path;
  const method = (flags.method || "GET").toUpperCase();
  if (!name || !/^[A-Za-z0-9._-]+$/.test(name)) {
    throw new Error("--name は英数字と . _ - のみで指定してください");
  }
  if (!reqPath || !reqPath.startsWith("/")) {
    throw new Error("--path は / から始まるパスで指定してください");
  }
  const reqHeaders = {};
  for (const h of flags.headers) {
    const idx = h.indexOf(":");
    if (idx === -1) throw new Error(`不正な --header: ${h}`);
    reqHeaders[h.slice(0, idx).trim()] = h.slice(idx + 1).trim();
  }
  const targetUrl = `${state.url}${reqPath}`;
  const resp = await fetch(targetUrl, { method, headers: reqHeaders });
  const rawBody = await resp.text();
  let parsedBody = null;
  try {
    parsedBody = rawBody ? JSON.parse(rawBody) : null;
  } catch {
    parsedBody = rawBody;
  }
  const respHeaders = {};
  resp.headers.forEach((v, k) => {
    respHeaders[k] = v;
  });
  const evidence = {
    run_id: runId,
    captured_at: new Date().toISOString(),
    data_mode: state.data_mode || "synthetic",
    worker_sha256: state.worker_sha256,
    request: { method, url: targetUrl, path: reqPath, headers: reqHeaders },
    response: { status: resp.status, headers: respHeaders, body: parsedBody },
  };
  mkdirSync(artifactsDir, { recursive: true });
  const outPath = path.join(artifactsDir, `${name}.json`);
  writeFileSync(outPath, JSON.stringify(evidence, null, 2));
  console.log(JSON.stringify({
    artifact: outPath,
    status: resp.status,
    cors: respHeaders["access-control-allow-origin"] || null,
    snapshot_date: parsedBody && typeof parsedBody === "object" ? parsedBody.snapshot_date ?? null : null,
  }, null, 2));
}

async function cmdCleanup(flags) {
  const runId = requireRunId(flags);
  const stateDir = path.resolve(flags["state-dir"] || defaultStateDir(runId));
  const statePath = path.join(stateDir, "state.json");
  let artifactsDir = path.resolve(flags["artifacts-dir"] || defaultArtifactsDir(runId));
  let cacheDir = null;
  let dataMode = null;
  let killedPid = null;
  let signalUsed = null;
  let skippedReason = null;

  if (existsSync(statePath)) {
    const state = JSON.parse(readFileSync(statePath, "utf8"));
    artifactsDir = state.artifacts_dir || artifactsDir;
    cacheDir = state.cache_dir || null;
    dataMode = state.data_mode || null;
    const pid = state.pid;
    if (typeof pid === "number" && isPidAlive(pid)) {
      if (verifyProcessOwnership(pid, stateDir)) {
        process.kill(pid, "SIGTERM");
        signalUsed = "SIGTERM";
        const deadline = Date.now() + 5000;
        while (Date.now() < deadline && isPidAlive(pid)) {
          await new Promise((r) => setTimeout(r, 100));
        }
        if (isPidAlive(pid) && verifyProcessOwnership(pid, stateDir)) {
          process.kill(pid, "SIGKILL");
          signalUsed = "SIGKILL";
          const killDeadline = Date.now() + 2000;
          while (Date.now() < killDeadline && isPidAlive(pid)) {
            await new Promise((r) => setTimeout(r, 100));
          }
        }
        killedPid = pid;
      } else {
        skippedReason = `pid ${pid} ownership mismatch; refused to kill`;
      }
    }
  }

  const stateRemoved = existsSync(stateDir);
  if (stateRemoved) {
    rmSync(stateDir, { recursive: true, force: true });
  }
  const survivingArtifacts = existsSync(artifactsDir)
    ? readdirSync(artifactsDir).sort()
    : [];
  console.log(JSON.stringify({
    status: "cleaned",
    run_id: runId,
    data_mode: dataMode,
    killed_pid: killedPid,
    signal: signalUsed,
    skipped_reason: skippedReason,
    state_dir_removed: stateRemoved ? stateDir : null,
    cache_dir_preserved: cacheDir && existsSync(cacheDir) ? cacheDir : null,
    artifacts_dir_preserved: artifactsDir,
    surviving_artifacts: survivingArtifacts,
  }, null, 2));
}

async function main() {
  const { command, flags } = parseArgs(process.argv.slice(2));
  if (command === "launch") return cmdLaunch(flags);
  if (command === "serve") return cmdServe(flags);
  if (command === "doctor") return cmdDoctor(flags);
  if (command === "capture") return cmdCapture(flags);
  if (command === "cleanup") return cmdCleanup(flags);
  throw new Error(
    "使い方: serving_harness.mjs <launch|doctor|capture|cleanup> --run-id <ID> ..."
    + " (launch は既定で実データ、合成シードは --synthetic)",
  );
}

main().catch((err) => {
  console.error(err?.stack || String(err));
  process.exit(1);
});
