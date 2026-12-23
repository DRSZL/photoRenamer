"""
Prototyp: Fotos nach Personen in Ordner kopieren.

Liest einen Ordner, gruppiert die Gesichter und KOPIERT die Fotos jeder
benannten Person in einen eigenen Ordner. Die Originale werden nur gelesen.
Kein Netzwerkzugriff. Gesichtsmerkmale bleiben im Arbeitsspeicher, ausser der
Nutzer schaltet "Personen merken" ein; dann liegen sie in personen.json im
Benutzerprofil, bis er es wieder ausschaltet.
"""
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time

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

_FACE_SIZE = 144
_REST_FOLDER = 'Nicht zugeordnet'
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


def _jpeg(img, quality=80):
    out = io.BytesIO()
    img.save(out, 'JPEG', quality=quality)
    return 'data:image/jpeg;base64,' + base64.b64encode(out.getvalue()).decode('ascii')


def _face_image(img, box):
    x, y, w, h = box
    side = min(max(w, h) * 1.5, *img.size)
    # Am Bildrand verschieben statt schwarz auffuellen.
    left = min(max(x + w / 2 - side / 2, 0), img.width - side)
    top = min(max(y + h / 2 - side / 2, 0), img.height - side)
    crop = img.crop([round(v) for v in (left, top, left + side, top + side)])
    return _jpeg(ImageOps.fit(crop, (_FACE_SIZE, _FACE_SIZE)))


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
            self._call('_onProgress', n, len(paths), len(self._faces))
        self._groups = [self._new_group(g) for g in gesichter.group(
            [f['feature'] for f in self._faces], [f['photo'] for f in self._faces])]
        return {'kind': 'scan', 'total': len(paths), 'cancelled': self._cancel,
                'recognized': self._recognize()}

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
        return {self._faces[i]['photo'] for g in groups for i in g['faces']}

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
            groups = []
            for g in self._groups:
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
                    'id': g['id'], 'name': g['name'], 'ignored': g['ignored'],
                    'faces': sorted(g['faces'], key=lambda i: -self._faces[i]['size']),
                    'photos': len(self._photo_set([g])),
                    'near': near, 'guess': guess, 'score': score})
            return {
                'source': self._source, 'groups': groups, 'canUndo': bool(self._undo),
                'photos': len(self._photos), 'withFaces': len(self._photo_set(self._groups)),
                'assigned': len(self._photo_set(named)), 'names': [n for n, _ in people],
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

    def get_photo(self, index):
        """Ganzes Foto zu einem Gesicht, mit dessen Lage und den Namen darauf."""
        try:
            face = self._faces[index]
            photo = face['photo']
            with self._lock:
                names = [g['name'] for g in self._groups
                         if g['name'] and photo in self._photo_set([g])]
            return {'image': _jpeg(gesichter.load_photo(photo, 1400)), 'path': photo,
                    'box': face['box'], 'names': names}
        except Exception as e:
            return {'image': '', 'path': str(e), 'box': None, 'names': []}

    def get_small_photos(self, indexes):
        """Kleine ganze Fotos zu Gesichtern, fuer die Gruppenbilder."""
        result = {}
        for i in indexes[:24]:
            try:
                result[str(i)] = _jpeg(gesichter.load_photo(self._faces[i]['photo'], 420))
            except Exception:
                result[str(i)] = ''
        return result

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
        Ordnername -> Fotos. shared: Fotos mit mehreren benannten Personen
        kommen einmal in einen gemeinsamen Ordner statt in jeden einzelnen.
        """
        plan = {}
        people = self._people_on_photos()
        for g in self._groups:
            if g['name']:
                plan.setdefault(folder_name(g['name']), set())
        for photo, names in people.items():
            folders = [_SHARED_FOLDER] if shared and len(names) > 1 else map(folder_name, names)
            for name in folders:
                plan.setdefault(name, set()).add(photo)
        if with_rest:
            plan.setdefault(_REST_FOLDER, set()).update(p for p in self._photos if p not in people)
        return {name: sorted(photos) for name, photos in plan.items() if photos}

    def preview_copy(self, with_rest, shared=False):
        with self._lock:
            plan = self._plan(with_rest, shared)
            people = self._people_on_photos()
            covers = {folder_name(g['name']): max(g['faces'], key=lambda i: self._faces[i]['size'])
                      for g in self._groups if g['name']}
            face_of = {}
            for i, face in enumerate(self._faces):
                face_of.setdefault(face['photo'], i)
            several = sorted(p for p, names in people.items() if len(names) > 1)
            return {'folders': [{'name': n, 'photos': len(p), 'cover': covers.get(n)}
                                for n, p in plan.items()],
                    'photos': len(set().union(*plan.values())),
                    'copies': sum(map(len, plan.values())),
                    'rest': len(self._photos) - len(people),
                    'several': len(several),
                    'examples': [{'face': face_of[p], 'names': people[p]} for p in several[:12]]}

    def check_target(self, target):
        """'' oder der Grund, warum der Zielordner nicht geht."""
        if not os.path.isdir(target):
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
            if size > shutil.disk_usage(target).free:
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
                self._call('_onProgress', done, total)
        self._unsaved = self._cancel or bool(errors)
        # Ein Foto mit zwei Personen ergibt zwei Kopien, ist aber ein Foto.
        return {'kind': 'copy', 'photos': len(set(copied)), 'copies': len(copied),
                'present': len(present),
                'folders': [{'name': n, 'photos': c} for n, c in folders.items()],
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
        js_api=api, width=1180, height=800, min_size=(760, 560))
    api._window.events.closing += api.on_closing
    webview.start()
