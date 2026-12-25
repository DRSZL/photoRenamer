import os
import sys
import types

import numpy as np
import pytest

sys.modules.setdefault('webview', types.ModuleType('webview'))
import gesichter
import personen_prototyp as pp


def vec(*values):
    v = np.zeros(8, np.float32)
    v[:len(values)] = values
    return v / np.linalg.norm(v)


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    path = str(tmp_path / 'profil' / 'personen.json')
    monkeypatch.setattr(pp, 'store_path', lambda: path)
    return path


@pytest.fixture
def api(tmp_path):
    """a, b: Person 0 und 1; c: beide; d: niemand."""
    source = tmp_path / 'quelle'
    source.mkdir()
    api = pp.Api()
    api._reset(str(source))
    paths = {}
    for name in 'abcd':
        paths[name] = str(source / f'{name}.jpg')
        with open(paths[name], 'w') as f:
            f.write(name * 10)
    api._photos = list(paths.values())
    for name, v in (('a', vec(1)), ('c', vec(1, .1)), ('b', vec(0, 1)), ('c', vec(.1, 1))):
        api._faces.append({'photo': paths[name], 'feature': v, 'size': 50, 'image': ''})
    api._groups = [api._new_group([0, 1]), api._new_group([2, 3])]
    return api


def test_group_separates_people_and_respects_same_photo():
    a, b = vec(1), vec(0, 1)
    assert gesichter.group([a, b, a, b], [1, 1, 2, 3]) == [[0, 2], [1, 3]]
    assert len(gesichter.group([a, a], ['x', 'x'])) == 2
    assert gesichter.group([], []) == []


def test_same_name_merges_and_undo_restores(api):
    first, second = (g['id'] for g in api._groups)
    api.assign([first], 'Anna')
    assert len(api.assign([second], ' anna ')['groups']) == 1
    state = api.undo()
    assert [g['name'] for g in state['groups']] == ['Anna', '']
    assert [g['faces'] for g in state['groups']] == [[0, 1], [2, 3]]


def test_rename_changes_or_merges(api):
    first, second = (g['id'] for g in api._groups)
    api.assign([first], 'Anna')
    api.assign([second], 'Ben')
    assert [g['name'] for g in api.rename(first, 'Anne')['groups']] == ['Anne', 'Ben']
    assert [g['name'] for g in api.rename(first, 'ben')['groups']] == ['Ben']


def test_rejected_person_is_not_suggested_again(api):
    first, second = (g['id'] for g in api._groups)
    api._faces[2]['feature'] = api._faces[3]['feature'] = vec(1, 1)
    guess = [g['guess'] for g in api.assign([first], 'Anna')['groups']]
    assert guess == ['', 'Anna']
    assert api.assign([], 'Anna', [second])['groups'][1]['guess'] == ''
    assert api.undo()['groups'][1]['guess'] == 'Anna'


def test_ignored_group_can_be_restored(api):
    second = api._groups[1]['id']
    assert api.ignore([second])['groups'][1]['ignored']
    assert not api.ignore([second], False)['groups'][1]['ignored']


def test_move_faces_out_and_to_person(api):
    first = api._groups[0]['id']
    state = api.move_faces(first, [1])
    assert [g['faces'] for g in state['groups']] == [[0], [1], [2, 3]]
    api.assign([state['groups'][2]['id']], 'Ben')
    state = api.move_faces(state['groups'][1]['id'], [1], 'ben')
    assert [g['faces'] for g in state['groups']] == [[0], [1, 2, 3]]


def test_copy_puts_shared_photo_in_both_folders(api, tmp_path):
    api.assign([api._groups[0]['id']], 'Anna')
    api.assign([api._groups[1]['id']], 'Ben')
    target = tmp_path / 'ziel'
    target.mkdir()
    before = {p: os.stat(p).st_mtime_ns for p in api._photos}
    result = api._copy(api._plan(True), str(target))
    assert (result['photos'], result['copies']) == (4, 5) and not result['errorCount']
    assert {d.name: sorted(f.name for f in d.iterdir()) for d in (target / 'Ohne Datum').iterdir()} == {
        'Anna': ['a.jpg', 'c.jpg'], 'Ben': ['b.jpg', 'c.jpg'], 'Ohne Person': ['d.jpg']}
    assert {p: os.stat(p).st_mtime_ns for p in api._photos} == before
    again = api._copy(api._plan(True), str(target))
    assert (again['copies'], again['present']) == (0, 5)


def test_copy_never_overwrites(api, tmp_path):
    target = tmp_path / 'ziel'
    target.mkdir()
    (target / 'a.jpg').write_text('anderes Foto')
    assert pp.copy_photo(api._photos[0], str(target))
    assert (target / 'a.jpg').read_text() == 'anderes Foto'
    assert (target / 'a_1.jpg').read_text() == 'a' * 10


def test_missing_photo_is_reported(api, tmp_path):
    api.assign([api._groups[0]['id']], 'Anna')
    os.remove(api._photos[0])
    result = api._copy(api._plan(False), str(tmp_path))
    assert (result['copies'], result['errorCount']) == (1, 1)


def test_target_inside_source_is_refused(api):
    assert api.start_copy(api._source, False) == 'inside'
    inner = os.path.join(api._source, 'neu')
    os.mkdir(inner)
    assert api.start_copy(inner, False) == 'inside'


@pytest.mark.parametrize('name, expected', [
    ('Anna', 'Anna'), ('A/B: C?', 'A_B_ C_'), ('con', 'con_'), ('Max. ', 'Max'), ('..', '_')])
def test_folder_name(name, expected):
    assert pp.folder_name(name) == expected


def test_shared_folder_takes_photos_with_several_people(api):
    api.assign([api._groups[0]['id']], 'Anna')
    api.assign([api._groups[1]['id']], 'Ben')
    names = {os.path.basename(n): [os.path.basename(p) for p in photos] for n, photos in api._plan(False, True).items()}
    assert names == {'Anna': ['a.jpg'], 'Ben': ['b.jpg'], 'Mehrere Personen': ['c.jpg']}
    preview = api.preview_copy(False)
    assert (preview['photos'], preview['copies']) == (3, 4)
    state = api.get_state()
    assert (state['several'], state['rest'], state['noFace']) == ([2], [3], 1)


def long_vec(*values):
    v = np.zeros(128, np.float32)
    v[:len(values)] = values
    return v / np.linalg.norm(v)


def test_people_are_only_stored_when_asked(api, store):
    for i, v in enumerate((long_vec(1), long_vec(1, .1), long_vec(0, 1), long_vec(.1, 1))):
        api._faces[i]['feature'] = v
    api.assign([api._groups[0]['id']], 'Anna')
    assert not os.path.exists(store)
    assert api.set_remember(True) == {'on': True, 'people': 1}
    api.rename(api._groups[0]['id'], 'Anne')

    again = pp.Api()                    # naechster Start
    assert again.get_remember() == {'on': True, 'people': 1}
    again._reset(api._source)
    again._photos, again._faces = api._photos, api._faces
    again._groups = [again._new_group([0, 1]), again._new_group([2, 3])]
    assert again._recognize() == 1
    assert [g['name'] for g in again._groups] == ['Anne', '']
    assert again.set_remember(False) == {'on': False, 'people': 0}
    assert not os.path.exists(store)


def test_renaming_a_remembered_person_leaves_no_old_name(api):
    api._known = {'Anna': (vec(1), 3)}
    api._groups[0]['name'] = 'Anna'
    api.rename(api._groups[0]['id'], 'Anne')
    assert list(api._known) == ['Anne']
    api.undo()
    assert list(api._known) == ['Anna']


def test_closing_asks_only_when_something_would_be_lost(api, tmp_path):
    assert api.on_closing()
    api.assign([api._groups[0]['id']], 'Anna')
    assert not api.on_closing()
    api._copy(api._plan(False), str(tmp_path))
    assert api.on_closing()


def test_merge_keeps_the_name_and_unname_drops_the_folder(api):
    first, second = (g['id'] for g in api._groups)
    api.assign([first], 'Anna')
    state = api.merge(first, second)
    assert [(g['id'], g['name'], g['faces']) for g in state['groups']] == [(second, 'Anna', [0, 1, 2, 3])]
    assert api.unname(second)['groups'][0]['name'] == '' and not api._plan(False)
    assert api.undo()['groups'][0]['name'] == 'Anna'


def test_switched_off_subfolder_is_neither_shown_nor_copied(api):
    inner = os.path.join(api._source, 'Reise', 'Tag 1', 'e.jpg')
    os.makedirs(os.path.dirname(inner))
    with open(inner, 'w') as f:
        f.write('e')
    api._photos.append(inner)
    api._faces.append({'photo': inner, 'feature': vec(1), 'size': 40, 'image': ''})
    api._groups[0]['faces'].append(4)
    api.assign([api._groups[0]['id']], 'Anna')
    assert api.get_state()['dirs'] == [{'name': '', 'photos': 4, 'on': True},
                                       {'name': 'Reise', 'photos': 1, 'on': True}]
    state = api.set_dir('Reise', False)
    assert (state['photos'], state['groups'][0]['pics']) == (4, [0, 2])
    assert inner not in sum(api._plan(True).values(), [])
    state = api.set_dir('', False)
    assert (state['photos'], state['groups']) == (0, [])
    assert api.set_dir('Reise', True)['groups'][0]['pics'] == [4]


def test_default_target_is_created_next_to_the_source(api):
    target = api.default_target()
    assert target == api._source + ' (sortiert)' and not os.path.exists(target)
    assert api.check_target(target) == ''
    assert api.check_target(os.path.join(target, 'zu', 'tief')) == 'missing'
    api.assign([api._groups[0]['id']], 'Anna')
    assert api._copy(api._plan(False), target)['photos'] == 2
    assert sorted(os.listdir(os.path.join(target, 'Ohne Datum', 'Anna'))) == ['a.jpg', 'c.jpg']


def photo_with_exif(path, **tags):
    exif = pp.Image.Exif()
    for tag, value in tags.items():
        if tag == 'edited':
            exif[306] = value
        else:
            exif.get_ifd(0x8769)[{'original': 36867, 'digitized': 36868}[tag]] = value
    pp.Image.new('RGB', (8, 8)).save(path, exif=exif)
    return str(path)


@pytest.mark.parametrize('name, tags, expected', [
    ('IMG_20200101_1.jpg', {'original': '2026:07:12 10:30:00', 'edited': '2024:01:01 00:00:00'}, (2026, 7)),
    ('a.jpg', {'digitized': '2025:12:24 18:00:00'}, (2025, 12)),
    ('IMG-20260614-WA0003.jpg', {'edited': '2026:09:01 00:00:00'}, (2026, 6)),
    ('b.jpg', {'edited': '2026:09:01 00:00:00'}, (2026, 9)),
    ('WhatsApp Bild 2026-06-14 um 10.11.12.jpg', {}, (2026, 6)),
    ('Screenshot_20260614103055.jpg', {}, (2026, 6)),
    ('Feier 03.05.2024.jpg', {}, (2024, 5)),
    ('c.jpg', {'original': '0000:00:00 00:00:00'}, None),
    ('DSC_4126.jpg', {}, None), ('20261399.jpg', {}, None), ('120260614.jpg', {}, None),
    ('2026061410.jpg', {}, None), ('IMG_20990101.jpg', {}, None)])
def test_taken_on(tmp_path, name, tags, expected):
    date = pp.taken_on(photo_with_exif(tmp_path / name, **tags))
    assert (date and (date.year, date.month)) == expected


def test_copy_sorts_by_year_month_and_person(api, tmp_path):
    for path, date in zip(api._photos, (pp.datetime(2026, 7, 1), pp.datetime(2025, 12, 24),
                                        pp.datetime(2026, 7, 9), None)):
        api._dates[path] = date
    july, december = os.path.join('2026', '07'), os.path.join('2025', '12')
    assert list(api._plan(True)) == [december, july, 'Ohne Datum']      # noch kein Name
    api.assign([api._groups[0]['id']], 'Anna')
    api.assign([api._groups[1]['id']], 'Ben')
    assert list(api._plan(True)) == [
        os.path.join(december, 'Ben'), os.path.join(july, 'Anna'), os.path.join(july, 'Ben'),
        os.path.join('Ohne Datum', 'Ohne Person')]
    preview = api.preview_copy(True, True)
    assert [(m['year'], m['month'], m['pics'], [f['name'] for f in m['folders']])
            for m in preview['months']] == [
        ('2025', '12', [1], ['Ben']),
        ('2026', '07', [0, 2], ['Anna', 'Mehrere Personen']),
        ('', 'Ohne Datum', [3], ['Ohne Person'])]
    target = tmp_path / 'ziel'
    target.mkdir()
    assert api._copy(api._plan(True, True), str(target))['photos'] == 4
    assert (target / '2026' / '07' / 'Mehrere Personen' / 'c.jpg').exists()
    assert api.get_state()['undated'] == [3]


def test_identical_files_are_copied_once(api, tmp_path):
    source = api._source
    original, copy = api._photos[0], os.path.join(source, 'a - Kopie.jpg')
    inner = os.path.join(source, 'Reise', 'a.jpg')
    os.makedirs(os.path.dirname(inner))
    for path in (copy, inner):
        with open(path, 'w') as f:
            f.write('a' * 10)
    api._photos += [copy, inner]
    for path in (copy, inner):
        api._faces.append({'photo': path, 'feature': vec(1), 'size': 50, 'image': ''})
        api._groups[0]['faces'].append(len(api._faces) - 1)
    # b hat dieselbe Groesse, aber anderen Inhalt und zaehlt deshalb mit
    api._same = pp.identical(api._photos)
    api._find_dupes()
    api.assign([api._groups[0]['id']], 'Anna')
    state = api.get_state()
    assert (state['photos'], state['duplicates']) == (4, [4, 5])
    assert api._plan(False) == {os.path.join('Ohne Datum', 'Anna'): sorted([original, api._photos[2]])}
    # Ordner mit dem behaltenen Exemplar abgewaehlt: das andere zaehlt
    state = api.set_dir('', False)
    assert (state['photos'], state['duplicates']) == (1, [])
    assert api._plan(False) == {os.path.join('Ohne Datum', 'Anna'): [inner]}
