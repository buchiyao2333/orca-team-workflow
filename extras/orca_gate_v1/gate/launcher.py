"""Isolated launch verification. Provision anchors offline into protected storage."""
import sys
if __name__ == '__main__' and not (
        sys.flags.isolated == sys.flags.no_site == sys.flags.dont_write_bytecode == 1):
    sys.stderr.write('ENV_TRUST_ANCHOR_VIOLATION: required flags -I -B -S\n')
    sys.exit(20)
import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

class TrustViolation(RuntimeError):
    code = exit_code = 20

def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def native_modules():
    if os.name != 'nt':
        raise TrustViolation('Windows module enumeration required')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    psapi = ctypes.WinDLL('psapi', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.EnumProcessModules.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE),
                                        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    process = kernel.GetCurrentProcess()
    count = 1024
    while True:
        modules = (wintypes.HMODULE * count)()
        needed = wintypes.DWORD()
        if not psapi.EnumProcessModules(process, modules, ctypes.sizeof(modules), ctypes.byref(needed)):
            raise TrustViolation('EnumProcessModules failed')
        if needed.value <= ctypes.sizeof(modules):
            break
        count = needed.value // ctypes.sizeof(wintypes.HMODULE) + 32
    result = {}
    for module in modules[:needed.value // ctypes.sizeof(wintypes.HMODULE)]:
        buf = ctypes.create_unicode_buffer(32768)
        n = kernel.GetModuleFileNameW(module, buf, len(buf))
        if not n or n >= len(buf):
            raise TrustViolation('module path unavailable')
        path = str(Path(buf.value).resolve())
        result[path.casefold()] = sha(path)
    return result

def source_manifest(root):
    root = Path(root).resolve()
    paths = (list((root / 'gate').glob('*.py')) + [root / 'gate/schema.sql']
             + list((root / 'contracts').glob('*')))
    return {p.relative_to(root).as_posix(): sha(p) for p in sorted(paths) if p.is_file()}

def snapshot(root):
    # Warm all native dependencies before taking the inventory.
    hashlib.sha256(b'probe').hexdigest()
    return dict(python=str(Path(sys.executable).resolve()), version=sys.version,
                python_sha=sha(sys.executable), files=source_manifest(root),
                modules=native_modules())

def build_trust_anchor(root, python_exe):
    exe = Path(python_exe)
    if not exe.is_absolute():
        raise TrustViolation('absolute interpreter required')
    command = [str(exe), '-I', '-B', '-S', str(Path(__file__).resolve()),
               '--build', '--root', str(Path(root).resolve())]
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    return json.loads(result.stdout)

def verify_trust_anchor(anchor, root):
    if isinstance(anchor, (str, Path)):
        anchor = json.loads(Path(anchor).read_text(encoding='utf-8'))
    if not (sys.flags.isolated == sys.flags.no_site == sys.flags.dont_write_bytecode == 1):
        raise TrustViolation('required flags: -I -B -S')
    if any(k.upper() in ('PYTHONPATH', 'PYTHONHOME') for k in os.environ):
        raise TrustViolation('Python environment override forbidden')
    if 'site' in sys.modules or any('site-packages' in p.casefold() for p in sys.path):
        raise TrustViolation('site loading forbidden')
    if anchor != snapshot(root):
        raise TrustViolation('interpreter/source/native module inventory mismatch')
    return True

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--verify')
    parser.add_argument('--build', action='store_true')
    parser.add_argument('--root', required=True)
    args = parser.parse_args()
    try:
        if args.build:
            value = snapshot(args.root)
            verify_trust_anchor(value, args.root)
            print(json.dumps(value, sort_keys=True))
        else:
            verify_trust_anchor(args.verify, args.root)
        return 0
    except Exception as exc:
        print('ENV_TRUST_ANCHOR_VIOLATION: ' + str(exc), file=sys.stderr)
        return 20

if __name__ == '__main__':
    sys.exit(main())
