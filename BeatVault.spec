# -*- mode: python ; coding: utf-8 -*-
import os
import re

block_cipher = None

project_dir = os.path.abspath(SPECPATH)
build_mode = (os.environ.get('BEATVAULT_BUILD_MODE') or 'onefile').strip().lower()
is_onedir = (build_mode == 'onedir')

# Read canonical app version dynamically for Windows PE VersionInfo & Manifest
app_version_str = '1.8.4'
ver_file = os.path.join(project_dir, 'version.py')
if os.path.isfile(ver_file):
    with open(ver_file, 'r', encoding='utf-8') as vf:
        m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', vf.read())
        if m:
            app_version_str = m.group(1).strip()

ver_nums = [int(x) for x in re.findall(r'\d+', app_version_str)[:4]]
while len(ver_nums) < 4:
    ver_nums.append(0)
ver_tuple = tuple(ver_nums[:4])
ver_dotted = '.'.join(str(x) for x in ver_tuple)

# Build clean UAC asInvoker + Windows 10/11 application manifest
build_dir = os.path.join(project_dir, 'build')
os.makedirs(build_dir, exist_ok=True)
manifest_path = os.path.join(build_dir, 'BeatVault.manifest')
with open(manifest_path, 'w', encoding='utf-8') as mf:
    mf.write(
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">\n'
        f'  <assemblyIdentity version="{ver_dotted}" processorArchitecture="*" name="AadityaShekhar.BeatVault" type="win32"/>\n'
        f'  <description>BeatVault - Music Archival &amp; Synchronized Lyrics Studio</description>\n'
        f'  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3">\n'
        f'    <security>\n'
        f'      <requestedPrivileges>\n'
        f'        <requestedExecutionLevel level="asInvoker" uiAccess="false"/>\n'
        f'      </requestedPrivileges>\n'
        f'    </security>\n'
        f'  </trustInfo>\n'
        f'  <compatibility xmlns="urn:schemas-microsoft-com:compatibility.v1">\n'
        f'    <application>\n'
        f'      <supportedOS Id="{{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}}"/>\n'
        f'      <supportedOS Id="{{1f676c76-80e1-4239-95bb-83d0f6d0da78}}"/>\n'
        f'    </application>\n'
        f'  </compatibility>\n'
        f'</assembly>\n'
    )

# Embed complete PE VersionInfo metadata to reduce Windows AV / SmartScreen heuristics
win_version_info = None
try:
    from PyInstaller.utils.win32.versioninfo import (
        VSVersionInfo,
        FixedFileInfo,
        StringFileInfo,
        StringTable,
        StringStruct,
        VarFileInfo,
        VarStruct,
    )
    win_version_info = VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=ver_tuple,
            prodvers=ver_tuple,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo([
                StringTable(
                    '040904B0',
                    [
                        StringStruct('CompanyName', 'Aaditya Shekhar'),
                        StringStruct('FileDescription', 'BeatVault - Music Studio & Synchronized Lyrics'),
                        StringStruct('FileVersion', ver_dotted),
                        StringStruct('InternalName', 'BeatVault'),
                        StringStruct('LegalCopyright', 'Copyright (C) 2026 Aaditya Shekhar (MIT License)'),
                        StringStruct('OriginalFilename', 'BeatVault.exe'),
                        StringStruct('ProductName', 'BeatVault'),
                        StringStruct('ProductVersion', app_version_str),
                    ],
                )
            ]),
            VarFileInfo([VarStruct('Translation', [1033, 1200])]),
        ],
    )
except Exception:
    win_version_info = None

datas = [
    (os.path.join(project_dir, 'gui'), 'gui'),
    (os.path.join(project_dir, 'assets'), 'assets'),
]
build_meta_path = os.path.join(project_dir, 'build_meta.json')
if os.path.isfile(build_meta_path):
    datas.append((build_meta_path, '.'))

hiddenimports = [
    'pywebview',
    'webview',
    'webview.platforms.winforms',
    'webview.platforms.edgechromium',
    'clr',
    'static_ffmpeg',
    'yt_dlp',
    'mutagen',
    'mutagen.easyid3',
    'mutagen.id3',
    'mutagen.mp3',
    'requests',
    'spotipy',
    'urllib.request',
    'concurrent.futures',
    'pystray',
    'pystray._win32',
    'PIL',
    'PIL.Image',
    'platform_service',
    'stream_resolver',
    'discover_service',
    'tray_and_media_service',
    'version',
    'updater',
]

a = Analysis(
    [os.path.join(project_dir, 'main.py')],
    pathex=[project_dir],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter.test', 'unittest', 'email.test'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

if is_onedir:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name='BeatVault',
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        version=win_version_info,
        manifest=manifest_path,
        icon=os.path.join(project_dir, 'assets', 'icon.ico'),
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        name='BeatVaultApp',
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name='BeatVault',
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        runtime_tmpdir=None,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        version=win_version_info,
        manifest=manifest_path,
        icon=os.path.join(project_dir, 'assets', 'icon.ico'),
    )
