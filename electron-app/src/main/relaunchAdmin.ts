/**
 * Windows 管理员提权重启控制器
 *
 * 负责防重入保护、先停旧 Sidecar 与释放单实例锁、拉起 UAC 提权进程，
 * 以及在用户取消 UAC 或拉起失败时安全恢复单实例锁与 Sidecar。
 */

import path from "node:path";
import type { RelaunchAsAdminResult } from "../shared/protocol";
import {
  buildWindowsElevationPlan,
  launchElevatedWindowsProcess,
  type WindowsElevationPlan,
} from "./elevation";

export interface AdminRelaunchDeps {
  platform?: NodeJS.Platform;
  isPackaged: () => boolean;
  execPath: () => string;
  argv: () => string[];
  cwd: () => string;
  stopSidecar: () => Promise<void>;
  startSidecar: () => void;
  releaseSingleInstanceLock: () => void;
  requestSingleInstanceLock: () => boolean;
  scheduleQuit: () => void;
  buildPlan?: (opts: {
    isPackaged: boolean;
    execPath: string;
    argv: string[];
    cwd: string;
  }) => WindowsElevationPlan;
  launchElevated?: (plan: WindowsElevationPlan) => Promise<RelaunchAsAdminResult>;
}

export interface AdminRelaunchController {
  relaunchAsAdmin: () => Promise<RelaunchAsAdminResult>;
  isInProgress: () => boolean;
}

export function createAdminRelaunchController(
  deps: AdminRelaunchDeps
): AdminRelaunchController {
  let inProgress = false;

  const relaunchAsAdmin = async (): Promise<RelaunchAsAdminResult> => {
    const platform = deps.platform ?? process.platform;
    if (platform !== "win32") {
      return { ok: false, error: "仅 Windows 平台支持以管理员身份重启" };
    }
    if (inProgress) {
      return { ok: false, error: "正在等待管理员权限确认..." };
    }
    inProgress = true;
    try {
      // 先优雅停止当前非管理员 Sidecar，避免新管理员实例误复用旧非提权 Sidecar 端口
      await deps.stopSidecar();
      // 释放单实例锁，确保新拉起的管理员实例可立即获取单实例锁
      deps.releaseSingleInstanceLock();

      const packaged = deps.isPackaged();
      const exe = deps.execPath();
      const buildPlan = deps.buildPlan ?? buildWindowsElevationPlan;
      const plan = buildPlan({
        isPackaged: packaged,
        execPath: exe,
        argv: deps.argv(),
        cwd: packaged ? path.dirname(exe) : deps.cwd(),
      });

      const launch = deps.launchElevated ?? launchElevatedWindowsProcess;
      const res = await launch(plan);
      if (res.ok) {
        deps.scheduleQuit();
        return res;
      }

      // 用户取消 UAC 或拉起失败时恢复单实例锁与 Sidecar
      deps.requestSingleInstanceLock();
      deps.startSidecar();
      return res;
    } finally {
      inProgress = false;
    }
  };

  return {
    relaunchAsAdmin,
    isInProgress: () => inProgress,
  };
}
