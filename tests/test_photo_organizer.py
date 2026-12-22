"""
Unit tests for the pure logic in photo_organizer.Api.

These exercise the parts that actually move files / decide names, since the
tool renames irreversibly. GUI/IPC is not covered (no window in tests;
_safe_eval swallows the missing-window error, so _do_run_rename runs fine).
"""
import os
import json
import re
from datetime import datetime

import pytest
from PIL import Image

import photo_organizer
from photo_organizer import Api, _UNDO_SIDECAR


# ── Helpers ───────────────────────────────────────────────────────────────────

def make_jpeg(path, dt_datetime=None):
    """Tiny JPEG; if dt_datetime given, write base EXIF DateTime (tag 306)."""
    img = Image.new('RGB', (4, 4), (120, 80, 40))
    if dt_datetime:
        exif = Image.Exif()
        exif[306] = dt_datetime  # 'YYYY:MM:DD HH:MM:SS'
        img.save(path, 'JPEG', exif=exif)
    else:
        img.save(path, 'JPEG')


def api():
    return Api()  # no window; _safe_eval tolerates that


@pytest.fixture(autouse=True)
def state_file(tmp_path_factory, monkeypatch):
    """Keep settings and folder history out of the real user profile."""
    path = tmp_path_factory.mktemp('state') / 'state.json'
    monkeypatch.setattr(photo_organizer, '_state_path', lambda: str(path))
    return path


def undo_latest(a=None):
    a = a or api()
    return a.undo_run(a.get_history()[0]['id'])


# ── _parse_exif_dt ────────────────────────────────────────────────────────────

@pytest.mark.parametrize('value,expected', [
    ('2021:07:15 09:30:00', datetime(2021, 7, 15, 9, 30, 0)),
    (b'2021:07:15 09:30:00', datetime(2021, 7, 15, 9, 30, 0)),
    ('2021:07:15 09:30:00.123', datetime(2021, 7, 15, 9, 30, 0)),
    ('2021-07-15 09:30:00', datetime(2021, 7, 15, 9, 30, 0)),
    ('0000:00:00 00:00:00', None),
    ('not a date', None),
    ('', None),
    (None, None),
])
def test_parse_exif_dt(value, expected):
    assert Api._parse_exif_dt(value) == expected


# ── _get_date_taken fallback chain ────────────────────────────────────────────

def test_get_date_taken_uses_exif(tmp_path):
    p = tmp_path / 'a.jpg'
    make_jpeg(str(p), '2019:03:04 12:00:00')
    dt, src = api()._get_date_taken(str(p))
    assert dt == datetime(2019, 3, 4, 12, 0, 0)
    assert src == 'datetime'


def test_get_date_taken_mtime_fallback(tmp_path):
    p = tmp_path / 'b.jpg'
    make_jpeg(str(p))  # no EXIF
    ts = datetime(2020, 1, 2, 3, 4, 5).timestamp()
    os.utime(str(p), (ts, ts))
    dt, src = api()._get_date_taken(str(p), allow_mtime=True)
    assert src == 'mtime'
    assert dt == datetime(2020, 1, 2, 3, 4, 5)


def test_get_date_taken_mtime_disabled(tmp_path):
    p = tmp_path / 'c.jpg'
    make_jpeg(str(p))  # no EXIF
    assert api()._get_date_taken(str(p), allow_mtime=False) == (None, None)


# ── scan_folder recursive count ───────────────────────────────────────────────

def test_scan_folder_recursive_count(tmp_path):
    sub = tmp_path / 'sub'
    sub.mkdir()
    make_jpeg(str(tmp_path / 'top.jpg'))
    make_jpeg(str(sub / 'x.jpg'))
    make_jpeg(str(sub / 'y.jpg'))
    (tmp_path / 'note.txt').write_text('ignore me')

    tree = api().scan_folder(str(tmp_path))
    assert tree['images'] == 3            # 1 top + 2 in sub (recursive)
    child = next(c for c in tree['children'] if c['name'] == 'sub')
    assert child['images'] == 2


# ── preview_renaming ──────────────────────────────────────────────────────────

def test_preview_collision_same_timestamp(tmp_path):
    make_jpeg(str(tmp_path / 'one.jpg'), '2021:05:05 10:10:10')
    make_jpeg(str(tmp_path / 'two.jpg'), '2021:05:05 10:10:10')
    a = api()
    res = a.preview_renaming([str(tmp_path)])
    new_names = sorted(op['newName'] for op in a._pending_ops)
    assert res['total'] == 2
    assert len(set(new_names)) == 2, 'same-timestamp files must not collide'
    assert new_names[0] == '2021_05_05_101010.jpg'
    assert new_names[1] == '2021_05_05_101010_1.jpg'


def test_preview_keeps_name_when_mtime_off(tmp_path):
    make_jpeg(str(tmp_path / 'no_exif.jpg'))
    a = api()
    res = a.preview_renaming([str(tmp_path)], allow_mtime=False)
    op = a._pending_ops[0]
    assert op['reasonCode'] == 'no_exif'
    assert op['newName'] == 'no_exif.jpg'
    assert res['changeCount'] == 0
    assert res['unnamedCount'] == 1
    assert res['folderCount'] == 1


# ── rename + durable undo roundtrip ───────────────────────────────────────────

def test_rename_then_undo_in_memory(tmp_path):
    p = tmp_path / 'pic.jpg'
    make_jpeg(str(p), '2018:11:23 08:09:10')
    a = api()
    a.preview_renaming([str(tmp_path)])
    a._do_run_rename(a._pending_ops, 'en')

    renamed = tmp_path / '2018_11_23_080910.jpg'
    assert renamed.exists() and not p.exists()
    assert (tmp_path / _UNDO_SIDECAR).exists()

    out = undo_latest(a)
    assert out['restored'] == 1
    assert p.exists() and not renamed.exists()
    assert not (tmp_path / _UNDO_SIDECAR).exists()


def test_undo_from_sidecar_after_restart(tmp_path):
    p = tmp_path / 'pic.jpg'
    make_jpeg(str(p), '2018:11:23 08:09:10')
    a = api()
    a.preview_renaming([str(tmp_path)])
    a._do_run_rename(a._pending_ops, 'en')

    # Simulate a fresh process: in-memory undo stack is gone.
    fresh = api()
    assert [h['count'] for h in fresh.get_history()] == [1]

    out = undo_latest(fresh)
    assert out['restored'] == 1
    assert p.exists()


# ── re-entrancy guard ─────────────────────────────────────────────────────────

def test_start_renaming_busy_guard():
    a = api()
    a._busy = True
    a._pending_ops = [{'oldPath': 'x', 'newPath': 'y'}]
    assert a.start_renaming('de') == {'started': False, 'busy': True}


def test_start_renaming_no_ops():
    a = api()
    a._pending_ops = []
    assert a.start_renaming('de') == {'started': False, 'busy': False, 'count': 0}


# ── _reason_text localisation ─────────────────────────────────────────────────

def test_reason_text():
    from photo_organizer import _LOG_I18N
    loc = _LOG_I18N['en']
    assert Api._reason_text(loc, 'no_exif', '') == loc['no_exif']
    assert Api._reason_text(loc, 'error', 'boom') == "%s: boom" % loc['error']
    assert Api._reason_text(loc, 'original', '2021-01-01 00:00:00') == \
        '2021-01-01 00:00:00 · ' + loc['original']


# ── Regressions: selection, repeated runs, overwrite protection, undo ─────────

def names(folder):
    return sorted(p.name for p in folder.iterdir() if p.suffix == '.jpg')


def run(folder, a=None, **kw):
    a = a or api()
    a.preview_renaming([str(folder)], **kw)
    return a, a._do_run_rename(a._pending_ops, 'en')


def test_deselected_subfolder_is_left_alone(tmp_path):
    (tmp_path / 'private').mkdir()
    make_jpeg(str(tmp_path / 'a.jpg'), '2021:01:01 10:00:00')
    make_jpeg(str(tmp_path / 'private' / 'b.jpg'), '2021:01:02 10:00:00')
    a = api()
    a.preview_renaming([str(tmp_path)], True, False)
    assert [op['oldName'] for op in a._pending_ops] == ['a.jpg']


@pytest.mark.parametrize('recursive', [True, False])
def test_overlapping_folders_are_counted_once(tmp_path, recursive):
    sub = tmp_path / 'sub'
    sub.mkdir()
    make_jpeg(str(tmp_path / 'a.jpg'), '2021:01:01 10:00:00')
    make_jpeg(str(sub / 'b.jpg'), '2021:01:02 10:00:00')
    paths = [str(tmp_path), str(sub), str(sub)]
    res = api().preview_renaming(paths, True, recursive)
    assert res['total'] == 2


def test_scan_reports_own_images(tmp_path):
    (tmp_path / 'sub').mkdir()
    make_jpeg(str(tmp_path / 'a.jpg'))
    make_jpeg(str(tmp_path / 'sub' / 'b.jpg'))
    tree = api().scan_folder(str(tmp_path))
    assert (tree['images'], tree['ownImages']) == (2, 1)


def test_second_run_changes_nothing(tmp_path):
    for i in range(12):
        make_jpeg(str(tmp_path / f'burst{i}.jpg'), '2021:01:01 10:00:00')
        make_jpeg(str(tmp_path / f'nodate{i}.jpg'))
    run(tmp_path, allow_mtime=False)
    before = names(tmp_path)
    assert api().preview_renaming([str(tmp_path)], False)['changeCount'] == 0
    run(tmp_path, allow_mtime=False)
    assert names(tmp_path) == before


def test_case_only_difference_is_same_file(tmp_path, monkeypatch):
    """Simulates Windows/macOS, where X.JPG and X.jpg are one file."""
    make_jpeg(str(tmp_path / '2021_01_01_100000.JPG'), '2021:01:01 10:00:00')
    monkeypatch.setattr(os.path, 'lexists', lambda p: True)
    monkeypatch.setattr(os.path, 'samefile', lambda a, b: True)
    assert not Api._is_taken('/x/A.jpg', '/x/A.JPG')
    assert Api._is_taken('/x/B.jpg', '/x/A.JPG')


def test_never_overwrites_file_created_after_preview(tmp_path):
    make_jpeg(str(tmp_path / 'a.jpg'), '2021:01:01 10:00:00')
    a = api()
    a.preview_renaming([str(tmp_path)])
    target = tmp_path / '2021_01_01_100000.jpg'
    target.write_bytes(b'someone else')
    summary = a._do_run_rename(a._pending_ops, 'en')
    assert (summary['renamed'], summary['errors']) == (0, 1)
    assert target.read_bytes() == b'someone else'
    assert (tmp_path / 'a.jpg').exists()
    assert api().get_history() == []
    log = (tmp_path / 'rename_log.txt').read_text(encoding='utf-8')
    assert 'Total renamed: 0' in log


@pytest.mark.parametrize('restart', [True, False])
def test_two_runs_can_both_be_undone(tmp_path, restart):
    make_jpeg(str(tmp_path / 'a.jpg'), '2021:01:01 10:00:00')
    a, _ = run(tmp_path)
    make_jpeg(str(tmp_path / 'b.jpg'), '2021:01:02 10:00:00')
    run(tmp_path, a)
    if restart:
        a = api()
    assert [h['count'] for h in a.get_history()] == [1, 1]
    assert undo_latest(a)['restored'] == 1
    assert names(tmp_path) == ['2021_01_01_100000.jpg', 'b.jpg']
    assert undo_latest(a)['restored'] == 1
    assert names(tmp_path) == ['a.jpg', 'b.jpg']
    assert not (tmp_path / _UNDO_SIDECAR).exists()


def test_aborted_run_can_be_undone(tmp_path, monkeypatch):
    for i in range(4):
        make_jpeg(str(tmp_path / f'{i}.jpg'), f'2021:01:0{i + 1} 10:00:00')
    real, calls = os.rename, []

    def rename(src, dst):
        calls.append(src)
        if len(calls) == 3:
            raise KeyboardInterrupt
        real(src, dst)

    a = api()
    a.preview_renaming([str(tmp_path)])
    monkeypatch.setattr(os, 'rename', rename)
    with pytest.raises(KeyboardInterrupt):
        a._do_run_rename(a._pending_ops, 'en')
    monkeypatch.setattr(os, 'rename', real)
    assert undo_latest() == {'restored': 2, 'failed': 0}
    assert names(tmp_path) == ['0.jpg', '1.jpg', '2.jpg', '3.jpg']


def test_failed_undo_entry_is_kept(tmp_path):
    make_jpeg(str(tmp_path / 'a.jpg'), '2021:01:01 10:00:00')
    run(tmp_path)
    (tmp_path / 'a.jpg').write_bytes(b'new file with the old name')
    assert undo_latest() == {'restored': 0, 'failed': 1}
    (tmp_path / 'a.jpg').unlink()
    assert undo_latest() == {'restored': 1, 'failed': 0}


def test_no_rename_without_journal(tmp_path, monkeypatch):
    make_jpeg(str(tmp_path / 'a.jpg'), '2021:01:01 10:00:00')

    def fail(folder, runs):
        raise OSError('read-only')
    monkeypatch.setattr(Api, '_write_runs', staticmethod(fail))
    _, summary = run(tmp_path)
    assert (summary['renamed'], summary['errors']) == (0, 1)
    assert names(tmp_path) == ['a.jpg']


def test_old_journal_format_and_corrupt_journal(tmp_path):
    journal = tmp_path / _UNDO_SIDECAR
    make_jpeg(str(tmp_path / 'new.jpg'))
    journal.write_text(json.dumps(
        {'created': 'x', 'entries': [{'from': 'new.jpg', 'to': 'old.jpg'}]}))
    api().scan_folder(str(tmp_path))   # registers journals it finds
    assert undo_latest()['restored'] == 1
    assert names(tmp_path) == ['old.jpg']
    journal.write_text('{broken')
    api().scan_folder(str(tmp_path))
    assert api().get_history() == []
    assert (tmp_path / (_UNDO_SIDECAR + '.corrupt')).exists()


@pytest.mark.parametrize('broken', ['log', 'everything'])
def test_ui_is_always_told_that_the_run_ended(tmp_path, monkeypatch, broken):
    make_jpeg(str(tmp_path / 'a.jpg'), '2021:01:01 10:00:00')
    a, sent = api(), []
    monkeypatch.setattr(a, '_safe_eval', sent.append)
    a.preview_renaming([str(tmp_path)])
    if broken == 'log':
        (tmp_path / 'rename_log.txt').mkdir()
    else:
        def boom(*args):
            raise RuntimeError('boom')
        monkeypatch.setattr(a, '_do_run_rename', boom)
    a._busy = True
    a._run_rename(a._pending_ops, 'en')
    assert sent[-1].startswith('window._onRenameDone(')
    assert not a._busy
    summary = json.loads(sent[-1][len('window._onRenameDone('):-1])
    assert summary['logFailed'] if broken == 'log' else summary['fatal'] == 'boom'


@pytest.mark.parametrize('as_list', [True, False])
def test_export_log(tmp_path, as_list):
    target = str(tmp_path / 'out.txt')

    class Window:
        def create_file_dialog(self, *args, **kwargs):
            return [target] if as_list else target
    a = api()
    a._window = Window()
    a._dialog_type = lambda *args: 0
    a._last_log = [('/x', [('ä.jpg', 'b.jpg', 'original', '', True)])]
    assert a.export_log('de')['saved']
    assert 'ä.jpg' in open(target, encoding='utf-8').read()


def test_ui_loads_nothing_from_the_network():
    """The README promises an offline tool, so ui.html must be self-contained."""
    ui = os.path.join(os.path.dirname(__file__), '..', 'ui.html')
    with open(ui, encoding='utf-8') as f:
        html = f.read()
    assert not re.search(r'(?:src|href)\s*=\s*["\']?(?:https?:)?//', html, re.I)
    assert not re.search(r'(?:url\(|@import)\s*["\']?(?:https?:)?//', html, re.I)


# ── Paging, thumbnails, stale plans, stopping, history, settings ──────────────

def test_plan_rows_paging_and_views(tmp_path):
    for i in range(5):
        make_jpeg(str(tmp_path / f'a{i}.jpg'), f'2021:01:01 10:00:0{i}')
    make_jpeg(str(tmp_path / 'nodate.jpg'))
    a = api()
    res = a.preview_renaming([str(tmp_path)], allow_mtime=False)
    assert (res['total'], res['changeCount'], res['sameCount'],
            res['unnamedCount']) == (6, 5, 1, 1)
    first = a.get_plan_rows(res['planId'], 'all', 0, 4)
    second = a.get_plan_rows(res['planId'], 'all', 4, 4)
    assert (len(first['rows']), first['more']) == (4, True)
    assert (len(second['rows']), second['more']) == (2, False)
    assert [r['index'] for r in first['rows'] + second['rows']] == list(range(6))
    for view in ('uncertain', 'same'):
        rows = a.get_plan_rows(res['planId'], view)['rows']
        assert [r['oldName'] for r in rows] == ['nodate.jpg']


def test_only_the_plan_on_screen_can_be_started(tmp_path):
    make_jpeg(str(tmp_path / 'a.jpg'), '2021:01:01 10:00:00')
    a = api()
    old = a.preview_renaming([str(tmp_path)])['planId']
    a.preview_renaming([str(tmp_path)])
    assert a.start_renaming('de', old)['stale']
    assert a.get_plan_rows(old)['stale']
    assert a.get_thumbnails(old, [0]) == {}
    assert names(tmp_path) == ['a.jpg']


def test_older_preview_request_loses(tmp_path):
    a = api()
    assert a.preview_renaming([str(tmp_path)], seq=5)['total'] == 0
    assert a.preview_renaming([str(tmp_path)], seq=4) == {'stale': True}


def test_exif_cache_notices_changed_file(tmp_path):
    p = tmp_path / 'a.jpg'
    make_jpeg(str(p), '2021:01:01 10:00:00')
    a = api()
    assert a._get_date_taken(str(p))[0].year == 2021
    make_jpeg(str(p), '2022:01:01 10:00:00')
    os.utime(str(p), (1, 1))
    assert a._get_date_taken(str(p))[0].year == 2022


def test_thumbnails(tmp_path):
    Image.new('RGB', (400, 900), (200, 0, 0)).save(str(tmp_path / 'a.jpg'))
    (tmp_path / 'broken.jpg').write_bytes(b'nope')
    a = api()
    plan_id = a.preview_renaming([str(tmp_path)])['planId']
    thumbs = a.get_thumbnails(plan_id, [0, 1, 99])
    assert thumbs['0'].startswith('data:image/jpeg;base64,')
    assert thumbs['1'] == '' and '99' not in thumbs


def test_stop_keeps_finished_files_undoable(tmp_path, monkeypatch):
    for i in range(4):
        make_jpeg(str(tmp_path / f'{i}.jpg'), f'2021:01:0{i + 1} 10:00:00')
    a = api()
    a.preview_renaming([str(tmp_path)])
    monkeypatch.setattr(
        a, '_safe_eval', lambda js: '(2, 4)' in js and a.cancel_renaming())
    summary = a._do_run_rename(a._pending_ops, 'en')
    assert (summary['renamed'], summary['cancelled']) == (2, True)
    assert a.get_history()[0]['count'] == 2
    assert undo_latest(a) == {'restored': 2, 'failed': 0}
    assert names(tmp_path) == ['0.jpg', '1.jpg', '2.jpg', '3.jpg']


def test_older_run_is_blocked_while_newer_one_built_on_it(tmp_path):
    make_jpeg(str(tmp_path / 'a.jpg'), '2021:01:01 10:00:00')
    make_jpeg(str(tmp_path / 'b.jpg'), '2021:01:01 10:00:00')
    run(tmp_path)                                    # a -> X, b -> X_1
    (tmp_path / '2021_01_01_100000.jpg').unlink()
    run(tmp_path)                                    # X_1 -> X
    newer, older = api().get_history()
    assert (newer['blocked'], older['blocked']) == (False, True)
    assert api().undo_run(older['id'])['blocked']
    assert undo_latest()['restored'] == 1
    assert undo_latest() == {'restored': 1, 'failed': 1}   # 'a' was deleted
    assert names(tmp_path) == ['b.jpg']


def test_independent_older_run_can_be_undone_first(tmp_path):
    make_jpeg(str(tmp_path / 'a.jpg'), '2021:01:01 10:00:00')
    run(tmp_path)
    make_jpeg(str(tmp_path / 'b.jpg'), '2021:01:02 10:00:00')
    run(tmp_path)
    assert api().undo_run(api().get_history()[1]['id'])['restored'] == 1
    assert names(tmp_path) == ['2021_01_02_100000.jpg', 'a.jpg']


def test_settings_survive_restart(state_file):
    assert api().save_setting('lang', 'pl')
    assert not api().save_setting('evil', 1)
    assert api().get_settings()['lang'] == 'pl'
    state_file.write_text('{broken')
    assert 'lang' not in api().get_settings()


def test_folder_without_changes_stays_untouched(tmp_path):
    make_jpeg(str(tmp_path / 'nodate.jpg'))
    run(tmp_path, allow_mtime=False)
    assert [p.name for p in tmp_path.iterdir()] == ['nodate.jpg']
