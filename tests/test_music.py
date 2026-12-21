import os
import random
import sys
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import music_player as mp  # noqa: E402


# ------------------------------------------------------------------ a fake NAS

class FakeConn:
    '''Just enough of pysmb's SMBConnection: listPath over a nested dict (folder = dict, file = int size).'''

    def __init__(self, tree):
        self.tree = tree

    def listPath(self, share, path):
        node = self.tree
        for part in [p for p in path.split('/') if p]:
            node = node[part]
        out = [SimpleNamespace(filename='.', isDirectory=True), SimpleNamespace(filename='..', isDirectory=True)]
        for name, v in node.items():
            out.append(SimpleNamespace(filename=name, isDirectory=isinstance(v, dict)))
        return out


TREE = {
    'Sting': {'02 Fields Of Gold.mp3': 1, '10 Shape of My Heart.mp3': 1, '1 Intro.mp3': 1, 'desktop.ini': 1, 'cover.jpg': 1},
    'The Cure': {'Disintegration': {'01 Plainsong.mp3': 1, '02 Pictures.flac': 1, 'Folder.jpg': 1},
                 'Wish': {'CD1': {'01 Open.mp3': 1}, 'CD2': {'01 Other.mp3': 1}},
                 '01 Loose.mp3': 1},
    'ABBA': {'03 Dancing Queen.mp3': 1},
    'Empty Artist': {'notes.txt': 1, 'Art': {'a.jpg': 1}},
    'System Volume Information': {'x.mp3': 1},
    '.webaxs': {'y.mp3': 1},
    'RunMe.exe': 1,
    'Single.mp3': 1,
}


def _lib():
    return mp.scan_library(FakeConn(TREE), 'usbdisk1', '/')


# ------------------------------------------------------------------ helpers

def test_natural_and_artist_sort():
    assert sorted(['Song 10', 'song 2', 'Song 1'], key=mp.natural_key) == ['Song 1', 'song 2', 'Song 10']
    names = ['The Cure', 'ABBA', 'Sting', 'Beatles']
    assert sorted(names, key=mp.artist_sort_key) == ['ABBA', 'Beatles', 'The Cure', 'Sting']


def test_is_audio_and_skip_name():
    assert mp.is_audio('x.MP3') and mp.is_audio('a.flac') and not mp.is_audio('cover.jpg')
    for bad in ('', '.hidden', '@eaDir', '$RECYCLE.BIN', '#recycle', 'System Volume Information', 'SanDiskSecureAccess'):
        assert mp.skip_name(bad)
    assert not mp.skip_name('Sting')


def test_label_safe_and_choice_editor():
    assert mp.label_safe('Truco & Zaperoko <live>') == 'Truco and Zaperoko (live)'
    ed = mp.choice_editor('ed_artist_sel', ['A', None, 'C' * 100])
    r = ed['ranges'][0]
    assert r['subset'] == '0,1,2,3' and r['uom'] == '56'
    assert r['names']['0'] == 'None' and r['names']['1'] == '1. A' and r['names']['2'] == '2. Untitled'
    assert len(r['names']['3']) == 60
    assert mp.choice_editor('x', [], 'All songs')['ranges'][0]['names'] == {'0': 'All songs'}


def test_format_time_and_gain():
    assert mp.format_time(65) == '1:05' and mp.format_time(3725) == '1:02:05' and mp.format_time(None) == '0:00'
    assert mp.volume_to_gain(100) == 1.0 and mp.volume_to_gain(0) == 0.0 and mp.volume_to_gain('x') == mp.volume_to_gain(50)


def test_build_queue():
    t = [{'p': str(i)} for i in range(6)]
    q, i = mp.build_queue(t, 2, False)
    assert q == t and i == 2
    q, i = mp.build_queue(t, 99, False)
    assert i == 5
    q, i = mp.build_queue(t, 3, True, random.Random(1))
    assert i == 0 and q[0] == t[3] and sorted(x['p'] for x in q) == sorted(x['p'] for x in t)
    assert mp.build_queue([], 0, True) == ([], -1)


def test_next_index():
    assert mp.next_index(0, 3, mp.REP_OFF, True) == 1
    assert mp.next_index(2, 3, mp.REP_OFF, True) is None
    assert mp.next_index(2, 3, mp.REP_ALL, True) == 0
    assert mp.next_index(1, 3, mp.REP_ONE, True) == 1        # song ended by itself: replay it
    assert mp.next_index(1, 3, mp.REP_ONE, False) == 2       # Next button: move on
    assert mp.next_index(0, 0, mp.REP_ALL, True) is None


def test_build_ffmpeg_cmd():
    c = mp.build_ffmpeg_cmd('/ff', '/tmp/a.mp3', 0, 0.5, '/dev/dsp1')
    assert '-ss' not in c and c[c.index('-i') + 1] == '/tmp/a.mp3' and c[-1] == '/dev/dsp1'
    assert c[c.index('-protocol_whitelist') + 1] == 'file'
    c = mp.build_ffmpeg_cmd('/ff', '/tmp/a.mp3', 75.9, 0.5, '/dev/dsp1')
    assert c[c.index('-ss') + 1] == '75' and c.index('-ss') < c.index('-i')


SNDSTAT = 'Installed devices:\npcm0: <Realtek ALC> (play/rec)\npcm1: <ATE1133 USB Audio> (play)\ndsp: <Virtual OSS> on pcm9\n'


def test_resolve_output():
    ex = lambda p: True  # noqa: E731
    assert mp.resolve_output(mp.OUT_AUTO, 'ATE1133', SNDSTAT, ex) == ('/dev/dsp', mp.OUT_BT)
    assert mp.resolve_output(mp.OUT_JACK, 'ATE1133', SNDSTAT, ex) == ('/dev/dsp1', mp.OUT_JACK)
    nobt = SNDSTAT.replace('dsp: <Virtual OSS> on pcm9\n', '')
    assert mp.resolve_output(mp.OUT_AUTO, 'ATE1133', nobt, ex) == ('/dev/dsp1', mp.OUT_JACK)
    assert mp.resolve_output(mp.OUT_BT, 'ATE1133', nobt, ex) == (None, mp.OUT_BT)
    assert mp.resolve_output(mp.OUT_AUTO, 'nothing', nobt, ex) == (None, mp.OUT_AUTO)


# ------------------------------------------------------------------ scanning

def test_scan_library_structure():
    lib = _lib()
    names = [a['name'] for a in lib['artists']]
    # sorted without 'The', junk and empty folders left out, loose root songs last
    assert names == ['ABBA', 'The Cure', 'Sting', '(Loose songs)']
    sting = lib['artists'][2]
    assert [g['name'] for g in sting['groups']] == ['(Songs)']
    assert [t['n'] for t in sting['groups'][0]['tracks']] == ['1 Intro', '02 Fields Of Gold', '10 Shape of My Heart']
    cure = lib['artists'][1]
    assert [g['name'] for g in cure['groups']] == ['(Songs)', 'Disintegration', 'Wish']
    wish = cure['groups'][2]['tracks']
    assert [t['p'] for t in wish] == ['/The Cure/Wish/CD1/01 Open.mp3', '/The Cure/Wish/CD2/01 Other.mp3']
    assert lib['total'] == 1 + 3 + 1 + 2 + 2 + 1 and lib['artists'][3]['groups'][0]['tracks'][0]['p'] == '/Single.mp3'


def test_scan_library_subfolder_root():
    tree = {'Music': {'Band': {'a.mp3': 1}}, 'Other': {'Nope': {'b.mp3': 1}}}
    lib = mp.scan_library(FakeConn(tree), 's', '/Music/')
    assert [a['name'] for a in lib['artists']] == ['Band']
    assert lib['artists'][0]['groups'][0]['tracks'][0]['p'] == '/Music/Band/a.mp3'
    lib2 = mp.scan_library(FakeConn(tree), 's', 'Music')
    assert lib2['total'] == 1


def test_valid_library():
    assert mp.valid_library(_lib())
    assert not mp.valid_library({'artists': [{'name': 1, 'groups': []}], 'total': 0})
    assert not mp.valid_library({'artists': []})
    assert not mp.valid_library(None)


# ------------------------------------------------------------------ the node

class _SyncThread:
    def __init__(self, target=None, args=(), daemon=None):
        self._t, self._a = target, args

    def start(self):
        self._t(*self._a)


class _NoTimer:
    def __init__(self, *a, **k):
        self.daemon = False

    def start(self):
        pass


def _node(tmp_path, monkeypatch, lib=None):
    ctrl = mock.Mock()
    ctrl.persist_dir = str(tmp_path)
    n = mp.MusicPlayer(mock.MagicMock(), 'ctl', 'music', 'NAS Music Player', ctrl)
    drivers = {}
    n.setDriver = lambda d, v, **kw: drivers.__setitem__(d, (v, kw.get('text')))
    n.apply_params({'NAS_HOST': '10.0.0.5', 'SHARE_NAME': 'usbdisk1'})
    n._lib = dict(lib or _lib(), source='x')
    monkeypatch.setattr(mp.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(mp.threading, 'Timer', _NoTimer)
    launched = []
    monkeypatch.setattr(n, '_launch', lambda: launched.append((n._cur['n'], n._pos)))
    monkeypatch.setattr(n, '_kill_proc', lambda: None)
    n._drivers = drivers
    return n, launched


def test_params_and_clamps(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    assert n.configured() and n.host == '10.0.0.5' and n.share == 'usbdisk1' and n.skip_seconds == 30
    n.apply_params({'NAS_HOST': ' nas ', 'SHARE_NAME': '/music/', 'MUSIC_FOLDER': '\\Rock\\Old/', 'SKIP_SECONDS': '9999'})
    assert (n.host, n.share, n.folder, n.skip_seconds) == ('nas', 'music', 'Rock/Old', 300)
    assert n.apply_params({'NAS_HOST': 'nas', 'SHARE_NAME': 'music', 'MUSIC_FOLDER': 'Rock/Old', 'SKIP_SECONDS': '30'}) is False
    n.apply_params({})
    assert not n.configured() and n._scan == mp.SC_SETUP


def test_select_artist_and_album(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    n.cmd_set_artist({'value': '2'})                       # The Cure
    assert n._sel_artist == 2 and n._sel_album == 0 and n._sel_names == ('The Cure', '')
    assert n._drivers['ARTIST_NO'] == (2, 'The Cure')
    assert n._drivers['ALBUM_NO'][1] == 'All songs'
    eds = {e['id']: e for e in n._editors()}
    assert list(eds['ed_album_sel']['ranges'][0]['names'].values())[:2] == ['All songs', '1. (Songs)']
    assert len(eds['ed_track_sel']['ranges'][0]['names']) == 1 + 5
    n.cmd_set_album({'value': '3'})                        # Wish
    assert n._sel_names == ('The Cure', 'Wish')
    assert [t['n'] for t in n._tracks_of(2, 3)] == ['01 Open', '01 Other']
    n.cmd_set_artist({'value': '99'})                      # out of range: ignored
    assert n._sel_artist == 2
    n.cmd_set_artist({'value': '3'})                       # Sting has one group: no albums to choose
    assert n._groups_of(n._artist(3)) == [] and n._sel_album == 0
    n.cmd_set_album({'value': '1'})
    assert n._sel_album == 0


def test_play_commands_build_queue(tmp_path, monkeypatch):
    n, launched = _node(tmp_path, monkeypatch)
    n.cmd_set_artist({'value': '3'})
    n.cmd_set_track({'value': '2'})                        # second Sting song
    assert launched[-1][0] == '02 Fields Of Gold' and n._want is True
    assert [t['n'] for t in n._queue] == ['1 Intro', '02 Fields Of Gold', '10 Shape of My Heart'] and n._qi == 1
    n.cmd_play_artist({'value': '1'})                      # ABBA
    assert launched[-1][0] == '03 Dancing Queen' and n._sel_artist == 1
    n.cmd_play_all()
    assert len(n._queue) == _lib()['total'] and n._qi == 0
    n.cmd_set_track({'value': '99'})
    assert n._cur['a']                                     # unchanged by a bad value


def test_next_prev_and_ends(tmp_path, monkeypatch):
    n, launched = _node(tmp_path, monkeypatch)
    n.cmd_play_artist({'value': '3'})
    n._pos = 0
    n.cmd_next()
    assert launched[-1][0] == '02 Fields Of Gold' and n._qi == 1
    n.cmd_next()
    n.cmd_next()                                           # past the end, repeat off: stays on the last song
    assert n._qi == 2
    n._pos = 10
    n.cmd_prev()                                           # played > 3 s: restart this song
    assert n._qi == 2 and launched[-1] == ('10 Shape of My Heart', 0.0)
    n._pos = 1
    n.cmd_prev()
    assert n._qi == 1
    n._repeat = mp.REP_ALL
    n._qi, n._cur = 2, n._queue[2]
    n.cmd_next()
    assert n._qi == 0


def test_song_done_advances_and_repeats(tmp_path, monkeypatch):
    n, launched = _node(tmp_path, monkeypatch)
    n.cmd_play_artist({'value': '3'})
    n._song_done()
    assert n._qi == 1 and launched[-1][0] == '02 Fields Of Gold'
    n._repeat = mp.REP_ONE
    n._song_done()
    assert n._qi == 1 and launched[-1][0] == '02 Fields Of Gold'
    n._repeat = mp.REP_OFF
    n._qi, n._cur = 2, n._queue[2]
    n._song_done()
    assert n._want is False and n._pstate == mp.STOPPED and n._pos == 0.0


def test_repeat_all_reshuffle_never_repeats_same_song_twice(tmp_path, monkeypatch):
    n, launched = _node(tmp_path, monkeypatch)
    n._shuffle, n._repeat = True, mp.REP_ALL
    n.cmd_play_artist({'value': '3'})
    for _ in range(40):
        last = n._cur['p']
        n._song_done()
        assert n._cur['p'] != last


def test_bad_song_skips_then_gives_up(tmp_path, monkeypatch):
    n, launched = _node(tmp_path, monkeypatch)
    n.cmd_play_artist({'value': '3'})
    gen = n._gen
    n._on_bad_song(gen, 'boom')
    assert n._qi == 1 and n._want is True
    n._on_bad_song(gen, 'boom')
    assert n._qi == 2
    n._on_bad_song(gen, 'boom')                            # last song, repeat off: nothing left
    assert n._want is False and n._pstate == mp.ERROR
    n.cmd_play_artist({'value': '3'})
    n._on_bad_song(n._gen + 1, 'stale')                    # a request that was replaced is ignored
    assert n._want is True


def test_pause_resume_stop_and_seek(tmp_path, monkeypatch):
    n, launched = _node(tmp_path, monkeypatch)
    n.cmd_play_artist({'value': '3'})
    n._pstate, n._pos = mp.PLAYING, 40.0
    n.cmd_pause()
    assert n._pstate == mp.PAUSED and n._want is False
    n.cmd_play()
    assert launched[-1] == ('1 Intro', 38.0) and n._want is True    # backs up 2 s
    n._pstate = mp.PLAYING
    n.cmd_skip_fwd()
    assert launched[-1][1] == 68.0
    n.cmd_skip_back()
    n.cmd_skip_back()
    assert launched[-1][1] == 8.0
    n.cmd_skip_back()
    assert launched[-1][1] == 0.0
    n.cmd_stop()
    assert n._pstate == mp.STOPPED and n._pos == 0.0 and n._want is False


def test_play_with_nothing_selected_and_resume_after_restart(tmp_path, monkeypatch):
    n, launched = _node(tmp_path, monkeypatch)
    n.cmd_play()                                           # nothing picked: a hint, no playback
    assert launched == [] and n._want is False
    n.cmd_set_artist({'value': '2'})
    n.cmd_play()
    assert launched[-1][0] == '01 Loose'
    # a restart: the current song and position come back from disk, the queue is rebuilt
    n._pos = 51
    n._save_state()
    n2, launched2 = _node(tmp_path, monkeypatch)
    n2._load_state()
    n2._restore_selection()
    assert n2._cur['n'] == '01 Loose' and n2._pos == 51 and n2._sel_artist == 2
    n2.cmd_play()
    assert launched2[-1] == ('01 Loose', 51.0) and n2._queue[n2._qi]['n'] == '01 Loose'


def test_selection_follows_library_changes(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    n.cmd_set_artist({'value': '2'})
    n.cmd_set_album({'value': '3'})
    tree = dict(TREE)
    tree['Aaa New'] = {'x.mp3': 1}                         # a new artist shifts the numbers
    n._lib = mp.scan_library(FakeConn(tree), 's', '/')
    n._restore_selection()
    assert n._sel_artist == 3 and n._artist(3)['name'] == 'The Cure' and n._sel_album == 3


def test_volume_output_shuffle_repeat(tmp_path, monkeypatch):
    n, launched = _node(tmp_path, monkeypatch)
    n.cmd_volume({'value': '250'})
    assert n._volume == 100
    n.cmd_volume({'value': 'x'})
    assert n._volume == 100
    n.cmd_shuffle({'value': '1'})
    n.cmd_repeat({'value': '2'})
    n.cmd_repeat({'value': '7'})
    assert n._shuffle is True and n._repeat == mp.REP_ONE
    n.cmd_output({'value': '9'})
    n.cmd_output({'value': '2'})
    assert n._mode == mp.OUT_JACK
    n._save_state()
    n2, _ = _node(tmp_path, monkeypatch)
    n2._load_state()
    assert (n2._volume, n2._shuffle, n2._repeat, n2._mode) == (100, True, mp.REP_ONE, mp.OUT_JACK)


def test_library_cache_roundtrip(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    n._lib['source'] = n._source_id()
    n._save_library_cache()
    n2, _ = _node(tmp_path, monkeypatch)
    n2._lib = {'artists': [], 'total': 0, 'source': ''}
    n2._load_library_cache()
    assert n2._lib['total'] == n._lib['total'] and n2._scan == mp.SC_DONE
    n2.apply_params({'NAS_HOST': 'other', 'SHARE_NAME': 'usbdisk1'})
    n2._lib = {'artists': [], 'total': 0, 'source': ''}
    n2._load_library_cache()                               # a different NAS: the cache is ignored
    assert n2._lib['total'] == 0


def test_cache_trim_keeps_current(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    n._cur = {'p': 'k0', 'n': 'x', 'a': '', 'g': ''}
    for i in range(6):
        f = tmp_path / ('f%d' % i)
        f.write_text('x')
        n._cache['k%d' % i] = {'file': str(f), 'dur': 1}
    n._trim_cache()
    assert len(n._cache) == mp.CACHE_KEEP and 'k0' in n._cache
    assert os.path.exists(n._cache['k0']['file']) and not (tmp_path / 'f1').exists()


def test_scan_worker_success_and_failure(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    n._lib = {'artists': [], 'total': 0, 'source': ''}
    monkeypatch.setattr(mp, 'smb_connect', lambda *a, **k: FakeConn(TREE))
    FakeConn.close = lambda self: None
    n._scan_worker()
    assert n._scan == mp.SC_DONE and n._lib['total'] == 10 and n._drivers['LIB_TRKS'][0] == 10
    assert (tmp_path / 'library.json').exists()
    monkeypatch.setattr(mp, 'smb_connect', mock.Mock(side_effect=RuntimeError('refused')))
    n._scan_worker()
    assert n._scan == mp.SC_FAIL and n._lib['total'] == 10      # the old list stays in use
    assert n._scan_lock.acquire(blocking=False)                  # and the lock was released
    n._scan_lock.release()


def test_smb_connect_guest_fallback(monkeypatch):
    calls = []

    class C:
        def __init__(self, user, pw, me, host, use_ntlm_v2, is_direct_tcp):
            self.user, self.direct = user, is_direct_tcp

        def connect(self, host, port, timeout=15):
            calls.append((self.user, port))
            if port == 445 and self.user == 'guest':
                return False
            if port == 445 and self.user == '':
                return True
            raise OSError('no')

        def close(self):
            pass

    monkeypatch.setattr(mp, 'SMBConnection', C)
    assert mp.smb_connect('h', '', '').user == ''
    assert calls == [('guest', 445), ('', 445)]
    monkeypatch.setattr(mp, 'SMBConnection', None)
    with pytest.raises(RuntimeError):
        mp.smb_connect('h', '', '')
