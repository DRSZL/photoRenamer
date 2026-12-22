import base64
import errno
import io
import os
import sys
import json
import threading
import uuid
import webview
from PIL import Image, ImageOps
from datetime import datetime

# EXIF tag IDs (see EXIF spec). DateTimeOriginal/Digitized live in the
# Exif sub-IFD (pointed to by tag 0x8769), NOT the base IFD — reading them
# off the base IFD is why so many photos used to fall back to "unnamed_".
_TAG_DATETIME           = 306      # base IFD
_TAG_DATETIME_ORIGINAL  = 36867    # Exif sub-IFD
_TAG_DATETIME_DIGITIZED = 36868    # Exif sub-IFD
_EXIF_IFD_POINTER       = 0x8769

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    _HEIC_SUPPORTED = True
except ImportError:
    _HEIC_SUPPORTED = False

_SUPPORTED_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.tiff', '.tif', '.webp'}
if _HEIC_SUPPORTED:
    _SUPPORTED_EXTENSIONS.add('.heic')

# Rows per get_plan_rows() call. The full plan stays server-side
# (self._pending_ops); the UI loads further rows while scrolling.
_PAGE_SIZE = 200

# Edge length of preview thumbnails (shown at 60x44, doubled for HiDPI).
_THUMB_SIZE = (120, 88)

# Machine-readable undo journal in every processed folder. It is written
# BEFORE the first file of a run is touched, so even an aborted run can be
# reverted, and each run is appended, so older runs stay revertible:
#   {"version": 2, "runs": [{"id", "created", "entries": [{"from", "to"}]}]}
# Not an image extension, so _collect_files ignores it.
_UNDO_SIDECAR = '.photo_renamer_undo.json'

# Localized strings for the rename_log.txt file and reason labels.
# The UI is fully i18n'd; the log file follows the active UI language too.
_LOG_I18N = {
    'de': {
        'title': 'Photo Renamer – Rename-Protokoll', 'created': 'Erstellt am',
        'folder': 'Ordner', 'col_old': 'Originalname', 'col_new': 'Neuer Name',
        'col_reason': 'Grund', 'total': 'Gesamt umbenannt', 'files': 'Datei(en)',
        'no_exif': 'Kein EXIF/Datum', 'error': 'Fehler',
        'original': 'EXIF Aufnahme', 'digitized': 'EXIF Digitalisiert',
        'datetime': 'EXIF Datum', 'mtime': 'Datei-Datum',
    },
    'en': {
        'title': 'Photo Renamer – Rename log', 'created': 'Created',
        'folder': 'Folder', 'col_old': 'Original name', 'col_new': 'New name',
        'col_reason': 'Reason', 'total': 'Total renamed', 'files': 'file(s)',
        'no_exif': 'No EXIF/date', 'error': 'Error',
        'original': 'EXIF taken', 'digitized': 'EXIF digitized',
        'datetime': 'EXIF date', 'mtime': 'File date',
    },
    'fr': {
        'title': 'Photo Renamer – Journal de renommage', 'created': 'Créé le',
        'folder': 'Dossier', 'col_old': 'Nom original', 'col_new': 'Nouveau nom',
        'col_reason': 'Raison', 'total': 'Total renommé', 'files': 'fichier(s)',
        'no_exif': 'Sans EXIF/date', 'error': 'Erreur',
        'original': 'EXIF prise', 'digitized': 'EXIF numérisé',
        'datetime': 'EXIF date', 'mtime': 'Date fichier',
    },
    'es': {
        'title': 'Photo Renamer – Registro de renombrado', 'created': 'Creado',
        'folder': 'Carpeta', 'col_old': 'Nombre original', 'col_new': 'Nombre nuevo',
        'col_reason': 'Motivo', 'total': 'Total renombrado', 'files': 'archivo(s)',
        'no_exif': 'Sin EXIF/fecha', 'error': 'Error',
        'original': 'EXIF captura', 'digitized': 'EXIF digitalizado',
        'datetime': 'EXIF fecha', 'mtime': 'Fecha archivo',
    },
    'pl': {
        'title': 'Photo Renamer – Dziennik zmian nazw', 'created': 'Utworzono',
        'folder': 'Folder', 'col_old': 'Oryginalna nazwa', 'col_new': 'Nowa nazwa',
        'col_reason': 'Powód', 'total': 'Łącznie zmieniono', 'files': 'plik(ów)',
        'no_exif': 'Brak EXIF/daty', 'error': 'Błąd',
        'original': 'EXIF zdjęcie', 'digitized': 'EXIF cyfrowe',
        'datetime': 'EXIF data', 'mtime': 'Data pliku',
    },
}


def resource_path(relative_path):
    """Get absolute path to resource – works for dev and PyInstaller .exe"""
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative_path)


def _state_path():
    """Per-user file for settings and the list of folders with a journal."""
    if sys.platform == 'win32':
        base = os.environ.get('APPDATA') or os.path.expanduser('~')
    elif sys.platform == 'darwin':
        base = os.path.expanduser('~/Library/Application Support')
    else:
        base = (os.environ.get('XDG_CONFIG_HOME')
                or os.path.expanduser('~/.config'))
    return os.path.join(base, 'PhotoRenamer', 'state.json')


class Api:
    """
    All public methods are callable from JavaScript via:
    window.pywebview.api.<method>()
    """

    def __init__(self):
        self._window = None       # injected after window creation
        self._pending_ops = []    # full plan from the last preview_renaming()
        self._plan_id = 0         # identifies that plan
        self._preview_seq = 0     # newest preview request; older ones give up
        self._exif_cache = {}     # path -> ((mtime_ns, size), (datetime, source))
        self._last_log = []       # [(folder, entries), ...] of the last run
        self._busy = False        # True while files are being renamed
        self._cancel = False      # set by cancel_renaming()
        self._lock = threading.Lock()

    # ── Settings and known folders ─────────────────────────────────────────────

    @staticmethod
    def _load_state():
        state = {'settings': {}, 'folders': []}
        try:
            with open(_state_path(), encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data.get('settings'), dict):
                state['settings'] = data['settings']
            if isinstance(data.get('folders'), list):
                state['folders'] = [p for p in data['folders']
                                    if isinstance(p, str)]
        except (OSError, ValueError, AttributeError):
            pass
        return state

    @staticmethod
    def _save_state(state):
        path = _state_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + '.tmp', 'w', encoding='utf-8') as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            os.replace(path + '.tmp', path)
        except OSError:
            pass   # only convenience data; the undo journals are elsewhere

    def get_settings(self):
        """UI settings. (localStorage is wiped by pywebview's private mode.)"""
        with self._lock:
            settings = self._load_state()['settings']
        return dict(settings, heic=_HEIC_SUPPORTED)

    def save_setting(self, key, value):
        if key not in ('lang', 'dateMode'):
            return False
        with self._lock:
            state = self._load_state()
            state['settings'][key] = value
            self._save_state(state)
        return True

    def _remember_folders(self, folders):
        """Remember folders that contain an undo journal (newest first)."""
        if not folders:
            return
        with self._lock:
            state = self._load_state()
            state['folders'] = list(dict.fromkeys(
                list(folders) + state['folders']))[:5000]
            self._save_state(state)

    # ── Folder picker ──────────────────────────────────────────────────────────

    def select_folder(self):
        """Open native OS folder dialog. Returns chosen path or None."""
        result = self._window.create_file_dialog(
            self._dialog_type('FOLDER', 'FOLDER_DIALOG'))
        if result and len(result) > 0:
            return result[0]
        return None

    @staticmethod
    def _dialog_type(name, legacy_name):
        """pywebview 6 moved the dialog constants into webview.FileDialog."""
        dialogs = getattr(webview, 'FileDialog', None)
        if dialogs is not None:
            return getattr(dialogs, name)
        return getattr(webview, legacy_name)

    def export_log(self, lang='de'):
        """
        Save the last run's log via a native "save as" dialog. (Browser-style
        downloads are blocked by pywebview.) Returns {'saved', 'error'}.
        """
        try:
            result = self._window.create_file_dialog(
                self._dialog_type('SAVE', 'SAVE_DIALOG'),
                save_filename='rename_log.txt')
            if not result:
                return {'saved': False, 'error': ''}
            # Depending on version/platform this is a string or a sequence.
            path = result if isinstance(result, str) else result[0]
            with open(path, 'w', encoding='utf-8') as f:
                f.write('\n\n'.join(
                    self._log_text(folder, entries, lang)
                    for folder, entries in self._last_log))
            return {'saved': True, 'error': ''}
        except Exception as e:
            return {'saved': False, 'error': str(e)}

    # ── Folder scanner ─────────────────────────────────────────────────────────

    def scan_folder(self, folder_path):
        """
        Recursively scan folder_path.
        Returns a nested dict tree:
          { name, path, images, ownImages, children: [...] }
        images = recursive count including children, ownImages = only the
        files directly inside the folder
        """
        journals = []

        def build_node(path):
            name = os.path.basename(path) or path
            children = []
            image_count = 0
            try:
                entries = sorted(
                    os.scandir(path),
                    key=lambda e: (not e.is_dir(), e.name.lower())
                )
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        children.append(build_node(entry.path))
                    elif entry.name == _UNDO_SIDECAR:
                        journals.append(path)
                    elif entry.is_file():
                        ext = os.path.splitext(entry.name)[1].lower()
                        if ext in _SUPPORTED_EXTENSIONS:
                            image_count += 1
            except OSError:
                pass
            # Add children's image counts recursively
            total_images = image_count + sum(c['images'] for c in children)
            return {'name': name, 'path': path, 'images': total_images,
                    'ownImages': image_count, 'children': children}

        if not os.path.isdir(folder_path):
            return None
        tree = build_node(folder_path)
        self._remember_folders(journals)
        return tree

    # ── EXIF helper ────────────────────────────────────────────────────────────

    @staticmethod
    def _parse_exif_dt(value):
        """Parse an EXIF datetime value (bytes or str) into a datetime."""
        if value is None:
            return None
        if isinstance(value, bytes):
            value = value.decode(errors='ignore')
        value = str(value).strip().split('.')[0]  # drop sub-seconds
        if not value or value.startswith('0000'):
            return None
        for fmt in ('%Y:%m:%d %H:%M:%S', '%Y-%m-%d %H:%M:%S'):
            try:
                return datetime.strptime(value, fmt)
            except ValueError:
                continue
        return None

    def _get_date_taken(self, path, allow_mtime=True):
        """
        Return (datetime, source_code). Tries, in order:
          1. EXIF DateTimeOriginal   -> 'original'
          2. EXIF DateTimeDigitized  -> 'digitized'
          3. EXIF DateTime           -> 'datetime'
          4. Filesystem mtime        -> 'mtime'   (only if allow_mtime)
        With allow_mtime=False, files without EXIF return (None, None) and
        keep their name instead of getting a possibly-wrong filesystem date
        (mtime is often the download/copy time, not the capture time).
        """
        dt, src = self._get_exif_date(path)
        if dt or not allow_mtime:
            return dt, src
        try:
            return datetime.fromtimestamp(os.path.getmtime(path)), 'mtime'
        except Exception:
            return None, None

    def _get_exif_date(self, path):
        """EXIF part of _get_date_taken, cached until the file changes."""
        try:
            st = os.stat(path)
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return None, None
        cached = self._exif_cache.get(path)
        if cached and cached[0] == stamp:
            return cached[1]
        result = self._read_exif_date(path)
        self._exif_cache[path] = (stamp, result)
        return result

    def _read_exif_date(self, path):
        try:
            with Image.open(path) as img:
                exif = img.getexif()
                try:
                    sub = exif.get_ifd(_EXIF_IFD_POINTER)
                except Exception:
                    sub = {}
                for tag, src in ((_TAG_DATETIME_ORIGINAL, 'original'),
                                 (_TAG_DATETIME_DIGITIZED, 'digitized')):
                    dt = self._parse_exif_dt(sub.get(tag))
                    if dt:
                        return dt, src
                dt = self._parse_exif_dt(exif.get(_TAG_DATETIME))
                if dt:
                    return dt, 'datetime'
        except Exception:
            pass
        return None, None

    # ── Rename ─────────────────────────────────────────────────────────────────

    @staticmethod
    def _collect_files(folder_paths, recursive=True):
        """
        Return [(folder, filename), ...] sorted. Every folder is visited at
        most once, even if the given paths overlap or repeat.
        """
        all_files = []
        seen = set()
        for folder in folder_paths:
            if not os.path.isdir(folder):
                continue
            for root, dirs, files in os.walk(folder):
                dirs.sort()
                if not recursive:
                    dirs[:] = []
                key = os.path.normcase(os.path.realpath(root))
                if key in seen:
                    continue
                seen.add(key)
                for filename in sorted(files):
                    ext = os.path.splitext(filename)[1].lower()
                    if ext in _SUPPORTED_EXTENSIONS:
                        all_files.append((root, filename))
        return all_files

    @staticmethod
    def _is_taken(target, source):
        """
        True if target exists and is not source itself. On case-insensitive
        file systems "A.JPG" and "A.jpg" are the same file, not a conflict.
        """
        if not os.path.lexists(target):
            return False
        if target == source:
            return False
        if target.lower() == source.lower():
            try:
                return not os.path.samefile(target, source)
            except OSError:
                return True
        return True

    @classmethod
    def _safe_rename(cls, source, target):
        """os.rename that never replaces an existing file (POSIX would)."""
        if cls._is_taken(target, source):
            raise FileExistsError(f'{os.path.basename(target)} already exists')
        os.rename(source, target)

    def preview_renaming(self, folder_paths, allow_mtime=True, recursive=True,
                         seq=None):
        """
        Compute the full rename plan WITHOUT touching any files. Returns
          { planId, total, changeCount, sameCount, unnamedCount, folderCount }
        or {'stale': True} if a newer request (higher seq) came in meanwhile.
        The rows themselves are fetched with get_plan_rows().

        allow_mtime: use the file date for photos without a capture date.
        Without it they keep their name (reason 'no_exif').
        The UI lists every selected folder explicitly and passes
        recursive=False, so deselected subfolders are left alone.
        """
        with self._lock:
            if seq is None:
                seq = self._preview_seq + 1
            if seq < self._preview_seq:
                return {'stale': True}
            self._preview_seq = seq
        operations = []
        no_date_count = 0
        # Track names already planned per folder so two photos with the
        # same timestamp don't collide (the file system alone can't show
        # files that haven't been renamed yet during preview).
        planned = {}

        files = self._collect_files(folder_paths, recursive)
        for idx, (folder, filename) in enumerate(files):
            if self._preview_seq != seq:
                return {'stale': True}
            if idx and idx % 100 == 0:
                self._safe_eval('window._onPreviewProgress'
                                f'({json.dumps([seq, idx, len(files)])})')
            old_path = os.path.join(folder, filename)
            dt, src = self._get_date_taken(old_path, allow_mtime=allow_mtime)
            ext = os.path.splitext(filename)[1].lower()

            if dt is None:
                candidate = filename
                no_date_count += 1
                reason_code, date_str, has_exif = 'no_exif', '', False
            else:
                base = dt.strftime('%Y_%m_%d_%H%M%S')
                reason_code = src
                date_str = dt.strftime('%Y-%m-%d %H:%M:%S')
                has_exif = src in ('original', 'digitized', 'datetime')

                used = planned.setdefault(folder, set())
                candidate = f'{base}{ext}'
                counter = 1
                while (candidate in used
                       or self._is_taken(os.path.join(folder, candidate),
                                         old_path)):
                    candidate = f'{base}_{counter}{ext}'
                    counter += 1
                used.add(candidate)

            operations.append({
                'oldPath': old_path,
                'newPath': os.path.join(folder, candidate),
                'oldName': filename,
                'newName': candidate,
                'reasonCode': reason_code,
                'dateStr': date_str,
                'hasExif': has_exif,
                'folder': folder,
            })

        changes = sum(1 for op in operations if op['oldName'] != op['newName'])
        with self._lock:
            if self._preview_seq != seq or self._busy:
                return {'stale': True}
            self._pending_ops = operations
            self._plan_id += 1
            plan_id = self._plan_id
        return {
            'planId': plan_id,
            'total': len(operations),
            'changeCount': changes,
            'sameCount': len(operations) - changes,
            'unnamedCount': sum(1 for op in operations if not op['hasExif']),
            'folderCount': len({op['folder'] for op in operations}),
        }

    def get_plan_rows(self, plan_id, view='all', offset=0, limit=_PAGE_SIZE):
        """
        One page of the current plan. view: 'all', 'uncertain' (no capture
        date) or 'same' (name stays). Returns {'rows': [...], 'more': bool}.
        """
        with self._lock:
            if plan_id != self._plan_id:
                return {'stale': True}
            operations = self._pending_ops
        rows = []
        skipped = 0
        for idx, op in enumerate(operations):
            same = op['oldName'] == op['newName']
            if (view == 'uncertain' and op['hasExif']
                    or view == 'same' and not same):
                continue
            if skipped < offset:
                skipped += 1
                continue
            if len(rows) == limit:
                return {'rows': rows, 'more': True}
            rows.append({
                'index': idx, 'folder': op['folder'],
                'oldName': op['oldName'], 'newName': op['newName'],
                'same': same, 'reasonCode': op['reasonCode'],
            })
        return {'rows': rows, 'more': False}

    def get_thumbnails(self, plan_id, indexes):
        """Return {index: data URI or ''} for rows of the current plan."""
        with self._lock:
            if plan_id != self._plan_id:
                return {}
            operations = self._pending_ops
        return {str(i): self._thumbnail(operations[i]['oldPath'])
                for i in indexes[:50] if 0 <= i < len(operations)}

    @staticmethod
    def _thumbnail(path):
        try:
            with Image.open(path) as img:
                # Lets the JPEG decoder skip detail we don't need. Factor 2
                # leaves room for rotation and cropping.
                img.draft('RGB', (_THUMB_SIZE[0] * 2, _THUMB_SIZE[0] * 2))
                img = ImageOps.exif_transpose(img).convert('RGB')
                img = ImageOps.fit(img, _THUMB_SIZE)
                out = io.BytesIO()
                img.save(out, 'JPEG', quality=75)
            return ('data:image/jpeg;base64,'
                    + base64.b64encode(out.getvalue()).decode('ascii'))
        except Exception:
            return ''

    def start_renaming(self, lang='de', plan_id=None):
        """
        Execute the plan of the last preview_renaming() on a background
        thread so the GUI stays responsive. plan_id must be the plan the user
        has seen. Progress is pushed via window._onProgress(done, total);
        window._onRenameDone(...) fires at the end. Returns immediately.
        """
        with self._lock:
            if self._busy:
                return {'started': False, 'busy': True}
            if plan_id is not None and plan_id != self._plan_id:
                return {'started': False, 'busy': False, 'stale': True}
            operations = self._pending_ops
            self._pending_ops = []
            self._plan_id += 1
            if not operations:
                return {'started': False, 'busy': False, 'count': 0}
            self._busy = True
            self._cancel = False
        thread = threading.Thread(
            target=self._run_rename, args=(operations, lang), daemon=True
        )
        thread.start()
        return {'started': True, 'count': len(operations)}

    def cancel_renaming(self):
        """Stop after the current file. Finished files stay renamed."""
        self._cancel = True

    def _safe_eval(self, js):
        """evaluate_js that tolerates the window going away (shutdown)."""
        try:
            self._window.evaluate_js(js)
        except Exception:
            pass

    def _run_rename(self, operations, lang):
        summary = {
            'renamed': 0, 'errors': 0, 'total': len(operations),
            'errorItems': [], 'cancelled': False,
            'logFailed': False, 'fatal': '',
        }
        try:
            self._do_run_rename(operations, lang, summary)
        except Exception as e:
            summary['fatal'] = str(e) or type(e).__name__
        finally:
            # Whatever happened, the UI must learn that the run is over.
            self._busy = False
            self._safe_eval(f'window._onRenameDone({json.dumps(summary)})')

    def _do_run_rename(self, operations, lang, summary=None):
        """Execute the plan and fill in / return the summary for the UI."""
        if summary is None:
            summary = {}
        summary.update({'renamed': 0, 'errors': 0, 'errorItems': [],
                        'cancelled': False, 'logFailed': False})
        folder_log_map = {}
        total = len(operations)

        # Journal first, rename second. Folders whose journal can't be
        # written are not touched at all: no rename without undo.
        planned = {}
        for op in operations:
            if op['oldName'] != op['newName']:
                planned.setdefault(op['folder'], []).append(
                    {'from': op['newName'], 'to': op['oldName']}
                )
        now = datetime.now()
        run = {
            'id': f"{now.strftime('%Y%m%d%H%M%S%f')}-{uuid.uuid4().hex[:8]}",
            'created': now.strftime('%Y-%m-%d %H:%M:%S'),
        }
        journal_errors = {}
        for folder, entries in planned.items():
            try:
                self._write_runs(
                    folder,
                    self._read_runs(folder) + [dict(run, entries=entries)])
            except OSError as e:
                journal_errors[folder] = f'{_UNDO_SIDECAR}: {e}'
        self._remember_folders([f for f in planned if f not in journal_errors])
        failed = {}   # folder -> {new names that were not produced}

        for idx, op in enumerate(operations):
            if self._cancel:
                summary['cancelled'] = True
                for rest in operations[idx:]:
                    if rest['oldName'] != rest['newName']:
                        failed.setdefault(rest['folder'], set()).add(
                            rest['newName'])
                break
            reason_code = op['reasonCode']
            date_str = op.get('dateStr', '')

            actually_renamed = False
            if op['oldName'] != op['newName']:
                try:
                    if op['folder'] in journal_errors:
                        raise PermissionError(journal_errors[op['folder']])
                    self._safe_rename(op['oldPath'], op['newPath'])
                    summary['renamed'] += 1
                    actually_renamed = True
                except OSError as e:
                    reason_code, date_str = 'error', str(e)
                    summary['errors'] += 1
                    if len(summary['errorItems']) < _PAGE_SIZE:
                        summary['errorItems'].append({
                            'folder': op['folder'], 'oldName': op['oldName'],
                            'newName': op['newName'],
                            'code': self._error_code(e), 'detail': str(e),
                        })
                    failed.setdefault(op['folder'], set()).add(op['newName'])

            folder_log_map.setdefault(op['folder'], []).append(
                (op['oldName'], op['newName'], reason_code, date_str,
                 actually_renamed)
            )
            # Large runs report every 25th file to keep the bridge quiet.
            if total <= 50 or (idx + 1) % 25 == 0:
                self._safe_eval(f'window._onProgress({idx + 1}, {total})')

        # Drop journal entries of files that were never renamed.
        for folder, names in failed.items():
            if folder in journal_errors:
                continue
            try:
                runs = self._read_runs(folder)
                for r in runs:
                    if r['id'] == run['id']:
                        r['entries'] = [e for e in r['entries']
                                        if e['from'] not in names]
                self._write_runs(folder, runs)
            except OSError:
                pass   # harmless: undo skips entries that were not executed

        self._last_log = list(folder_log_map.items())
        for folder, entries in folder_log_map.items():
            if folder not in planned:
                continue   # nothing to change there: leave no trace
            try:
                self._write_log_file(folder, entries, lang)
            except OSError:
                summary['logFailed'] = True
        return summary

    @staticmethod
    def _error_code(error):
        """Classify an OSError so the UI can explain it in plain words."""
        if isinstance(error, FileExistsError):
            return 'exists'
        if isinstance(error, FileNotFoundError):
            return 'missing'
        if isinstance(error, PermissionError):
            return 'denied'
        if error.errno == errno.ENAMETOOLONG:
            return 'toolong'
        return 'other'

    # ── Undo journal ───────────────────────────────────────────────────────────

    @staticmethod
    def _read_runs(folder):
        """
        Return the journal's runs, oldest first. Understands the old
        single-run format, too. An unreadable journal is set aside, not
        overwritten; raises OSError if the file can't be accessed.
        """
        path = os.path.join(folder, _UNDO_SIDECAR)
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
            if 'runs' in data:
                raw = data['runs']
            else:   # version 1: sorts before every version 2 run
                raw = [{'id': '0', 'created': data.get('created', ''),
                        'entries': data['entries']}]
            runs = []
            for r in raw:
                entries = [{'from': e['from'], 'to': e['to']}
                           for e in r['entries']]
                for e in entries:
                    for name in e.values():
                        # Entries are plain names inside this very folder.
                        if name != os.path.basename(name) or not name:
                            raise ValueError('invalid name in journal')
                runs.append({'id': str(r['id']),
                             'created': str(r.get('created', '')),
                             'entries': entries})
            return runs
        except FileNotFoundError:
            return []
        except (ValueError, KeyError, TypeError, AttributeError):
            os.replace(path, path + '.corrupt')
            return []

    @staticmethod
    def _write_runs(folder, runs):
        """Atomically replace the journal; remove it once nothing is left."""
        path = os.path.join(folder, _UNDO_SIDECAR)
        runs = [r for r in runs if r['entries']]
        if not runs:
            if os.path.exists(path):
                os.remove(path)
            return
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'version': 2, 'runs': runs}, f,
                      ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def _known_journals(self):
        """{folder: runs} for all remembered folders; forgets empty ones."""
        with self._lock:
            folders = self._load_state()['folders']
        found, gone = {}, set()
        for folder in folders:
            if not os.path.isdir(folder):
                continue   # e.g. an unplugged drive: may come back
            try:
                runs = self._read_runs(folder)
            except OSError:
                continue
            if runs:
                found[folder] = runs
            else:
                gone.add(folder)
        if gone:
            with self._lock:
                state = self._load_state()
                state['folders'] = [f for f in state['folders']
                                    if f not in gone]
                self._save_state(state)
        return found

    def get_history(self, limit=10):
        """
        The most recent runs that can be undone, newest first:
          [{id, created, name, path, count, blocked}]
        blocked: a newer run renamed some of the same files again, so that
        one has to be undone first.
        """
        history = {}
        for folder, runs in self._known_journals().items():
            renamed_later = set()
            for run in reversed(runs):
                names = {e['from'] for e in run['entries']}
                count = sum(1 for n in names
                            if os.path.lexists(os.path.join(folder, n)))
                item = history.setdefault(run['id'], {
                    'id': run['id'], 'created': run['created'],
                    'folders': [], 'count': 0, 'blocked': False})
                item['folders'].append(folder)
                item['count'] += count
                if names & renamed_later:
                    item['blocked'] = True
                renamed_later |= {e['to'] for e in run['entries']}
        result = []
        for item in sorted(history.values(), key=lambda h: h['id'],
                           reverse=True):
            folders = item.pop('folders')
            if not item['count'] and not item['blocked']:
                continue   # aborted before the first file
            try:
                path = os.path.commonpath(folders)
            except ValueError:   # different drives
                path = folders[0]
            item['path'] = path
            item['name'] = os.path.basename(path) or path
            result.append(item)
        return result[:limit]

    def undo_run(self, run_id):
        """
        Reverse one run from get_history(). Entries leave the journal only
        when the file is back (or no longer exists under either name).
        Returns {'restored': n, 'failed': n} or {'busy'|'blocked': True}.
        """
        with self._lock:
            if self._busy:
                return {'restored': 0, 'failed': 0, 'busy': True}
            self._busy = True
        try:
            if any(h['id'] == run_id and h['blocked']
                   for h in self.get_history(limit=None)):
                return {'restored': 0, 'failed': 0, 'blocked': True}
            restored = failed = 0
            for folder, runs in self._known_journals().items():
                for run in runs:
                    if run['id'] == run_id:
                        done, kept = self._undo_entries(folder, run)
                        restored += done
                        failed += kept
                        try:
                            self._write_runs(folder, runs)
                        except OSError:
                            pass   # stale entries are skipped next time
            return {'restored': restored, 'failed': failed}
        finally:
            self._busy = False

    def _undo_entries(self, folder, run):
        restored = failed = 0
        remaining = []
        for e in reversed(run['entries']):
            cur = os.path.join(folder, e['from'])
            orig = os.path.join(folder, e['to'])
            if not os.path.lexists(cur):
                # Never renamed (aborted run), already back, or gone.
                if not os.path.lexists(orig):
                    failed += 1
                continue
            try:
                self._safe_rename(cur, orig)
                restored += 1
            except OSError:
                failed += 1
                remaining.append(e)
        run['entries'] = remaining[::-1]
        return restored, failed

    @staticmethod
    def _reason_text(loc, reason_code, date_str):
        if reason_code == 'no_exif':
            return loc['no_exif']
        if reason_code == 'error':
            return f"{loc['error']}: {date_str}" if date_str else loc['error']
        label = loc.get(reason_code, reason_code)
        return f'{date_str} · {label}' if date_str else label

    def _write_log_file(self, folder, entries, lang='de'):
        log_path = os.path.join(folder, 'rename_log.txt')
        with open(log_path, 'w', encoding='utf-8') as f:
            f.write(self._log_text(folder, entries, lang))

    def _log_text(self, folder, entries, lang='de'):
        loc = _LOG_I18N.get(lang, _LOG_I18N['de'])
        timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        lines = [
            '=' * 70,
            f"  {loc['title']}",
            f"  {loc['created']}: {timestamp}",
            f"  {loc['folder']}: {folder}",
            '=' * 70,
            '',
            f"{loc['col_old']:<40} {loc['col_new']:<40} {loc['col_reason']}",
            '-' * 100,
        ]
        for old_name, new_name, reason_code, date_str, _ in entries:
            reason = self._reason_text(loc, reason_code, date_str)
            lines.append(f'{old_name:<40} {new_name:<40} {reason}')
        renamed = sum(1 for *_, was_renamed in entries if was_renamed)
        lines += [
            '',
            '-' * 100,
            f"{loc['total']}: {renamed} {loc['files']}",
            '=' * 70,
        ]
        return '\n'.join(lines)


# ── Entry point ────────────────────────────────────────────────────────────────

def _system_prefers_light():
    """Only used for the window color before ui.html is painted."""
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize',
        ) as key:
            return bool(winreg.QueryValueEx(key, 'AppsUseLightTheme')[0])
    except (ImportError, OSError):
        return False


if __name__ == '__main__':
    api = Api()

    window = webview.create_window(
        title='Photo Renamer',
        url=resource_path('ui.html'),
        js_api=api,
        width=1000,
        height=760,
        min_size=(700, 600),
        background_color='#ffffff' if _system_prefers_light() else '#151517',
    )

    api._window = window
    webview.start(debug=False)
