import os
import sys
import subprocess
import shutil
from version import __version__

def find_iscc() -> str:
    """Finds the Inno Setup Command-Line Compiler (ISCC.exe)."""
    # 1. Check if iscc is in PATH
    iscc_path = shutil.which("iscc") or shutil.which("ISCC")
    if iscc_path:
        return iscc_path

    # 2. Check standard installation directories
    candidate_dirs = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Inno Setup 6"),
        os.path.expandvars(r"%ProgramFiles%\Inno Setup 6"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Inno Setup 5"),
        os.path.expandvars(r"%ProgramFiles%\Inno Setup 5"),
        os.path.expandvars(r"%LocalAppData%\Programs\Inno Setup 6"),
        r"C:\Program Files (x86)\Inno Setup 6",
        r"C:\Program Files\Inno Setup 6",
        r"C:\Inno Setup 6",
    ]

    for d in candidate_dirs:
        exe = os.path.join(d, "ISCC.exe")
        if os.path.exists(exe):
            return exe

    return ""

def main():
    project_dir = os.path.dirname(os.path.abspath(__file__))
    dist_dir = os.path.join(project_dir, "dist")
    onedir_exe = os.path.join(dist_dir, "BeatVaultApp", "BeatVault.exe")
    onefile_exe = os.path.join(dist_dir, "BeatVault.exe")
    iss_path = os.path.join(project_dir, "installer", "BeatVault.iss")

    print("==================================================")
    print("      BeatVault Windows Setup Installer Builder   ")
    print("==================================================")
    print(f"Project directory: {project_dir}")

    # Step 1: Ensure dist/BeatVaultApp (--onedir) exists for faster launch & fewer AV false positives
    if not os.path.exists(onedir_exe):
        print("\n[INFO] dist/BeatVaultApp not found. Building --onedir package first...")
        build_exe_script = os.path.join(project_dir, "build_exe.py")
        res = subprocess.run([sys.executable, build_exe_script, "--onedir"], cwd=project_dir)
        if res.returncode != 0:
            print("[ERROR] Failed to build BeatVaultApp (--onedir) with PyInstaller!")
            sys.exit(res.returncode)

    use_onedir = os.path.exists(onedir_exe)
    source_exe = onedir_exe if use_onedir else onefile_exe
    if not os.path.exists(source_exe):
        print("[ERROR] Neither BeatVaultApp nor BeatVault.exe exists in dist folder!")
        sys.exit(1)

    print(f"[OK] Installer payload ready: {source_exe} (onedir={use_onedir})")

    # Step 2: Locate Inno Setup Compiler
    iscc = find_iscc()
    if not iscc:
        print("\n[ERROR] Inno Setup compiler (ISCC.exe) was not found!")
        print("Please install Inno Setup 6 from: https://jrsoftware.org/isdl.php")
        print("Or run: winget install JRSoftware.InnoSetup")
        sys.exit(1)

    print(f"[OK] Found Inno Setup Compiler: {iscc}")
    print(f"[INFO] Compiling installer script: {iss_path}\n")

    # Step 3: Compile the installer
    cmd = [iscc, f"/DMyAppVersion={__version__}"]
    if use_onedir:
        cmd.append("/DUseOnedir=1")
    cmd.append(iss_path)
    res = subprocess.run(cmd, cwd=os.path.join(project_dir, "installer"))
    if res.returncode == 0:
        installer_path = os.path.join(dist_dir, "BeatVault-Setup.exe")
        print("\n==================================================")
        print(" [SUCCESS] BeatVault-Setup.exe Successfully Created!")
        print("==================================================")
        print(f" Installer: {installer_path}")
        if os.path.exists(installer_path):
            size_mb = os.path.getsize(installer_path) / (1024 * 1024)
            print(f" File Size: {size_mb:.2f} MB")
        print("==================================================")
    else:
        print(f"\n[ERROR] Inno Setup compilation failed with exit code {res.returncode}")
        sys.exit(res.returncode)

if __name__ == "__main__":
    main()
