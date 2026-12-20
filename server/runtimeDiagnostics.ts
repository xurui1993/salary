import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { StringDecoder } from "node:string_decoder";
import type { Readable } from "node:stream";

/**
 * Runtime crash diagnostics for the Node gateway.
 *
 * - Tees everything written to stdout/stderr (including the Python backend output that
 *   is forwarded through {@link pipeChildOutput}) into logs/server-YYYYMMDD.log with
 *   timestamps. Writes are synchronous so the last lines survive an abrupt exit.
 * - Records why the process exits: exit code, uncaughtException, unhandledRejection,
 *   SIGINT / SIGTERM / SIGHUP (console window closed) / SIGBREAK.
 * - Writes a memory heartbeat (Node RSS/heap + system memory) every 30 seconds.
 */

const MAX_LOG_BYTES = 20 * 1024 * 1024;
const MB = 1024 * 1024;

let logFd: number | null = null;
let logPath = "";
let logDay = "";
let logDir = "";
let installed = false;
const pendingLine = new Map<string, boolean>();

const pad = (n: number) => String(n).padStart(2, "0");
const dayStamp = (d = new Date()) => `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}`;
const timeStamp = (d = new Date()) =>
  `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;

function openLog(): void {
  const today = dayStamp();
  if (logFd !== null && today === logDay) {
    try {
      if (fs.fstatSync(logFd).size < MAX_LOG_BYTES) return;
    } catch {
      /* reopen below */
    }
  }
  if (logFd !== null) {
    try { fs.closeSync(logFd); } catch { /* ignore */ }
    logFd = null;
  }
  logDay = today;
  logPath = path.join(logDir, `server-${today}.log`);
  try {
    if (fs.existsSync(logPath) && fs.statSync(logPath).size >= MAX_LOG_BYTES) {
      fs.renameSync(logPath, `${logPath}.${Date.now()}.old`);
    }
  } catch { /* keep appending to the current file */ }
  try {
    logFd = fs.openSync(logPath, "a");
  } catch {
    logFd = null;
  }
}

/** Write text into the log file, prefixing each new line with a timestamp and source tag. */
function appendToLog(source: string, text: string): void {
  if (!text) return;
  try {
    openLog();
    if (logFd === null) return;
    const stamp = timeStamp();
    let atLineStart = !pendingLine.get(source);
    let out = "";
    for (const piece of text.split(/(\n)/)) {
      if (piece === "\n") {
        out += "\n";
        atLineStart = true;
        continue;
      }
      if (!piece) continue;
      if (atLineStart) out += `${stamp} [${source}] `;
      out += piece.replace(/\r$/, "");
      atLineStart = false;
    }
    pendingLine.set(source, !atLineStart);
    fs.writeSync(logFd, out);
  } catch {
    /* diagnostics must never break the server */
  }
}

export function diagLog(message: string): void {
  // Goes to the console (and therefore the tee'd log file) like any other output.
  process.stderr.write(`[diag] ${message}\n`);
}

function teeStream(stream: NodeJS.WriteStream, source: string): void {
  const original = stream.write.bind(stream) as (...args: any[]) => boolean;
  (stream as any).write = (chunk: any, encoding?: any, cb?: any) => {
    try {
      const text = typeof chunk === "string"
        ? chunk
        : Buffer.from(chunk).toString(typeof encoding === "string" ? (encoding as BufferEncoding) : "utf8");
      appendToLog(source, text);
    } catch { /* ignore */ }
    try {
      return original(chunk, encoding, cb);
    } catch {
      // Console may be gone (closed IDE terminal); the file log still has the line.
      if (typeof cb === "function") cb();
      else if (typeof encoding === "function") encoding();
      return true;
    }
  };
}

/** Forward a child process stream to our stdout/stderr (which are tee'd into the log). */
export function pipeChildOutput(stream: Readable | null | undefined, target: "stdout" | "stderr", tag: string): void {
  if (!stream) return;
  const decoder = new StringDecoder("utf8");
  let carry = "";
  const out = target === "stdout" ? process.stdout : process.stderr;
  const flush = (text: string, final = false) => {
    carry += text;
    const lines = carry.split("\n");
    carry = lines.pop() ?? "";
    if (final && carry) {
      lines.push(carry);
      carry = "";
    }
    for (const line of lines) out.write(`[${tag}] ${line.replace(/\r$/, "")}\n`);
  };
  stream.on("data", (chunk: Buffer) => flush(decoder.write(chunk)));
  stream.on("end", () => flush(decoder.end(), true));
  stream.on("error", () => { /* child died; exit is logged elsewhere */ });
}

export function memorySummary(): string {
  const m = process.memoryUsage();
  return [
    `node_rss=${Math.round(m.rss / MB)}MB`,
    `heap=${Math.round(m.heapUsed / MB)}/${Math.round(m.heapTotal / MB)}MB`,
    `external=${Math.round(m.external / MB)}MB`,
    `sys_free=${Math.round(os.freemem() / MB)}MB/${Math.round(os.totalmem() / MB)}MB`,
    `uptime=${Math.round(process.uptime())}s`,
  ].join(" ");
}

export interface RuntimeDiagnosticsOptions {
  logDir: string;
  heartbeatMs?: number;
}

export function installRuntimeDiagnostics(options: RuntimeDiagnosticsOptions): string {
  if (installed) return logPath;
  installed = true;
  logDir = options.logDir;
  fs.mkdirSync(logDir, { recursive: true });
  openLog();
  teeStream(process.stdout, "out");
  teeStream(process.stderr, "err");
  // A vanished console (closed IDE terminal) raises EPIPE on stdout/stderr; without a
  // listener that becomes an uncaught exception that kills the whole gateway.
  process.stdout.on("error", (err) => appendToLog("diag", `stdout error ignored: ${err.message}\n`));
  process.stderr.on("error", (err) => appendToLog("diag", `stderr error ignored: ${err.message}\n`));

  diagLog(
    `gateway start pid=${process.pid} ppid=${process.ppid} node=${process.version} ` +
      `argv=${JSON.stringify(process.argv.slice(1))} cwd=${process.cwd()} log=${logPath}`,
  );
  diagLog(`memory ${memorySummary()}`);

  process.on("exit", (code) => {
    diagLog(`gateway exit code=${code} ${memorySummary()}`);
  });

  const fatal = (kind: string, err: unknown) => {
    const detail = err instanceof Error ? err.stack || err.message : String(err);
    diagLog(`FATAL ${kind}: ${detail}`);
    diagLog(`memory at fatal ${memorySummary()}`);
    // Preserve Node's default behaviour (crash) so supervisors notice the failure.
    process.exit(1);
  };
  process.on("uncaughtException", (err) => fatal("uncaughtException", err));
  process.on("unhandledRejection", (reason) => fatal("unhandledRejection", reason));

  // SIGHUP = console window closed / IDE terminal killed (Windows force-kills ~10s later).
  // SIGBREAK = Ctrl+Break. Exit explicitly so the regular cleanup (Python child, lock) runs.
  for (const sig of ["SIGHUP", "SIGBREAK"] as const) {
    try {
      process.on(sig, () => {
        diagLog(`received ${sig} (console/terminal closed or broken); shutting down`);
        process.exit(128 + (sig === "SIGHUP" ? 1 : 21));
      });
    } catch { /* signal unsupported on this platform */ }
  }
  for (const sig of ["SIGINT", "SIGTERM"] as const) {
    // Logged first; existing handlers in server.ts perform the actual shutdown. If none are
    // registered yet, keep Node's default behaviour (terminate) instead of swallowing it.
    process.prependListener(sig, () => {
      diagLog(`received ${sig}; shutting down`);
      if (process.listenerCount(sig) <= 1) process.exit(sig === "SIGINT" ? 130 : 143);
    });
  }

  const heartbeatMs = options.heartbeatMs ?? Number(process.env.DIAG_HEARTBEAT_SECONDS || 30) * 1000;
  if (heartbeatMs > 0) {
    const timer = setInterval(() => diagLog(`heartbeat ${memorySummary()}`), heartbeatMs);
    timer.unref();
  }
  return logPath;
}
