import crypto from "node:crypto";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const APP_DIR = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(APP_DIR, "..");
const PYPROJECT_PATH = path.join(REPO_ROOT, "pyproject.toml");

const args = process.argv.slice(2);
const force = args.includes("--force");
const pyVersionArgIdx = args.indexOf("--python");
const PYTHON_VERSION = pyVersionArgIdx >= 0 && args[pyVersionArgIdx + 1] ? args[pyVersionArgIdx + 1] : "3.12";

const OS_MAP = {
  win32: "win",
  darwin: "mac",
  linux: "linux",
};
const targetOs = OS_MAP[process.platform] || process.platform;
const targetArch = process.arch;
const OUT_DIR = path.join(APP_DIR, "build-python", `${targetOs}-${targetArch}`);
const MANIFEST_PATH = path.join(OUT_DIR, ".bundle-manifest.json");

// Extra runtime packages not always listed in base pyproject.toml
const EXTRA_DEPS = process.platform === "win32" ? ["mss>=10.0", "uiautomation>=2.0"] : [];
// Silero VAD ONNX model without pulling PyTorch
const NO_DEPS_PACKAGES = ["silero-vad"];

function run(cmd, cmdArgs, options = {}) {
  console.log(`[prepare-python] $ ${cmd} ${cmdArgs.join(" ")}`);
  return execFileSync(cmd, cmdArgs, {
    stdio: "inherit",
    ...options,
  });
}

function runCapture(cmd, cmdArgs, options = {}) {
  return execFileSync(cmd, cmdArgs, {
    encoding: "utf-8",
    stdio: ["ignore", "pipe", "pipe"],
    ...options,
  }).trim();
}

function parsePyprojectDependencies(tomlText) {
  const depsMatch = tomlText.match(/^\s*dependencies\s*=\s*\[([\s\S]*?)\]/m);
  if (!depsMatch) {
    throw new Error("Could not find [project].dependencies in pyproject.toml");
  }
  const deps = [];
  const itemRegex = /"([^"]+)"|'([^']+)'/g;
  let m;
  while ((m = itemRegex.exec(depsMatch[1])) !== null) {
    const dep = (m[1] || m[2] || "").trim();
    if (dep) deps.push(dep);
  }
  return deps;
}

function findOrInstallStandalonePython() {
  try {
    execFileSync("uv", ["--version"], { stdio: "ignore" });
  } catch {
    throw new Error(
      "未找到 `uv` 命令。打包独立 Python 运行时需要 uv（https://docs.astral.sh/uv/）。"
    );
  }

  let pyExe = "";
  try {
    pyExe = runCapture("uv", ["python", "find", "--managed-python", PYTHON_VERSION]);
  } catch {
    console.log(`[prepare-python] Installing standalone Python ${PYTHON_VERSION} via uv...`);
    run("uv", ["python", "install", PYTHON_VERSION]);
    pyExe = runCapture("uv", ["python", "find", "--managed-python", PYTHON_VERSION]);
  }

  const realPyExe = fs.realpathSync(pyExe);
  const pyRoot =
    process.platform === "win32"
      ? path.dirname(realPyExe)
      : path.resolve(path.dirname(realPyExe), "..");

  console.log(`[prepare-python] Standalone Python root: ${pyRoot}`);
  return { realPyExe, pyRoot };
}

function rmSafe(targetPath) {
  if (fs.existsSync(targetPath)) {
    fs.rmSync(targetPath, { recursive: true, force: true });
  }
}

function pruneDirectory(rootDir) {
  const relRemovals =
    process.platform === "win32"
      ? [
          "tcl",
          "include",
          "libs",
          "Doc",
          "Lib/test",
          "Lib/tkinter",
          "Lib/idlelib",
          "Lib/turtledemo",
          "Lib/ensurepip",
          "Lib/pydoc_data",
          "Lib/lib2to3",
        ]
      : [
          "include",
          "share",
          `lib/python${PYTHON_VERSION}/test`,
          `lib/python${PYTHON_VERSION}/tkinter`,
          `lib/python${PYTHON_VERSION}/idlelib`,
          `lib/python${PYTHON_VERSION}/turtledemo`,
          `lib/python${PYTHON_VERSION}/ensurepip`,
          `lib/python${PYTHON_VERSION}/pydoc_data`,
        ];

  for (const rel of relRemovals) {
    rmSafe(path.join(rootDir, rel));
  }

  const walk = (dir) => {
    let entries;
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const ent of entries) {
      const full = path.join(dir, ent.name);
      if (ent.isDirectory()) {
        if (ent.name === "__pycache__" || ent.name === "tests" && full.includes("site-packages")) {
          rmSafe(full);
          continue;
        }
        walk(full);
      } else if (ent.isFile()) {
        if (/\.(pyc|pyo|pdb|chm)$/i.test(ent.name)) {
          rmSafe(full);
        }
      }
    }
  };
  walk(rootDir);
}

function dirSizeBytes(dir) {
  let total = 0;
  const stack = [dir];
  while (stack.length) {
    const cur = stack.pop();
    let entries;
    try {
      entries = fs.readdirSync(cur, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const ent of entries) {
      const full = path.join(cur, ent.name);
      if (ent.isDirectory()) {
        stack.push(full);
      } else if (ent.isFile()) {
        try {
          total += fs.statSync(full).size;
        } catch {
          // ignore
        }
      }
    }
  }
  return total;
}

function bundledPythonPath() {
  return process.platform === "win32"
    ? path.join(OUT_DIR, "python.exe")
    : path.join(OUT_DIR, "bin", "python3");
}

function verifyBundledPython(pyExe) {
  const verifyScript = [
    "import importlib.util, os, sys, pathlib",
    "root = pathlib.Path(sys.executable).resolve().parent",
    "if sys.platform != 'win32': root = root.parent",
    "mods = ['uvicorn', 'starlette', 'httpx', 'numpy', 'onnxruntime', 'PIL', 'pydantic', 'sherpa_onnx', 'sounddevice', 'websockets']",
    "if sys.platform == 'win32': mods += ['mss', 'uiautomation']",
    "for m in mods:",
    "    mod = __import__(m)",
    "    fp = getattr(mod, '__file__', None)",
    "    if fp and not str(pathlib.Path(fp).resolve()).lower().startswith(str(root).lower()):",
    "        raise RuntimeError(f'Module {m} resolved outside bundle: {fp}')",
    "from skydive_agent.audio.vad import _locate_silero_onnx, SileroVAD",
    "onnx_fp = _locate_silero_onnx()",
    "if not str(onnx_fp.resolve()).lower().startswith(str(root).lower()):",
    "    raise RuntimeError(f'silero_vad.onnx resolved outside bundle: {onnx_fp}')",
    "SileroVAD()",
    "from skydive_agent.api.server import create_app",
    "app = create_app()",
    "print(f'[prepare-python] Verified isolated bundle OK: python={sys.version.split()[0]}, modules={len(mods)}, silero_onnx={onnx_fp.name}')",
  ].join("\n");

  const cleanEnv = {
    SYSTEMROOT: process.env.SYSTEMROOT || "C:\\Windows",
    WINDIR: process.env.WINDIR || "C:\\Windows",
    TEMP: process.env.TEMP || os.tmpdir(),
    TMP: process.env.TMP || os.tmpdir(),
    USERPROFILE: process.env.USERPROFILE || os.homedir(),
    LOCALAPPDATA: process.env.LOCALAPPDATA || "",
    APPDATA: process.env.APPDATA || "",
    HOME: process.env.HOME || os.homedir(),
    PATH: process.platform === "win32" ? "C:\\Windows\\System32;C:\\Windows" : "/usr/bin:/bin",
    PYTHONNOUSERSITE: "1",
    PYTHONUTF8: "1",
    PYTHONPATH: path.join(REPO_ROOT, "src"),
  };

  run(pyExe, ["-s", "-c", verifyScript], {
    env: cleanEnv,
    cwd: os.tmpdir(),
  });
}

async function main() {
  const pyprojectText = fs.readFileSync(PYPROJECT_PATH, "utf-8");
  const coreDeps = parsePyprojectDependencies(pyprojectText);
  const allDeps = [...coreDeps, ...EXTRA_DEPS];

  const fingerprint = crypto
    .createHash("sha256")
    .update(
      JSON.stringify({
        python: PYTHON_VERSION,
        targetOs,
        targetArch,
        allDeps,
        NO_DEPS_PACKAGES,
      })
    )
    .digest("hex");

  const targetPy = bundledPythonPath();
  if (!force && fs.existsSync(targetPy) && fs.existsSync(MANIFEST_PATH)) {
    try {
      const prev = JSON.parse(fs.readFileSync(MANIFEST_PATH, "utf-8"));
      if (prev.fingerprint === fingerprint) {
        console.log(`[prepare-python] Up-to-date bundle found at ${OUT_DIR}, verifying...`);
        verifyBundledPython(targetPy);
        return;
      }
    } catch {
      // rebuild
    }
  }

  const { pyRoot } = findOrInstallStandalonePython();

  console.log(`[prepare-python] Copying standalone Python to ${OUT_DIR}...`);
  rmSafe(OUT_DIR);
  fs.mkdirSync(path.dirname(OUT_DIR), { recursive: true });
  fs.cpSync(pyRoot, OUT_DIR, {
    recursive: true,
    verbatimSymlinks: process.platform !== "win32",
  });

  if (!fs.existsSync(targetPy)) {
    throw new Error(`Bundled python executable not found at ${targetPy}`);
  }

  // Remove PEP 668 EXTERNALLY-MANAGED marker from our private bundled copy
  rmSafe(path.join(OUT_DIR, "Lib", "EXTERNALLY-MANAGED"));
  rmSafe(path.join(OUT_DIR, "lib", `python${PYTHON_VERSION}`, "EXTERNALLY-MANAGED"));

  const reqFile = path.join(os.tmpdir(), `skyduplex-bundle-reqs-${process.pid}.txt`);
  fs.writeFileSync(reqFile, allDeps.join("\n") + "\n", "utf-8");

  try {
    console.log(`[prepare-python] Installing ${allDeps.length} dependencies into bundled Python...`);
    run("uv", [
      "pip",
      "install",
      "--link-mode=copy",
      "--break-system-packages",
      "--python",
      targetPy,
      "--requirement",
      reqFile,
    ]);

    if (NO_DEPS_PACKAGES.length > 0) {
      console.log(`[prepare-python] Installing no-deps packages (${NO_DEPS_PACKAGES.join(", ")})...`);
      run("uv", [
        "pip",
        "install",
        "--link-mode=copy",
        "--break-system-packages",
        "--python",
        targetPy,
        "--no-deps",
        ...NO_DEPS_PACKAGES,
      ]);
    }
  } finally {
    rmSafe(reqFile);
  }

  console.log("[prepare-python] Pruning test/doc/cache files to shrink installer...");
  pruneDirectory(OUT_DIR);

  console.log("[prepare-python] Running isolated import & app creation verification...");
  verifyBundledPython(targetPy);

  const totalMb = (dirSizeBytes(OUT_DIR) / (1024 * 1024)).toFixed(1);
  fs.writeFileSync(
    MANIFEST_PATH,
    JSON.stringify(
      {
        fingerprint,
        pythonVersion: PYTHON_VERSION,
        targetOs,
        targetArch,
        sizeMB: Number(totalMb),
        builtAt: new Date().toISOString(),
      },
      null,
      2
    ),
    "utf-8"
  );
  console.log(`[prepare-python] Done! Bundled Python size: ${totalMb} MB (${OUT_DIR})`);
}

main().catch((err) => {
  console.error("[prepare-python] FAILED:", err instanceof Error ? err.message : err);
  process.exit(1);
});
