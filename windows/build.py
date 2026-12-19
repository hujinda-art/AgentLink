"""Build from a dedicated Windows Python 3.11 venv with this project and PyInstaller installed."""
import hashlib
import re
import os
from pathlib import Path
import subprocess
import sys
import tomllib
from zipfile import ZipFile, ZIP_DEFLATED

root = Path(__file__).resolve().parents[1]
os.chdir(root)
version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf8"))["project"]["version"]
work = root / "build" / "windows"
work.mkdir(parents=True, exist_ok=True)
dest = root / "dist"
dest.mkdir(exist_ok=True)
compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
if not compiler.exists():
    raise SystemExit("Windows .NET Framework C# compiler not found")
if "--launcher-only" not in sys.argv:
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--noupx",
        "--log-level", "WARN", "--onedir", "--console", "--name", "AgentLinkHost",
        "--paths", str(root / "src"), "--specpath", str(work), "--workpath", str(work / "cache"),
        "--distpath", str(work / "bundle"), "--collect-data", "agentlink",
        "--copy-metadata", "agentlink-local", "--recursive-copy-metadata", "mcp",
        "--copy-metadata", "ruamel.yaml", "--copy-metadata", "tomlkit", "--copy-metadata", "json5",
        "--copy-metadata", "cffi", "--hidden-import", "ruamel.yaml", str(root / "windows/runtime.py")
    ], check=True)
    folder = work / "bundle/AgentLinkHost"
    actual = subprocess.check_output([folder / "AgentLinkHost.exe", "--version"], text=True).strip()
    if actual != version:
        raise ValueError("Reinstall current package in the build environment")
    with ZipFile(work / "runtime.zip", "w", ZIP_DEFLATED) as archive:
        archive.write(Path(sys.base_prefix) / "LICENSE.txt", "PYTHON-LICENSE.txt")
        archive.write(root / "LICENSE", "AgentLink-LICENSE.txt")
        for item in sorted(folder.rglob("*")):
            if item.name == "direct_url.json" and item.parent.name.endswith(".dist-info"):
                continue
            if item.is_file():
                archive.write(item, item.relative_to(folder).as_posix())

digest = hashlib.sha256((work / "runtime.zip").read_bytes()).hexdigest()
source = Path("windows/Launcher.cs").read_text(encoding="utf8")
(work / "Launcher.cs").write_text(source.replace("@FILEVERSION@", ".".join(re.findall(r"\d+", version)[:4])).replace("@VERSION@", version).replace("@HASH@", digest),
                                  encoding="utf-8-sig")
subprocess.run([compiler, "/nologo", "/target:winexe", "/platform:x64", "/optimize+",
                "/r:System.IO.Compression.dll", "/r:System.IO.Compression.FileSystem.dll",
                "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll",
                "/resource:" + str(work / "runtime.zip") + ",runtime.zip",
                "/out:" + str(dest / "AgentLink.exe"), str(work / "Launcher.cs")], check=True)
print(dest / "AgentLink.exe")

import shutil
kit = dest / "AgentLink-Adapter-Kit.zip"
shutil.copyfile(root / "src/agentlink/host/adapter-kit.zip", kit)
exe = dest / "AgentLink.exe"
(dest / "SHA256SUMS.txt").write_text("".join(hashlib.sha256(f.read_bytes()).hexdigest() + "  " + f.name + "\n" for f in (exe, kit)), encoding="ascii")
