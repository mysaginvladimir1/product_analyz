# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

from PyInstaller.utils.hooks import collect_all


embedded_keys = {
    'WINNUM_URL',
    'WINNUM_APP_ID',
    'WINNUM_USER',
    'WINNUM_PASSWORD',
    'WINNUM_TIMEZONE',
    'WINNUM_TIMEOUT',
    'WINNUM_SETUP_STATE',
    'WINNUM_SETUP_FRESHNESS_MINUTES',
    'WINNUM_SETUP_OPERATOR_SIGNAL',
    'WINNUM_SETUP_CHAT_ID',
    'WINNUM_SETUP_DB_PATH',
    'BITRIX24_WEBHOOK_URL',
    'BITRIX24_BOT_TOKEN',
    'BITRIX24_BOT_ID',
    'BITRIX24_REQUEST_TIMEOUT',
}
source_env = Path('.env')
if not source_env.is_file():
    raise SystemExit('Build requires .env in the project directory')
embedded_lines = []
found_keys = set()
for source_line in source_env.read_text(encoding='utf-8').splitlines():
    stripped = source_line.strip()
    if not stripped or stripped.startswith('#') or '=' not in stripped:
        continue
    key = stripped.split('=', 1)[0].strip()
    if key in embedded_keys:
        embedded_lines.append(source_line)
        found_keys.add(key)
missing = embedded_keys - found_keys
if missing:
    raise SystemExit('Missing monitor settings in .env: ' + ', '.join(sorted(missing)))
embedded_env = Path('build') / 'WinnumSetupMonitor.embedded.env'
embedded_env.parent.mkdir(parents=True, exist_ok=True)
embedded_env.write_text('\n'.join(embedded_lines) + '\n', encoding='utf-8')

datas = [(str(embedded_env), '.')]
binaries = []
hiddenimports = []
tmp_ret = collect_all('tzdata')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['winnum_setup_monitor.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='WinnumSetupMonitor',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
