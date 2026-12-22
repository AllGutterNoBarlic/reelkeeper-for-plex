"""Finds your movies, explains what Plex lost, adds finished downloads."""
import argparse
import importlib.util
import json
import logging
import logging.handlers
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from branding import BRAND, HERE, NAME, page
from core import RECENT, RETRY, Catalog, Matcher, Plex, PlexApi, is_under, own_folder, parse_name, split_path

DATA = os.path.join(os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'), NAME)
try:
    with open(os.path.join(HERE, 'build.txt'), encoding='utf-8-sig') as f:
        BUILD = f.read().strip() if getattr(sys, 'frozen', False) else 'Not a build'
except OSError:
    BUILD = 'Not a build'
EVERY = 5 * 60
MANY = 5            # more new files than this under one library folder: scan that folder once
INVITE = 'https://app.plex.tv/desktop/#!/settings/manage-library-access'    # only Plex itself can invite people
log = logging.getLogger('app')


class App:
    def __init__(self, catalog, plex, api=None):
        self.catalog, self.plex, self.matcher = catalog, plex, Matcher(catalog, plex)
        self.api = api or PlexApi()
        plex.shared_base = self.api.shared_base = os.path.join(os.path.dirname(os.path.abspath(catalog.path)), 'Shared')
        self.changing, self.changed = threading.Lock(), 0   # folder changes made in Plex
        self.scanning = None    # names of libraries Plex is scanning after a folder change
        self.lock, self.wake = threading.Lock(), threading.Event()
        self.wanted = set()     # files the user asked to add by hand
        self.data = {'items': [], 'folders': {'plex': [], 'watched': []}, 'drives': []}
        self.paths, self.version = {}, 0
        self.arrivals = json.loads(catalog.setting('arrivals', '{}'))   # path: when Plex was first seen to have it
        self.tuck = {}          # titles Plex filed in the wrong library, by (library, type)
        self.named = set(json.loads(catalog.setting('named', '[]')))    # new titles already checked for a proper name
        self.added = 0          # when Plex was last asked to scan for new files
        self.posters = {}       # Plex's own address for each poster, by title key
        self.busy, self.error, self.last = 'Starting', None, None
        self.searching = self.search_error = None   # state of a search of every drive
        self.logged = None
        if not catalog.setting('setup'):            # first run: change nothing in Plex until the person agrees
            for k, v in {'welcome': '1', 'auto': '0', 'tidy': '0'}.items():
                catalog.set_setting(k, v)
        # Kept in memory: the page asks every two seconds.
        self.auto, self.tidy = (catalog.setting(k, '1') == '1' for k in ('auto', 'tidy'))
        self.welcome = catalog.setting('welcome') == '1'
        self.show = lambda: None                    # replaced when there is a window

    # called from web requests
    def ask(self):
        self.wake.set()

    def want(self, item):
        with self.lock:
            self.wanted.add(item)
        self.ask()

    def deep(self):
        """Search every drive in the background, so normal checks and adding carry on."""
        with self.lock:
            if self.searching:
                return
            self.searching, self.search_error = 'Searching every drive', None
        threading.Thread(target=self._deep, daemon=True).start()

    def _deep(self):
        def progress(n, drives):
            self.searching = f'Searching {", ".join(drives)}: {n:,} videos found'
        lost = self.lost()
        try:
            self.catalog.scan(whole_drives=True, progress=progress, drive_done=self.ask)
        except Exception as e:
            log.exception('Search of every drive stopped')
            self.search_error = f'The search stopped early: {e}'
        if lost:
            self.catalog.set_setting('looked_for', json.dumps(lost))
        self.searching = None

    def lost(self):
        """Plex folders that are gone, with files that are nowhere to be found."""
        return sorted(f['path'] for f in self.data['folders']['plex'] if not f['exists'] and not f['now'] and f['lost'])

    def look_for_lost(self):
        """A folder that is gone was often just moved, so search every drive for it. Once, unless it comes back in between."""
        lost, before = self.lost(), json.loads(self.catalog.setting('looked_for', '[]'))
        if set(lost) - set(before):
            self.deep()
        elif lost != before:
            self.catalog.set_setting('looked_for', json.dumps(lost))

    def status(self):
        return {'app': 'reelkeeper', 'name': NAME, 'build': BUILD, 'version': self.version,
                'busy': self.busy or self.scanning or self.searching,
                'error': self.error or self.search_error, 'last': self.last, 'auto': self.auto, 'tidy': self.tidy,
                'welcome': self.welcome, 'plex': os.path.isfile(self.plex.db_path)}

    def choose(self, **choices):
        """Turn 'auto' (add finished downloads) or 'tidy' (hide double listings) on or off."""
        for k, on in choices.items():
            self.catalog.set_setting(k, '1' if on else '0')
            setattr(self, k, on is True)
        self.ask()

    # background worker
    def run(self):
        while True:
            self.wake.clear()
            try:
                self.cycle()
                self.error = None
            except Exception as e:
                self.error = str(e) or type(e).__name__
                if self.error != self.logged:   # a problem that returns is logged once, not every time
                    log.exception('Check failed')
                    self.logged = self.error
            self.busy = None
            self.wake.wait(self.pause())

    def pause(self):
        """Seconds until the next check: short while something is arriving."""
        now = time.time()
        if self.scanning:
            return 15
        if now - self.added < 180:      # Plex fetches posters just after adding
            return 30
        due = [i['due'] - now for i in self.data['items'] if i.get('due', 0) > now]
        return min(60, max(15, min(due) + 2)) if due else EVERY

    def cycle(self):
        self.busy = 'Checking your folders'
        if not self.catalog.setting('setup'):
            self.catalog.detect_roots([l['path'] for l in self.plex.read()[0]])
            self.catalog.set_setting('plex_folders', '[]')
            self.catalog.set_setting('setup', '1')
        self.catalog.scan()
        self.watch_plex()
        self.follow_shares()
        tried, problem = self.add(self.publish())
        if tried:
            self.added = time.time()
            self.publish()
        self.name_arrivals()
        self.tidy_twins()
        self.follow_plex()
        self.look_for_lost()
        if problem:
            raise RuntimeError(problem)

    def follow_plex(self):
        """Check folders Plex was given since the last look. Each is taken up once, so "Stop checking" lasts."""
        here = {os.path.normcase(f['path']): f['path'] for f in self.data['folders']['plex'] if f['exists']}
        seen = self.catalog.setting('plex_folders')
        new = here.keys() - set(json.loads(seen or '[]'))
        if not new:
            return
        self.catalog.set_setting('plex_folders', json.dumps(sorted(new | set(json.loads(seen or '[]')))))
        if seen:        # a catalog from before this was tracked only takes note
            self.catalog.detect_roots([here[k] for k in new], guess=False)
            self.ask()

    def watch_plex(self):
        """After a folder change, note while Plex is still scanning, so its work is not doubled."""
        if not self.changed:
            return
        try:
            names = [s['name'] for s in self.api.sections().values() if s['refreshing']]
        except ValueError:
            names = []
        if names:
            self.scanning = f'Plex is scanning {" and ".join(names)}'
        elif time.time() - self.changed > 60:       # Plex may take a moment to begin
            self.scanning, self.changed = None, 0

    def change_folders(self, action, body):
        """Fix, add or remove Plex library folders. Judged on a fresh look, not on what the page showed."""
        with self.changing:
            folders = self.matcher.build()['folders']
            jobs = []       # (section, add, remove)
            if action == 'fix':     # a copy, whose original is only unplugged, has to be asked for by name
                for f in folders['plex']:
                    if f['path'] == body['path'] if body.get('path') else not f['away']:
                        jobs += [(s, [f['now']], []) for s in f['need']]
            elif action == 'use':
                known = {os.path.normcase(w['path']) for w in folders['watched']}
                if os.path.normcase(str(body['path'])) not in known:
                    raise ValueError(f'{NAME} is not checking that folder.')
                jobs.append((int(body['library']), [str(body['path'])], []))
            else:
                old = next((f for f in folders['plex'] if f['path'] == body['path']), None)
                if not old or not old['canForget']:
                    raise ValueError('Plex still needs that folder, so it was left alone.')
                jobs += [(s, [], [old['path']]) for s in old['sections']]
            if not jobs:
                raise ValueError('There is nothing left to fix.')
            merged = {}
            for section, add, remove in jobs:
                a, d = merged.setdefault(section, ([], []))
                a += add
                d += remove
            try:
                for section, (add, remove) in merged.items():
                    before, after = self.api.change(section, add, remove)
                    if before != after:
                        self.remember(section, before, after)
                    for folder in add:
                        self.changed = time.time()
                        self.scanning = 'Plex is getting ready to scan'
                        self.api.refresh(section, folder)
            finally:
                self.ask()

    def share(self, key, on):
        """Put one movie in the library friends are invited to, or take it out."""
        with self.changing:
            data = self.matcher.build()
            files = [i for i in data['items'] if i.get('plex') == key and not i['tv']]
            if not files:
                raise ValueError('Plex no longer lists that movie.')
            shares, vols = json.loads(self.catalog.setting('shares', '[]')), self.catalog.volumes()
            try:
                if on:
                    folder = own_folder(files, [f['path'] for k in ('plex', 'watched') for f in data['folders'][k]])
                    place = split_path(folder, vols)
                    if place and list(place) not in shares:     # noted first, so it is followed if the drive letter changes
                        self.catalog.set_setting('shares', json.dumps(shares + [list(place)]))
                    self.api.share(folder)
                else:
                    gone = [f for f in self.plex.shared['folders'] if any(is_under(i['path'], f) for i in files if i['path'])]
                    self.api.unshare(gone)
                    places = [list(split_path(f, vols) or ()) for f in gone]
                    self.catalog.set_setting('shares', json.dumps([s for s in shares if s not in places]))
                self.changed, self.scanning = time.time(), 'Plex is updating your shared movies'
            finally:
                self.ask()

    def follow_shares(self):
        """Keep shared movies shared when Windows gives their drive another letter, and finish removals."""
        shared = self.plex.shared
        lost = [f for f in shared['folders'] if not os.path.isdir(f)]
        if not (lost or shared['leaving']) or not self.changing.acquire(blocking=False):
            return
        try:
            vols = self.catalog.volumes()
            for vol, rel in json.loads(self.catalog.setting('shares', '[]')):
                now = vols[vol]['mount'] + rel if vol in vols else ''
                old = [f for f in lost if os.path.normcase(f).endswith('\\' + os.path.normcase(rel))]
                if old and os.path.isdir(now):
                    self.api.share(now)
                    self.api.unshare(old)
            if shared['leaving'] and self.api.shared() is not None:
                self.api.refresh(self.api.shared())
        except ValueError:
            pass        # Plex is closed; the next check tries again
        finally:
            self.changing.release()

    def remember(self, section, before, after):
        """Keep the last 20 folder changes, so any of them can be put back by hand."""
        past = json.loads(self.catalog.setting('folder_changes', '[]'))
        past.append({'time': time.strftime('%Y-%m-%d %H:%M'), 'library': section, 'before': before, 'after': after})
        self.catalog.set_setting('folder_changes', json.dumps(past[-20:]))

    def library(self):
        cards = self.api.library()
        self.posters = {c['key']: c['thumb'] for c in cards if c['thumb']}
        for c in cards:
            c['poster'] = (c.pop('thumb') or '').rpartition('/')[2]     # changes when the picture does
        return cards

    def publish(self):
        self.busy = 'Comparing with Plex'
        data = self.matcher.build()
        queue, self.tuck = data.pop('queue'), data.pop('tuck')
        data['folders']['canEdit'] = self.api.available()
        data['leaving'] = len(self.plex.shared['leaving'])
        self.note_arrivals(data['items'])
        if data != self.data:
            self.paths = {i['id']: i['path'] for i in data['items'] if i['path']}
            self.data = data
            self.version += 1
        self.last = time.time()
        return queue

    def note_arrivals(self, items):
        """Mark files that were waiting before and are now listed by Plex itself."""
        now, before = time.time(), dict(self.arrivals)
        waiting = {i['path'] for i in self.data['items'] if i['status'] in ('ready', 'downloading', 'unwatched', 'refused')}
        self.arrivals = {p: t for p, t in before.items() if now - t < RECENT}
        for i in items:
            if i['status'] == 'ok' and i.get('plex'):
                if i['path'] in waiting:
                    self.arrivals.setdefault(i['path'], now)
                if i['path'] in self.arrivals:
                    i['arrived'] = self.arrivals[i['path']]
        if self.arrivals != before:
            self.catalog.set_setting('arrivals', json.dumps(self.arrivals))

    def tidy_twins(self):
        """Hide movies that Plex also lists as shows, and the reverse. Each is done once, so undoing it in Plex lasts."""
        done = set(json.loads(self.catalog.setting('tucked', '[]')))
        for (section, kind, place), keys in self.tuck.items() if self.tidy else ():
            if keys <= done:
                continue
            try:
                self.api.tuck_away(section, kind, f'{"Movies" if kind == 2 else "Episodes"} (watch in {place})', keys - done)
            except (ValueError, KeyError, IndexError):
                return      # Plex is closed or busy; the next check tries again
            done |= keys
            self.catalog.set_setting('tucked', json.dumps(sorted(done)))

    def name_arrivals(self):
        """Plex can miss the name of a new download with a messy folder name. Give it a moment, then help."""
        if self.welcome or time.time() - self.added < 20:
            return
        for i in self.data['items']:
            if not i.get('arrived') or i['plex'] in self.named:
                continue
            title, year, _ = parse_name(i['path'])
            title = re.sub(r'\s*S\d+E\d+.*$', '', title) if i['tv'] else title
            try:
                if title and self.api.identify(i['plex'], title, year):
                    self.added = time.time()        # look again soon, for the poster
            except ValueError:
                return      # Plex is closed; the next check tries again
            self.named.add(i['plex'])
            self.catalog.set_setting('named', json.dumps(sorted(self.named)))

    def add(self, queue):
        """Returns (whether Plex was asked to scan, problem or None)."""
        with self.lock:
            wanted = set(self.wanted)
        scans, now = {}, time.time()
        for q in queue:
            if q['id'] in wanted or (self.auto and not self.scanning and q['status'] == 'ready' and now - q['last_try'] >= RETRY):
                for s in q['sections']:
                    scans.setdefault((s, q['folder']), []).append(q)
        tops = {}
        for (section, folder), files in scans.items():
            tops.setdefault((section, files[0]['tops'][section]), []).append(folder)
        for (section, top), folders in tops.items():
            if len(folders) > MANY and not any(q['status'] == 'downloading' and is_under(q['folder'], top) for q in queue):
                scans[section, top] = [q for f in folders for q in scans.pop((section, f))]
        if scans and not self.plex.running():
            return False, 'Plex Media Server is not running. New files will be added once it is.'
        if scans and not self.plex.can_scan():
            return False, 'Plex’s scanner was not found, so new files cannot be added.'
        with self.lock:
            self.wanted -= wanted
        for q in queue:
            if q['id'] in wanted:
                self.catalog.reset_add(q['vol'], q['key'])
        problem = None
        for n, ((section, folder), files) in enumerate(scans.items(), 1):
            self.busy = f'Adding to Plex: {n} of {len(scans)}'
            scanned = False
            try:
                self.plex.scan(section, folder)
                scanned = True
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                problem = f'Plex could not scan {folder}: {e}'
            for q in files:
                self.catalog.record_add(q['vol'], q['key'], scanned)
        return bool(scans), problem


class Handler(BaseHTTPRequestHandler):
    app = None
    timeout = 30

    def _local(self):
        # Refuse other hostnames, so a web page cannot reach this through DNS tricks.
        return self.headers.get('Host', '') in {f'{h}:{self.server.server_port}' for h in ('127.0.0.1', 'localhost')}

    def _send(self, code, body, kind='application/json; charset=utf-8', keep=False):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'private, max-age=31536000, immutable' if keep else 'no-store')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._local():
            return self._send(403, {'error': 'Local use only'})
        if self.path == '/':
            return self._send(200, page(BRAND), 'text/html; charset=utf-8')
        if self.path == '/api/status':
            return self._send(200, self.app.status())
        if self.path == '/api/data':
            version = self.app.version  # read first: at worst the page fetches once more
            return self._send(200, {**self.app.data, 'version': version})
        try:
            if self.path == '/api/library':
                return self._send(200, {'cards': self.app.library()})
            if self.path.startswith('/api/poster/'):
                thumb = self.app.posters.get(self.path[12:].partition('?')[0])
                if thumb:
                    return self._send(200, self.app.api.poster(thumb), 'image/jpeg', keep=True)
        except ValueError as e:     # Plex is closed, or has no picture
            return self._send(503, {'error': str(e)})
        self._send(404, {'error': 'Not found'})

    def do_POST(self):
        # The custom header makes browsers block requests from other sites.
        if not self._local() or self.headers.get('X-App') != '1':
            return self._send(403, {'error': 'Local use only'})
        try:
            size = int(self.headers.get('Content-Length') or 0)
            if not 0 <= size <= 65536:
                raise ValueError('Request too large')
            body = json.loads(self.rfile.read(size) or b'{}')
            if not isinstance(body, dict):
                raise ValueError('Unknown request')
            self._act(self.path, body)
        except KeyError as e:
            return self._send(400, {'error': f'Missing {e}'})
        except (ValueError, OSError) as e:
            return self._send(400, {'error': str(e)})
        except Exception as e:
            log.exception('Request failed')
            return self._send(500, {'error': str(e)})
        self._send(200, {'ok': True})

    def _act(self, path, body):
        app = self.app
        if path == '/api/refresh':
            app.ask()
        elif path == '/api/deep':
            app.deep()
        elif path == '/api/show':
            app.show()
        elif path in ('/api/auto', '/api/tidy'):
            app.choose(**{path[5:]: body['on'] is True})
        elif path == '/api/start':
            app.choose(auto=body['auto'] is True, tidy=body['tidy'] is True, welcome=False)
        elif path == '/api/add':
            app.want(str(body['id']))
        elif path == '/api/open':
            target = app.paths.get(str(body['id']))
            if not target or not os.path.exists(target):
                raise ValueError('That file is not reachable right now. It may have moved, or its drive is unplugged.')
            subprocess.Popen(f'explorer /select,"{os.path.normpath(target)}"')
        elif path == '/api/share':
            app.share(str(body['key']), body['on'] is True)
        elif path == '/api/invite':
            webbrowser.open(INVITE)
        elif path == '/api/play':
            key = str(body['key'])
            if not (key.isascii() and key.isdigit()):
                raise ValueError('Unknown title')
            webbrowser.open(app.api.web_page(key))
        elif path == '/api/watch':
            app.catalog.add_root(str(body['path']).strip().strip('"'))
            app.ask()
        elif path in ('/api/plex/fix', '/api/plex/use', '/api/plex/forget'):
            app.change_folders(path.rsplit('/', 1)[1], body)
        elif path == '/api/unwatch':
            app.catalog.remove_root(str(body['vol']), str(body['key']))
            app.ask()
        else:
            raise ValueError('Unknown request')

    def log_message(self, *a):
        pass


class Server(ThreadingHTTPServer):
    allow_reuse_address = False     # on Windows, reuse would let two copies share the port
    request_queue_size = 64         # a page full of posters asks for many at once
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):   # a closed page is not worth logging
            log.exception('Request failed')


def already_running(url):
    """The name of the copy that is already open, or None. If it is this same app, it is asked to show itself."""
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with direct.open(url + 'api/status', timeout=5) as r:
            other = json.load(r)
        if other.get('app') != 'reelkeeper':
            return None
        if other['name'] == NAME:
            direct.open(urllib.request.Request(url + 'api/show', b'{}', {'X-App': '1'}), timeout=5).close()
        return other['name']
    except (OSError, ValueError, AttributeError, KeyError):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=38765)
    ap.add_argument('--data', default=DATA, help='where the catalog is kept')
    ap.add_argument('--no-window', action='store_true', help='only serve the page')
    ap.add_argument('--view', help=argparse.SUPPRESS)   # the window process
    a = ap.parse_args()
    url = f'http://127.0.0.1:{a.port}/'

    os.makedirs(a.data, exist_ok=True)
    # Problems only, and never more than about 200 KB in total.
    handler = logging.handlers.RotatingFileHandler(
        os.path.join(a.data, 'problems.log'), maxBytes=100_000, backupCount=1, encoding='utf-8', delay=True)
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    log.addHandler(handler)
    log.propagate = False
    webview_log = logging.getLogger('pywebview')
    webview_log.handlers[:] = [handler]
    webview_log.setLevel(logging.ERROR)

    try:
        window = importlib.import_module('window') if importlib.util.find_spec('webview') else None
    except ImportError:
        window = None
    if a.view:
        window.view(a.view, a.data)
        os._exit(0)
    try:
        server = Server(('127.0.0.1', a.port), Handler)
    except OSError:
        if window:
            window.allow_focus()
        other = already_running(url)
        if other != NAME:
            text = (f'{other} is already open, and only one of them can work with Plex at a time. Quit {other} from the tray first.'
                    if other else f'{NAME} could not start because port {a.port} is in use by another program.')
            window.alert(text) if window else print(text)
            sys.exit(1)
        return
    try:
        app = Handler.app = App(Catalog(os.path.join(a.data, 'catalog.db')), Plex())
        threading.Thread(target=app.run, daemon=True).start()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        if a.no_window:
            threading.Event().wait()
        elif window:
            window.run(app, url, a.data)
        else:
            print(f'{NAME} is running at {url}  Press Ctrl+C to stop it.')
            webbrowser.open(url)
            threading.Event().wait()
    except KeyboardInterrupt:
        pass
    except Exception as e:
        log.exception('The app stopped')
        if window:
            window.alert(f'{NAME} had to stop: {e}')
    os._exit(0)     # do not wait for a long drive search


if __name__ == '__main__':
    main()
