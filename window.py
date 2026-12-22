"""The tray icon and the window.

The tray icon lives in the small process that does the work. The window is a second
process that ends when it is closed, so nothing heavy stays in memory in the tray.
"""
import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
import winreg

from branding import BRAND, NAME, TITLE

log = logging.getLogger('app')
user32 = ctypes.windll.user32


def alert(text):
    user32.MessageBoxW(None, text, NAME, 0x30)


def allow_focus():
    """Let the copy that is already running bring its window to the front."""
    user32.AllowSetForegroundWindow(-1)


def _to_front(pid):
    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def each(hwnd, _):
        hwnd, owner = ctypes.c_void_p(hwnd), ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)
            user32.SetForegroundWindow(hwnd)
        return True
    user32.EnumWindows(each, None)


def can_show():
    """True if Windows has WebView2, which the window needs. An older Windows 10 may not."""
    key = r'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
    for hive, base in ((winreg.HKEY_LOCAL_MACHINE, 'SOFTWARE\\WOW6432Node\\'), (winreg.HKEY_LOCAL_MACHINE, 'SOFTWARE\\'),
                       (winreg.HKEY_CURRENT_USER, 'Software\\')):
        try:
            with winreg.OpenKey(hive, base + key) as k:
                if winreg.QueryValueEx(k, 'pv')[0] not in ('', '0.0.0.0'):
                    return True
        except OSError:
            pass
    return False


def run(app, url, data):
    """Tray icon. Returns when the user chooses Quit."""
    import clr
    clr.AddReference('System.Windows.Forms')
    clr.AddReference('System.Drawing')
    from System.Drawing import Icon
    from System.Threading import ApartmentState, Thread, ThreadStart
    from System.Windows.Forms import Application, ContextMenuStrip, MouseButtons, NotifyIcon

    command = [sys.executable] + ([] if getattr(sys, 'frozen', False) else [sys.argv[0]])
    lock, state = threading.Lock(), {'window': None, 'quit': False}

    def show():
        if not can_show():
            return webbrowser.open(url)     # the same page, in the person's own browser
        with lock:
            if state['window'] and state['window'].poll() is None:
                return _to_front(state['window'].pid)
            allow_focus()
            state['window'] = subprocess.Popen(command + ['--view', url, '--data', data])
            threading.Thread(target=closed, args=(state['window'],), daemon=True).start()

    def closed(process):
        process.wait()
        if not state['quit'] and not app.catalog.setting('tray_hint'):  # said once, ever
            app.catalog.set_setting('tray_hint', '1')
            tray.ShowBalloonTip(5000)

    def quit_app(*_):
        state['quit'] = True
        tray.Visible = False
        with lock:
            if state['window'] and state['window'].poll() is None:
                state['window'].terminate()
        Application.ExitThread()

    def loop():
        nonlocal tray
        try:
            menu = ContextMenuStrip()
            menu.Items.Add(f'Open {NAME}').Click += lambda *_: show()
            menu.Items.Add('Check now').Click += lambda *_: app.ask()
            menu.Items.Add('Quit').Click += quit_app
            tray = NotifyIcon()
            tray.Icon = Icon(BRAND['icon'])
            tray.Text = TITLE[:63]      # Windows allows no more
            tray.BalloonTipTitle = f'{NAME} is still running'
            tray.BalloonTipText = 'It keeps adding new movies. Right-click this icon to quit.'
            tray.ContextMenuStrip = menu
            tray.MouseClick += lambda _, e: show() if e.Button == MouseButtons.Left else None
            tray.Visible = True
            app.show = show
            show()
            Application.Run()
        except Exception as e:
            log.exception('Tray icon failed')
            alert(f'{NAME} had to stop: {e}')

    tray = None
    thread = Thread(ThreadStart(loop))
    thread.SetApartmentState(ApartmentState.STA)
    thread.Start()
    thread.Join()


def _trim(cache, limit=60 * 2**20):
    """Saved pictures hold nothing of value, so start afresh if they grow."""
    total = 0
    for folder, _, names in os.walk(cache):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(folder, n))
            except OSError:
                pass
    if total > limit:
        shutil.rmtree(cache, ignore_errors=True)


def _dark():
    """True if Windows shows apps in dark colors, which the page follows too."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize') as k:
            return not winreg.QueryValueEx(k, 'AppsUseLightTheme')[0]
    except OSError:
        return False


def _middle(width, height):
    """In the middle of the main screen, and no larger than what the taskbar leaves free. A small laptop would lose the bottom."""
    area = (ctypes.c_long * 4)()
    user32.SystemParametersInfoW(0x30, 0, area, 0)      # SPI_GETWORKAREA
    left, top, right, bottom = (v * 96 // user32.GetDpiForSystem() for v in area)
    width, height = min(width, right - left), min(height, bottom - top)
    return {'x': (left + right - width) // 2, 'y': (top + bottom - height) // 2, 'width': width, 'height': height}


def view(url, data):
    """The window itself. Returns when it is closed."""
    import webview
    saved = os.path.join(data, 'window.json')
    place = {'width': 1120, 'height': 780, 'maximized': False}
    try:
        with open(saved, encoding='utf-8') as f:
            old = json.load(f)
        place = {'width': max(440, int(old['width'])), 'height': max(480, int(old['height'])),
                 'maximized': bool(old['maximized'])}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    win = webview.create_window(TITLE, url, min_size=(440, 480), background_color='#161718' if _dark() else '#f5f5f4',
                                text_select=True, maximized=place['maximized'], **_middle(place['width'], place['height']))

    def closing():
        try:
            state = str(win.native.WindowState)
            new = {**place, 'maximized': state == 'Maximized'}
            if state == 'Normal':
                new.update(width=win.width, height=win.height)
            if new != place:
                with open(saved, 'w', encoding='utf-8') as f:
                    json.dump(new, f)
        except Exception:
            log.exception('Window size not saved')

    win.events.closing += closing
    cache = os.path.join(data, 'window')
    _trim(os.path.join(cache, 'EBWebView', 'Default', 'Cache'))      # only pictures; preferences live beside it
    webview.start(private_mode=False, storage_path=cache)
