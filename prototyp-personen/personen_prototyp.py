"""
Prototyp: Fotos nach Jahr, Monat und Person in Ordner kopieren.

Liest einen Ordner, gruppiert die Gesichter und KOPIERT die Fotos nach
Jahr/Monat/Person. Die Originale werden nur gelesen.
Kein Netzwerkzugriff. Gesichtsmerkmale bleiben im Arbeitsspeicher, ausser der
Nutzer schaltet "Personen merken" ein; dann liegen sie in personen.json im
Benutzerprofil, bis er es wieder ausschaltet.
"""
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta

import numpy as np
import webview
from PIL import Image, ImageOps

import gesichter

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    _HEIC = True
except ImportError:
    _HEIC = False

_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.tif', '.tiff', '.webp'}
if _HEIC:
    _EXTENSIONS.add('.heic')

_FACE_SIZE = 256
_THUMB_SIZE = 480
_THUMB_MEMORY = 200_000_000     # so viele Bytes Vorschaubilder bleiben im Speicher
_REST_FOLDER = 'Ohne Person'
_UNDATED_FOLDER = 'Ohne Datum'
# 20260712, 2026-07-12, IMG_20260712_1030 und 12.07.2026; keine laengeren Zahlen
_DATE_IN_NAME = re.compile(
    r'(?<!\d)(?:(?P<y>(?:19|20)\d\d)(?P<sep>[-_.]?)(?P<m>\d\d)(?P=sep)(?P<d>\d\d)(?!\d(?!\d{5}(?!\d)))'
    r'|(?P<d2>\d\d)\.(?P<m2>\d\d)\.(?P<y2>(?:19|20)\d\d)(?!\d))')
_SHARED_FOLDER = 'Mehrere Personen'
# Zwischen "sicher dieselbe" und "sicher nicht": nur als Frage anzeigen.
_SUGGEST_FROM = 0.36
_RESERVED = {'CON', 'PRN', 'AUX', 'NUL',
             *(f'{p}{n}' for p in ('COM', 'LPT') for n in range(1, 10))}


def resource_path(name):
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def store_path():
    """Datei fuer gemerkte Personen, im selben Ordner wie beim PhotoRenamer."""
    if sys.platform == 'win32':
        base = os.environ.get('APPDATA') or os.path.expanduser('~')
    elif sys.platform == 'darwin':
        base = os.path.expanduser('~/Library/Application Support')
    else:
        base = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    return os.path.join(base, 'PhotoRenamer', 'personen.json')


def find_photos(folder):
    photos = []
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        photos += [os.path.join(root, f) for f in sorted(files)
                   if os.path.splitext(f)[1].lower() in _EXTENSIONS]
    return photos


def _date(year, month, day):
    """datetime oder None, wenn das kein plausibler Aufnahmetag ist."""
    try:
        date = datetime(int(year), int(month), int(day))
    except ValueError:
        return None
    return date if date.year >= 1900 and date <= datetime.now() + timedelta(days=1) else None


def _exif_date(value):
    if isinstance(value, bytes):
        value = value.decode(errors='ignore')
    match = re.match(r'\s*(\d{4})[:-](\d\d)[:-](\d\d)', str(value or ''))
    return _date(*match.groups()) if match else None


def taken_on(path):
    """
    Aufnahmetag: erst was die Kamera gespeichert hat, dann das Datum im
    Dateinamen, dann das Bearbeitungsdatum im Foto. Nie das Dateidatum, das ist
    oft nur der Tag des Kopierens. None, wenn nichts davon da ist.
    """
    exif, sub = {}, {}
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            sub = exif.get_ifd(0x8769)
    except Exception:
        pass
    date = _exif_date(sub.get(36867)) or _exif_date(sub.get(36868))
    if date:
        return date
    for m in _DATE_IN_NAME.finditer(os.path.basename(path)):
        date = _date(m['y'] or m['y2'], m['m'] or m['m2'], m['d'] or m['d2'])
        if date:
            return date
    return _exif_date(exif.get(306))


def month_folder(date):
    return os.path.join(str(date.year), f'{date.month:02d}') \
        if date else _UNDATED_FOLDER


def identical(paths):
    """Listen von Dateien mit Byte fuer Byte gleichem Inhalt."""
    sizes = {}
    for path in paths:
        try:
            sizes.setdefault(os.path.getsize(path), []).append(path)
        except OSError:
            pass
    same = {}
    for group in sizes.values():
        if len(group) < 2:          # nur bei gleicher Groesse muss gelesen werden
            continue
        for path in group:
            digest = hashlib.sha256()
            try:
                with open(path, 'rb') as f:
                    for block in iter(lambda: f.read(1 << 20), b''):
                        digest.update(block)
            except OSError:
                continue
            same.setdefault(digest.digest(), []).append(path)
    return [group for group in same.values() if len(group) > 1]


def folder_name(name):
    """Personenname als Ordnername, der auch unter Windows gueltig ist."""
    clean = ''.join('_' if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in name)
    clean = clean.strip().rstrip('. ')[:80].rstrip('. ')
    if not clean:
        return '_'
    return clean + '_' if clean.split('.')[0].upper() in _RESERVED else clean


def is_inside(path, folder):
    path, folder = (os.path.normcase(os.path.realpath(p)) for p in (path, folder))
    try:
        return os.path.commonpath([path, folder]) == folder
    except ValueError:      # verschiedene Laufwerke
        return False


def copy_photo(source, folder):
    """
    Kopiert, ohne je etwas zu ueberschreiben. Liegt dasselbe Foto schon dort,
    passiert nichts (False); ist nur der Name belegt, wird durchnummeriert.
    """
    info = os.stat(source)
    stem, ext = os.path.splitext(os.path.basename(source))
    target, counter = os.path.join(folder, stem + ext), 1
    while os.path.lexists(target):
        there = os.stat(target)
        if there.st_size == info.st_size and abs(there.st_mtime - info.st_mtime) <= 2:
            return False
        target = os.path.join(folder, f'{stem}_{counter}{ext}')
        counter += 1
    part = target + '.part'
    try:
        shutil.copy2(source, part)
        os.rename(part, target)
    except BaseException:
        if os.path.exists(part):
            os.remove(part)
        raise
    return True


def _jpeg_bytes(img, quality=80):
    out = io.BytesIO()
    img.save(out, 'JPEG', quality=quality)
    return out.getvalue()


def _data_url(jpeg):
    return 'data:image/jpeg;base64,' + base64.b64encode(jpeg).decode('ascii')


def _thumb(img):
    img = img.copy()
    img.thumbnail((_THUMB_SIZE * 2, _THUMB_SIZE))
    return _jpeg_bytes(img, 78)


def _face_image(img, box):
    x, y, w, h = box
    side = min(max(w, h) * 1.5, *img.size)
    # Am Bildrand verschieben statt schwarz auffuellen.
    left = min(max(x + w / 2 - side / 2, 0), img.width - side)
    top = min(max(y + h / 2 - side / 2, 0), img.height - side)
    crop = img.crop([round(v) for v in (left, top, left + side, top + side)])
    return _data_url(_jpeg_bytes(ImageOps.fit(crop, (_FACE_SIZE, _FACE_SIZE))))


class Api:
    """Alle oeffentlichen Methoden sind aus JavaScript aufrufbar."""

    def __init__(self):
        self._window = None
        self._engine = None
        self._lock = threading.RLock()
        self._busy = False
        self._cancel = False
        self._quit = False
        self._remembering = False
        self._stored = {}       # gemerkte Personen: Name -> (Merkmal, Anzahl)
        self._load_people()
        self._reset('')

    def _reset(self, source):
        self._source = source
        self._photos = []       # gelesene Fotos
        self._sizes = {}        # Foto -> (Breite, Hoehe)
        self._thumbs = {}       # Foto -> kleines JPEG
        self._thumb_bytes = 0
        self._dates = {}        # Foto -> Aufnahmetag oder None
        self._off = set()       # abgewaehlte Unterordner, '' = direkt im Ordner
        self._same = []         # Listen inhaltsgleicher Dateien
        self._dupes = set()     # davon die, die nicht mitzaehlen
        self._unreadable = []
        self._faces = []        # {'photo', 'feature', 'size', 'image'}
        # {'id', 'name', 'faces': [Index, ...], 'ignored', 'not': Namen, die
        # der Nutzer fuer diese Gruppe schon verneint hat}
        self._groups = []
        self._next_id = 1
        self._undo = []
        # Gemerkte Personen als Vergleich fuer diesen Lauf. Umbenennen aendert
        # sie mit, deshalb gehoeren sie zu dem, was "Rueckgaengig" zuruecksetzt.
        self._known = dict(self._stored)
        self._unsaved = False   # benannt, aber noch nicht kopiert

    # ── Ordner waehlen ───────────────────────────────────────────────────────

    def select_folder(self):
        dialogs = getattr(webview, 'FileDialog', None)
        kind = dialogs.FOLDER if dialogs is not None else webview.FOLDER_DIALOG
        result = self._window.create_file_dialog(kind)
        return result[0] if result else None

    # ── Fotos lesen ──────────────────────────────────────────────────────────

    def start_scan(self, folder):
        with self._lock:
            if self._busy:
                return False
            self._busy, self._cancel = True, False
        threading.Thread(target=self._run, args=(self._scan, folder), daemon=True).start()
        return True

    def cancel(self):
        self._cancel = True

    def _run(self, work, *args):
        """Arbeit im Hintergrund; meldet das Ende immer, auch nach Fehlern."""
        try:
            result = work(*args)
        except Exception as e:
            result = {'fatal': str(e) or type(e).__name__}
        with self._lock:
            self._busy = False
        self._call('_onDone', result)

    def _call(self, function, *args):
        if self._window is not None:
            values = ', '.join(json.dumps(a) for a in args)
            try:
                self._window.evaluate_js(f'window.{function}({values})')
            except Exception:
                pass            # Fenster schon geschlossen

    def _scan(self, folder):
        self._reset(folder)
        paths = find_photos(folder)
        self._call('_onProgress', 0, len(paths))
        if paths and self._engine is None:
            self._engine = gesichter.FaceEngine(resource_path('modelle'))
        for n, path in enumerate(paths, 1):
            if self._cancel:
                break
            try:
                img = gesichter.load_photo(path)
                found = self._engine.faces(img)
                new = [{'photo': path, 'feature': feature,
                        'size': min(box[2:]), 'box': self._relative(box, img),
                        'image': _face_image(img, box)}
                       for box, feature in found]
            except Exception as e:
                self._unreadable.append({'path': path, 'reason': str(e)})
            else:
                self._photos.append(path)
                self._faces += new
                self._sizes[path] = img.size
                self._dates[path] = taken_on(path)
                self._keep_thumb(path, img)
            self._call('_onProgress', n, len(paths), len(self._faces))
        self._same = identical(self._photos)
        self._find_dupes()
        self._groups = [self._new_group(g) for g in gesichter.group(
            [f['feature'] for f in self._faces], [f['photo'] for f in self._faces])]
        return {'kind': 'scan', 'total': len(paths), 'cancelled': self._cancel,
                'recognized': self._recognize()}

    def _keep_thumb(self, path, img):
        small = _thumb(img)
        if self._thumb_bytes + len(small) <= _THUMB_MEMORY:
            self._thumbs[path] = small
            self._thumb_bytes += len(small)
        return small

    @staticmethod
    def _relative(box, img):
        x, y, w, h = box
        return [x / img.width, y / img.height, w / img.width, h / img.height]

    def _recognize(self):
        """Gemerkte Personen gleich benennen, wo sie so aehnlich sind wie
        Gesichter innerhalb einer Gruppe. Liefert die Zahl der Personen."""
        if not self._known:
            return 0
        names = list(self._known)
        means = np.stack([self._known[n][0] for n in names])
        for group in list(self._groups):
            scores = means @ self._mean(group)
            best = int(scores.argmax())
            if scores[best] < gesichter.SAME_PERSON:
                continue
            person = self._named(names[best])
            if person is None:
                group['name'] = names[best]
            elif not self._photo_set([person]) & self._photo_set([group]):
                person['faces'] = sorted(person['faces'] + group['faces'])
                self._groups.remove(group)
        found = sum(1 for g in self._groups if g['name'])
        self._unsaved = found > 0
        return found

    # ── Personen merken (freiwillig) ─────────────────────────────────────────

    def _load_people(self):
        try:
            with open(store_path(), encoding='utf-8') as f:
                data = json.load(f)
            for person in data['persons']:
                feature = np.array(person['feature'], dtype=np.float32)
                if feature.shape == (128,):
                    self._stored[str(person['name'])] = (feature, int(person['faces']))
            self._remembering = True
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            self._stored = {}

    def _save_people(self):
        """Gemerkte Personen plus die aus diesem Lauf; False, wenn es scheitert."""
        people = dict(self._known)
        for g in self._groups:
            if not g['name']:
                continue
            count, feature = len(g['faces']), self._mean(g)
            key = next((n for n in people if n.casefold() == g['name'].casefold()), None)
            if key is not None:
                old, n = people.pop(key)
                feature, count = (old * n + feature * count) / (n + count), n + count
            people[g['name']] = (feature, count)
        path = store_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + '.tmp', 'w', encoding='utf-8') as f:
                json.dump({'version': 1, 'persons': [
                    {'name': n, 'faces': c, 'feature': [round(float(v), 5) for v in feature]}
                    for n, (feature, c) in people.items()]}, f, ensure_ascii=False)
            os.replace(path + '.tmp', path)
        except OSError:
            return False
        self._stored = people
        return True

    def set_remember(self, on):
        """Ausschalten loescht die gespeicherten Merkmale sofort."""
        with self._lock:
            if on:
                self._remembering = self._save_people()
            else:
                try:
                    os.remove(store_path())
                except FileNotFoundError:
                    pass
                except OSError:
                    return self.get_remember()
                self._remembering, self._stored = False, {}
            return self.get_remember()

    def get_remember(self):
        return {'on': self._remembering, 'people': len(self._stored)}

    def _changed(self):
        """Nach jeder Aenderung an den Personen."""
        self._unsaved = any(g['name'] for g in self._groups)
        if self._remembering:
            self._save_people()
        return self.get_state()

    # ── Schliessen ───────────────────────────────────────────────────────────

    def on_closing(self):
        """Nachfragen, bevor Benanntes oder ein laufendes Kopieren verloren geht."""
        lost = self._unsaved and not self._remembering
        if self._quit or not (lost or self._busy):
            return True
        # Nicht aus dem Fenster-Thread heraus: evaluate_js wuerde ihn blockieren.
        threading.Thread(target=self._call, args=('_onClosing',), daemon=True).start()
        return False

    def quit(self):
        self._quit = True
        self._cancel = True
        for _ in range(100):        # angefangene Kopie noch fertig schreiben
            if not self._busy:
                break
            time.sleep(0.1)
        self._window.destroy()

    # ── Personen ─────────────────────────────────────────────────────────────

    def _new_group(self, faces, name=''):
        group = {'id': self._next_id, 'name': name, 'faces': list(faces),
                 'ignored': False, 'not': set()}
        self._next_id += 1
        return group

    def _group(self, group_id):
        return next((g for g in self._groups if g['id'] == group_id), None)

    def _named(self, name):
        return next((g for g in self._groups
                     if g['name'] and g['name'].casefold() == name.casefold()), None)

    def _photo_set(self, groups):
        photos = {self._faces[i]['photo'] for g in groups for i in g['faces']}
        return {p for p in photos if self._on(p)} if self._off or self._dupes else photos

    def _dir(self, photo):
        """Unterordner der ersten Ebene, '' fuer Fotos direkt im Ordner."""
        parts = os.path.relpath(photo, self._source).split(os.sep)
        return parts[0] if len(parts) > 1 else ''

    def _on(self, photo):
        if photo in self._dupes:
            return False
        return not self._off or self._dir(photo) not in self._off

    def _find_dupes(self):
        """
        Von inhaltsgleichen Dateien zaehlt nur eine, und zwar aus den
        angehakten Ordnern: mit Datum vor ohne, dann der kuerzeste Name, also
        das Original statt "... - Kopie" oder "... (1)".
        """
        self._dupes = set()
        for paths in self._same:
            here = sorted((p for p in paths if self._dir(p) not in self._off), key=lambda p: (
                self._dates.get(p) is None, len(os.path.basename(p)), p.count(os.sep), p))
            self._dupes.update(here[1:])

    def set_dir(self, name, on):
        """Unterordner dazunehmen oder auslassen, ohne neu zu lesen."""
        with self._lock:
            if not self._busy:
                (self._off.discard if on else self._off.add)(name)
                self._find_dupes()
            return self.get_state()

    def _remember(self):
        self._undo.append(([dict(g, faces=list(g['faces']), **{'not': set(g['not'])})
                            for g in self._groups], dict(self._known)))
        del self._undo[:-30]

    def get_state(self):
        """
        Alle Gruppen, ihre deutlichsten Gesichter zuerst. Unbenannte bringen in
        'near' die aehnlichsten Personen mit und in 'guess' die wahrscheinliche.
        """
        with self._lock:
            named = [g for g in self._groups if g['name']]
            here = {g['name'].casefold() for g in named}
            people = [(g['name'], self._mean(g)) for g in named]
            people += [(n, f) for n, (f, _) in self._known.items() if n.casefold() not in here]
            means = np.stack([f for _, f in people]) if people else None
            index = {p: i for i, p in enumerate(self._photos)}
            on = [p for p in self._photos if self._on(p)]
            people_on = self._people_on_photos()
            dirs = {}
            for p in self._photos:
                dirs[self._dir(p)] = dirs.get(self._dir(p), 0) + 1
            groups = []
            for g in self._groups:
                pics = sorted(index[p] for p in self._photo_set([g]))
                if not pics:
                    continue
                near, guess, score = [], '', 0.0
                if people and not g['name']:
                    scores = means @ self._mean(g)
                    order = [int(i) for i in np.argsort(-scores)]
                    near = [people[i][0] for i in order[:6]]
                    best = next((i for i in order
                                 if people[i][0].casefold() not in g['not']), None)
                    if best is not None and scores[best] >= _SUGGEST_FROM:
                        guess, score = people[best][0], float(scores[best])
                groups.append({
                    'id': g['id'], 'name': g['name'],
                    'folder': folder_name(g['name']) if g['name'] else '', 'ignored': g['ignored'],
                    'faces': sorted((i for i in g['faces'] if self._on(self._faces[i]['photo'])),
                                    key=lambda i: -self._faces[i]['size']),
                    'pics': pics, 'near': near, 'guess': guess, 'score': score})
            return {
                'source': self._source, 'groups': groups, 'canUndo': bool(self._undo),
                'photos': len(on), 'names': [n for n, _ in people],
                'rest': [index[p] for p in on if p not in people_on],
                'duplicates': [index[p] for p in self._photos if p in self._dupes],
                'noFace': len(on) - len(self._photo_set(self._groups)),
                'several': [index[p] for p in on if len(people_on.get(p, ())) > 1],
                'undated': [index[p] for p in on if not self._dates.get(p)],
                'dirs': [{'name': d, 'photos': n, 'on': d not in self._off}
                         for d, n in sorted(dirs.items())],
                'unreadable': [u['path'] for u in self._unreadable],
            }

    def _mean(self, group):
        return sum(self._faces[i]['feature'] for i in group['faces']) / len(group['faces'])

    def rename(self, group_id, name):
        """Person umbenennen. Ein vergebener Name fuehrt beide zusammen."""
        name = ' '.join(str(name).split())
        with self._lock:
            group = self._group(group_id)
            if self._busy or group is None or not name or group['name'] == name:
                return self.get_state()
            if self._named(name) not in (None, group):
                return self.assign([group_id], name)
            self._remember()
            for old in [n for n in self._known if n.casefold() == group['name'].casefold()]:
                self._known[name] = self._known.pop(old)
            group['name'] = name
            return self._changed()

    def assign(self, group_ids, name, rejected=()):
        """
        Gruppen einer Person zuordnen; gibt es sie noch nicht, wird sie
        angelegt. rejected: Gruppen, die ausdruecklich nicht diese Person sind.
        """
        name = ' '.join(str(name).split())
        with self._lock:
            groups = [g for g in map(self._group, group_ids) if g]
            others = [g for g in map(self._group, rejected) if g]
            if self._busy or not name or not (groups or others):
                return self.get_state()
            self._remember()
            person = self._named(name)
            for group in groups:
                if person is None:
                    person = group
                    group.update(name=name, ignored=False)
                elif group is not person:
                    person['faces'] = sorted(person['faces'] + group['faces'])
                    self._groups.remove(group)
            for group in others:
                group['not'].add(name.casefold())
            return self._changed()

    def merge(self, source_id, target_id):
        """Zwei Gruppen sind dieselbe Person; der vorhandene Name bleibt."""
        with self._lock:
            source, target = self._group(source_id), self._group(target_id)
            if self._busy or not source or not target or source is target:
                return self.get_state()
            self._remember()
            target['name'] = target['name'] or source['name']
            target['faces'] = sorted(target['faces'] + source['faces'])
            target['ignored'] = False
            self._groups.remove(source)
            return self._changed()

    def unname(self, group_id):
        """Name weg, also kein Ordner fuer diese Person."""
        with self._lock:
            group = self._group(group_id)
            if group and group['name'] and not self._busy:
                self._remember()
                for old in [n for n in self._known if n.casefold() == group['name'].casefold()]:
                    del self._known[old]
                group['name'] = ''
                return self._changed()
            return self.get_state()

    def ignore(self, group_ids, ignored=True):
        """Gruppen beiseitelegen, etwa Fremde im Hintergrund."""
        with self._lock:
            groups = [g for g in map(self._group, group_ids) if g and not g['name']]
            if groups and not self._busy:
                self._remember()
                for group in groups:
                    group['ignored'] = bool(ignored)
            return self.get_state()

    def move_faces(self, group_id, faces, name=''):
        """
        Gesichter aus einer Gruppe nehmen: zu einer Person (name) oder, ohne
        Namen, neu gruppiert als unbenannte Gruppen gleich dahinter.
        """
        name = ' '.join(str(name).split())
        with self._lock:
            group = self._group(group_id)
            moving = [i for i in group['faces'] if i in set(faces)] if group else []
            if self._busy or not moving:
                return self.get_state()
            target = self._named(name) if name else None
            if target is group:
                return self.get_state()
            self._remember()
            position = self._groups.index(group) + 1
            group['faces'] = [i for i in group['faces'] if i not in set(moving)]
            if target is not None:
                target['faces'] = sorted(target['faces'] + moving)
            elif name:
                self._groups.insert(position, self._new_group(moving, name))
            else:
                parts = gesichter.group([self._faces[i]['feature'] for i in moving],
                                        [self._faces[i]['photo'] for i in moving])
                new = [self._new_group([moving[i] for i in part]) for part in parts]
                for g in new:       # nicht gleich wieder dieselbe Person vorschlagen
                    g['not'] = group['not'] | ({group['name'].casefold()} - {''})
                self._groups[position:position] = new
            if not group['faces']:
                self._groups.remove(group)
            return self._changed()

    def undo(self):
        with self._lock:
            if self._undo and not self._busy:
                self._groups, self._known = self._undo.pop()
                return self._changed()
            return self.get_state()

    def get_faces(self, indexes):
        return {str(i): self._faces[i]['image'] for i in indexes[:200]
                if 0 <= i < len(self._faces)}

    def get_photos(self):
        """Alle gelesenen Fotos: Pfad ab dem Quellordner, Breite, Hoehe."""
        return [[os.path.relpath(p, self._source), *self._sizes.get(p, (4, 3))]
                for p in self._photos]

    def get_thumbs(self, indexes):
        result = {}
        for i in indexes[:40]:
            try:
                path = self._photos[i]
                small = self._thumbs.get(path) or self._keep_thumb(
                    path, gesichter.load_photo(path, _THUMB_SIZE * 2))
                result[str(i)] = _data_url(small)
            except Exception:
                result[str(i)] = ''
        return result

    def get_photo(self, index):
        """Ein Foto gross, mit der Lage aller Gesichter darauf."""
        try:
            path = self._photos[index]
            return {'image': _data_url(_jpeg_bytes(gesichter.load_photo(path, 1800), 86)),
                    'faces': [{'face': i, 'box': f['box']} for i, f in enumerate(self._faces)
                              if f['photo'] == path]}
        except Exception as e:
            return {'image': '', 'faces': [], 'error': str(e)}

    # ── Ordner anlegen ───────────────────────────────────────────────────────

    def _people_on_photos(self):
        """Foto -> Namen der benannten Personen darauf."""
        photos = {}
        for g in self._groups:
            if g['name']:
                for photo in self._photo_set([g]):
                    photos.setdefault(photo, []).append(g['name'])
        return photos

    def _plan(self, with_rest, shared=False):
        """
        Zielordner -> Fotos, nach Jahr/Monat/Person. shared: Fotos mit mehreren
        benannten Personen kommen einmal in einen gemeinsamen Ordner statt in
        jeden einzelnen. Ohne jeden Namen liegen die Fotos direkt im Monat.
        """
        plan = {}
        people = self._people_on_photos()
        for photo in self._photos:
            if not self._on(photo):
                continue
            names = people.get(photo, [])
            if not names:
                if not with_rest:
                    continue
                folders = [_REST_FOLDER if people else '']
            elif shared and len(names) > 1:
                folders = [_SHARED_FOLDER]
            else:
                folders = [folder_name(n) for n in names]
            month = month_folder(self._dates.get(photo))
            for name in folders:
                plan.setdefault(os.path.join(month, name) if name else month, set()).add(photo)
        # Jahre und Monate der Reihe nach, "Ohne Datum" zuletzt
        return {name: sorted(plan[name]) for name in
                sorted(plan, key=lambda n: (n.split(os.sep)[0] == _UNDATED_FOLDER, n))}

    def preview_copy(self, with_rest, shared=False):
        """Was beim Kopieren entsteht: Monate mit ihren Ordnern."""
        with self._lock:
            plan = self._plan(with_rest, shared)
            index = {p: i for i, p in enumerate(self._photos)}
            covers = {folder_name(g['name']): max(g['faces'], key=lambda i: self._faces[i]['size'])
                      for g in self._groups if g['name']}
            months, seen = [], {}
            for path, photos in plan.items():
                parts = path.split(os.sep)
                key = tuple(parts[:1] if parts[0] == _UNDATED_FOLDER else parts[:2])
                if key not in seen:
                    seen[key] = {'year': key[0] if len(key) > 1 else '', 'month': key[-1],
                                 'pics': set(), 'folders': []}
                    months.append(seen[key])
                seen[key]['pics'].update(index[p] for p in photos)
                if len(parts) > len(key):
                    seen[key]['folders'].append(
                        {'name': parts[-1], 'photos': len(photos), 'cover': covers.get(parts[-1])})
            for month in months:
                month['pics'] = sorted(month['pics'], key=lambda i: (
                    self._dates.get(self._photos[i]) or datetime.min, i))
            return {'months': months, 'photos': len(set().union(*plan.values())),
                    'copies': sum(map(len, plan.values()))}

    def default_target(self):
        """Vorschlag neben dem Quellordner; '' wenn dort kein Platz dafuer ist."""
        source = os.path.normpath(self._source)
        parent, name = os.path.split(source)
        if not name or not os.access(parent, os.W_OK):
            return ''
        return os.path.join(parent, name + ' (sortiert)')

    def check_target(self, target):
        """'' oder der Grund, warum der Zielordner nicht geht. Er selbst darf
        noch fehlen, der Ordner darueber nicht."""
        if not target or os.path.isfile(target) or not (
                os.path.isdir(target) or os.path.isdir(os.path.dirname(target))):
            return 'missing'
        if is_inside(target, self._source):
            return 'inside'         # die Kopien waeren beim naechsten Lesen dabei
        return ''

    def start_copy(self, target, with_rest, shared=False):
        """Liefert '' bei Erfolg, sonst den Grund, warum nichts gestartet ist."""
        with self._lock:
            if self._busy:
                return 'busy'
            reason = self.check_target(target)
            if reason:
                return reason
            plan = self._plan(with_rest, shared)
            size = 0
            for photo in (p for photos in plan.values() for p in photos):
                try:
                    size += os.path.getsize(photo)
                except OSError:
                    pass            # wird beim Kopieren gemeldet
            if size > shutil.disk_usage(
                    target if os.path.isdir(target) else os.path.dirname(target)).free:
                return 'space'
            self._busy, self._cancel = True, False
        threading.Thread(target=self._run, args=(self._copy, plan, target), daemon=True).start()
        return ''

    def _copy(self, plan, target):
        total = sum(map(len, plan.values()))
        done = 0
        copied, present, folders = [], [], {}
        errors = []
        for name, photos in plan.items():
            folder = os.path.join(target, name)
            for photo in photos:
                if self._cancel:
                    break
                try:
                    os.makedirs(folder, exist_ok=True)
                    (copied if copy_photo(photo, folder) else present).append(photo)
                    folders[name] = folders.get(name, 0) + 1
                except OSError as e:
                    errors.append({'path': photo, 'reason': e.strerror or str(e)})
                done += 1
                self._call('_onProgress', done, total, os.path.basename(name))
        self._unsaved = self._cancel or bool(errors)
        # Ein Foto mit zwei Personen ergibt zwei Kopien, ist aber ein Foto.
        return {'kind': 'copy', 'photos': len(set(copied)), 'copies': len(copied),
                'present': len(present),
                'folders': len(folders),
                'errors': errors[:100], 'errorCount': len(errors),
                'cancelled': self._cancel, 'target': target}

    def open_folder(self, path):
        if not os.path.isdir(path):
            return
        if sys.platform == 'win32':
            os.startfile(path)
        else:
            subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', path])


def self_test(folder, report):
    """Ohne Fenster: prueft in der fertigen EXE, ob Modelle und HEIC da sind."""
    api = Api()
    api._run(api._scan, folder)
    state = api.get_state()
    with open(report, 'w', encoding='utf-8') as f:
        json.dump({'heic': _HEIC, 'photos': state['photos'],
                   'unreadable': api._unreadable,
                   'groups': [len(g['faces']) for g in state['groups']]}, f, indent=1)


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--selbsttest':
        self_test(sys.argv[2], sys.argv[3])
        sys.exit()
    api = Api()
    api._window = webview.create_window(
        'Fotos nach Personen (Prototyp)', url=resource_path('personen.html'),
        js_api=api, width=1240, height=840, min_size=(760, 560))
    api._window.events.closing += api.on_closing
    webview.start()
