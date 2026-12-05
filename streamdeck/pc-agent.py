#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
스트림덱 PC 도우미

태블릿·폰의 스트림덱 화면에서 누른 키를 받아서, 이 PC에서 앱을 열고
단축키·볼륨·글 입력을 대신 해 줘요. CPU·RAM 사용량과 Claude 사용량도 알려 줘요.

  실행:  start-pc.bat 더블클릭  (또는  py pc-agent.py)
  필요:  Windows 10/11, Python 3.8 이상. 따로 설치할 패키지는 없어요.

같은 와이파이의 태블릿에서 화면에 나오는 주소를 열고, PIN 6자리를 넣으면 연결돼요.
PIN을 아는 기기만 이 PC를 조작할 수 있어요.
"""
import ctypes
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = '1.0'
HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get('DECK_DATA') or HERE / 'pc-data')
ICON_DIR = DATA / 'icons'
PORT = int(os.environ.get('DECK_PORT') or 8765)
FAKE = '--fake' in sys.argv          # 시험용: Windows가 아닌 곳에서 동작을 흉내만 내요
NEW_PIN = '--new-pin' in sys.argv    # PIN을 새로 만들고, 연결해 둔 기기를 모두 끊어요
IS_WIN = sys.platform == 'win32'
NO_WINDOW = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW

STATIC = {
    '/': 'index.html', '/index.html': 'index.html', '/icon.svg': 'icon.svg', '/icon-180.png': 'icon-180.png',
    '/icon-192.png': 'icon-192.png', '/icon-512.png': 'icon-512.png', '/manifest.webmanifest': 'manifest.webmanifest',
}
MIME = {'.html': 'text/html; charset=utf-8', '.svg': 'image/svg+xml', '.png': 'image/png', '.webmanifest': 'application/manifest+json'}


class UserError(Exception):
    """화면에 그대로 보여 줄 수 있는 오류"""


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


# ----------------------------------------------------------------- 저장소 (PIN, 연결된 기기, 키 배치)
class Store:
    def __init__(self):
        DATA.mkdir(parents=True, exist_ok=True)
        ICON_DIR.mkdir(exist_ok=True)
        self.path = DATA / 'agent.json'
        self.layout_path = DATA / 'layout.json'
        self.lock = threading.Lock()
        try:
            self.d = json.loads(self.path.read_text('utf-8'))
        except (OSError, ValueError):
            self.d = {}
        if NEW_PIN or not re.fullmatch(r'\d{6}', str(self.d.get('pin', ''))):
            self.d['pin'] = f'{secrets.randbelow(10 ** 6):06d}'
            self.d['tokens'] = []
        self.d.setdefault('tokens', [])
        self.fails = []
        self._write(self.path, self.d)

    @staticmethod
    def _write(path, obj):
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(obj, ensure_ascii=False), 'utf-8')
        os.replace(tmp, path)

    @staticmethod
    def _hash(tok):
        return hashlib.sha256(tok.encode()).hexdigest()

    def check(self, tok):
        return bool(tok) and self._hash(tok) in self.d['tokens']

    def pair(self, pin):
        with self.lock:
            now = time.time()
            self.fails = [t for t in self.fails if now - t < 300]
            if len(self.fails) >= 5:
                raise UserError('PIN을 여러 번 틀렸어요. 5분 뒤에 다시 해 주세요.')
            if not secrets.compare_digest(str(pin).strip(), self.d['pin']):
                self.fails.append(now)
                raise UserError('PIN이 맞지 않아요. PC 도우미 창에 나온 숫자 6자리를 넣어 주세요.')
            tok = secrets.token_urlsafe(24)
            self.d['tokens'] = (self.d['tokens'] + [self._hash(tok)])[-20:]
            self._write(self.path, self.d)
            return tok

    def layout(self):
        try:
            return json.loads(self.layout_path.read_text('utf-8'))
        except (OSError, ValueError):
            return None

    def save_layout(self, obj):
        with self.lock:
            self._write(self.layout_path, obj)


# ----------------------------------------------------------------- 키 이름 → 가상 키 코드
VK = {
    'ctrl': 0x11, 'control': 0x11, 'shift': 0x10, 'alt': 0x12, 'win': 0x5B, 'windows': 0x5B,
    'enter': 0x0D, 'esc': 0x1B, 'escape': 0x1B, 'tab': 0x09, 'space': 0x20, 'backspace': 0x08,
    'delete': 0x2E, 'del': 0x2E, 'insert': 0x2D, 'home': 0x24, 'end': 0x23, 'pageup': 0x21, 'pagedown': 0x22,
    'left': 0x25, 'up': 0x26, 'right': 0x27, 'down': 0x28, 'printscreen': 0x2C, 'capslock': 0x14,
    'hangul': 0x15, '한영': 0x15, 'hanja': 0x19, '한자': 0x19,
    'volume_mute': 0xAD, 'volume_down': 0xAE, 'volume_up': 0xAF,
    'next': 0xB0, 'prev': 0xB1, 'stop': 0xB2, 'play_pause': 0xB3,
    ';': 0xBA, '=': 0xBB, ',': 0xBC, '-': 0xBD, '.': 0xBE, '/': 0xBF, '`': 0xC0, '[': 0xDB, '\\': 0xDC, ']': 0xDD, "'": 0xDE,
}
VK.update({chr(c).lower(): c for c in range(0x41, 0x5B)})
VK.update({str(n): 0x30 + n for n in range(10)})
VK.update({f'f{n}': 0x6F + n for n in range(1, 25)})
EXTENDED = {0x2D, 0x2E, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0x5B, 0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3}
MEDIA = {'volume_up', 'volume_down', 'volume_mute', 'play_pause', 'next', 'prev', 'stop'}


def parse_keys(combo):
    parts = [p.strip().lower() for p in re.split(r'\s*\+\s*', str(combo).strip()) if p.strip()]
    if not parts:
        raise UserError('보낼 키가 비어 있어요')
    if len(parts) > 5:
        raise UserError('한 번에 누를 수 있는 키는 5개까지예요')
    codes = []
    for p in parts:
        if p not in VK:
            raise UserError(f'‘{p}’는 모르는 키 이름이에요')
        codes.append(VK[p])
    return codes


def parsing_target(t):
    t = str(t or '').strip()
    if not t:
        raise UserError('열 대상이 비어 있어요')
    if len(t) > 2000:
        raise UserError('대상이 너무 길어요')
    return t


def int_arg(v, default, lo, hi):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def is_web(t):
    return re.match(r'^(https?|mailto):', t, re.I) is not None


# ----------------------------------------------------------------- 공통 동작 (Windows와 시험용이 함께 씀)
class Base:
    def __init__(self):
        self._apps, self._apps_t = [], 0
        self.apps_lock = threading.Lock()
        self.input_lock = threading.Lock()
        self.cpu = 0.0

    def apps(self, fresh=False):
        with self.apps_lock:
            if fresh or not self._apps or time.time() - self._apps_t > 300:
                self._apps = sorted(self.list_apps(), key=lambda a: a['name'].lower())
                self._apps_t = time.time()
            return self._apps

    def find_app(self, names):
        apps = self.apps()
        for name in [n.strip().lower() for n in names.split('|') if n.strip()]:
            for test in (lambda a: a['name'].lower() == name,
                         lambda a: a['name'].lower().startswith(name),
                         lambda a: name in a['name'].lower()):
                hits = [a for a in apps if test(a)]
                if hits:
                    return min(hits, key=lambda a: len(a['name']))
        return None

    def resolve(self, target):
        """대상 → ('app', AppID) | ('uri', 주소) | ('path', 파일 경로)"""
        t = parsing_target(target)
        if t.startswith('app:'):
            return 'app', t[4:]
        if t.startswith('find:'):
            hit = self.find_app(t[5:])
            if not hit:
                raise UserError(f'PC에서 ‘{t[5:].split("|")[0]}’ 앱을 찾지 못했어요. 키 편집에서 PC 앱 목록으로 다시 골라 주세요.')
            return 'app', hit['id']
        if is_web(t) or re.match(r'^(shell|ms-settings|ms-[\w-]+):', t, re.I):
            return 'uri', t
        p = os.path.expandvars(os.path.expanduser(t))
        if os.path.exists(p):
            return 'path', os.path.abspath(p)
        found = shutil.which(p)
        if found:
            return 'path', found
        raise UserError(f'PC에서 ‘{t}’을(를) 찾지 못했어요')

    def icon_name(self, target):
        """아이콘을 뽑을 셸 이름. 웹 주소는 None (파비콘을 씀)"""
        kind, v = self.resolve(target)
        if kind == 'app':
            return 'shell:AppsFolder\\' + v
        if kind == 'path':
            return v
        return v if v.lower().startswith('shell:') else None


class FakePC(Base):
    """Windows가 아닌 곳에서 시험할 때 쓰는 가짜 PC. 하는 일을 로그로만 남겨요."""
    APPS = [('Claude', 'AnthropicClaude'), ('ChatGPT', 'OpenAI.ChatGPT-Desktop_2p2nqsd0c76g0!ChatGPT'),
            ('Google Chrome', 'Chrome'), ('카카오톡', 'KakaoTalk'), ('Microsoft Edge', 'MSEdge'),
            ('메모장', 'Microsoft.WindowsNotepad_8wekyb3d8bbwe!App'), ('계산기', 'Microsoft.WindowsCalculator_8wekyb3d8bbwe!App'),
            ('Notion', 'Notion'), ('Slack', 'com.squirrel.slack.slack'), ('Visual Studio Code', 'Microsoft.VisualStudioCode'),
            ('KakaoTalk 제거', 'uninstall')]

    def list_apps(self):
        return [{'name': n, 'id': i} for n, i in self.APPS if '제거' not in n]

    def open(self, target):
        kind, v = self.resolve(target)
        log('[시험] 열기', kind, v)

    def keys(self, codes):
        log('[시험] 키', '+'.join(hex(c) for c in codes))

    def type_text(self, text, enter):
        log('[시험] 입력', repr(text), '엔터' if enter else '')

    def lock(self):
        log('[시험] 잠금')

    def stats(self):
        self.cpu = max(1.0, min(99.0, self.cpu + (secrets.randbelow(100) - 50) / 10 or 7.5))
        return {'cpu': round(self.cpu, 1), 'ram_pct': 62.0, 'ram_used': 9.9 * 2 ** 30, 'ram_total': 16 * 2 ** 30}

    def extract_icons(self, pairs):
        for name, out in pairs:
            h = hashlib.sha1(name.encode()).digest()
            Path(out).write_bytes(solid_png(h[:3]))

    def clip_image(self, path):
        log('[시험] 클립보드에 사진', path)


def solid_png(rgb, n=64):
    """시험 모드용 아이콘: 모서리가 둥근 색 네모 (PNG, 투명 배경)"""
    r = n * 0.22

    def alpha(x, y):
        dx = max(r - x - 0.5, 0, x + 0.5 - (n - r))
        dy = max(r - y - 0.5, 0, y + 0.5 - (n - r))
        return 255 if dx * dx + dy * dy <= r * r else 0
    raw = b''.join(b'\x00' + b''.join(bytes(rgb) + bytes([alpha(x, y)]) for x in range(n)) for y in range(n))

    def chunk(t, d):
        return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', n, n, 8, 6, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')


ICON_PS1 = r'''
param([string]$List)
$ErrorActionPreference = 'Stop'
Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition @"
using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
public static class DeckIcon {
  [ComImport, Guid("bcc18b79-ba16-442f-80c4-8a59c30c463b"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IShellItemImageFactory { [PreserveSig] int GetImage(SIZE size, int flags, out IntPtr phbm); }
  [StructLayout(LayoutKind.Sequential)] public struct SIZE { public int cx; public int cy; }
  [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
  static extern void SHCreateItemFromParsingName(string path, IntPtr pbc, [MarshalAs(UnmanagedType.LPStruct)] Guid riid, [MarshalAs(UnmanagedType.Interface)] out IShellItemImageFactory ppv);
  [DllImport("gdi32.dll")] static extern bool DeleteObject(IntPtr h);
  public static void Save(string name, int size, string outPath) {
    IShellItemImageFactory f;
    SHCreateItemFromParsingName(name, IntPtr.Zero, typeof(IShellItemImageFactory).GUID, out f);
    IntPtr hbm;
    int hr = f.GetImage(new SIZE { cx = size, cy = size }, 0x5, out hbm);
    if (hr != 0) Marshal.ThrowExceptionForHR(hr);
    try {
      using (Bitmap src = Image.FromHbitmap(hbm)) {
        Bitmap result = null;
        if (Image.GetPixelFormatSize(src.PixelFormat) == 32) {
          Rectangle r = new Rectangle(0, 0, src.Width, src.Height);
          BitmapData bd = src.LockBits(r, ImageLockMode.ReadOnly, src.PixelFormat);
          try {
            int stride = Math.Abs(bd.Stride), bytes = stride * bd.Height;
            byte[] buf = new byte[bytes];
            Marshal.Copy(bd.Scan0, buf, 0, bytes);
            bool alpha = false;
            for (int i = 3; i < bytes; i += 4) if (buf[i] != 0) { alpha = true; break; }
            if (alpha && bd.Stride > 0) {
              result = new Bitmap(src.Width, src.Height, PixelFormat.Format32bppPArgb);
              BitmapData od = result.LockBits(r, ImageLockMode.WriteOnly, PixelFormat.Format32bppPArgb);
              for (int y = 0; y < src.Height; y++) Marshal.Copy(buf, y * stride, od.Scan0 + y * od.Stride, src.Width * 4);
              result.UnlockBits(od);
            }
          } finally { src.UnlockBits(bd); }
        }
        if (result != null) { result.Save(outPath, ImageFormat.Png); result.Dispose(); }
        else src.Save(outPath, ImageFormat.Png);
      }
    } finally { DeleteObject(hbm); }
  }
}
"@
$items = Get-Content -Raw -Encoding UTF8 $List | ConvertFrom-Json
foreach ($it in @($items)) { try { [DeckIcon]::Save($it.name, 256, $it.out) } catch { } }
'''


class WinPC(Base):
    """진짜 Windows 동작"""
    def __init__(self):
        super().__init__()
        from ctypes import wintypes
        self.u32 = ctypes.WinDLL('user32', use_last_error=True)
        self.k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k, u = self.k32, self.u32
        k.GlobalAlloc.restype, k.GlobalAlloc.argtypes = ctypes.c_void_p, [wintypes.UINT, ctypes.c_size_t]
        k.GlobalLock.restype, k.GlobalLock.argtypes = ctypes.c_void_p, [ctypes.c_void_p]
        k.GlobalUnlock.argtypes = [ctypes.c_void_p]
        k.GlobalFree.argtypes = [ctypes.c_void_p]
        u.OpenClipboard.argtypes = [wintypes.HWND]
        u.CreateWindowExW.restype = wintypes.HWND
        u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        u.DestroyWindow.argtypes = [wintypes.HWND]
        u.SetClipboardData.restype, u.SetClipboardData.argtypes = ctypes.c_void_p, [wintypes.UINT, ctypes.c_void_p]
        u.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_void_p]
        self.ps1 = DATA / 'icons.ps1'
        self.ps1.write_text(ICON_PS1, 'utf-8-sig')
        threading.Thread(target=self._cpu_loop, daemon=True).start()

    def powershell(self, script, timeout=60, sta=False, env=None):
        cmd = ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass']
        if sta:
            cmd.append('-STA')
        r = subprocess.run(cmd + ['-Command', '[Console]::OutputEncoding=[Text.Encoding]::UTF8;' + script],
                           capture_output=True, timeout=timeout, creationflags=NO_WINDOW, env=env)
        return r.stdout.decode('utf-8', 'replace')

    def list_apps(self):
        out = self.powershell('Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress')
        data = json.loads(out or '[]')
        if isinstance(data, dict):
            data = [data]
        skip = re.compile(r'uninstall|제거|삭제|readme|help|도움말|웹 사이트|website', re.I)
        return [{'name': a['Name'], 'id': a['AppID']} for a in data if a.get('Name') and a.get('AppID') and not skip.search(a['Name'])]

    def open(self, target):
        kind, v = self.resolve(target)
        if kind == 'app':
            subprocess.Popen(['explorer.exe', 'shell:AppsFolder\\' + v], creationflags=NO_WINDOW)
        else:
            os.startfile(v)

    def _kb(self, vk, up):
        self.u32.keybd_event(vk, 0, (2 if up else 0) | (1 if vk in EXTENDED else 0), None)

    def keys(self, codes):
        for c in codes:
            self._kb(c, False)
            time.sleep(0.015)
        for c in reversed(codes):
            self._kb(c, True)
            time.sleep(0.015)

    def set_clipboard(self, text):
        data = (text + '\0').encode('utf-16-le')
        # 주인 창 없이 연 클립보드에는 글을 못 넣을 수 있어서, 보이지 않는 창을 잠깐 만들어 써요
        hwnd = self.u32.CreateWindowExW(0, 'STATIC', None, 0, 0, 0, 0, 0, None, None, None, None)
        try:
            for _ in range(20):
                if self.u32.OpenClipboard(hwnd):
                    break
                time.sleep(0.05)
            else:
                raise UserError('PC 클립보드를 쓸 수 없어요. 잠시 뒤 다시 해 주세요.')
            self._fill_clipboard(data)
        finally:
            if hwnd:
                self.u32.DestroyWindow(hwnd)

    def _fill_clipboard(self, data):
        try:
            self.u32.EmptyClipboard()
            h = self.k32.GlobalAlloc(0x0002, len(data))
            p = self.k32.GlobalLock(h)
            ctypes.memmove(p, data, len(data))
            self.k32.GlobalUnlock(h)
            if not self.u32.SetClipboardData(13, h):
                self.k32.GlobalFree(h)
                raise UserError('PC 클립보드에 글을 넣지 못했어요')
        finally:
            self.u32.CloseClipboard()

    def type_text(self, text, enter):
        if text:
            self.set_clipboard(text)
            time.sleep(0.05)
            self.keys([VK['ctrl'], VK['v']])
        if enter:
            time.sleep(0.12 if text else 0)
            self.keys([VK['enter']])

    def lock(self):
        self.u32.LockWorkStation()

    def _cpu_loop(self):
        class FT(ctypes.Structure):
            _fields_ = [('lo', ctypes.c_uint32), ('hi', ctypes.c_uint32)]

        def times():
            i, k, u = FT(), FT(), FT()
            self.k32.GetSystemTimes(ctypes.byref(i), ctypes.byref(k), ctypes.byref(u))
            return [(t.hi << 32) | t.lo for t in (i, k, u)]
        prev = times()
        while True:
            time.sleep(1)
            cur = times()
            idle, total = cur[0] - prev[0], (cur[1] - prev[1]) + (cur[2] - prev[2])
            if total > 0:
                self.cpu = round(max(0.0, min(100.0, 100.0 * (1 - idle / total))), 1)
            prev = cur

    def stats(self):
        class MS(ctypes.Structure):
            _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong)] + \
                       [(n, ctypes.c_ulonglong) for n in ('total', 'avail', 'tpf', 'apf', 'tv', 'av', 'aev')]
        m = MS()
        m.dwLength = ctypes.sizeof(MS)
        self.k32.GlobalMemoryStatusEx(ctypes.byref(m))
        used = m.total - m.avail
        return {'cpu': self.cpu, 'ram_pct': round(100.0 * used / m.total, 1) if m.total else 0,
                'ram_used': used, 'ram_total': m.total}

    def extract_icons(self, pairs):
        fd, lst = tempfile.mkstemp(suffix='.json', dir=str(DATA))
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump([{'name': n, 'out': o} for n, o in pairs], f, ensure_ascii=False)
        try:
            subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-STA',
                            '-File', str(self.ps1), '-List', lst], capture_output=True, timeout=180, creationflags=NO_WINDOW)
        finally:
            os.remove(lst)

    def clip_image(self, path):
        env = dict(os.environ, DECK_IMG=str(path))
        self.powershell('Add-Type -AssemblyName System.Windows.Forms,System.Drawing;'
                        '$i=[System.Drawing.Image]::FromFile($env:DECK_IMG);'
                        '[System.Windows.Forms.Clipboard]::SetImage($i);$i.Dispose()', timeout=30, sta=True, env=env)


# ----------------------------------------------------------------- 아이콘 (앱 아이콘은 모아서 한 번에 뽑아요)
class Icons:
    def __init__(self, pc):
        self.pc = pc
        self.cv = threading.Condition()
        self.queue, self.failed = {}, {}
        threading.Thread(target=self._worker, daemon=True).start()

    @staticmethod
    def file(name):
        return ICON_DIR / (hashlib.sha1(name.encode('utf-8')).hexdigest()[:24] + '.png')

    def get(self, target, wait=12):
        name = self.pc.icon_name(target)
        if not name:
            return None
        f = self.file(name)
        if f.exists():
            return f
        if time.time() - self.failed.get(name, 0) < 600:
            return None
        with self.cv:
            self.queue[name] = str(f)
            self.cv.notify_all()
            end = time.time() + wait
            while not f.exists() and name not in self.failed and time.time() < end:
                self.cv.wait(0.25)
        return f if f.exists() else None

    def prefetch(self, apps):
        with self.cv:
            for a in apps:
                n = 'shell:AppsFolder\\' + a['id']
                if not self.file(n).exists() and n not in self.failed:
                    self.queue[n] = str(self.file(n))
            self.cv.notify_all()

    def _worker(self):
        while True:
            with self.cv:
                while not self.queue:
                    self.cv.wait()
            time.sleep(0.15)
            with self.cv:
                batch, self.queue = list(self.queue.items()), {}
            try:
                self.pc.extract_icons(batch)
            except Exception as e:  # noqa: BLE001
                log('아이콘을 뽑지 못했어요:', e)
            with self.cv:
                for n, out in batch:
                    if not os.path.exists(out):
                        self.failed[n] = time.time()
                self.cv.notify_all()


def favicon(url):
    host = urllib.parse.urlsplit(url).hostname or ''
    if not host:
        return None
    f = ICON_DIR / ('fav-' + hashlib.sha1(host.encode()).hexdigest()[:20] + '.png')
    if f.exists():
        return f
    if FAKE:
        f.write_bytes(solid_png(hashlib.sha1(host.encode()).digest()[:3]))
        return f
    req = urllib.request.Request('https://www.google.com/s2/favicons?sz=128&domain=' + urllib.parse.quote(host),
                                 headers={'User-Agent': 'streamdeck-pc-agent/' + VERSION})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            data = r.read(500_000)
        if data[:8] == b'\x89PNG\r\n\x1a\n':
            f.write_bytes(data)
            return f
    except (OSError, ValueError):
        pass
    return None


# ----------------------------------------------------------------- Claude 사용량 (Claude Code 로그인 정보로 읽어요, 비공식)
class Claude:
    URL = 'https://api.anthropic.com/api/oauth/usage'

    def __init__(self):
        self.lock = threading.Lock()
        self.cache, self.t, self.wait_until = None, 0, 0

    @staticmethod
    def cred_path():
        return Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / '.credentials.json'

    def available(self):
        return FAKE or self.cred_path().exists()

    @staticmethod
    def _win(w):
        return {'pct': w.get('utilization'), 'resets_at': w.get('resets_at')} if isinstance(w, dict) else None

    def get(self):
        with self.lock:
            now = time.time()
            if self.cache and (now - self.t < 300 or now < self.wait_until):
                return self.cache
            if FAKE:
                t = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(now + 4 * 60))
                w = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(now + 4 * 86400 + 36000))
                self.cache, self.t = {'five_hour': {'pct': 71.0, 'resets_at': t}, 'seven_day': {'pct': 15.0, 'resets_at': w}, 'at': now}, now
                return self.cache
            try:
                tok = json.loads(self.cred_path().read_text('utf-8'))['claudeAiOauth']['accessToken']
            except FileNotFoundError:
                return {'error': '이 PC에서 Claude Code에 로그인한 기록이 없어요'}
            except (OSError, ValueError, KeyError, TypeError):
                return {'error': 'Claude Code 로그인 정보를 읽지 못했어요'}
            req = urllib.request.Request(self.URL, headers={
                'Authorization': 'Bearer ' + tok, 'anthropic-beta': 'oauth-2025-04-20',
                'Content-Type': 'application/json', 'User-Agent': 'streamdeck-pc-agent/' + VERSION})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    d = json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    self.wait_until = now + 900
                    return self.cache or {'error': '잠시 뒤에 다시 읽을게요 (요청이 많아요)'}
                if e.code in (401, 403):
                    return {'error': '로그인이 만료됐어요. PC에서 Claude Code를 한 번 실행하면 다시 읽어요'}
                return self.cache or {'error': f'Claude 사용량을 읽지 못했어요 ({e.code})'}
            except (OSError, ValueError):
                return self.cache or {'error': 'Claude 사용량을 읽지 못했어요 (인터넷 연결 확인)'}
            self.cache, self.t = {'five_hour': self._win(d.get('five_hour')), 'seven_day': self._win(d.get('seven_day')), 'at': now}, now
            return self.cache


def pictures_dir():
    for p in (Path.home() / 'Pictures', Path.home() / 'OneDrive' / 'Pictures', Path.home()):
        if p.is_dir():
            d = p / '스트림덱'
            d.mkdir(exist_ok=True)
            return d
    return DATA


# ----------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = 'StreamDeckPC/' + VERSION
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body=b'', ctype='application/json; charset=utf-8', cache='no-store'):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode('utf-8')
        elif isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        if getattr(self, '_unread', 0):
            self.send_header('Connection', 'close')
            self.close_connection = True
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', cache)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def fail(self, code, msg):
        self.send(code, {'error': msg, 'app': 'streamdeck-pc'})

    def read_body(self, limit):
        n = int(self.headers.get('Content-Length') or 0)
        if n > limit:
            raise UserError(f'보낸 내용이 너무 커요 ({limit // 1_000_000}MB까지)')
        self._unread = 0
        return self.rfile.read(n) if n else b''

    def json_body(self, limit=1_000_000):
        try:
            d = json.loads(self.read_body(limit) or b'{}')
        except ValueError:
            raise UserError('요청 형식이 올바르지 않아요')
        if not isinstance(d, dict):
            raise UserError('요청 형식이 올바르지 않아요')
        return d

    def host_ok(self):
        # DNS 리바인딩을 막으려고, IP 주소·localhost·이 PC 이름으로 들어온 요청만 받아요
        host = (self.headers.get('Host') or '').strip().lower()
        host = host[1:host.index(']')] if host.startswith('[') and ']' in host else host.rsplit(':', 1)[0]
        if host in ('localhost', socket.gethostname().lower()) or host.endswith('.local'):
            return True
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return False

    def do_HEAD(self):
        self.route('GET')

    def do_GET(self):
        self.route('GET')

    def do_POST(self):
        self.route('POST')

    def do_PUT(self):
        self.route('PUT')

    def route(self, method):
        try:
            self._unread = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            self._unread = 1
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if not self.host_ok():
                return self.fail(403, '허용되지 않은 주소로 들어온 요청이에요')
            if not u.path.startswith('/api/'):
                return self.static(u.path) if method == 'GET' else self.fail(405, '지원하지 않는 요청이에요')
            origin = self.headers.get('Origin')
            if origin and origin != 'null' and urllib.parse.urlsplit(origin).netloc.lower() != (self.headers.get('Host') or '').lower():
                return self.fail(403, '다른 사이트에서 온 요청은 받지 않아요')
            name = u.path[5:]
            if name == 'pair' and method == 'POST':
                tok = store.pair(self.json_body().get('pin', ''))
                log('새 기기가 연결됐어요')
                return self.send(200, {'token': tok})
            tok = self.headers.get('X-Deck-Token') or (q.get('t') or [''])[0]
            if not store.check(tok):
                return self.send(401, {'error': 'PIN으로 연결해 주세요', 'app': 'streamdeck-pc', 'name': socket.gethostname()})
            fn = ROUTES.get((method, name))
            if not fn:
                return self.fail(404, '없는 기능이에요')
            return fn(self, q)
        except UserError as e:
            return self.fail(400, str(e))
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self.fail(500, f'PC에서 오류가 났어요: {e}')

    def static(self, path):
        fname = STATIC.get(path)
        f = HERE / fname if fname else None
        if not f or not f.is_file():
            return self.fail(404, '없는 파일이에요')
        cache = 'no-cache' if f.suffix == '.html' else 'max-age=3600'
        return self.send(200, f.read_bytes(), MIME.get(f.suffix, 'application/octet-stream'), cache)

    # --- API
    def api_hello(self, q):
        self.send(200, {'app': 'streamdeck-pc', 'version': VERSION, 'name': socket.gethostname(),
                        'fake': FAKE, 'claude': claude.available()})

    def api_stats(self, q):
        self.send(200, pc.stats())

    def api_apps(self, q):
        apps = pc.apps(fresh='fresh' in q)
        icons.prefetch(apps)
        self.send(200, apps)

    def api_icon(self, q):
        target = (q.get('target') or [''])[0]
        f = favicon(target) if is_web(target) else icons.get(target)
        if not f:
            return self.fail(404, '아이콘이 없어요')
        self.send(200, f.read_bytes(), 'image/png', 'private, max-age=86400')

    def api_open(self, q):
        t = self.json_body().get('target')
        pc.open(t)
        log('열기:', t)
        self.send(200, {'ok': True})

    def api_keys(self, q):
        d = self.json_body()
        codes = parse_keys(d.get('keys'))
        with pc.input_lock:
            for _ in range(int_arg(d.get('repeat'), 1, 1, 20)):
                pc.keys(codes)
                time.sleep(0.02)
        log('키:', d.get('keys'))
        self.send(200, {'ok': True})

    def api_type(self, q):
        d = self.json_body()
        text = str(d.get('text') or '')
        if not text and not d.get('enter'):
            raise UserError('보낼 글이 비어 있어요')
        if len(text) > 20000:
            raise UserError('글이 너무 길어요 (2만 자까지)')
        with pc.input_lock:
            pc.type_text(text, bool(d.get('enter')))
        log(f'글 입력: {len(text)}자')
        self.send(200, {'ok': True})

    def api_lock(self, q):
        pc.lock()
        self.send(200, {'ok': True})

    def api_photo(self, q):
        data = self.read_body(40_000_000)
        if not data:
            raise UserError('사진이 비어 있어요')
        raw = urllib.parse.unquote(self.headers.get('X-File-Name') or '')
        stem = re.sub(r'[^\w가-힣.\- ]+', '_', Path(raw).stem)[:60].strip() or 'photo'
        ext = (Path(raw).suffix.lower() if Path(raw).suffix.lower() in ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.heic', '.bmp') else '.jpg')
        f = pictures_dir() / f'{time.strftime("%Y%m%d-%H%M%S")}-{stem}{ext}'
        f.write_bytes(data)
        copied = False
        if ext in ('.jpg', '.jpeg', '.png', '.gif', '.bmp'):
            try:
                pc.clip_image(f)
                copied = True
            except Exception as e:  # noqa: BLE001
                log('사진을 클립보드에 넣지 못했어요:', e)
        log('사진 받음:', f)
        self.send(200, {'ok': True, 'path': str(f), 'copied': copied})

    def api_claude(self, q):
        self.send(200, claude.get())

    def api_layout_get(self, q):
        self.send(200, store.layout() or {})

    def api_layout_put(self, q):
        d = self.json_body(5_000_000)
        if not isinstance(d.get('pages'), list):
            raise UserError('키 배치 형식이 아니에요')
        store.save_layout(d)
        self.send(200, {'ok': True})


ROUTES = {
    ('GET', 'hello'): Handler.api_hello, ('GET', 'stats'): Handler.api_stats, ('GET', 'apps'): Handler.api_apps,
    ('GET', 'icon'): Handler.api_icon, ('POST', 'open'): Handler.api_open, ('POST', 'keys'): Handler.api_keys,
    ('POST', 'type'): Handler.api_type, ('POST', 'lock'): Handler.api_lock, ('POST', 'photo'): Handler.api_photo,
    ('GET', 'claude'): Handler.api_claude, ('GET', 'layout'): Handler.api_layout_get, ('PUT', 'layout'): Handler.api_layout_put,
}


def lan_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('10.255.255.255', 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith('127.') and not ip.startswith('169.254.'))


def main():
    global store, pc, icons, claude
    if not IS_WIN and not FAKE:
        print('이 도우미는 Windows PC용이에요. (시험해 보려면 --fake 를 붙여 실행하세요)')
        sys.exit(1)
    store = Store()
    pc = FakePC() if FAKE else WinPC()
    icons = Icons(pc)
    claude = Claude()
    try:
        srv = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    except OSError:
        print(f'포트 {PORT}을(를) 이미 쓰고 있어요. 도우미가 이미 켜져 있는지 확인하세요.')
        sys.exit(1)
    srv.daemon_threads = True
    line = '─' * 46
    print(line)
    print(f' 스트림덱 PC 도우미 {VERSION}' + (' (시험 모드)' if FAKE else ''))
    print(line)
    for ip in lan_ips() or ['이 PC의 IP']:
        print(f'  태블릿에서 열 주소:  http://{ip}:{PORT}')
    print(f'  이 PC에서 열 주소:   http://localhost:{PORT}')
    print(f'  연결 PIN:            {store.d["pin"]}')
    print(line)
    print('  · 태블릿과 PC가 같은 와이파이에 있어야 해요.')
    print('  · 처음 켤 때 Windows 방화벽 창이 뜨면 ‘개인 네트워크’에 허용해 주세요.')
    print('  · 이 창을 닫으면 도우미가 꺼져요.')
    print('  · PIN을 바꾸고 연결된 기기를 모두 끊으려면: start-pc.bat --new-pin')
    print(line, flush=True)
    threading.Thread(target=lambda: icons.prefetch(pc.apps()), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
