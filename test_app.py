"""Run: python -m unittest -v     (uses temporary folders as pretend drives)"""
import http.client
import json
import os
import shutil
import socketserver
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.parse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import core
from core import Catalog, Matcher, Plex, PlexApi, parse_name
import app
import branding
import window
from app import App, Handler, Server

OLD = time.time() - 3600


class Names(unittest.TestCase):
    def test_titles(self):
        for path, want in {
            r'D:\x\Night.Of.The.Living.Dead.1968.1080p.BrRip.x264.mp4': ('Night Of The Living Dead', 1968, False),
            r'D:\1941 (1979) [1080p]\1941.1979.1080p.mp4': ('1941', 1979, False),
            r'D:\2012.The.Long.Way.Home.1998.2160p.mkv': ('2012 The Long Way Home', 1998, False),
            r'D:\www.Example.org    -    The Vampire Bat 1933 1080p WEB.mkv': ('The Vampire Bat', 1933, False),
            r'D:\Dementia 13 (1963) [1080p]\xy-dementia13.mkv': ('Dementia 13', 1963, False),
            r'D:\Show\Some.Show.S02E05.720p.mkv': ('Some Show S02E05', None, True),
            r'D:\x\Film.Name.2019.DDP5.1x265.mkv': ('Film Name', 2019, False),
        }.items():
            self.assertEqual(parse_name(path), want)


class Look(unittest.TestCase):
    """The folder "brand" has the public name and logo. "mybrand" is there only if someone made their own."""
    folders = [f for f in (os.path.join(branding.HERE, n) for n in ('brand', 'mybrand')) if os.path.isdir(f)]

    def test_page_has_every_part(self):
        for folder in self.folders:
            with self.subTest(folder):
                look = branding.load(folder)
                page = branding.page(look).decode()
                self.assertNotRegex(page, '%[A-Z_]+%')
                self.assertEqual(page.count(look['logo']), 2)       # the page and its tab
                for part in (f'<title>{look["title"]}</title>', f'>{look["name"]}</h1>', *look['accent'], *look['on_accent']):
                    self.assertIn(part, page)
                self.assertTrue(os.path.isfile(look['icon']))

    def test_names_with_special_letters(self):
        page = branding.page({**branding.BRAND, 'name': "Joe's <Films> & more"}).decode()
        self.assertIn('>Joe&#x27;s &lt;Films&gt; &amp; more</h1>', page)

    def test_no_name_is_written_into_the_code(self):
        names = [branding.load(f)['name'] for f in self.folders]
        for file in ('app.py', 'branding.py', 'core.py', 'window.py', 'index.html', 'build.ps1', '.gitignore', 'README.md', 'LICENSE'):
            with self.subTest(file), open(os.path.join(branding.HERE, file), encoding='utf-8') as f:
                text = f.read()
                for name in names[1:] if file in ('README.md', 'LICENSE') else names:       # these two are about the public one
                    self.assertNotIn(name, text)


class Window(unittest.TestCase):
    def test_opens_inside_every_screen(self):
        for name, area, dpi, want in (('large', (0, 0, 1920, 1040), 96, (400, 130, 1120, 780)),
                                      ('small', (0, 0, 1024, 720), 96, (0, 0, 1024, 720)),
                                      ('laptop at 150%', (0, 0, 1920, 1008), 144, (80, 0, 1120, 672)),
                                      ('taskbar on the left', (60, 0, 1366, 768), 96, (153, 0, 1120, 768))):
            with self.subTest(name), mock.patch.object(window, 'user32') as u:
                u.SystemParametersInfoW.side_effect = lambda a, b, out, c: out.__setitem__(slice(4), area)
                u.GetDpiForSystem.return_value = dpi
                self.assertEqual(window._middle(1120, 780), dict(zip(('x', 'y', 'width', 'height'), want)))


class Flow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for n in ('MIN_INDEX', 'MIN_NEW'):
            p = mock.patch.object(core, n, 1)
            p.start()
            self.addCleanup(p.stop)
        self.vols = {}
        for v in 'AB':
            mount = os.path.join(self.tmp, v) + '\\'
            os.makedirs(mount)
            self.vols['vol' + v] = {'mount': mount, 'label': 'Drive ' + v}
        # The real drive holding the temp folder counts as connected too.
        self.vols['real'] = {'mount': os.path.splitdrive(self.tmp)[0] + '\\', 'label': 'Real'}
        self.db = os.path.join(self.tmp, 'plex.db')
        with closing(sqlite3.connect(self.db)) as c, c:
            c.executescript('''
                create table library_sections(id integer, name text, section_type int);
                create table section_locations(library_section_id int, root_path text);
                create table metadata_items(id integer primary key, library_section_id int, metadata_type int, title text,
                    year int, "index" int, parent_id int, deleted_at int);
                create table media_items(id integer primary key, metadata_item_id int, deleted_at int);
                create table media_parts(media_item_id int, file text, size int, deleted_at int);
                insert into library_sections values(1,'Movies',1),(2,'TV Shows',2);''')
        self.cat = Catalog(os.path.join(self.tmp, 'data', 'c.db'), lambda: dict(self.vols))
        self.plex = Plex(self.db, 'unused')
        self.plex.running = self.plex.can_scan = lambda: True
        self.scans = []
        self.plex.scan = lambda s, d: self.scans.append((s, d))
        self.cat.set_setting('setup', '1')
        self.app = App(self.cat, self.plex, self.fake_api())
        self.searches = []
        self.app.deep = lambda: self.searches.append(1)     # would search the real drive that holds the temp folder

    def fake_api(self):
        """A pretend Plex server that keeps its folders in the pretend database."""
        case = self
        self.requests, self.refreshing, self.stubborn = [], False, False
        self.guid, self.suggest, self.agent = 'plex://known', [], 'x'
        self.collections = {}

        class H(BaseHTTPRequestHandler):
            def reply(self):
                path, _, query = self.path.partition('?')
                q = urllib.parse.parse_qs(query)
                case.requests.append((self.command, path, q))
                if self.headers['X-Plex-Token'] != 'secret':
                    self.send_response(401)
                    self.end_headers()
                    return
                out = {}
                with closing(sqlite3.connect(case.db)) as c, c:
                    if path.endswith('/collections') and self.command == 'POST':
                        new = '7' + q['sectionId'][0]
                        case.collections[new] = {'title': q['title'][0], 'mode': '-1', 'keys': q['uri'][0].rsplit('/', 1)[1].split(',')}
                        out = {'MediaContainer': {'Metadata': [{'ratingKey': new}]}}
                    elif path.endswith('/collections'):
                        out = {'MediaContainer': {'Metadata': [{'ratingKey': k, 'title': c['title'], 'collectionMode': c['mode']}
                                                               for k, c in case.collections.items() if k == '7' + path.split('/')[3]]}}
                    elif path.endswith('/children'):
                        out = {'MediaContainer': {'Metadata': [{'ratingKey': k} for k in case.collections[path.split('/')[3]]['keys']]}}
                    elif path.endswith('/items'):
                        case.collections[path.split('/')[3]]['keys'] += q['uri'][0].rsplit('/', 1)[1].split(',')
                    elif path.endswith('/prefs'):
                        case.collections[path.split('/')[3]]['mode'] = q['collectionMode'][0]
                    elif path == '/identity':
                        out = {'MediaContainer': {'machineIdentifier': 'abc'}}
                    elif path.endswith('/match'):
                        case.guid = q['guid'][0]
                    elif self.command == 'PUT':
                        section = int(path.rsplit('/', 1)[1])
                        c.execute('delete from section_locations where library_section_id=?', (section,))
                        kept = q['location'][:1] if case.stubborn else q['location']
                        case.stubborn = False
                        c.executemany('insert into section_locations values(?,?)', [(section, p) for p in kept])
                    elif path.endswith('/matches'):
                        out = {'MediaContainer': {'SearchResult': case.suggest}}
                    elif path.startswith('/library/metadata/'):
                        out = {'MediaContainer': {'librarySectionID': 1, 'Metadata': [{'guid': case.guid}]}}
                    elif self.command == 'POST':
                        c.execute('insert into library_sections values(3,?,1)', q['name'])
                        c.executemany('insert into section_locations values(3,?)', [(p,) for p in q['location']])
                    elif path == '/library/sections/1/all':
                        out = {'MediaContainer': {'Metadata': [
                            {'ratingKey': str(i), 'title': t, 'year': y, 'duration': 5400000,
                             'thumb': f'/library/metadata/{i}/thumb/77', 'Genre': [{'tag': 'Drama'}]}
                            for i, t, y in c.execute('select id, title, year from metadata_items where metadata_type=1')]}}
                    elif path == '/library/sections/2/all':
                        out = {'MediaContainer': {'size': 0}}
                    elif path == '/library/sections':
                        out = {'MediaContainer': {'Directory': [
                            {'key': str(i), 'title': n, 'type': 'movie' if t == 1 else 'show', 'agent': case.agent, 'refreshing': case.refreshing, 'Location': [
                                {'path': p} for p, in c.execute(
                                    'select root_path from section_locations where library_section_id=?', (i,))]}
                            for i, n, t in c.execute('select id, name, section_type from library_sections').fetchall()]}}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(out).encode())
            do_GET = do_PUT = do_POST = reply

            def log_message(self, *a):
                pass

        class S(HTTPServer):
            def server_bind(self):      # skip the slow name lookup
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address[:2]
        server = S(('127.0.0.1', 0), H)
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with open(os.path.join(self.tmp, 'token'), 'w') as f:
            f.write('secret')
        return PlexApi(os.path.join(self.tmp, 'token'), f'http://127.0.0.1:{server.server_port}')

    def locations(self, section):
        with closing(sqlite3.connect(self.db)) as c:
            return sorted(p for p, in c.execute(
                'select root_path from section_locations where library_section_id=?', (section,)))

    def shifted(self):
        """Plex watches Q:\\M in both libraries, but the folder is really on drive B."""
        self.watch('volB', 'M')
        self.new = self.vols['volB']['mount'] + 'M'
        self.other = os.path.join(self.tmp, 'other')
        os.makedirs(self.other)
        self.location(1, 'Q:\\M')
        self.location(1, self.other)
        self.location(2, 'Q:\\M')
        self.film = self.file('volB', r'M\Film.2001.mkv')
        self.in_plex(r'Q:\M\Film.2001.mkv', 'Film', 2001)

    def old(self):
        return next(f for f in self.app.matcher.build()['folders']['plex'] if f['path'] == 'Q:\\M')

    def test_fix_then_remove_old_location(self):
        self.shifted()
        self.app.change_folders('fix', {})
        self.assertEqual(self.locations(1), sorted(['Q:\\M', self.other, self.new]))
        self.assertEqual(self.locations(2), sorted(['Q:\\M', self.new]))
        self.assertEqual([q['path'] for m, p, q in self.requests if p.endswith('/refresh')], [[self.new]] * 2)
        self.assertFalse([1 for r in self.requests if 'secret' in str(r)], 'the key must not be in addresses')
        self.assertFalse(self.old()['canForget'])
        with self.assertRaisesRegex(ValueError, 'still needs'):
            self.app.change_folders('forget', {'path': 'Q:\\M'})
        self.in_plex(self.film, 'Film', 2001)       # Plex picked it up
        self.app.change_folders('forget', {'path': 'Q:\\M'})
        self.assertEqual((self.locations(1), self.locations(2)), (sorted([self.other, self.new]), [self.new]))
        self.assertEqual(len(json.loads(self.cat.setting('folder_changes'))), 4)

    def movies(self, *names):
        """Plex lists these from drive B, and they are there."""
        self.vols.pop('real')
        self.ready(*names)
        self.movies_at = self.vols['volB']['mount'] + 'Movies'
        for n in names:
            self.in_plex(rf'{self.movies_at}\{n}\{n}.2001.mkv', n, 2001)
        self.assertEqual({i['status'] for i in self.cycle().values()}, {'ok'})

    def move(self, to, *names, vol='volA'):
        to = self.vols[vol]['mount'] + (to or self.movies_at[3:])      # nothing given: the same folder on that drive
        os.makedirs(to, exist_ok=True)
        for n in names:
            os.rename(rf'{self.movies_at}\{n}', rf'{to}\{n}')
        self.cycle()
        return to

    def old_movies(self):
        return next(f for f in self.app.data['folders']['plex'] if f['path'] == self.movies_at)

    def offers(self):
        """What the Folders tab offers: folders to fix, and folders with videos to add."""
        self.cycle()
        d = self.app.data['folders']
        return ([(f['now'], f['count']) for f in d['plex'] if not f['exists'] and f['need']],
                [(f['path'], f['movies'], f['tv']) for f in d['offers']])

    def test_moved_folder_is_looked_for_once_and_fixed(self):
        self.movies('Aaa', 'Bbb', 'Ccc')
        self.assertEqual(self.searches, [])
        new = self.move(r'odd place\Films', 'Aaa', 'Bbb', 'Ccc')
        os.rmdir(self.movies_at)
        self.assertEqual({i['status'] for i in self.cycle().values()}, {'gone'})
        self.assertTrue(self.searches)
        self.app._deep()
        self.searches.clear()
        self.assertEqual(self.offers(), ([(new, 3)], []))
        self.assertFalse(self.old_movies()['canForget'])
        self.app.change_folders('fix', {})
        self.assertEqual(self.locations(1), sorted([self.movies_at, new]))
        self.assertEqual(self.offers(), ([], []))
        for n in ('Aaa', 'Bbb', 'Ccc'):         # Plex picked them up
            self.in_plex(rf'{new}\{n}\{n}.2001.mkv', n, 2001)
        self.cycle()
        self.assertTrue(self.old_movies()['canForget'])
        shutil.rmtree(new)      # and now they are really gone
        self.offers()
        self.app._deep()
        self.searches.clear()
        self.offers()
        self.assertEqual(self.searches, [], 'searched for the same folder again')

    def test_old_folder_left_behind_empty(self):
        self.movies('Aaa', 'Bbb')
        new = self.move('', 'Aaa', 'Bbb')
        self.assertTrue(os.path.isdir(self.movies_at))
        self.assertEqual((self.offers(), self.searches), (([(new, 2)], []), []), 'the same folder on another drive needs no search')
        self.app.change_folders('fix', {})
        for n in ('Aaa', 'Bbb'):
            self.in_plex(rf'{new}\{n}\{n}.2001.mkv', n, 2001)
        self.assertEqual(self.offers(), ([], []))
        self.assertTrue(self.old_movies()['canForget'])
        self.file('volB', r'Movies\Aaa\Aaa.2001.mkv')       # used again
        self.cycle()
        self.assertTrue(self.old_movies()['exists'])

    def test_only_some_were_moved(self):
        self.movies('Aaa', 'Bbb', 'Ccc')
        new = self.move('Films', 'Aaa')
        self.assertEqual((self.offers(), self.searches), (([], []), []))
        self.app._deep()
        self.assertEqual(self.offers(), ([], [(new, 1, 0)]))
        self.app.change_folders('use', {'path': new, 'library': 1})
        self.assertEqual(self.locations(1), sorted([self.movies_at, new]))
        self.assertEqual(self.offers(), ([], []))

    def test_split_over_two_drives(self):
        self.movies('Aaa', 'Bbb', 'Ccc')
        self.vols['volC'] = {'mount': self.tmp + '\\C\\', 'label': 'C'}
        one, two = self.move('', 'Aaa', 'Bbb'), self.move('', 'Ccc', vol='volC')
        os.rmdir(self.movies_at)
        self.assertEqual(self.offers(), ([(one, 2)], [(two, 1, 0)]))

    def test_a_checked_folder_that_is_not_in_plex(self):
        self.movies('Aaa', 'Bbb')
        new = self.move('Films', 'Aaa')
        os.rename(new + r'\Aaa', new + r'\Aaa (2001)')
        self.watch('volA', 'Films')
        self.file('volA', r'Films\New.2002.mkv')
        self.assertEqual(self.offers(), ([], [(new, 2, 0)]))

    def test_loose_files_that_got_folders_of_their_own(self):
        self.vols.pop('real')
        self.ready()
        old, new = self.vols['volB']['mount'] + 'Movies', self.vols['volA']['mount'] + 'Films'
        for n in ('Aaa', 'Bbb', 'Ccc'):
            self.in_plex(self.file('volA', rf'Films\{n} (2001)\{n}.2001.mkv').replace(new, old).replace(f'{n} (2001)\\', ''), n, 2001)
        self.in_plex(self.file('volA', r'Films\Ddd (2001)\Ddd.2001.mkv').replace(new, old + r'\Old'), 'Ddd', 2001)
        self.app._deep()
        self.assertEqual(self.offers(), ([(new, 4)], []))

    def test_never_mixes_libraries(self):
        self.movies('Aaa', 'Bbb')
        kids, tv = self.vols['volA']['mount'] + 'Kids', self.vols['volA']['mount'] + r'Media\TV'
        self.watch('volA', 'Media')
        for n in ('Moon', 'Star'):          # was in a library of its own, and is now among all movies
            self.in_plex(self.file('volB', rf'Movies\{n}\{n}.2001.mkv').replace(self.movies_at, kids), n, 2001)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("insert into library_sections values(4,'Kids',1)")
            c.execute("update metadata_items set library_section_id=4 where title in ('Moon','Star')")
        self.location(4, kids)
        self.location(2, tv)
        self.file('volA', r'Media\TV\Show\Show.S01E01.mkv')
        self.file('volA', r'Media\Loose.2001.mkv')           # its folder holds the shows
        self.file('volA', r'Media\Films\Ccc\Ccc.2001.mkv')
        self.file('volA', r'Media\Films\Ddd\Ddd.2001.mkv')
        self.assertEqual(self.offers(), ([], [(self.vols['volA']['mount'] + r'Media\Films', 2, 0)]))

    def test_whole_drive_next_to_another_library(self):
        self.vols.pop('real')
        new = self.vols['volA']['mount']
        self.location(1, 'Q:\\')
        self.location(2, new + 'TV')
        self.watch('volA', 'TV')
        self.file('volA', r'TV\Show\Show.S01E01.mkv')
        self.in_plex(self.file('volA', r'Drama\Film\Film.2001.mkv').replace(new, 'Q:\\'), 'Film', 2001)
        self.assertEqual(self.offers(), ([], [(new + 'Drama', 1, 0)]), 'the shows would end up among the movies')
        self.location(2, 'Q:\\TV')       # they were on that drive before, too
        self.assertEqual(self.offers(), ([(new.rstrip('\\'), 1)], []))

    def test_tidied_inside_the_same_folder(self):
        self.movies('Aaa', 'Bbb')
        self.move(r'Movies\A to Z', 'Aaa', 'Bbb', vol='volB')
        self.assertEqual((self.offers(), self.searches), (([], []), []))
        self.assertTrue(self.old_movies()['exists'])

    def test_a_few_stray_files_are_not_a_moved_folder(self):
        self.movies('Aaa', 'Bbb', 'Ccc')
        stray = self.move('Downloads', 'Aaa')
        shutil.rmtree(self.movies_at)
        self.app._deep()
        self.assertEqual(self.offers(), ([], [(stray, 1, 0)]), 'offered by itself, not as the new place for all')

    def test_folder_moved_into_another_plex_folder(self):
        self.ready('Aaa')
        film = self.file('volB', r'Movies\Old films\Film.2001.mkv')
        self.location(1, 'Q:\\Films')
        self.in_plex(r'Q:\Films\Film.2001.mkv', 'Film', 2001)
        self.cycle()
        row = next(f for f in self.app.data['folders']['plex'] if f['path'] == 'Q:\\Films')
        self.assertEqual((row['now'], row['need'], row['canForget']), (None, [], False), 'Plex has a folder around it')
        self.in_plex(film, 'Film', 2001)        # Plex picked it up
        self.cycle()
        row = next(f for f in self.app.data['folders']['plex'] if f['path'] == 'Q:\\Films')
        self.assertEqual((row['need'], row['canForget']), ([], True))

    def test_copies_of_an_unplugged_drive_are_not_offered(self):
        self.movies('Aaa', 'Bbb', 'Ccc')
        self.file('volA', r'Backup\Aaa\Aaa.2001.mkv')
        self.app._deep()
        os.rename(self.vols.pop('volB')['mount'], self.tmp + '\\unplugged')
        self.assertEqual(self.offers(), ([], []))
        self.assertEqual(self.app.data['items'][0]['status'], 'moved')

    def test_searches_for_a_drive_only_if_it_was_never_seen(self):
        self.movies('Aaa', 'Bbb')
        drive = self.vols.pop('volB')
        os.rename(drive['mount'], self.tmp + '\\unplugged')
        self.assertEqual({i['status'] for i in self.cycle().values()}, {'unplugged'})
        self.assertEqual(self.searches, [], 'it is only unplugged')
        self.location(1, 'Q:\\Films')
        self.in_plex(r'Q:\Films\Film.2001.mkv', 'Film', 2001)
        self.cycle()
        self.assertEqual(self.searches, [1])

    def test_folders_put_back_if_plex_misbehaves(self):
        self.shifted()
        self.stubborn = True
        with self.assertRaisesRegex(ValueError, 'put back'):
            self.app.change_folders('fix', {})
        self.assertEqual(self.locations(1), sorted(['Q:\\M', self.other]))

    def test_very_long_path_as_plex_writes_it(self):
        self.ready('Aaa')
        p = self.vols['volB']['mount'] + r'Movies\Aaa\Aaa.2001.mkv'
        self.in_plex('\\\\?\\' + p)
        self.assertEqual((self.cycle()['Aaa.2001.mkv']['status'], self.scans), ('ok', []))

    def test_old_location_plex_has_emptied_can_go(self):
        self.location(1, 'Q:\\Empty')
        self.location(1, self.tmp)
        self.app.change_folders('forget', {'path': 'Q:\\Empty'})
        self.assertEqual(self.locations(1), [self.tmp])

    def test_unplugged_location_cannot_be_removed(self):
        self.location(1, 'Q:\\Away')
        self.location(1, self.tmp)
        self.in_plex(r'Q:\Away\Gone.2001.mkv', 'Gone', 2001)
        with self.assertRaisesRegex(ValueError, 'still needs'):
            self.app.change_folders('forget', {'path': 'Q:\\Away'})
        self.assertEqual(len(self.locations(1)), 2)

    def test_add_watched_folder_to_library(self):
        self.ready()
        self.watch('volA', 'New')
        new = self.vols['volA']['mount'] + 'New'
        self.file('volA', r'New\Film.2001.mkv')
        self.file('volA', r'New\Show.S01E01.mkv')
        self.assertEqual(self.offers(), ([], [(new, 1, 1)]))
        self.app.change_folders('use', {'path': new, 'library': '1'})
        self.assertIn(new, self.locations(1))
        self.assertEqual(len(self.locations(1)), 2)
        with self.assertRaisesRegex(ValueError, 'waiting'):
            self.app.change_folders('use', {'path': 'C:\\Windows', 'library': '1'})

    def test_waits_while_plex_scans(self):
        self.ready('Aaa')
        self.app.changed, self.app.scanning, self.refreshing = time.time() - 99, 'x', True
        self.cycle()
        self.assertEqual((self.scans, self.app.status()['busy'] is None), ([], False))
        self.refreshing = False
        self.cycle()
        self.assertEqual((len(self.scans), self.app.scanning), (1, None))

    def test_many_new_files_are_one_scan(self):
        self.ready(*[f'Film{i}' for i in range(9)])
        self.cycle()
        self.assertEqual(self.scans, [(1, self.vols['volB']['mount'] + 'Movies')])

    def serve(self):
        class H(Handler):
            app = self.app
        server = Server(('127.0.0.1', 0), H)
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def fetch(self, port, path, body=None):
        with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=10)) as c:
            c.request('POST' if body else 'GET', path, body and json.dumps(body), {'X-App': '1'})
            r = c.getresponse()
            return r.status, r.read(), dict(r.getheaders())

    def test_posters(self):
        self.location(1, self.tmp)
        self.in_plex(self.file('volA', r'M\Film.2001.mkv'), 'Film', 2001)
        port = self.serve()
        self.assertEqual(json.loads(self.fetch(port, '/api/status')[1])['build'], 'Not a build')
        status, body, _ = self.fetch(port, '/api/library')
        card = json.loads(body)['cards'][0]
        self.assertEqual((status, card['title'], card['minutes'], card['genres'], card['poster']), (200, 'Film', 90, ['Drama'], '77'))
        self.assertEqual(self.app.matcher.build()['items'][0]['plex'], card['key'])
        status, _, headers = self.fetch(port, f'/api/poster/{card["key"]}?v=77')
        self.assertEqual((status, headers['Content-Type']), (200, 'image/jpeg'))
        self.assertEqual(self.requests[-1][2]['url'], [f'/library/metadata/{card["key"]}/thumb/77'])
        for odd in ('999', '1/identity', ''):
            self.assertEqual(self.fetch(port, '/api/poster/' + odd)[0], 404)
        with mock.patch('webbrowser.open') as opened:
            self.assertEqual(self.fetch(port, '/api/play', {'key': '1&calc'})[0], 400)
            opened.assert_not_called()
            self.assertEqual(self.fetch(port, '/api/invite', {'url': 'http://elsewhere'})[0], 200)
            opened.assert_called_once_with(app.INVITE)
        self.app.api.base = 'http://127.0.0.1:1'
        self.assertEqual(self.fetch(port, '/api/library')[0], 503)

    def test_plex_with_secure_connections_only(self):
        api, asked = self.app.api, []
        plain = api.opener.open

        def strict(req, timeout):
            asked.append(req.type)
            if req.type == 'http':
                raise http.client.RemoteDisconnected('Plex hung up')
            req.full_url = 'http' + req.full_url[5:]        # the pretend Plex has no certificate
            return plain(req, timeout=timeout)
        with mock.patch.object(api.opener, 'open', strict):
            self.assertTrue(api.sections() and api.sections())
            self.assertEqual(asked, ['http', 'https', 'https'])     # found once, then remembered
            self.assertTrue(api.web_page('5').startswith('https://app.plex.tv/desktop/#!/server/'))
        self.assertTrue(api.sections())     # the setting was turned off again
        self.assertTrue(api.base.startswith('http:') and api.web_page('5').startswith(api.base + '/web/'))
        with mock.patch.object(api.opener, 'open', side_effect=ConnectionResetError) as tried:
            self.assertRaises(ValueError, api._call, 'PUT', '/library/sections/1')
            self.assertEqual(tried.call_count, 1)       # a change is never sent twice

    def test_second_copy(self):
        url, shown = f'http://127.0.0.1:{self.serve()}/', []
        self.app.show = lambda: shown.append(1)
        self.assertEqual((app.already_running(url), shown), (branding.NAME, [1]))
        for status, name in (({'app': 'reelkeeper', 'name': 'Another look'}, 'Another look'), ({'app': 'else'}, None), ([], None)):
            with mock.patch.object(self.app, 'status', lambda: status):
                self.assertEqual((app.already_running(url), shown), (name, [1]))        # only the same app is asked to show itself

    def shareable(self):
        self.watch('volA', 'M')
        self.location(1, self.vols['volA']['mount'] + 'M')
        self.film = self.file('volA', r'M\Film (2001)\Film.2001.mkv')
        self.in_plex(self.film, 'Film', 2001)
        self.app.publish()
        return next(i['plex'] for i in self.app.data['items'] if i['title'] == 'Film')

    def film_item(self):
        self.app.publish()
        return next(i for i in self.app.data['items'] if i['title'] == 'Film')

    def test_share_and_stop(self):
        key, folder = self.shareable(), os.path.dirname(self.film)
        mine = self.locations(1)
        self.app.share(key, True)
        self.assertEqual(self.locations(3), sorted([self.app.api.shared_base, folder]))
        self.assertTrue(self.film_item()['shared'])
        # The second listing in the shared library must not show up as a duplicate, a card or a folder.
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute('insert into metadata_items(id,library_section_id,metadata_type,title,year) values(900,3,1,?,2001)', ('Film',))
            c.execute('insert into media_items values(900,900,null)')
            c.execute('insert into media_parts values(900,?,1,null)', (self.film,))
        self.assertNotIn('stale', self.film_item())
        self.assertEqual([l['name'] for l in self.app.data['folders']['libraries']], ['Movies'])
        self.app.share(key, True)       # sharing twice changes nothing
        self.assertEqual(len(self.locations(3)), 2)
        self.app.share(key, False)
        self.assertEqual(self.locations(3), [self.app.api.shared_base])
        self.assertNotIn('shared', self.film_item())
        self.assertEqual(self.app.data['leaving'], 1)
        self.assertEqual((self.locations(1), self.cat.setting('shares')), (mine, '[]'))
        self.assertTrue(os.path.isfile(self.film))

    def test_sharing_never_exposes_other_videos(self):
        key = self.shareable()
        other = self.file('volA', r'M\Film (2001)\Other.2002.mkv')
        with self.assertRaisesRegex(ValueError, 'Other videos'):
            self.app.share(key, True)
        os.remove(other)
        self.file('volA', r'M\Film (2001)\Featurettes\Making of.mkv')
        self.app.share(key, True)
        for rel, why in ((r'M\Loose.2003.mkv', 'loose'), (r'M\2026\Vague.2004.mkv', 'not named after')):
            title = os.path.basename(rel).split('.')[0]
            self.in_plex(self.file('volA', rel), title, 2003)
            self.app.publish()
            key = next(i['plex'] for i in self.app.data['items'] if i['title'] == title)
            with self.assertRaisesRegex(ValueError, why):
                self.app.share(key, True)
        self.assertEqual(len(self.locations(3)), 2)

    def test_shared_movie_follows_its_drive(self):
        self.app.share(self.shareable(), True)
        old = self.vols['volA']['mount']
        new = os.path.join(self.tmp, 'C') + '\\'
        os.rename(old, new)
        self.app.publish()
        self.app.follow_shares()        # unplugged or not yet found: leave it alone
        self.assertEqual(self.locations(3), sorted([self.app.api.shared_base, os.path.dirname(self.film)]))
        self.vols['volA'] = {'mount': new, 'label': 'Drive A'}
        self.app.follow_shares()
        self.assertEqual(self.locations(3), sorted([self.app.api.shared_base, new + r'M\Film (2001)']))

    def test_new_download_is_added_soon_and_confirmed(self):
        self.ready()
        path = self.file('volB', r'Movies\Harbor\Harbor.S01E01.mkv', mtime=time.time() - 30)
        self.location(2, self.vols['volB']['mount'] + 'Movies')
        item = self.cycle()['Harbor.S01E01.mkv']
        self.assertEqual((item['status'], self.scans), ('downloading', []))
        self.assertTrue(60 < item['due'] - time.time() < 120)
        self.assertLessEqual(self.app.pause(), 60)
        os.utime(path, (time.time() - 150,) * 2)
        with open(path, 'r+b'):         # the download app still holds it
            self.assertEqual(self.cycle()['Harbor.S01E01.mkv']['status'], 'downloading')
        self.assertEqual(self.scans, [])
        self.assertNotIn('arrived', self.app.data['items'][0])
        self.plex.scan = lambda s, d: self.in_plex(path, 'Harbor', 2017)
        item = self.cycle()['Harbor.S01E01.mkv']
        self.assertEqual(item['status'], 'ok')
        self.assertAlmostEqual(item['arrived'], time.time(), delta=10)
        self.assertEqual(self.app.pause(), 30)      # soon again, for the poster
        self.app.added = 0
        self.assertEqual(self.app.pause(), app.EVERY)

    def test_new_arrival_gets_its_real_name(self):
        self.ready()
        self.location(2, self.vols['volB']['mount'] + 'Movies')
        path = self.file('volB', r'Movies\Harbor.SEASON.01.COMPLETE\Harbor.S01E01.Arrival.1080p.mkv')
        self.plex.scan = lambda s, d: self.in_plex(path, 'Harbor SEASON 01 COMPLETE', None)
        self.guid = 'local://1'
        self.suggest = [{'name': 'The Harbor Side', 'year': 2026, 'guid': 'plex://wrong'}]
        self.cycle()
        self.assertFalse([r for r in self.requests if '/metadata/' in r[1]], 'Plex gets a moment first')
        self.app.added = 0
        self.cycle()
        self.assertEqual(self.guid, 'local://1', 'a doubtful suggestion is not used')
        self.app.named.clear()
        self.suggest = [{'name': 'Harbor', 'year': 2017, 'guid': 'plex://harbor'}]
        self.app.data['items'][0]['tv'] = True      # the pretend Plex only makes movies
        self.app.name_arrivals()
        self.assertEqual(self.guid, 'plex://harbor')
        self.assertEqual(self.app.pause(), 30)
        self.requests.clear()
        self.cycle()
        self.assertFalse([r for r in self.requests if '/metadata/' in r[1]], 'checked once')

    def test_identify_respects_year_and_choices(self):
        self.suggest = [{'name': 'Lantern', 'year': 2009, 'guid': 'plex://lantern'}]
        self.assertFalse(self.app.api.identify('5', 'Lantern', 2009))     # already recognised
        self.guid = 'local://5'
        self.assertFalse(self.app.api.identify('5', 'Lantern', 1979))
        self.agent = 'com.plexapp.agents.none'
        self.assertFalse(self.app.api.identify('5', 'Lantern', 2009), 'home videos keep their own names')
        self.agent = 'x'
        self.assertTrue(self.app.api.identify('5', 'Lantern', 2009))
        self.assertEqual(self.guid, 'plex://lantern')

    def as_show(self, path, key):
        """List a file as the only episode of a show with this key."""
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute('insert into metadata_items values(?,2,2,?,null,null,null,null)', (key, 'Odd show'))
            c.execute('insert into metadata_items values(?,2,3,null,null,1,?,null)', (key + 1, key))
            c.execute('insert into metadata_items values(?,2,4,null,null,1,?,null)', (key + 2, key + 1))
            c.execute('insert into media_items values(?,?,null)', (key, key + 2))
            c.execute('insert into media_parts values(?,?,1,null)', (key, path))

    def test_movie_filed_as_show_is_tucked_away(self):
        self.watch('volA', 'M')
        self.location(1, self.tmp)
        self.location(2, self.tmp)
        for n, key in (('Lantern.2009.mkv', 500), ('Real.S01E01.mkv', 600)):
            path = self.file('volA', 'M\\' + n)
            self.in_plex(path, n, 2009)
            self.as_show(path, key)
        self.cycle()
        made = self.collections['72']
        # The movie leaves TV Shows. A real first episode stays there, whatever Movies says about it.
        self.assertEqual((made['title'], made['keys'], made['mode']), ('Movies (watch in Movies)', ['500'], '1'))
        self.assertEqual((self.collections['71']['title'], len(self.collections['71']['keys'])), ('Episodes (watch in TV Shows)', 1))
        path = self.file('volA', r'M\Second.2010.mkv')
        self.in_plex(path, 'Second', 2010)
        self.as_show(path, 700)
        self.cycle()
        self.assertEqual(self.collections['72']['keys'], ['500', '700'])
        self.collections.clear()        # undone in Plex
        self.cycle()
        self.assertEqual(self.collections, {})

    def test_new_download_outside_plex_is_not_on_its_way(self):
        self.watch('volB', 'Downloads')     # no library has this folder
        path = self.file('volB', r'Downloads\Film.2001.mkv', mtime=time.time() - 30)
        item = self.cycle()['Film.2001.mkv']
        self.assertEqual((item['status'], item.get('due')), ('downloading', None))
        os.utime(path, (time.time() - 150,) * 2)
        with open(path, 'r+b'):         # the download app still holds it
            item = self.cycle()['Film.2001.mkv']
            self.assertEqual((item['status'], item.get('due')), ('downloading', None))
        self.assertEqual((self.cycle()['Film.2001.mkv']['status'], self.scans), ('unwatched', []))

    def test_confirmed_when_plex_finds_it_first(self):
        self.watch('volB', 'Movies')        # no library has this folder, so nothing can be added from it
        path = self.file('volB', r'Movies\Film.2001.mkv')
        self.assertEqual(self.cycle()['Film.2001.mkv']['status'], 'unwatched')
        self.in_plex(path, 'Film', 2001)
        self.assertIn('arrived', self.cycle()['Film.2001.mkv'])
        self.assertIn(path, json.loads(self.cat.setting('arrivals')))

    def test_same_files_as_movie_and_show_appear_once(self):
        def part(kind, key, path):
            return {'type': kind, 'item': key, 'show_id': key if kind == 4 else None, 'path': path}
        one, two = r'D:\S\[Grp] Show - 01 [1080p].mkv', r'D:\S\[Grp] Show - 02 [1080p].mkv'
        parts = [part(1, 1, 'film'), part(4, 2, 'film'), part(4, 3, one), part(4, 3, two), part(1, 4, one), part(1, 5, 'other')]
        self.assertEqual(Matcher._twins(parts), ['2', '4'])
        # Films that Plex groups as a show stay with the movies. A first episode, alone and unclear, is left as it is.
        a, b = r'D:\T\The.Thin.Man.1934.mkv', r'D:\T\After.the.Thin.Man.1936.mkv'
        self.assertEqual(Matcher._twins([part(4, 6, a), part(4, 6, b), part(1, 7, a), part(1, 8, b)]), ['6'])
        self.assertEqual(Matcher._twins([part(4, 6, one), part(1, 7, one)]), [])

    def file(self, vol, rel, data=b'video' * 2000, mtime=OLD):
        p = self.vols[vol]['mount'] + rel
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(data)
        os.utime(p, (mtime, mtime))
        return p

    def in_plex(self, path, title='Film', year=2000, size=10000):
        with closing(sqlite3.connect(self.db)) as c, c:
            i = c.execute('insert into metadata_items values(null,1,1,?,?,null,null,null)', (title, year)).lastrowid
            m = c.execute('insert into media_items values(null,?,null)', (i,)).lastrowid
            c.execute('insert into media_parts values(?,?,?,null)', (m, path, size))

    def location(self, section, path):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute('insert into section_locations values(?,?)', (section, path))

    def cycle(self):
        self.app.cycle()
        return {os.path.basename(i['path'] or i['plexPath']): i for i in self.app.data['items']}

    def watch(self, vol, rel):
        os.makedirs(self.vols[vol]['mount'] + rel, exist_ok=True)
        self.cat.add_root(self.vols[vol]['mount'] + rel)

    def test_moved_file_is_found(self):
        self.watch('volB', 'Movies')
        new = self.file('volB', r'Movies\f.mkv')
        self.in_plex(self.vols['volA']['mount'] + r'old\f.mkv')
        i = self.cycle()['f.mkv']
        self.assertEqual((i['status'], i['path']), ('moved', new))

    def test_changed_drive_letter(self):
        vols = {'v': {'mount': 'G:\\', 'label': 'x'}}
        f = {'size': 5, 'path': r'G:\m\f.mkv'}
        got = Matcher._locate({'path': r'F:\m\f.mkv', 'size': 5, 'type': 1, 'year': 2000, 'title': 'F'},
                              vols, {os.path.normcase(f['path']): f}, {}, {}, {}, {})
        self.assertEqual(got, ('shifted', r'G:\m\f.mkv', f))

    def test_unplugged_drive_keeps_its_files(self):
        self.watch('volB', 'Movies')
        self.in_plex(self.file('volB', r'Movies\f.mkv'))
        self.assertEqual(self.cycle()['f.mkv']['status'], 'ok')
        gone = self.vols.pop('volB')
        os.rename(gone['mount'], self.tmp + '\\away')
        i = self.cycle()['f.mkv']
        self.assertEqual((i['status'], i['drive']), ('unplugged', 'Drive B'))

    def test_deleted_file(self):
        self.watch('volB', 'Movies')
        p = self.file('volB', r'Movies\f.mkv')
        self.in_plex(p)
        self.cycle()
        os.remove(p)
        self.assertEqual(self.cycle()['f.mkv']['status'], 'gone')
        self.assertEqual(self.cat.files(), [])

    def test_recorded_mid_download(self):
        self.watch('volB', 'Movies')
        self.file('volB', r'Movies\The.Film.2000.1080p.BluRay.mkv')
        self.in_plex(self.tmp + r'\temp\The.Film.2000.1080p.BluRay.mkv', size=123)
        self.assertEqual(self.cycle()['The.Film.2000.1080p.BluRay.mkv']['status'], 'moved')

    def test_two_records_of_one_file_show_once(self):
        self.watch('volB', 'Movies')
        self.in_plex(self.file('volB', r'Movies\The.Film.2000.1080p.BluRay.mkv'))
        self.in_plex(self.tmp + r'\temp\The.Film.2000.1080p.BluRay.mkv', size=123)
        self.cycle()
        self.assertEqual([(i['status'], i['stale']) for i in self.app.data['items']], [('ok', 1)])

    def test_search_every_drive(self):
        self.vols.pop('real')
        self.watch('volB', 'Movies')
        self.file('volB', r'Movies\In.2001.mkv')
        self.file('volA', r'odd place\Lost.2001.mkv')
        self.file('volA', r'node_modules\Junk.2001.mkv')
        self.assertNotIn('Lost.2001.mkv', self.cycle())
        self.app._deep()
        self.assertIsNone(self.app.searching)
        got = self.cycle()
        self.assertEqual({k: v['status'] for k, v in got.items()}, {'In.2001.mkv': 'unwatched', 'Lost.2001.mkv': 'file'})

    def ready(self, *names):
        self.watch('volB', 'Movies')
        self.location(1, self.vols['volB']['mount'] + 'Movies')
        for n in names:
            self.file('volB', f'Movies\\{n}\\{n}.2001.mkv')

    def test_one_failing_folder_does_not_block_others(self):
        self.ready('Aaa', 'Bbb')

        def scan(section, folder):
            self.scans.append(folder[-3:])
            if folder.endswith('Aaa'):
                raise RuntimeError('boom')
        self.plex.scan = scan
        with self.assertRaisesRegex(RuntimeError, 'boom'):
            self.app.cycle()
        self.assertEqual(sorted(self.scans), ['Aaa', 'Bbb'])
        self.app.cycle()
        self.assertEqual(len(self.scans), 2, 'must wait before trying again')

    def test_manual_add_waits_for_plex(self):
        self.ready('Aaa')
        self.app.choose(auto=False)
        item = self.cycle()['Aaa.2001.mkv']['id']
        self.app.want(item)
        self.plex.running = lambda: False
        with self.assertRaisesRegex(RuntimeError, 'not running'):
            self.app.cycle()
        self.plex.running = lambda: True
        self.app.cycle()
        self.assertEqual(len(self.scans), 1)

    def test_gives_up_after_three_tries(self):
        self.ready('Aaa')
        with mock.patch('app.RETRY', 0):
            for _ in range(5):
                got = self.cycle()
        self.assertEqual((len(self.scans), got['Aaa.2001.mkv']['status']), (3, 'refused'))

    def test_quiet_when_nothing_changes(self):
        self.ready('Aaa')
        self.app.choose(auto=False)
        self.cycle()
        version = self.app.version
        with closing(self.cat.db()) as c:
            before = c.execute('pragma data_version').fetchone()[0]
            self.cycle()
            self.assertEqual(c.execute('pragma data_version').fetchone()[0], before, 'wrote to disk needlessly')
        self.assertEqual(self.app.version, version)

    def test_deleted_file_outside_watched_folders(self):
        self.vols.pop('real')
        p = self.file('volA', r'odd\Film.Two.2001.mkv')
        self.in_plex(p, 'Film Two', 2001)
        self.app._deep()
        self.assertEqual(self.cycle()['Film.Two.2001.mkv']['status'], 'ok')
        os.remove(p)
        self.assertNotEqual(self.cycle()['Film.Two.2001.mkv']['status'], 'ok')

    def test_other_copy(self):
        self.watch('volB', 'Movies')
        self.file('volB', r'Movies\The.Film.2000.720p.mkv')
        self.in_plex(self.tmp + r'\nowhere\x.mkv', 'The Film', 2000, 77)
        statuses = sorted(i['status'] for i in (self.cycle(), self.app.data['items'])[1])
        self.assertEqual(statuses, ['othercopy', 'unwatched'])

    def test_auto_add_only_when_finished_and_watched_by_plex(self):
        self.watch('volB', 'Movies')
        self.watch('volB', 'Else')
        root = self.vols['volB']['mount'] + 'Movies'
        self.location(1, root)
        self.location(2, root)
        self.file('volB', r'Movies\a\Good.2001.mkv')
        self.file('volB', r'Movies\b\Some.Show.S01E01.mkv')
        self.file('volB', r'Movies\c\Fresh.2001.mkv', mtime=time.time())
        self.file('volB', r'Movies\temp\Temp.2001.mkv')
        self.file('volB', r'Movies\h\...Dots.2001.mkv')
        self.file('volB', r'Movies\d\Hole.2001.mkv', b'x' * 50000 + bytes(50000))
        self.file('volB', r'Movies\e\Film.2001.sample.mkv')
        self.file('volB', r'Else\Other.2001.mkv')
        self.file('volB', r'Movies\a\Featurettes\Making Of.mkv')
        got = {k: v['status'] for k, v in self.cycle().items()}
        self.assertEqual(got, {'Good.2001.mkv': 'ready', 'Some.Show.S01E01.mkv': 'ready',
                               'Fresh.2001.mkv': 'downloading', 'Temp.2001.mkv': 'downloading',
                               'Hole.2001.mkv': 'downloading', 'Film.2001.sample.mkv': 'file',
                               'Other.2001.mkv': 'unwatched', 'Making Of.mkv': 'file', '...Dots.2001.mkv': 'refused'})
        self.assertEqual(sorted(self.scans), [(1, root + r'\a'), (2, root + r'\b')])
        self.cycle()
        self.assertEqual(len(self.scans), 2, 'must not rescan straight away')

    def test_moved_into_watched_folder_is_added(self):
        self.ready('Aaa')
        self.in_plex(self.tmp + r'\temp\Aaa.2001.mkv', 'Aaa', 2001)
        i = self.cycle()['Aaa.2001.mkv']
        self.assertEqual((i['status'], i['canAdd'], len(self.scans)), ('moved', True, 1))

    def test_broken_file_name(self):
        self.watch('volB', 'Movies')
        self.file('volB', r'Movies\Good.2001.mkv')
        self.file('volB', 'Movies\\Bad\ud800.mkv')
        self.assertEqual(list(self.cycle()), ['Good.2001.mkv'])

    def test_library_at_drive_root(self):
        self.vols.pop('real')
        for v in self.vols.values():
            os.makedirs(v['mount'] + 'Movies')
        self.cat.detect_roots([os.environ['SystemDrive'] + '\\'])     # never all of the Windows drive
        self.assertEqual([r['rel'] for r in self.cat.roots()], ['Movies', 'Movies'])

    def test_library_that_is_a_whole_drive(self):
        self.vols.pop('real')
        drive = self.vols['volA']['mount']
        self.location(1, drive)
        self.file('volA', r'Good (2001)\Good.2001.mkv')
        self.cat.detect_roots([drive])
        self.assertEqual([r['rel'] for r in self.cat.roots()], [''])
        self.assertEqual(self.cycle()['Good.2001.mkv']['status'], 'ready')
        self.assertEqual(self.scans, [(1, drive + 'Good (2001)')])
        with self.assertRaisesRegex(ValueError, 'rather than a whole drive'):
            self.cat.add_root(drive)

    def test_first_run_changes_nothing_until_agreed(self):
        self.vols.pop('real')
        drive = self.vols['volB']['mount']
        self.location(1, drive + 'Movies')
        self.file('volB', r'Movies\New (2001)\New.2001.mkv')
        twin = self.file('volB', r'Movies\Lantern (2009)\Lantern.2009.mkv')
        self.in_plex(twin, 'Lantern', 2009)
        self.as_show(twin, 500)
        cat = Catalog(os.path.join(self.tmp, 'new', 'c.db'), lambda: dict(self.vols))
        self.app = App(cat, self.plex, self.app.api)
        self.assertEqual(self.cycle()['New.2001.mkv']['status'], 'ready')
        self.assertEqual((self.scans, self.collections, self.app.status()['welcome']), ([], {}, True))
        self.assertTrue(App(cat, self.plex, self.app.api).welcome, 'still asks after a restart')
        with mock.patch.object(self.app.api, 'identify') as named:
            self.app.data['items'][0].update(arrived=time.time(), plex='1')
            self.app.name_arrivals()
            named.assert_not_called()
        self.app.choose(auto=True, tidy=True, welcome=False)
        self.cycle()
        self.assertEqual((len(self.scans), self.collections['72']['title']), (1, 'Movies (watch in Movies)'))
        again = App(cat, self.plex, self.app.api)
        self.assertEqual((again.auto, again.tidy, again.welcome), (True, True, False))

    def test_plex_set_up_after_this_app(self):
        self.vols.pop('real')
        self.app = App(Catalog(os.path.join(self.tmp, 'new', 'c.db'), lambda: dict(self.vols)), self.plex, self.app.api)
        self.assertEqual(self.cycle(), {})      # Plex has no libraries yet
        self.file('volB', r'Stuff\New (2001)\New.2001.mkv')
        self.location(1, self.vols['volB']['mount'] + 'Stuff')
        self.cycle()
        self.assertEqual(self.cycle()['New.2001.mkv']['status'], 'ready')

    def test_plex_folders_come_from_the_registry(self):
        with mock.patch('core._registered', lambda hive, name: 'X:\\' + name):
            p = Plex()
            self.assertEqual(p.scanner, r'X:\InstallFolder\Plex Media Scanner.exe')
            self.assertTrue(p.db_path.startswith('X:\\LocalAppDataPath\\Plex Media Server\\Plug-in Support'))
            self.assertEqual(PlexApi().token_path, r'X:\LocalAppDataPath\Plex Media Server\.LocalAdminToken')

    def test_network_place_that_is_off_is_asked_once(self):
        for n in range(5):
            self.in_plex(f'1:\\Films\\Film{n}.mkv', f'Film{n}', 2001)     # no local drive has this name
        real, asked = os.path.isfile, []
        with mock.patch('os.path.isfile', lambda p: asked.append(p) or real(p)):
            got = {i['status'] for i in self.app.matcher.build()['items']}
        self.assertEqual((got, [p for p in asked if p.startswith('1:')]), ({'unplugged'}, []))

    def test_tv_folder_with_other_naming(self):
        self.vols.pop('real')
        self.watch('volB', 'Shows')
        top = self.vols['volB']['mount'] + 'Shows\\'
        self.location(2, top[:-1])
        for name in (r'One Piece\One Piece - 1100.mkv', r'Extras\Season 1\Extras.S01E01.mkv', 'Trailer.Park.Boys.S01E01.mkv',
                     r'Harbor\Extras\Harbor.S01E09.mkv', 'Harbor.S01E01.trailer.mkv'):
            self.file('volB', 'Shows\\' + name)
        got = {n: i['status'] for n, i in self.cycle().items()}
        self.assertEqual(sorted(n for n, s in got.items() if s == 'ready'),
                         ['Extras.S01E01.mkv', 'One Piece - 1100.mkv', 'Trailer.Park.Boys.S01E01.mkv'])
        self.assertEqual({s for s, _ in self.scans}, {2})

    def test_copy_of_an_unplugged_drive_is_only_used_when_asked(self):
        self.shifted()
        with closing(self.cat.db()) as c, c:        # the drive that was Q: is known, and not connected
            c.execute('insert into volumes values(?,?,?,0)', ('volQ', 'Films', 'Q:\\'))
            c.execute('insert into files values(?,?,?,?,10000,?,?,?,1)',
                      ('volQ', r'm\film.2001.mkv', r'M\Film.2001.mkv', 'film.2001.mkv', OLD, OLD, OLD))
        self.assertTrue(self.app.matcher.build()['items'][0]['away'])
        self.assertTrue(self.old()['away'])
        with self.assertRaisesRegex(ValueError, 'nothing left'):
            self.app.change_folders('fix', {})
        self.app.change_folders('fix', {'path': 'Q:\\M'})
        self.assertIn(self.new, self.locations(1))

    def test_folder_added_to_plex_later_is_checked_once(self):
        self.ready('Aaa')
        self.cycle()
        drive = self.vols['volA']['mount']
        self.file('volA', r'Later\New (2001)\New.2001.mkv')
        self.location(1, drive + 'Later')
        self.cycle()
        self.assertEqual(self.cycle()['New.2001.mkv']['status'], 'ready')
        root = next(r for r in self.cat.roots() if r['rel'] == 'Later')
        self.cat.remove_root(root['vol'], root['key'])
        self.cycle()
        self.assertNotIn('Later', [r['rel'] for r in self.cat.roots()], 'Stop checking lasts')

    def test_trash_keeps_an_old_location(self):
        self.location(1, 'Q:\\Away')
        self.location(1, self.tmp)
        self.in_plex(r'Q:\Away\Gone.2001.mkv', 'Gone', 2001)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute('update media_parts set deleted_at=1')
        self.assertEqual(self.app.matcher.build()['items'], [])
        with self.assertRaisesRegex(ValueError, 'still needs'):
            self.app.change_folders('forget', {'path': 'Q:\\Away'})

    def test_season_waits_for_its_last_episode(self):
        self.watch('volB', 'TV')
        top = self.vols['volB']['mount'] + 'TV'
        self.location(2, top)
        self.file('volB', r'TV\Harbor.S01\Harbor.S01E01.mkv')
        late = self.file('volB', r'TV\Harbor.S01\Harbor.S01E02.mkv', mtime=time.time())
        got = self.cycle()
        self.assertEqual((got['Harbor.S01E01.mkv'].get('held'), got['Harbor.S01E02.mkv']['status'], self.scans), (True, 'downloading', []))
        os.utime(late, (OLD, OLD))
        self.cycle()
        self.assertEqual(self.scans, [(2, top + r'\Harbor.S01')])

    def test_download_that_stands_still(self):
        self.ready('Aaa')
        self.file('volB', r'Movies\temp\Bbb.2001.mkv', mtime=time.time() - 8.5 * 86400)
        self.assertEqual({n: (i['status'], i.get('idle')) for n, i in self.cycle().items()},
                         {'Aaa.2001.mkv': ('ready', None), 'Bbb.2001.mkv': ('downloading', 8)})

    def test_times_are_read_from_the_file_itself(self):
        path = self.ready('Aaa')
        self.cat.scan()
        os.utime(self.vols['volB']['mount'] + r'Movies\Aaa\Aaa.2001.mkv')     # written to after the listing was read
        self.assertEqual({i['status'] for i in self.app.matcher.build()['items']}, {'downloading'})

    def test_connected_network_letter(self):
        self.in_plex(r'1:\Films\Deleted.mkv', 'Deleted', 2001)
        real = os.path.isdir
        with mock.patch('os.path.isdir', lambda p: p == '1:\\' or real(p)):
            self.assertEqual({i['status'] for i in self.app.matcher.build()['items']}, {'gone'})

    def test_folder_named_after_a_movie(self):
        for folder, title, want in (('Favorites', 'It', False), ('It (1927)', 'It', True), ('Catch-22.1970.1080p', 'Catch-22', True),
                                    ('The_Thin_Man', 'The Thin Man', True), ('Fast & Loose', 'Fast & Loose', True), ('', '', False),
                                    ("Oceans.Eleven", 'Ocean\u2019s Eleven', True)):
            self.assertEqual(core.named_after('D:\\M\\' + folder, title), want, (folder, title))

    def test_odd_answer_from_plex(self):
        with mock.patch.object(self.app.api, '_call', lambda *a: b'<html>'):
            with self.assertRaisesRegex(ValueError, 'does not understand'):
                self.app.api.library()

    def test_scanner_failure_is_not_blamed_on_the_file(self):
        self.ready('Aaa')
        self.plex.scan = mock.Mock(side_effect=RuntimeError('boom'))
        with mock.patch('app.RETRY', 0):
            for _ in range(4):
                with self.assertRaises(RuntimeError):
                    self.app.cycle()
        self.assertEqual(self.app.data['items'][0]['status'], 'ready')

    def test_letters_swapped_during_scan(self):
        self.watch('volA', 'M')
        self.file('volB', r'M\Theirs.2001.mkv')
        real, calls = dict(self.vols), []

        def volumes():
            calls.append(1)
            return real if len(calls) == 1 else {**real, 'volA': real['volB'], 'volB': real['volA']}
        self.cat.volumes = volumes
        self.cat.scan()
        self.assertEqual(self.cat.files(), [])

    def test_nothing_left_in_plex_folder(self):
        with closing(sqlite3.connect(self.db)) as c:
            c.execute('pragma journal_mode=wal')
        before = sorted(os.listdir(self.tmp))
        self.plex.read()
        self.assertEqual(sorted(os.listdir(self.tmp)), before)

    def test_auto_off_and_add_by_hand(self):
        self.watch('volB', 'Movies')
        self.location(1, self.vols['volB']['mount'] + 'Movies')
        self.file('volB', r'Movies\a\Good.2001.mkv')
        self.app.choose(auto=False)
        i = self.cycle()['Good.2001.mkv']
        self.assertEqual(self.scans, [])
        self.app.want(i['id'])
        self.cycle()
        self.assertEqual(len(self.scans), 1)

    def test_plex_database_is_not_modified(self):
        with open(self.db, 'rb') as f:
            before = f.read()
        self.cycle()
        with open(self.db, 'rb') as f:
            self.assertEqual(before, f.read())


if __name__ == '__main__':
    unittest.main()
