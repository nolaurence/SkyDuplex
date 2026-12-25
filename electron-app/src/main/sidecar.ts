import { ChildProcess, spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import type { SidecarHealth } from "../shared/protocol";

export type { SidecarHealth };

export class SidecarManager {
  private proc: ChildProcess | null = null;
  private readonly host = "127.0.0.1";
  private readonly port: number;
  private readonly repoRoot: string;
  private readonly isPackaged: boolean;
  private readonly userDataDir: string | null;
  private readonly allowedOrigins: string[];
  private stopping = false;
  private restartCount = 0;
  private lastError: string | null = null;
  private managed = false;
  private listeners = new Set<(health: SidecarHealth) => void>();

  constructor(options: {
    port?: number;
    repoRoot: string;
    allowedOrigins: string[];
    isPackaged?: boolean;
    userDataDir?: string;
  }) {
    this.port = options.port ?? 8790;
    this.repoRoot = options.repoRoot;
    this.allowedOrigins = options.allowedOrigins;
    this.isPackaged = Boolean(options.isPackaged);
    this.userDataDir = options.userDataDir ?? null;
  }

  get baseUrl(): string {
    return `http://${this.host}:${this.port}`;
  }

  get wsUrl(): string {
    return `ws://${this.host}:${this.port}/v1/sidecar`;
  }

  onStatusChange(cb: (health: SidecarHealth) => void): () => void {
    this.listeners.add(cb);
    return () => this.listeners.delete(cb);
  }

  private emitStatus(state: string, running: boolean): void {
    const snap: SidecarHealth = {
      running,
      managed: this.managed,
      url: this.baseUrl,
      pid: this.proc?.pid ?? null,
      state,
      lastError: this.lastError,
      restartCount: this.restartCount,
    };
    for (const cb of this.listeners) {
      try {
        cb(snap);
      } catch {
        // ignore listener failure
      }
    }
  }

  private hasSidecarDeps(pythonExe: string): boolean {
    try {
      const res = spawnSync(pythonExe, ["-c", "import uvicorn, starlette"], {
        stdio: "ignore",
        timeout: 4000,
        windowsHide: true,
      });
      return res.status === 0;
    } catch {
      return false;
    }
  }

  private resolveBundledPython(): string | null {
    const bundledCandidates =
      process.platform === "win32"
        ? [path.join(this.repoRoot, "python", "python.exe")]
        : [
            path.join(this.repoRoot, "python", "bin", "python3"),
            path.join(this.repoRoot, "python", "bin", "python"),
          ];
    for (const cand of bundledCandidates) {
      if (fs.existsSync(cand)) {
        return cand;
      }
    }
    return null;
  }

  private resolvePythonExecutable(): { executable: string; bundled: boolean } {
    const envPython = process.env.MINISKYDIVE_PYTHON || process.env.SKYDIVE_PYTHON;
    if (envPython && fs.existsSync(envPython)) {
      return { executable: envPython, bundled: false };
    }
    const bundledPy = this.resolveBundledPython();
    if (bundledPy) {
      return { executable: bundledPy, bundled: true };
    }
    const home = os.homedir();
    const candidates = Array.from(
      new Set(
        [
          path.join(this.repoRoot, ".venv", "Scripts", "python.exe"),
          path.join(this.repoRoot, ".venv", "bin", "python"),
          path.join(home, ".skyduplex", ".venv", "Scripts", "python.exe"),
          path.join(home, ".skyduplex", ".venv", "bin", "python"),
          path.join(home, "projects", "SkyDuplex", ".venv", "bin", "python"),
          process.env.CONDA_PREFIX ? path.join(process.env.CONDA_PREFIX, "python.exe") : "",
          process.env.CONDA_PREFIX ? path.join(process.env.CONDA_PREFIX, "bin", "python") : "",
          process.env.USERPROFILE
            ? path.join(process.env.USERPROFILE, "miniforge3", "envs", "py312", "python.exe")
            : "",
          process.env.USERPROFILE
            ? path.join(process.env.USERPROFILE, "miniconda3", "envs", "py312", "python.exe")
            : "",
          process.env.USERPROFILE
            ? path.join(process.env.USERPROFILE, "anaconda3", "envs", "py312", "python.exe")
            : "",
          ...(process.platform === "darwin"
            ? ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
            : []),
        ].filter(Boolean)
      )
    );

    const existing = candidates.filter((cand) => fs.existsSync(cand));
    for (const cand of existing) {
      if (this.hasSidecarDeps(cand)) {
        return { executable: cand, bundled: false };
      }
    }
    if (existing.length > 0) {
      return { executable: existing[0], bundled: false };
    }
    return {
      executable: process.platform === "win32" ? "python.exe" : "python3",
      bundled: false,
    };
  }

  async checkHealth(timeoutMs = 1500): Promise<boolean> {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
      const resp = await fetch(`${this.baseUrl}/health`, { signal: ctrl.signal });
      return resp.ok;
    } catch {
      return false;
    } finally {
      clearTimeout(timer);
    }
  }

  async start(): Promise<SidecarHealth> {
    this.stopping = false;
    this.lastError = null;

    // Attach to existing healthy sidecar if user launched it externally
    if (await this.checkHealth(800)) {
      this.managed = false;
      this.emitStatus("attached", true);
      return this.getStatus();
    }

    const { executable: pythonExe, bundled: isBundledPython } = this.resolvePythonExecutable();
    const configPath = path.join(this.repoRoot, "config.toml");
    const args = [
      ...(isBundledPython ? ["-s"] : []),
      "-m",
      "skydive_agent.cli",
      "serve",
      "--host",
      this.host,
      "--port",
      String(this.port),
    ];
    if (fs.existsSync(configPath)) {
      args.push("--config", configPath);
    }

    const backendSrc = path.join(this.repoRoot, "src");
    const existingPyPath = isBundledPython ? "" : process.env.PYTHONPATH || "";
    const pythonPath = fs.existsSync(backendSrc)
      ? existingPyPath
        ? `${backendSrc}${path.delimiter}${existingPyPath}`
        : backendSrc
      : existingPyPath;

    const home = os.homedir();
    const extraMacPath =
      process.platform === "darwin"
        ? `/opt/homebrew/bin:/usr/local/bin:${path.join(home, ".local", "bin")}`
        : "";
    const mergedPath = extraMacPath
      ? `${extraMacPath}:${process.env.PATH || "/usr/bin:/bin:/usr/sbin:/sbin"}`
      : process.env.PATH;

    const env: NodeJS.ProcessEnv = {
      ...process.env,
      ...(mergedPath ? { PATH: mergedPath } : {}),
      PYTHONUTF8: "1",
      PYTHONIOENCODING: "utf-8",
      ...(pythonPath ? { PYTHONPATH: pythonPath } : {}),
      ...(isBundledPython ? { PYTHONNOUSERSITE: "1" } : {}),
      ...(this.isPackaged ? { SKYDIVE_PACKAGED: "1" } : {}),
      SKYDIVE_ALLOWED_ORIGINS: this.allowedOrigins.join(","),
    };
    if (isBundledPython) {
      delete env.PYTHONHOME;
      delete env.CONDA_PREFIX;
      delete env.VIRTUAL_ENV;
    }

    let spawnCwd = this.repoRoot;
    if (this.isPackaged && this.userDataDir) {
      try {
        fs.mkdirSync(this.userDataDir, { recursive: true });
        spawnCwd = this.userDataDir;
      } catch {
        // fallback to repoRoot
      }
    }

    this.managed = true;
    this.emitStatus("starting", false);

    const child = spawn(pythonExe, args, {
      cwd: spawnCwd,
      env,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    });
    this.proc = child;

    child.stdout?.on("data", (buf: Buffer) => {
      const line = buf.toString("utf-8").trim();
      if (line) {
        console.log(`[Sidecar] ${line}`);
      }
    });
    child.stderr?.on("data", (buf: Buffer) => {
      const line = buf.toString("utf-8").trim();
      if (line) {
        console.error(`[Sidecar:err] ${line}`);
      }
    });

    child.on("exit", (code, signal) => {
      this.proc = null;
      if (this.stopping) {
        this.emitStatus("stopped", false);
        return;
      }
      this.lastError = `Python Sidecar 意外退出 (code=${code}, signal=${signal})`;
      this.emitStatus("crashed", false);
      if (this.restartCount < 5) {
        this.restartCount += 1;
        const delayMs = Math.min(8000, 1000 * this.restartCount);
        setTimeout(() => {
          if (!this.stopping) {
            void this.start();
          }
        }, delayMs);
      }
    });

    const deadline = Date.now() + 18000;
    while (Date.now() < deadline) {
      if (this.stopping || !this.proc) break;
      if (await this.checkHealth(800)) {
        this.restartCount = 0;
        this.emitStatus("running", true);
        return this.getStatus();
      }
      await new Promise((r) => setTimeout(r, 350));
    }

    if (!(await this.checkHealth(800))) {
      this.lastError = `等待 Python Sidecar 就绪超时 (${pythonExe})`;
      this.emitStatus("error", false);
    }
    return this.getStatus();
  }

  async restart(): Promise<SidecarHealth> {
    await this.stop();
    this.restartCount = 0;
    return this.start();
  }

  stopSync(): void {
    this.stopping = true;
    const child = this.proc;
    this.proc = null;
    const pid = child?.pid;
    if (pid) {
      if (process.platform === "win32") {
        try {
          spawnSync("taskkill", ["/F", "/T", "/PID", String(pid)], {
            stdio: "ignore",
            timeout: 4000,
            windowsHide: true,
          });
        } catch {
          // ignore
        }
      } else {
        try {
          child?.kill("SIGKILL");
        } catch {
          // ignore
        }
      }
    }
  }

  async stop(): Promise<void> {
    this.stopping = true;
    if (this.managed) {
      const ctrl = new AbortController();
      const t = setTimeout(() => ctrl.abort(), 2200);
      try {
        await fetch(`${this.baseUrl}/v1/shutdown`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ force: true }),
          signal: ctrl.signal,
        });
      } catch {
        // fallback to process-tree termination
      } finally {
        clearTimeout(t);
      }
    }
    const child = this.proc;
    this.proc = null;
    if (child && !child.killed) {
      const pid = child.pid;
      if (process.platform === "win32" && pid) {
        // Wait briefly for graceful `/v1/shutdown` exit, then force-kill the ENTIRE process tree
        // (`python.exe` + child `llama-omni-server.exe` / `llama-server.exe`) so zero VRAM leaks.
        await new Promise<void>((resolve) => {
          const timer = setTimeout(() => {
            try {
              spawnSync("taskkill", ["/F", "/T", "/PID", String(pid)], {
                stdio: "ignore",
                timeout: 4000,
                windowsHide: true,
              });
            } catch {
              // ignore
            }
            resolve();
          }, 1200);
          child.once("exit", () => {
            clearTimeout(timer);
            resolve();
          });
        });
      } else {
        try {
          child.kill("SIGTERM");
        } catch {
          // ignore
        }
        await new Promise<void>((resolve) => {
          const timer = setTimeout(() => {
            try {
              child.kill("SIGKILL");
            } catch {
              // ignore
            }
            resolve();
          }, 2500);
          child.once("exit", () => {
            clearTimeout(timer);
            resolve();
          });
        });
      }
    }
    this.emitStatus("stopped", false);
  }

  getStatus(): SidecarHealth {
    return {
      running: this.proc !== null || !this.managed,
      managed: this.managed,
      url: this.baseUrl,
      pid: this.proc?.pid ?? null,
      state: this.proc ? "running" : this.stopping ? "stopped" : "idle",
      lastError: this.lastError,
      restartCount: this.restartCount,
    };
  }
}
