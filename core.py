"""The core: a catalog of video files, matched against what Plex believes.

Media files are only ever read. Plex's database is only ever read. Plex is changed
only through its own scanner (Plex.scan) and its own local API (PlexApi).
"""
import collections
import ctypes
import hashlib
import http.client
import json
import os
import re
import socket
import sqlite3
import ssl
import subprocess
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import winreg
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing

from branding import NAME

VIDEO = {'.mkv', '.mp4', '.avi', '.m4v', '.mov', '.wmv', '.ts', '.m2ts', '.mpg', '.mpeg', '.webm'}
# Kinds that are never added on their own. They only matter before a folder is shared, because Plex may still show them.
OTHER_VIDEO = {'.vob', '.iso', '.img', '.divx', '.xvid', '.flv', '.f4v', '.rm', '.rmvb', '.ogm', '.ogv', '.3gp', '.3g2',
               '.asf', '.mts', '.m2t', '.m2v', '.mpe', '.mpv', '.wtv', '.dvr-ms', '.tp', '.trp', '.dv', '.evo', '.qt', '.mxf'}
MIN_INDEX = 50 * 2**20      # ignore tiny clips
MIN_NEW = 150 * 2**20       # smallest movie worth offering to Plex; an episode only has to be indexed
SETTLE = 2 * 60             # a file must be untouched this long before it is added
LOCKED = 10 * 60            # and this long if another program still has it open for writing
RECENT = 3 * 86400          # how long an addition is listed as new
RETRY = 10 * 60
MAX_TRIES = 3
TEMP_DIRS = {'temp', 'tmp', 'incomplete', 'downloading', 'partial'}
EXTRA_DIRS = {'featurettes', 'extras', 'bonus', 'behind the scenes', 'deleted scenes', 'interviews', 'trailers',
              'sample', 'samples', 'shorts', 'scenes'}
SHARED = 'Shared with friends'     # the Plex library that holds shared movies
CLIENT = re.sub('[^a-z0-9]', '', NAME.lower()) or 'app'    # what Plex calls this app in its list of devices
SKIP_DIRS = {'$recycle.bin', 'system volume information', 'windows', 'windows.old', 'program files',
             'program files (x86)', 'programdata', 'appdata', 'node_modules', '.git', 'steamlibrary',
             'windowsapps', 'wpsystem', '$systemupdate', 'xboxgames', '$windows.~bt', 'site-packages', '__pycache__',
             '.pnpm-store', '.cache', '.venv', 'venv', '.npm', '.cargo', '.gradle', 'steamapps'}
MEDIA_FOLDER = re.compile(r'torrent|movie|^(films?|media|videos?|series|anime|downloads)$|^tv([ _-]?(shows?|series))?$', re.I)
EXTRA = re.compile(r'(?:^|[\W_])(sample|trailer(?![\W_]+park)|featurette)(?:[\W_]|$)', re.I)
EPISODE = re.compile(r'(?:^|[\W_])(?:s(\d{1,2})[\W_]?e(\d{1,3})|(\d{1,2})x(?!26[45])(\d{2,3}))(?!\d)', re.I)
SEASON_DIR = re.compile(r'(?:season|series)[\W_]*\d|(?:^|[\W_])s\d{1,2}(?:[\W_]|$)', re.I)
QUALITY = re.compile(r'(?:^|[\W_])(?:\d{3,4}p|4k|uhd|blu-?ray|b[rd]-?rip|web-?(?:rip|dl)|hdrip|dvd-?rip|x26[45]|'
                     r'h\W?26[45]|hevc|xvid|remastered|criterion|unrated|extended|proper)(?:[\W_]|$)', re.I)


# ---------- drives ----------

def list_volumes():
    """Connected drives as {volume id: {mount, label}}. The id survives letter changes."""
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    old_mode = k.SetErrorMode(1)  # no "insert a disk" popups
    out = {}
    try:
        mask = k.GetLogicalDrives()
        for i in range(26):
            mount = chr(65 + i) + ':\\'
            if not mask >> i & 1 or k.GetDriveTypeW(mount) not in (2, 3):
                continue
            guid, label = ctypes.create_unicode_buffer(64), ctypes.create_unicode_buffer(261)
            if (k.GetVolumeNameForVolumeMountPointW(mount, guid, 64) and
                    k.GetVolumeInformationW(mount, label, 261, None, None, None, None, 0)):
                out[guid.value] = {'mount': mount, 'label': label.value or 'Unnamed drive'}
    finally:
        k.SetErrorMode(old_mode)
    return out


def split_path(path, vols):
    """(volume id, path relative to it) or None."""
    path = os.path.abspath(path)
    for vid, v in vols.items():
        if (os.path.normcase(path).rstrip('\\') + '\\').startswith(os.path.normcase(v['mount'])):
            return vid, path[len(v['mount']):].strip('\\')
    return None


def is_under(path, folder):
    """True if path is the folder or inside it. An empty folder means the whole drive."""
    path, folder = os.path.normcase(path).rstrip('\\'), os.path.normcase(folder).rstrip('\\')
    return not folder or path == folder or path.startswith(folder + '\\')


def named_after(folder, title):
    """True if the folder's name holds the title as whole words. "Favorites" does not hold "It"."""
    words = [norm_title(w) for w in re.split(r"[^\w']+|_+", os.path.basename(folder).replace('&', ' and '))]
    return norm_title(title) in {''.join(words[a:b]) for a in range(len(words)) for b in range(a + 1, len(words) + 1)} - {''}


def shelf_of(path, title):
    """The folder a movie or show was put in, above the folders that are only its own."""
    folder = os.path.dirname(path)
    while SEASON_DIR.search(os.path.basename(folder)) or named_after(folder, title):
        folder = os.path.dirname(folder)
    return folder


def own_folder(files, taken):
    """The folder that holds one movie and nothing else, so sharing it shares only that movie."""
    problem = 'The file for this movie is not reachable right now.'
    mine, taken = {os.path.normcase(i['path']) for i in files if i['path']}, list(taken)
    for i in files:
        if i['status'] != 'ok':
            continue
        folder = os.path.dirname(i['path'])
        if os.path.dirname(folder) == folder or any(is_under(t, folder) for t in taken):
            problem = f'This movie sits loose in {folder}, so sharing it would share everything there. Give it a folder of its own first.'
            continue
        for d, dirs, names in os.walk(folder):
            dirs[:] = [x for x in dirs if x.lower() not in EXTRA_DIRS]
            if any(os.path.splitext(n)[1].lower() in VIDEO | OTHER_VIDEO and not EXTRA.search(n)
                   and os.path.normcase(os.path.join(d, n)) not in mine for n in names):
                problem = f'Other videos are in {folder} too, and would be shared with it. Give this movie a folder of its own first.'
                break
        else:
            # A folder with a general name may receive other movies later, and they would be shared silently.
            if any(named_after(folder, t) for t in (i['title'], parse_name(i['path'])[0])):
                return folder
            problem = f'{folder} is not named after this movie, so other videos could end up there and be shared. Rename it first.'
    raise ValueError(problem)


# ---------- names ----------

def parse_name(path):
    """Best-effort (title, year, is_tv) from a file path."""
    parts = path.replace('/', '\\').split('\\')
    stem, folder = os.path.splitext(parts[-1])[0], parts[-2] if len(parts) > 1 else ''
    ep = EPISODE.search(stem)
    tv = bool(ep) or any(SEASON_DIR.search(p) for p in parts[:-1][-2:])
    if ep:
        title = _tidy(stem[:ep.start()]) or _tidy(folder)
        s, e = (ep[1], ep[2]) if ep[1] else (ep[3], ep[4])
        return f'{title} S{int(s):02}E{int(e):02}', None, True
    title, year = _title_year(stem)
    if year is None and not tv:
        t2, y2 = _title_year(folder)
        if y2:
            title, year = t2, y2
    return title or stem, year, tv


def _title_year(text):
    text = re.sub(r'^\s*(?:\[[^\]]*\]\s*)?(?:www[. ]\S+(?:\s\S+)?\s+-\s+)?', '', text)
    q = QUALITY.search(text)
    head = text[:q.start()] if q and q.start() > 0 else text
    top = time.localtime().tm_year + 1
    years = [m for m in re.finditer(r'(?<!\d)(?:19|20)\d\d(?!\d)', head)
             if m.start() > 0 and 1900 <= int(m[0]) <= top]
    if years:
        return _tidy(head[:years[-1].start()]), int(years[-1][0])
    return _tidy(head), None


def _tidy(s):
    return re.sub(r'\s+', ' ', re.sub(r'[._]+', ' ', s)).strip(' -([{')


def norm_title(s):
    s = unicodedata.normalize('NFKD', s or '').lower().replace('&', 'and')
    s = ''.join(c for c in s if c.isalnum() or c.isspace())
    return re.sub(r'^(the|a|an) ', '', ' '.join(s.split())).replace(' ', '')


# ---------- catalog ----------

class Catalog:
    def __init__(self, path, volumes=list_volumes):
        self.path, self.volumes = path, volumes
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with closing(self.db()) as c, c:
            c.executescript('''
                pragma journal_mode=wal;
                create table if not exists volumes(id text primary key, label text, mount text, last_seen real);
                create table if not exists files(vol text, key text, rel text, name text, size int, mtime real,
                    first_seen real, last_seen real, present int, primary key(vol, key));
                create index if not exists by_name on files(name, size);
                create table if not exists roots(vol text, key text, rel text, primary key(vol, key));
                create table if not exists adds(vol text, key text, tries int, last_try real, primary key(vol, key));
                create table if not exists settings(k text primary key, v text);''')

    def db(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def setting(self, k, default=None):
        with closing(self.db()) as c:
            r = c.execute('select v from settings where k=?', (k,)).fetchone()
        return r['v'] if r else default

    def set_setting(self, k, v):
        with closing(self.db()) as c, c:
            c.execute('insert or replace into settings values(?,?)', (k, v))

    def note_volumes(self):
        vols = self.volumes()
        known = self.known_volumes()
        new = [(k, v['label'], v['mount'], time.time()) for k, v in vols.items()
               if k not in known or (known[k]['label'], known[k]['mount']) != (v['label'], v['mount'])]
        if new:
            with closing(self.db()) as c, c:
                c.executemany('insert or replace into volumes values(?,?,?,?)', new)
        return vols

    def known_volumes(self):
        with closing(self.db()) as c:
            return {r['id']: dict(r) for r in c.execute('select * from volumes')}

    def roots(self):
        with closing(self.db()) as c:
            return [dict(r) for r in c.execute('select * from roots order by rel')]

    def add_root(self, path, whole=False):
        vols = self.volumes()
        if not os.path.isdir(path):
            raise ValueError('That folder does not exist or its drive is not connected.')
        hit = split_path(path, vols)
        if not hit:
            raise ValueError(f'{NAME} can check drives inside or plugged into this PC, but not network folders.')
        if not hit[1] and not whole:
            raise ValueError('Pick a folder rather than a whole drive. Use "Search every drive" for that.')
        with closing(self.db()) as c, c:
            c.execute('insert or replace into roots values(?,?,?)', (hit[0], hit[1].lower(), hit[1]))

    def remove_root(self, vol, key):
        with closing(self.db()) as c, c:
            c.execute('delete from roots where vol=? and key=?', (vol, key))

    def detect_roots(self, plex_locations, guess=True):
        """Check the folders Plex watches. On the first run, also those that look like media."""
        windows = os.environ.get('SystemDrive', 'C:') + '\\'
        found = [p for p in plex_locations if os.path.isdir(p) and os.path.normcase(p) != os.path.normcase(windows)]
        vols = self.volumes()
        for v in vols.values() if guess else ():
            if 'google drive' in v['label'].lower():   # reading files there would download them
                continue
            try:
                found += [e.path for e in os.scandir(v['mount']) if e.is_dir() and MEDIA_FOLDER.search(e.name)]
            except OSError:
                pass
        kept = [vols[r['vol']]['mount'] + r['rel'] for r in self.roots() if r['vol'] in vols]
        for p in sorted(set(found), key=len):
            if not any(is_under(p, k) for k in kept):
                kept.append(p)
                try:
                    self.add_root(p, whole=True)        # a whole drive only if Plex itself watches all of it
                except ValueError:
                    pass        # a network folder

    def scan(self, whole_drives=False, progress=None, drive_done=None):
        """Walk watched folders (or whole drives), one thread per drive. Each drive is saved as it finishes."""
        vols = self.note_volumes()
        jobs = collections.defaultdict(list)
        if whole_drives:
            jobs.update({vid: [''] for vid in vols})
        else:
            for r in self.roots():
                if r['vol'] in vols:
                    jobs[r['vol']].append(r['rel'])
        if not jobs:
            return
        counts, waiting = collections.Counter(), {vols[vid]['label'] for vid in jobs}
        report = progress and (lambda: progress(sum(counts.values()), sorted(waiting)))

        def work(vid):
            out = []
            for rel in jobs[vid]:
                out.append((rel, *self._walk(vols[vid]['mount'], rel, vid, counts, report)))
            return vid, out

        with ThreadPoolExecutor(len(jobs)) as ex:
            for done in as_completed([ex.submit(work, vid) for vid in jobs]):
                vid, results = done.result()
                # If the drive vanished or changed letter mid-scan, trust nothing it reported.
                if self.volumes().get(vid, {}).get('mount') == vols[vid]['mount']:
                    for rel, files, unread in results:
                        self._store(vid, rel, files, unread)
                waiting.discard(vols[vid]['label'])
                if drive_done:
                    drive_done()

    @staticmethod
    def _walk(mount, rel, vid, counts, progress):
        files, unread, stack = [], [], [rel]
        while stack:
            d = stack.pop()
            try:
                with os.scandir(os.path.join(mount, d)) as it:
                    entries = list(it)
            except FileNotFoundError:
                if not os.path.isdir(mount):
                    unread.append(d.lower())
                continue
            except OSError:
                unread.append(d.lower())
                continue
            for e in entries:
                try:
                    e.name.encode('utf-8')
                except UnicodeEncodeError:
                    continue    # a broken name cannot be stored or shown
                p = os.path.join(d, e.name)
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.is_junction() or e.name.lower() in SKIP_DIRS:
                            unread.append(p.lower())
                        else:
                            stack.append(p)
                    elif os.path.splitext(e.name)[1].lower() in VIDEO:
                        st = e.stat()
                        if st.st_size >= MIN_INDEX:
                            files.append((p, e.name, st.st_size, st.st_mtime))
                            counts[vid] += 1
                except OSError:
                    unread.append(p.lower())
            if progress:
                progress()
        return files, unread

    def _store(self, vid, root, files, unread):
        now = time.time()
        with closing(self.db()) as c, c:
            c.executemany('''insert into files values(?,?,?,?,?,?,?,?,1) on conflict(vol,key) do update set
                rel=excluded.rel, name=excluded.name, size=excluded.size, mtime=excluded.mtime,
                last_seen=excluded.last_seen, present=1
                where present=0 or size<>excluded.size or mtime<>excluded.mtime or rel<>excluded.rel''',
                          [(vid, p.lower(), p, n.lower(), s, m, now, now) for p, n, s, m in files])
            seen = {f[0].lower() for f in files}
            for r in c.execute('select key from files where vol=? and present=1', (vid,)).fetchall():
                k = r['key']
                if (k not in seen and (not root or is_under(k, root)) and
                        not any(not u or is_under(k, u) for u in unread)):
                    c.execute('update files set present=0, last_seen=? where vol=? and key=?', (now, vid, k))
            c.execute('delete from files where present=0 and last_seen<?', (now - 30 * 86400,))

    def files(self):
        with closing(self.db()) as c:
            return [dict(r) for r in c.execute('select * from files where present=1')]

    def adds(self):
        with closing(self.db()) as c:
            return {(r['vol'], r['key']): dict(r) for r in c.execute('select * from adds')}

    def record_add(self, vol, key, scanned):
        """Note the time of every attempt, but count only those where Plex really scanned."""
        with closing(self.db()) as c, c:
            c.execute('''insert into adds values(?,?,?,?) on conflict(vol,key) do update set
                tries=tries+excluded.tries, last_try=excluded.last_try''', (vol, key, int(scanned), time.time()))

    def reset_add(self, vol, key):
        with closing(self.db()) as c, c:
            c.execute('delete from adds where vol=? and key=?', (vol, key))


# ---------- Plex ----------

def _registered(hive, name):
    """A folder Plex noted in the Windows registry, or None."""
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(hive, r'Software\Plex, Inc.\Plex Media Server', 0, winreg.KEY_READ | view) as k:
                return str(winreg.QueryValueEx(k, name)[0]) or None
        except OSError:
            pass


def plex_data():
    """Plex's data folder. People with large libraries often move it to another drive."""
    base = _registered(winreg.HKEY_CURRENT_USER, 'LocalAppDataPath') or os.environ.get('LOCALAPPDATA', '')
    return os.path.join(base, 'Plex Media Server')


class Plex:
    def __init__(self, db_path=None, scanner=None):
        self.db_path = db_path or os.path.join(
            plex_data(), 'Plug-in Support', 'Databases', 'com.plexapp.plugins.library.db')
        self.scanner = scanner or os.path.join(
            _registered(winreg.HKEY_LOCAL_MACHINE, 'InstallFolder') or r'C:\Program Files\Plex\Plex Media Server',
            'Plex Media Scanner.exe')
        self.shared_base = None     # the empty folder that marks the library movies are shared from
        self.shared = {'folders': [], 'leaving': []}
        self.trash = []             # entries Plex means to forget, because it could not reach their files

    def read(self):
        """(locations, parts) from Plex's database, which is opened for reading only."""
        if not os.path.isfile(self.db_path):
            raise FileNotFoundError("Plex's library database was not found on this computer.")
        uri = 'file:' + self.db_path.replace('\\', '/').replace('%', '%25').replace('#', '%23').replace('?', '%3f')
        # With no -wal file Plex is closed; immutable then stops SQLite creating helper files in Plex's folder.
        mode = '?mode=ro' if os.path.exists(self.db_path + '-wal') else '?mode=ro&immutable=1'
        with closing(sqlite3.connect(uri + mode, uri=True, timeout=10)) as db:
            db.text_factory = lambda b: b.decode('utf-8', 'replace')
            db.row_factory = sqlite3.Row
            db.execute('begin')     # both answers come from the same moment
            locations = [dict(r) for r in db.execute(
                '''select l.library_section_id section, l.root_path path, s.name name, s.section_type type
                   from section_locations l join library_sections s on s.id=l.library_section_id
                   where s.section_type in (1,2)''')]
            parts = [dict(r) for r in db.execute(
                '''select m.library_section_id section, m.id item, m.metadata_type type, m.title title, m.year year, m."index" ep,
                          season."index" season, show.title show, show.id show_id, p.file path, p.size size,
                          coalesce(p.deleted_at, mi.deleted_at, m.deleted_at) is not null trashed
                   from media_parts p join media_items mi on p.media_item_id=mi.id
                   join metadata_items m on mi.metadata_item_id=m.id
                   join library_sections s on s.id=m.library_section_id
                   left join metadata_items season on m.metadata_type=4 and season.id=m.parent_id
                   left join metadata_items show on show.id=season.parent_id
                   where p.file<>'' and s.section_type in (1,2) and m.metadata_type in (1,4)''')]
        for p in parts:
            if p['path'].startswith('\\\\?\\') and p['path'][5:6] == ':':     # how Plex writes very long paths
                p['path'] = p['path'][4:]
            if p['type'] == 4:
                p['title'] = f"{p['show'] or 'Unknown show'} S{p['season'] or 0:02}E{p['ep'] or 0:02} {p['title'] or ''}".strip()
        # Shared movies are second listings of files that are already in the main libraries, so keep them apart.
        mark = os.path.normcase(self.shared_base or '')
        ids = {l['section'] for l in locations if mark and os.path.normcase(l['path']) == mark}
        self.trash = [p for p in parts if p['trashed'] and p['section'] not in ids]
        parts = [p for p in parts if not p['trashed']]
        folders = [l['path'] for l in locations if l['section'] in ids and os.path.normcase(l['path']) != mark]
        self.shared = {'folders': folders, 'leaving': [
            p['path'] for p in parts if p['section'] in ids and not any(is_under(p['path'], f) for f in folders)]}
        return [l for l in locations if l['section'] not in ids], [p for p in parts if p['section'] not in ids]

    def running(self):
        try:
            with socket.create_connection(('127.0.0.1', 32400), 1):
                return True
        except OSError:
            return False

    def can_scan(self):
        return os.path.isfile(self.scanner)

    def scan(self, section, folder):
        r = subprocess.run([self.scanner, '--scan', '--section', str(section), '--directory', folder],
                           capture_output=True, timeout=300, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if r.returncode:
            raise RuntimeError(f'Plex scanner stopped with code {r.returncode}')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None     # the key must never follow a redirect elsewhere


class PlexApi:
    """Library folders, through Plex's own local API.

    Uses the key Plex keeps on this computer for local tools. It is read when needed,
    sent only to this computer, and never stored or logged.
    """

    def __init__(self, token_path=None, base='http://127.0.0.1:32400'):
        self.token_path = token_path or os.path.join(plex_data(), '.LocalAdminToken')
        self.base, self.shared_base = base, None
        # Plex's certificate is made out to a web address, never to this PC, so there is no name to check. The key stays on this PC.
        secure = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        secure.check_hostname = False
        secure.verify_mode = ssl.CERT_NONE
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=secure), _NoRedirect)

    def available(self):
        return os.path.isfile(self.token_path)

    def _call(self, method, path, params=()):
        try:
            with open(self.token_path, encoding='utf-8') as f:
                token = f.read().strip()
        except OSError:
            raise ValueError(f'Plex did not leave a local key on this computer, so {NAME} cannot change its folders.')
        path += '?' + urllib.parse.urlencode(list(params), quote_via=urllib.parse.quote) if params else ''
        # A Plex set to "Secure connections: Required" hangs up on a plain one. Only questions are asked both ways: a change is sent once.
        now = self.base
        other = now.replace('http:', 'https:') if now.startswith('http:') else now.replace('https:', 'http:')
        for base in (now, other) if method == 'GET' else (now,):
            req = urllib.request.Request(base + path, method=method, headers={
                'X-Plex-Token': token, 'X-Plex-Client-Identifier': CLIENT, 'Accept': 'application/json'})
            try:
                with self.opener.open(req, timeout=20) as resp:
                    self.base = base
                    return resp.read()
            except urllib.error.HTTPError as e:
                raise ValueError('Plex did not accept its own local key. Restart Plex Media Server and try again.' if e.code in (401, 403)
                                 else 'Plex is still starting. Give it a minute.' if e.code == 503
                                 else f'Plex answered with error {e.code}.') from None
            except (OSError, http.client.HTTPException) as e:
                why = e.reason if isinstance(e, urllib.error.URLError) else e
                if not isinstance(why, (ConnectionResetError, ConnectionAbortedError, ssl.SSLError, http.client.HTTPException)):
                    break       # closed or very slow, so the other way will not help
        raise ValueError('Plex Media Server is not answering. Check that it is running.')

    def _get(self, path, params=()):
        try:
            return json.loads(self._call('GET', path, params))['MediaContainer']
        except (KeyError, TypeError, json.JSONDecodeError):
            raise ValueError(f'Plex gave an answer that {NAME} does not understand.') from None

    def sections(self):
        found = self._get('/library/sections').get('Directory', [])
        return {int(d['key']): {'name': d['title'], 'type': d['type'], 'agent': d['agent'], 'scanner': d.get('scanner'),
                                'language': d.get('language'), 'refreshing': bool(d.get('refreshing')),
                                'folders': [l['path'] for l in d.get('Location', [])]} for d in found}

    def shared(self):
        """The library made for sharing, known by its marker folder so that renaming it is fine."""
        mark = os.path.normcase(self.shared_base)
        return next((k for k, s in self.sections().items() if mark in map(os.path.normcase, s['folders'])), None)

    def share(self, folder):
        section = self.shared()
        if section is None:
            # Set up like the person's own movie library. One for home videos has no agent, so it is the last choice.
            like = min((s for s in self.sections().values() if s['type'] == 'movie'),
                       key=lambda s: s['agent'].endswith('.none'), default=None)
            if not like:
                raise ValueError('Plex has no movie library yet.')
            os.makedirs(self.shared_base, exist_ok=True)
            self._call('POST', '/library/sections', [
                ('name', SHARED), ('type', 'movie'), ('agent', like['agent']), ('scanner', like['scanner'] or 'Plex Movie'),
                ('language', like['language'] or 'en-US'), ('location', self.shared_base), ('location', folder)])
            section = self.shared()
            if section is None or not self._same(section, [self.shared_base, folder]):
                raise ValueError(f'Plex did not set up the {SHARED} library correctly. Check it in Plex before inviting anyone.')
        else:
            self.change(section, add=[folder])
        self.refresh(section, folder)

    def unshare(self, folders):
        section = self.shared()
        if section is not None:
            self.change(section, remove=folders)
            self.refresh(section)

    def library(self):
        """Every movie and show, as Plex describes it."""
        cards = []
        for d in self._get('/library/sections').get('Directory', []):
            if d['type'] not in ('movie', 'show') or os.path.normcase(self.shared_base or '') in {
                    os.path.normcase(l['path']) for l in d.get('Location', [])}:
                continue
            tv = d['type'] == 'show'
            for m in self._get(f'/library/sections/{int(d["key"])}/all', [('type', 2 if tv else 1)]).get('Metadata', []):
                def tags(name):
                    return [t['tag'] for t in m.get(name, [])]
                cards.append({
                    'key': str(m['ratingKey']), 'tv': tv, 'title': m.get('title', ''), 'sort': m.get('titleSort') or m.get('title', ''),
                    'year': m.get('year'), 'summary': m.get('summary', ''), 'minutes': round(m.get('duration', 0) / 60000),
                    'rating': m.get('audienceRating') or m.get('rating'), 'certificate': m.get('contentRating'),
                    'genres': tags('Genre'), 'directors': tags('Director'), 'cast': tags('Role'),
                    'added': m.get('addedAt', 0), 'thumb': m.get('thumb')})
        return cards

    def identify(self, key, title, year):
        """Give a title Plex did not recognise its real name and poster, if there is no doubt. True if changed."""
        path = f'/library/metadata/{key}'

        found = self._get(path)
        if not (found.get('Metadata') or [{}])[0].get('guid', '').startswith('local://'):
            return False        # already recognised, or chosen by hand
        if self.sections().get(found.get('librarySectionID'), {}).get('agent', '').endswith('.none'):
            return False        # a library of home videos, which are not in any film database
        # Plex's own best guess first, then a search for the name in the file.
        for params in ([], [('manual', 1), ('title', title), ('year', year or '')]):
            found = self._get(path + '/matches', params).get('SearchResult') or [{}]
            best, same = found[0], [m for m in found if norm_title(m.get('name')) == norm_title(title)]
            # Without a year in the file name, two films with this title leave doubt.
            if best in same and best.get('guid') and (abs(int(best.get('year') or 0) - year) <= 1 if year else len(same) == 1):
                self._call('PUT', path + '/match', [('guid', best['guid']), ('name', best['name'])])
                return True
        return False

    def tuck_away(self, section, kind, title, keys):
        """Fold titles into one collection that hides them. Deleting the collection brings them back."""
        found = self._get(f'/library/sections/{section}/collections').get('Metadata', [])
        hidden = set()
        for c in found:
            if str(c.get('collectionMode')) == '1':
                inside = self._get(f'/library/collections/{c["ratingKey"]}/children')
                hidden |= {str(m['ratingKey']) for m in inside.get('Metadata', [])}
        keys = sorted(set(keys) - hidden)
        if not keys:
            return
        uri = f'server://{self._get("/identity")["machineIdentifier"]}/com.plexapp.plugins.library/library/metadata/{",".join(keys)}'
        mine = next((c['ratingKey'] for c in found if c['title'] == title), None)
        if mine:
            self._call('PUT', f'/library/collections/{mine}/items', [('uri', uri)])
        else:
            made = json.loads(self._call('POST', '/library/collections', [
                ('type', kind), ('title', title), ('smart', 0), ('sectionId', section), ('uri', uri)]))
            mine = made['MediaContainer']['Metadata'][0]['ratingKey']
        self._call('PUT', f'/library/metadata/{mine}/prefs', [('collectionMode', 1)])

    def poster(self, thumb):
        return self._call('GET', '/photo/:/transcode', [
            ('width', 300), ('height', 450), ('minSize', 1), ('upscale', 1), ('url', thumb)])

    def web_page(self, key):
        """Address of a title in Plex on this computer, or on Plex's site if a browser would warn about the local one."""
        server = self._get('/identity').get('machineIdentifier', '')
        page = 'https://app.plex.tv/desktop/' if self.base.startswith('https:') else self.base + '/web/index.html'
        return f'{page}#!/server/{server}/details?key=%2Flibrary%2Fmetadata%2F{key}'

    def change(self, section, add=(), remove=()):
        """Add or remove library folders. Returns (before, after). Plex needs the full list every time."""
        lib = self.sections().get(section)
        if not lib:
            raise ValueError('Plex no longer has that library.')
        before, drop = lib['folders'], {os.path.normcase(p) for p in remove}
        after = [p for p in before if os.path.normcase(p) not in drop]
        for p in add:
            if not os.path.isdir(p):
                raise ValueError(f'{p} is not reachable right now.')
            if os.path.normcase(p) not in {os.path.normcase(x) for x in after}:
                after.append(p)
        if not after:
            raise ValueError(f'{lib["name"]} would be left without any folder.')
        if after == before:
            return before, before
        self._put(section, lib['agent'], after)
        if self._same(section, after):
            return before, after
        self._put(section, lib['agent'], before)
        raise ValueError(f'Plex did not accept the change to {lib["name"]}, so its folders were put back.'
                         if self._same(section, before) else
                         f'Plex did not accept the change to {lib["name"]}. Check its folders in Plex.')

    def _put(self, section, agent, folders):
        self._call('PUT', f'/library/sections/{section}', [('agent', agent)] + [('location', p) for p in folders])

    def _same(self, section, folders):
        now = self.sections().get(section, {}).get('folders', [])
        return {os.path.normcase(p) for p in now} == {os.path.normcase(p) for p in folders}

    def refresh(self, section, folder=None):
        self._call('GET', f'/library/sections/{section}/refresh', [('path', folder)] if folder else ())


# ---------- matching ----------

def looks_unfinished(path, size):
    """Download apps can reserve full size up front; unwritten areas read as zeros."""
    try:
        with open(path, 'rb') as f:
            for i in range(20):
                f.seek(int(size * i / 20) // 4096 * 4096)
                if not any(f.read(4096)):
                    return True
        return False
    except OSError:
        return True  # locked or unreadable: not ready


def being_written(path):
    """True while another program, such as a download app, has the file open for writing."""
    if os.name != 'nt':
        return False
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateFileW.restype = ctypes.c_void_p
    k.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                              ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    # Read access, sharing only reading and deleting: refused if anyone holds the file for writing.
    h = k.CreateFileW('\\\\?\\' + path if path[1:2] == ':' else path, 0x80000000, 1 | 4, None, 3, 0, None)
    if h in (None, ctypes.c_void_p(-1).value):
        return ctypes.get_last_error() == 32
    k.CloseHandle(h)
    return False


def item_id(*bits):
    return hashlib.sha1('|'.join(map(str, bits)).encode('utf-8', 'replace')).hexdigest()[:16]


class Matcher:
    """Combines the catalog with Plex's records into the list the page shows."""

    def __init__(self, catalog, plex):
        self.catalog, self.plex, self.finished = catalog, plex, {}

    def build(self):
        vols = self.catalog.note_volumes()
        known = self.catalog.known_volumes()
        locations, parts = self.plex.read()
        files, roots, adds = self.catalog.files(), self.catalog.roots(), self.catalog.adds()

        for f in files:
            f['online'] = f['vol'] in vols
            mount = (vols if f['online'] else known)[f['vol']]['mount']
            f['path'], f['label'] = mount + f['rel'], known[f['vol']]['label']
        # Files outside the watched folders are only as fresh as the last full search, so check before relying on them.
        names = {os.path.basename(p['path']).lower() for p in parts}
        titles = {norm_title(p['title']) for p in parts if p['type'] == 1}

        def stale(f):
            return (f['online'] and not any(r['vol'] == f['vol'] and is_under(f['key'], r['key']) for r in roots)
                    and (f['name'] in names or norm_title(parse_name(f['path'])[0]) in titles)
                    and not os.path.isfile(f['path']))
        files = [f for f in files if not stale(f)]
        by_path = {os.path.normcase(f['path']): f for f in files if f['online']}
        by_name, by_title = collections.defaultdict(list), collections.defaultdict(list)
        any_size = collections.defaultdict(list)
        for f in files:
            by_name[f['name'], f['size']].append(f)
            any_size[f['name']].append(f)
            f['title'], f['year'], f['tv'] = parse_name(f['path'])
            if not f['tv'] and f['year']:
                by_title[norm_title(f['title'])].append(f)

        shares, items, used, queue = {}, [], set(), []
        recorded = {os.path.normcase(p['path']) for p in parts}
        held = {(p['section'], os.path.normcase(p['path'])) for p in parts}
        absent = {os.path.normcase(f['path']) for f in files if not f['online']}
        spots, fates = [], []
        for p in parts + self.plex.trash:
            status, path, f = self._locate(p, vols, by_path, by_name, by_title, shares, any_size)
            spots.append((p, status, path, f))
            if status != 'ok':
                safe = bool(path) and status != 'unplugged' and (p['section'], os.path.normcase(path)) in held
                fates.append((p['path'], 'safe' if safe else 'lost' if status in ('gone', 'othercopy') else 'waiting'))
            if p['trashed']:        # not shown, but its old folder stays for as long as it may be needed
                continue
            if f:
                used.add((f['vol'], f['key']))
            label = f['label'] if f else self._label(path, vols)
            items.append({'id': item_id('p', p['item'], p['path']), 'title': p['title'], 'year': p['year'],
                          'tv': p['type'] == 4, 'status': status, 'path': path, 'plexPath': p['path'],
                          'drive': label, 'size': p['size'], 'item': p['item'],
                          'plex': str(p['show_id'] or p['item'])})
            if status in ('shifted', 'moved') and os.path.normcase(p['path']) in absent:
                items[-1]['away'] = True        # a copy. The original is on a drive that is not connected
            add = f and status == 'ok' and adds.get((f['vol'], f['key']))
            if add and add['tries'] and time.time() - add['last_try'] < RECENT:
                items[-1]['arrived'] = add['last_try']
            # Plex has only the old location. If the file now sits in a folder it watches, it can be added there.
            if f and f['online'] and status in ('moved', 'shifted') and os.path.normcase(f['path']) not in recorded:
                root = self._root(f, roots)
                if root:
                    f['tv'] = p['type'] == 4
                    self._offer(items[-1], f, root, locations, adds, queue)
        fine = {i['item'] for i in items if i['status'] == 'ok'}
        for i in items:
            i['spare'] = i['status'] != 'ok' and i.pop('item') in fine
            i.pop('item', None)
        items = self._merge(items)
        for i in items:
            if not i['tv'] and i['path'] and any(is_under(i['path'], s) for s in self.plex.shared['folders']):
                i['shared'] = True

        for f in files:
            if (f['vol'], f['key']) in used:
                continue
            root = self._root(f, roots)
            if root and not f['tv'] and {l['type'] for l in locations if is_under(f['path'], l['path'])} == {2}:
                f['tv'] = True      # whatever its name, only a TV library watches this folder
            row = {'id': item_id('f', f['vol'], f['key']), 'title': f['title'], 'year': f['year'], 'tv': f['tv'],
                   'path': f['path'], 'drive': f['label'], 'size': f['size'], 'added': f['first_seen']}
            inside = f['key'][len(root['key']):].strip('\\').split('\\')[:-1] if root else []
            # Extras sit inside a title's own folder. Right below the watched folder, it is a show with such a name.
            if not root or f['size'] < (MIN_INDEX if f['tv'] else MIN_NEW) or EXTRA.search(f['name']) or EXTRA_DIRS & set(inside[1:] if f['tv'] else inside):
                row['status'] = 'file' if f['online'] else 'file-offline'
            elif not f['online']:
                row['status'] = 'file-offline'
            else:
                row['status'] = self._offer(row, f, root, locations, adds, queue)
                row['root'] = vols[f['vol']]['mount'] + root['rel']
            items.append(row)

        # Plex scans whole folders, so a finished file waits while others in its folder are still arriving.
        rows = {i['id']: i for i in items}
        arriving = [q['folder'] for q in queue if q['status'] == 'downloading' and time.time() - q['mtime'] < 86400]
        for q in queue:
            if (q['status'] == 'ready' and any(is_under(a, q['folder']) for a in arriving)
                    and not any(is_under(top, q['folder']) for top in q['tops'].values())):
                q['status'] = 'held'
                rows.get(q['id'], {})['held'] = True

        twins = self._twins(parts)
        tuck, libraries, right = collections.defaultdict(set), {l['section']: l['name'] for l in locations}, {}
        for p in sorted(parts, key=lambda p: str(p['show_id'] or p['item']) in twins):      # the right listings first
            key, path = str(p['show_id'] or p['item']), os.path.normcase(p['path'])
            if key in twins:
                tuck[p['section'], 2 if p['type'] == 4 else 1, right.get(path, 'the other library')].add(key)
            else:
                right[path] = libraries.get(p['section'], 'the other library')
        return {'items': items, 'queue': queue, 'twins': twins, 'tuck': dict(tuck),
                'folders': self._folders(locations, roots, vols, known, self._moves(spots, locations, vols, absent), items, fates),
                'drives': [{'label': v['label'], 'mount': v['mount'], 'online': k in vols}
                           for k, v in sorted(known.items(), key=lambda x: x[1]['mount'])]}

    @staticmethod
    def _root(f, roots):
        return next((r for r in roots if r['vol'] == f['vol'] and is_under(f['key'], r['key'])), None)

    def _offer(self, row, f, root, locations, adds, queue):
        """Queue a file for Plex if a library watches its folder. Returns how ready it is."""
        add = adds.get((f['vol'], f['key']))
        state, sections = self._readiness(f, root, locations, add)
        row['canAdd'] = bool(sections)
        if 'due' in f:
            row['due'] = f['due']
        elif state == 'downloading':
            row['idle'] = int((time.time() - f['mtime']) // 86400)      # days without anything new
        if sections:
            queue.append({'id': row['id'], 'vol': f['vol'], 'key': f['key'], 'sections': sections, 'status': state, 'mtime': f['mtime'],
                          'folder': os.path.dirname(f['path']),
                          'tops': {l['section']: l['path'] for l in locations if is_under(f['path'], l['path'])}, 'last_try': add['last_try'] if add else 0})
        return state

    @staticmethod
    def _twins(parts):
        """Titles to leave off the poster wall, because Plex lists the same files as both a movie and a show."""
        shows, movies = collections.defaultdict(set), collections.defaultdict(set)
        for p in parts:
            (shows if p['type'] == 4 else movies)[str(p['show_id'] or p['item'])].add(os.path.normcase(p['path']))
        real = {k: Matcher._episodes(s) for k, s in shows.items()}
        series = set().union(*(s for k, s in shows.items() if real[k]))
        films = set().union(*movies.values()) - series
        return sorted([k for k, s in shows.items() if real[k] is False and s <= films] + [k for k, s in movies.items() if s <= series])

    @staticmethod
    def _episodes(files):
        """True if the files of a Plex show are episodes, False if they are films, None if the names leave doubt."""
        if any(parse_name(f)[2] for f in files):
            return True
        names = [_title_year(os.path.splitext(os.path.basename(f))[0]) for f in files]
        if all(year for _, year in names):
            return False
        starts = {re.split(r'\d', title)[0] if re.search(r'\d', title) and not year else None for title, year in names}
        if len(files) == 1:
            return False if starts == {None} else None
        return True if len(starts) == 1 and starts != {None} else None      # Show - 01, Show - 02

    @staticmethod
    def _merge(items):
        """Plex can hold several records of one file. Show it once, with its best state."""
        rank, best = ['ok', 'shifted', 'moved'], {}
        for i in sorted(items, key=lambda i: rank.index(i['status']) if i['status'] in rank else 9):
            key = (i['title'], os.path.normcase(i['path'])) if i['path'] else i['id']
            if key in best:
                best[key]['stale'] = best[key].get('stale', 0) + 1
                if i.get('canAdd') and best[key]['status'] != 'ok' and not best[key].get('canAdd'):
                    best[key].update(canAdd=True, id=i['id'])
            else:
                best[key] = i
        return list(best.values())

    @staticmethod
    def _label(path, vols):
        return next((v['label'] for v in vols.values() if path and path.lower().startswith(v['mount'].lower())), None)

    @staticmethod
    def _locate(p, vols, by_path, by_name, by_title, shares, any_size):
        path, size = p['path'], p['size']
        f = by_path.get(os.path.normcase(path))
        if f:
            return 'ok', path, f
        drive = os.path.splitdrive(path)[0]
        # Network places are asked once, not once per file: each question can take seconds while they are off.
        if drive not in shares and drive + '\\' not in {v['mount'] for v in vols.values()}:
            shares[drive] = os.path.isdir(drive + '\\')
        if shares.get(drive, True) and os.path.isfile(path):
            return 'ok', path, None
        letter = re.match(r'[A-Za-z]:\\', path)
        if letter:
            for v in vols.values():
                q = v['mount'] + path[3:]
                f = by_path.get(os.path.normcase(q))
                if f and f['size'] == size:
                    return 'shifted', q, f
                try:
                    if not f and os.path.getsize(q) == size:
                        return 'shifted', q, None
                except OSError:
                    pass
        same = by_name.get((os.path.basename(path).lower(), size), [])
        for f in sorted(same, key=lambda f: not f['online']):
            return ('moved' if f['online'] else 'unplugged'), f['path'], f
        if not shares.get(drive, True):
            return 'unplugged', None, None
        # Plex often records a download before it finishes, so its size is wrong. Trust long, single matches.
        name = os.path.basename(path).lower()
        same = [f for f in any_size.get(name, []) if f['online']]
        if len(same) == 1 and len(name) > 20:
            return 'moved', same[0]['path'], same[0]
        if p['type'] == 1 and p['year']:
            for f in by_title.get(norm_title(p['title']), []):
                if f['online'] and abs(f['year'] - p['year']) <= 1:
                    # Not marked as used: this other copy may still need adding to Plex.
                    return 'othercopy', f['path'], None
        return 'gone', None, None

    def _readiness(self, f, root, locations, add):
        tv = f['tv'] or bool(re.match(r'tv\b|tv[ _-]?shows?$', os.path.basename(root['rel']), re.I))
        here = [l for l in locations if is_under(f['path'], l['path'])]
        sections = sorted({l['section'] for l in here if l['type'] == (2 if tv else 1)})
        if TEMP_DIRS & set(os.path.dirname(f['key']).split('\\')):
            return 'downloading', sections
        try:        # a folder listing can lag behind while a file is still being written
            now = os.stat(f['path'])
            f['size'], f['mtime'] = now.st_size, now.st_mtime
        except OSError:
            pass
        quiet = time.time() - f['mtime']
        if 0 <= quiet < SETTLE:
            if sections:        # otherwise it is not on its way to Plex
                f['due'] = f['mtime'] + SETTLE
            return 'downloading', sections
        if 0 <= quiet < LOCKED and being_written(f['path']):
            if sections:
                f['due'] = f['mtime'] + LOCKED
            return 'downloading', sections
        if not sections:
            return 'unwatched', []
        stamp = (f['size'], f['mtime'])
        if self.finished.get(f['path']) != stamp:
            if looks_unfinished(f['path'], f['size']):
                return 'downloading', sections
            self.finished[f['path']] = stamp
        hidden = f['name'].startswith('.')  # Plex appears to ignore these
        return ('refused' if hidden or add and add['tries'] >= MAX_TRIES else 'ready'), sections

    @staticmethod
    def _moves(spots, locations, vols, absent):
        """Follow the files that are no longer where Plex looks for them. Returns
        gone: Plex folders that do not exist, or whose files are all in another folder now: {folder: (new folder, files) or None}
        nowhere: Plex folders with files that are nowhere to be found
        strays: (folder, shelf, file, is it TV) for files that were found again"""
        places = {os.path.normcase(l['path']): l['path'] for l in locations}
        kept, listed, unknown = set(), collections.Counter(), collections.Counter()
        homes, strays = collections.defaultdict(collections.Counter), []
        for p, status, path, f in spots:
            mine = sorted((k for k in places if not (status == 'ok' and k in kept) and is_under(p['path'], k)), key=len)
            if status == 'ok':
                kept.update(mine)
                continue
            listed.update(mine)
            if status not in ('shifted', 'moved'):
                unknown.update(() if f else mine)
                continue
            home = shelf = shelf_of(path, p['show'] or p['title'])
            for k in mine:      # the innermost folder last
                inside = p['path'][len(places[k].rstrip('\\')):]
                same = path[:len(path) - len(inside)] if os.path.normcase(path).endswith(os.path.normcase(inside)) else shelf
                home = same if status == 'shifted' else min(same, shelf, key=len)       # a movie's own folder is not a new home
                home += '\\' if home.endswith(':') else ''
                homes[k][status == 'shifted', home] += 1
            if os.path.normcase(p['path']) not in absent:       # otherwise a copy of what is only unplugged
                strays.append((home, shelf, path, p['type'] == 4))
        gone, nowhere = {}, set()
        for k in places.keys() - kept:
            missing, own = not os.path.isdir(places[k]), {l['section'] for l in locations if os.path.normcase(l['path']) == k}
            (letter, home), n = max(homes[k].items(), key=lambda h: (h[0][0], h[1]), default=((False, ''), 0))
            others = [l for l in locations if l['section'] not in own or os.path.normcase(l['path']) != os.path.normcase(home)]
            around = [l for l in others if is_under(home, l['path'])]
            # A folder of another library in there would get mixed up with this one, unless the old place held it as well.
            old, new = places[k].rstrip('\\'), home.rstrip('\\')
            mixed = [l for l in others if is_under(l['path'], home) and os.path.normcase(l['path']) != k
                     and os.path.normcase(old + l['path'][len(new):]) not in places]
            if missing and letter:      # the same path under another letter is proof enough, unless Plex finds it there anyway
                moved = not mixed and not any(l['section'] in own for l in around)
            else:       # most of its files have to be together, and not just somewhere on a drive
                moved = n * 2 > listed[k] and not mixed and not around and not any(is_under(v['mount'], home) for v in vols.values())
            if missing or moved:
                gone[k] = (home, n) if moved else None
            if unknown[k] * 2 > listed[k]:
                nowhere.add(k)
        return gone, nowhere, strays

    def _offers(self, items, strays, locations, vols, fixed):
        """Folders to add to Plex, with how many files they hold. Never a whole drive, nor a folder that is, holds
        or is inside one that Plex has: that may belong to another library, which would then get mixed up."""
        new = [(i['root'], shelf_of(i['path'], i['title']), i['path'], i['tv']) for i in items if i['status'] == 'unwatched']
        plex = [l['path'] for l in locations]
        taken, rows, seen, free = plex + [v['mount'] for v in vols.values()], {}, set(), {}
        for n, (home, shelf, path, tv) in enumerate(new + strays):
            key = os.path.normcase(path)
            if key in seen or any(is_under(path, f) for f in plex + fixed):
                continue
            seen.add(key)
            while True:     # the largest folder that will do
                if home not in free:
                    free[home] = not any(is_under(t, home) for t in taken)
                if free[home] or len(home) >= len(shelf):
                    break
                home = os.path.join(home, path[len(home):].strip('\\').split('\\')[0])
            if free[home]:
                row = rows.setdefault(os.path.normcase(home), {'path': home, 'drive': self._label(home, vols), 'movies': 0, 'tv': 0, 'lost': 0})
                row['tv' if tv else 'movies'] += 1
                row['lost'] += n >= len(new)
        return list(rows.values())

    def _folders(self, locations, roots, vols, known, moves, items, fates):
        gone, nowhere, strays = moves
        have = {(l['section'], os.path.normcase(l['path'])) for l in locations}
        plex = {}
        for l in locations:
            key = os.path.normcase(l['path'])
            row = plex.setdefault(key, {'path': l['path'], 'libraries': [], 'exists': key not in gone, 'nowhere': key in nowhere,
                                        'now': None, 'count': 0, 'done': True, 'sections': [], 'need': []})
            row['libraries'].append(l['name'])
            row['sections'].append(l['section'])
            if not row['exists']:
                if gone[key]:
                    row['now'], row['count'] = gone[key]
                    if (l['section'], os.path.normcase(row['now'])) not in have:
                        row['need'].append(l['section'])
                        row['done'] = False
                else:
                    row['done'] = False
        for row in plex.values():
            here = collections.Counter(fate for path, fate in fates if is_under(path, row['path']))
            row['waiting'], row['lost'] = here['waiting'], here['lost']
            row['away'] = not row['exists'] and any(i.get('away') and is_under(i['plexPath'], row['path']) for i in items)
            # An old folder may go only when nothing depends on it. With no new home and files
            # unaccounted for, it could simply be a drive that is unplugged.
            row['canForget'] = (not row['exists'] and not here['waiting'] and
                                (row['done'] or (not row['now'] and not here['lost'])))
        watched = [{'vol': r['vol'], 'key': r['key'], 'online': r['vol'] in vols,
                    'path': (vols if r['vol'] in vols else known)[r['vol']]['mount'] + r['rel'],
                    'drive': known[r['vol']]['label']} for r in roots if r['vol'] in known]
        offers = self._offers(items, strays, locations, vols, [r['now'] for r in plex.values() if r['need']])
        libraries = {l['section']: {'id': l['section'], 'name': l['name'], 'tv': l['type'] == 2} for l in locations}
        return {'plex': list(plex.values()), 'watched': watched, 'offers': offers, 'libraries': list(libraries.values())}
