import { spawn, spawnSync } from "node:child_process";
import type { RelaunchAsAdminResult, WindowsElevationStatus } from "../shared/protocol";

export interface WindowsElevationPlan {
  filePath: string;
  argumentList: string[];
  workingDirectory: string;
  powershellCommand: string;
}

export interface BuildElevationPlanOptions {
  isPackaged: boolean;
  execPath: string;
  argv: string[];
  cwd: string;
}

export interface SyncCommandResult {
  status: number | null;
  error?: Error;
}

export type SyncCommandRunner = (command: string, args: string[]) => SyncCommandResult;
export type AsyncCommandRunner = (command: string, args: string[]) => Promise<{ code: number | null; stderr: string }>;

/**
 * Escapes a string for PowerShell single-quoted literals (`'` -> `''`).
 * Single-quoted strings in PowerShell perform zero variable expansion or subexpression evaluation,
 * preventing command injection from arbitrary paths or CLI arguments.
 */
export function escapePowerShellSingleQuoted(value: string): string {
  return value.replace(/'/g, "''");
}

/**
 * Quotes an individual argument according to Win32 `CommandLineToArgvW` rules.
 * Needed because Windows PowerShell 5.1 joins `Start-Process -ArgumentList @(...)`
 * with spaces without quoting arguments that contain spaces or double quotes.
 */
export function quoteWindowsCommandArg(arg: string): string {
  if (arg.length === 0) return '""';
  if (!/[\s"]/.test(arg)) return arg;
  let out = '"';
  let backslashes = 0;
  for (let i = 0; i < arg.length; i += 1) {
    const ch = arg[i];
    if (ch === "\\") {
      backslashes += 1;
    } else if (ch === '"') {
      out += "\\".repeat(backslashes * 2 + 1) + '"';
      backslashes = 0;
    } else {
      if (backslashes > 0) {
        out += "\\".repeat(backslashes);
        backslashes = 0;
      }
      out += ch;
    }
  }
  if (backslashes > 0) {
    out += "\\".repeat(backslashes * 2);
  }
  out += '"';
  return out;
}

export function buildWindowsElevationPlan(options: BuildElevationPlanOptions): WindowsElevationPlan {
  const filePath = options.execPath;
  const rawArgs = options.argv.slice(1).filter((arg) => typeof arg === "string" && arg.length > 0);
  const argumentList = !options.isPackaged && rawArgs.length === 0 ? [options.cwd] : rawArgs;
  const workingDirectory = options.cwd;

  const parts = [
    `Start-Process`,
    `-FilePath '${escapePowerShellSingleQuoted(filePath)}'`,
    `-WorkingDirectory '${escapePowerShellSingleQuoted(workingDirectory)}'`,
    `-Verb RunAs`,
  ];

  if (argumentList.length > 0) {
    const escapedArgs = argumentList
      .map((a) => `'${escapePowerShellSingleQuoted(quoteWindowsCommandArg(a))}'`)
      .join(", ");
    parts.splice(2, 0, `-ArgumentList @(${escapedArgs})`);
  }

  return {
    filePath,
    argumentList,
    workingDirectory,
    powershellCommand: parts.join(" "),
  };
}

function defaultSyncRunner(command: string, args: string[]): SyncCommandResult {
  const res = spawnSync(command, args, {
    stdio: "ignore",
    timeout: 2500,
    windowsHide: true,
  });
  return { status: res.status, error: res.error };
}

function defaultAsyncRunner(
  command: string,
  args: string[]
): Promise<{ code: number | null; stderr: string }> {
  return new Promise((resolve) => {
    let stderr = "";
    const child = spawn(command, args, {
      stdio: ["ignore", "ignore", "pipe"],
      windowsHide: true,
    });
    child.stderr?.on("data", (buf: Buffer) => {
      stderr += buf.toString("utf-8");
    });
    child.on("error", (err) => {
      resolve({ code: -1, stderr: err.message });
    });
    child.on("close", (code) => {
      resolve({ code, stderr: stderr.trim() });
    });
  });
}

/**
 * Checks whether the current process is running with elevated Administrator privileges on Windows.
 * On non-Windows platforms returns `isWindows: false, isElevated: false`.
 */
export function detectWindowsElevation(options?: {
  platform?: NodeJS.Platform;
  runSync?: SyncCommandRunner;
}): WindowsElevationStatus {
  const platform = options?.platform ?? process.platform;
  if (platform !== "win32") {
    return { platform, isWindows: false, isElevated: false };
  }
  const runner = options?.runSync ?? defaultSyncRunner;
  try {
    const netRes = runner("net", ["session"]);
    if (!netRes.error && netRes.status === 0) {
      return { platform, isWindows: true, isElevated: true };
    }
    if (netRes.error) {
      // Fallback to PowerShell principal check if `net` is unavailable
      const psRes = runner("powershell.exe", [
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-Command",
        "if (([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { exit 0 } else { exit 1 }",
      ]);
      return { platform, isWindows: true, isElevated: !psRes.error && psRes.status === 0 };
    }
    return { platform, isWindows: true, isElevated: false };
  } catch {
    return { platform, isWindows: true, isElevated: false };
  }
}

/**
 * Launches an elevated copy of the app via PowerShell `Start-Process -Verb RunAs`.
 * Resolves `ok: true` only after UAC is approved and Start-Process succeeds.
 */
export async function launchElevatedWindowsProcess(
  plan: WindowsElevationPlan,
  options?: {
    platform?: NodeJS.Platform;
    runAsync?: AsyncCommandRunner;
  }
): Promise<RelaunchAsAdminResult> {
  const platform = options?.platform ?? process.platform;
  if (platform !== "win32") {
    return { ok: false, error: "仅 Windows 平台支持以管理员身份重启" };
  }
  const runner = options?.runAsync ?? defaultAsyncRunner;
  const res = await runner("powershell.exe", [
    "-NoProfile",
    "-NonInteractive",
    "-WindowStyle",
    "Hidden",
    "-Command",
    plan.powershellCommand,
  ]);
  if (res.code === 0) {
    return { ok: true };
  }
  const lowerErr = res.stderr.toLowerCase();
  const cancelled =
    lowerErr.includes("canceled by the user") ||
    lowerErr.includes("cancelled by the user") ||
    lowerErr.includes("已取消") ||
    lowerErr.includes("1223");
  return {
    ok: false,
    cancelled,
    error: cancelled
      ? "用户取消了管理员权限确认（UAC）"
      : res.stderr || `管理员提权启动失败 (code=${res.code})`,
  };
}
