'''Music player node for the eisy Network Music plugin.

Reads a music library from a network share (SMB / Windows file sharing, for example a Buffalo
LinkStation) laid out as Artist / Album / songs, lets you pick an artist, album or song from
lists on the eisy screen, and plays it with ffmpeg on the Bluetooth speaker (virtual_oss,
/dev/dsp) or the USB-audio back jack (found by name in /dev/sndstat).

Each song is first copied from the share to a small temporary file (the next song is copied while
the current one plays), and ffmpeg plays that file. That keeps pause, resume and skip simple:
they stop ffmpeg and start it again at a position (ffmpeg -ss), so the position is always known.
Output selection and the stray-ffmpeg protection follow the Podcast Player and Internet Radio
plugins.
'''
import hashlib
import json
import os
import random
import re
import shutil
import signal
import subprocess
import threading
import time

import udi_interface

try:
    from smb.SMBConnection import SMBConnection
except Exception:           # the library is installed by install.sh; tests can run without it
    SMBConnection = None

LOGGER = udi_interface.LOGGER
Node = udi_interface.Node

VERSION = '0.1.1'
BT_DEVICE = '/dev/dsp'
AUDIO_EXTS = ('.mp3', '.m4a', '.aac', '.flac', '.wav', '.ogg', '.oga', '.opus', '.wma', '.aif', '.aiff')
SKIP_FOLDERS = {'system volume information', 'recycler', 'lost+found', 'sandisksecureaccess', 'trash'}
MAX_ARTISTS = 1000                  # artists offered in the pick list
MAX_ALBUMS = 100                    # albums offered for one artist
MAX_LIST_TRACKS = 300               # songs offered in the song pick list
MAX_SCAN_DEPTH = 4                  # folder levels below an artist folder that are searched
REWIND_ON_RESUME = 2                # seconds to back up when resuming a paused song
RESTART_IF_OVER = 3                 # Previous restarts the song when it has played more than this
MAX_FAILS = 3                       # songs in a row that may fail before playback stops
CACHE_KEEP = 3                      # copied songs kept in the temporary folder
FLASH_SECONDS = 60
REFRESH_HOURS = 24                  # the library is re-read this often while nothing is playing

# Playback state (the ST driver)
STOPPED, PLAYING, STARTING, ERROR, NO_OUTPUT, PAUSED = 0, 1, 2, 3, 4, 5
STATE_TEXT = {0: 'Stopped', 1: 'Playing', 2: 'Starting', 3: 'Error', 4: 'No speaker found', 5: 'Paused'}
OUT_AUTO, OUT_BT, OUT_JACK = 0, 1, 2
OUT_NAMES = {0: 'Auto', 1: 'Bluetooth', 2: 'Back jack'}
REP_OFF, REP_ALL, REP_ONE = 0, 1, 2
# Library scan state (the SCAN_ST driver)
SC_IDLE, SC_BUSY, SC_DONE, SC_FAIL, SC_SETUP = 0, 1, 2, 3, 4
SC_TEXT = {0: 'Idle', 1: 'Reading Share', 2: 'Done', 3: 'Failed', 4: 'Not set up'}


# ----------------------------------------------------------------- small helpers

def _to_int(v, default=None):
    try:
        return int(float(v))
    except (TypeError, ValueError, OverflowError):
        return default


def _cmd_value(command):
    '''The value sent with a command (command['value'], else the first query value).'''
    if not isinstance(command, dict):
        return None
    v = command.get('value')
    if v is None:
        q = command.get('query')
        if isinstance(q, dict) and q:
            v = next(iter(q.values()))
    return v


def _clean_text(s):
    s = re.sub(r'[\x00-\x1f\x7f]+', ' ', str(s or ''))
    return re.sub(r'\s+', ' ', s).strip()


def label_safe(text):
    '''Text as it is put into a label on the eisy screen (& becomes 'and', < > become parentheses).'''
    s = str(text or '')
    s = re.sub(r'\s*&\s*', ' and ', s)
    s = s.replace('<', '(').replace('>', ')')
    return re.sub(r'\s+', ' ', s).strip()


def short_error(e):
    return _clean_text(str(e) or e.__class__.__name__)[:120]


def flag(value, default=True):
    s = str(value if value is not None else '').strip().lower()
    if s in ('no', 'false', '0', 'off', 'n'):
        return False
    if s in ('yes', 'true', '1', 'on', 'y'):
        return True
    return default


def format_time(sec):
    sec = max(0, int(sec or 0))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return '%d:%02d:%02d' % (h, m, s) if h else '%d:%02d' % (m, s)


def volume_to_gain(pct):
    try:
        pct = max(0, min(100, int(pct)))
    except (TypeError, ValueError):
        pct = 50
    return round((pct / 100.0) ** 1.6, 4)


def natural_key(text):
    '''Sort key that puts 'Song 2' before 'Song 10' and ignores upper/lower case.'''
    parts = re.split(r'(\d+)', str(text or '').lower())
    return [int(p) if i % 2 else p for i, p in enumerate(parts)]


def artist_sort_key(name):
    '''Artists sort without a leading 'The ' (so 'The Cure' sits under C).'''
    s = re.sub(r'^the\s+', '', str(name or '').strip().lower())
    return natural_key(s)


def is_audio(name):
    return str(name or '').lower().endswith(AUDIO_EXTS)


def skip_name(name):
    '''Folders and files that are never music: hidden, system, recycle bins, resource forks.'''
    n = str(name or '').strip().lower()
    return (not n or n.startswith('.') or n.startswith('@') or n.startswith('$')
            or n.startswith('#') or n in SKIP_FOLDERS)


def _join(base, name):
    return base.rstrip('/') + '/' + name


def choice_editor(editor_id, labels, none_label='None'):
    '''An editor with `none_label` as choice 0 and one named choice per entry (choice N = entry N-1).'''
    names = {'0': none_label}
    for i, text in enumerate(labels, 1):
        names[str(i)] = label_safe('%d. %s' % (i, text or 'Untitled'))[:60]
    return {'id': editor_id, 'ranges': [{'uom': '56', 'subset': ','.join(names.keys()), 'names': names}]}


def build_queue(tracks, start=0, shuffle=False, rng=random):
    '''Return (queue, index). In order: the list itself, starting at `start`. Shuffled: the
    chosen song first, then everything else in random order.'''
    q = list(tracks)
    if not q:
        return [], -1
    start = max(0, min(int(start or 0), len(q) - 1))
    if not shuffle:
        return q, start
    first = q[start]
    rest = q[:start] + q[start + 1:]
    rng.shuffle(rest)
    return [first] + rest, 0


def next_index(qi, n, repeat, auto):
    '''Index of the song after `qi` in a queue of `n`, or None when the queue is over.
    `auto` is True when the song ended by itself (Repeat One then replays it).'''
    if n <= 0:
        return None
    if auto and repeat == REP_ONE:
        return qi
    if qi + 1 < n:
        return qi + 1
    if repeat in (REP_ALL, REP_ONE):
        return 0
    return None


# ----------------------------------------------------------------- reading the share (SMB)

def smb_connect(host, user, password, timeout=15):
    '''Open an SMB connection. No user name means guest access.'''
    if SMBConnection is None:
        raise RuntimeError('The pysmb library is not installed')
    u = (user or '').strip()
    logins = [(u, password or '')] if u else [('guest', ''), ('', '')]
    last = 'could not connect'
    for port, direct in ((445, True), (139, False)):
        for name, pw in logins:
            conn = SMBConnection(name, pw, 'eisy', host, use_ntlm_v2=True, is_direct_tcp=direct)
            try:
                if conn.connect(host, port, timeout=timeout):
                    return conn
                last = 'the storage refused the login'
            except Exception as e:
                last = short_error(e)
                try:
                    conn.close()
                except Exception:
                    pass
                break               # nothing listening on this port: try the next one
    raise RuntimeError(last)


def list_dir(conn, share, path):
    '''[(name, is_dir)] for one folder, without . and ..'''
    out = []
    for f in conn.listPath(share, path):
        if f.filename in ('.', '..'):
            continue
        out.append((f.filename, bool(f.isDirectory)))
    return out


def _collect(conn, share, path, depth, out, rel=''):
    for name, is_dir in list_dir(conn, share, path):
        if skip_name(name):
            continue
        full = _join(path, name)
        if is_dir:
            if depth < MAX_SCAN_DEPTH:
                _collect(conn, share, full, depth + 1, out, rel + name + '/')
        elif is_audio(name):
            out.append((rel + name, {'p': full, 'n': os.path.splitext(name)[0]}))


def scan_artist(conn, share, path):
    '''The groups (albums) of one artist folder: songs lying loose in it, then one group per
    subfolder (all songs below it, in order). Groups without songs are left out.'''
    loose, groups = [], []
    for name, is_dir in sorted(list_dir(conn, share, path), key=lambda e: natural_key(e[0])):
        if skip_name(name):
            continue
        full = _join(path, name)
        if is_dir:
            items = []
            _collect(conn, share, full, 2, items)
            items.sort(key=lambda it: natural_key(it[0]))
            if items:
                groups.append({'name': name, 'tracks': [t for _, t in items]})
        elif is_audio(name):
            loose.append({'p': full, 'n': os.path.splitext(name)[0]})
    if loose:
        groups.insert(0, {'name': '(Songs)', 'tracks': loose})
    return groups


def scan_library(conn, share, root='/'):
    '''Read the whole library: {'artists': [{'name', 'groups': [{'name', 'tracks': [{'p','n'}]}]}], 'total', 'ts'}.'''
    root = str(root or '').strip().strip('/\\').replace('\\', '/')
    root = '/' + root if root else '/'
    artists, loose = [], []
    for name, is_dir in list_dir(conn, share, root):
        if skip_name(name):
            continue
        full = _join(root, name)
        if is_dir:
            groups = scan_artist(conn, share, full)
            if groups:
                artists.append({'name': name, 'groups': groups})
        elif is_audio(name):
            loose.append({'p': full, 'n': os.path.splitext(name)[0]})
    artists.sort(key=lambda a: artist_sort_key(a['name']))
    if loose:
        loose.sort(key=lambda t: natural_key(t['n']))
        artists.append({'name': '(Loose songs)', 'groups': [{'name': '(Songs)', 'tracks': loose}]})
    artists = artists[:MAX_ARTISTS]
    total = sum(len(g['tracks']) for a in artists for g in a['groups'])
    return {'artists': artists, 'total': total, 'ts': int(time.time())}


def valid_library(d):
    '''True if `d` (read back from the saved cache) has the shape scan_library returns.'''
    try:
        for a in d['artists']:
            if not isinstance(a['name'], str):
                return False
            for g in a['groups']:
                for t in g['tracks']:
                    if not isinstance(t['p'], str) or not isinstance(t['n'], str):
                        return False
        return isinstance(d['total'], int)
    except (KeyError, TypeError):
        return False


# ----------------------------------------------------------------- playing

def find_ffmpeg():
    for p in ('/usr/local/bin/ffmpeg', '/usr/bin/ffmpeg'):
        if os.path.exists(p):
            return p
    return shutil.which('ffmpeg')


def find_ffprobe():
    for p in ('/usr/local/bin/ffprobe', '/usr/bin/ffprobe'):
        if os.path.exists(p):
            return p
    return shutil.which('ffprobe')


def probe_duration(path, exe=None, timeout=8):
    '''Length of an audio file in seconds, or 0 if it cannot be found out.'''
    exe = exe or find_ffprobe()
    if not exe:
        return 0
    try:
        out = subprocess.run([exe, '-v', 'error', '-show_entries', 'format=duration',
                              '-of', 'default=noprint_wrappers=1:nokey=1', path],
                             capture_output=True, text=True, timeout=timeout).stdout.strip()
        return max(0, min(86400, int(float(out))))
    except Exception:
        return 0


def build_ffmpeg_cmd(ffmpeg, path, start, gain, dev, fmt='oss'):
    '''The ffmpeg command line: play the local file from `start` seconds, with progress on stdout.'''
    cmd = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostats', '-protocol_whitelist', 'file']
    if start and start >= 1:
        cmd += ['-ss', str(int(start))]
    cmd += ['-i', path, '-vn', '-af', 'volume@v=%s:eval=once' % gain,
            '-ar', '48000', '-ac', '2', '-progress', 'pipe:1', '-f', fmt, dev]
    return cmd


# ----------------------------------------------------------------- sound output

def read_sndstat(path='/dev/sndstat'):
    try:
        with open(path, 'r') as f:
            return f.read()
    except OSError:
        return ''


def find_bluetooth_device(sndstat=None, exists=os.path.exists):
    '''/dev/dsp exists only while virtual_oss is serving a connected Bluetooth speaker.'''
    text = read_sndstat() if sndstat is None else sndstat
    if re.search(r'^dsp:\s*<Virtual OSS>', text, re.M) and exists(BT_DEVICE):
        return BT_DEVICE
    return None


def find_jack_device(match, sndstat=None, exists=os.path.exists):
    '''Find /dev/dspN for the sound card whose name contains `match`.'''
    text = read_sndstat() if sndstat is None else sndstat
    needle = (match or '').strip().lower()
    if not needle:
        return None
    for m in re.finditer(r'^pcm(\d+):\s*<([^>]*)>', text, re.M):
        if needle in m.group(2).lower():
            dev = '/dev/dsp%s' % m.group(1)
            if exists(dev):
                return dev
    return None


def resolve_output(mode, jack_match, sndstat=None, exists=os.path.exists):
    '''Return (device_path_or_None, kind) for the requested output mode.'''
    text = read_sndstat() if sndstat is None else sndstat
    bt = find_bluetooth_device(text, exists)
    jack = find_jack_device(jack_match, text, exists)
    if mode == OUT_BT:
        return (bt, OUT_BT)
    if mode == OUT_JACK:
        return (jack, OUT_JACK)
    if bt:
        return (bt, OUT_BT)
    if jack:
        return (jack, OUT_JACK)
    return (None, OUT_AUTO)


# ------------------------------------------- stray-ffmpeg protection (same as Podcast Player)
#
# ffmpeg runs in its own session so a stop can signal its whole group. If the plugin process
# is killed, ffmpeg would otherwise keep playing: a tiny watchdog shell process per song
# stops it when the plugin is gone, and a pid file lets the next start stop a leftover one.

WATCHDOG_SH = '''
parent=$1; child=$2; name=$3
ps -o command= -p "$child" 2>/dev/null | grep -q "$name" || exit 0
while kill -0 "$parent" 2>/dev/null; do
  kill -0 "$child" 2>/dev/null || exit 0
  sleep 1
done
kill -TERM -- "-$child" 2>/dev/null || kill -TERM "$child" 2>/dev/null
sleep 2
if kill -0 "$child" 2>/dev/null; then
  kill -KILL -- "-$child" 2>/dev/null || kill -KILL "$child" 2>/dev/null
fi
exit 0
'''


def spawn_watchdog(parent_pid, child_pid, name='ffmpeg', sh='/bin/sh'):
    try:
        wd = subprocess.Popen([sh, '-c', WATCHDOG_SH, 'sh', str(parent_pid), str(child_pid), name],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
    except Exception as e:
        LOGGER.warning('Could not start the ffmpeg watchdog: %s', e)
        return None
    threading.Thread(target=wd.wait, daemon=True).start()
    return wd


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _signal_pid(pid, sig):
    try:
        os.killpg(pid, sig)
        return True
    except OSError:
        pass
    try:
        os.kill(pid, sig)
        return True
    except OSError:
        return False


def pid_is_ffmpeg(pid):
    '''True only if pid is really an 'ffmpeg ... -f oss' process (guards against pid reuse).'''
    try:
        out = subprocess.run(['ps', '-o', 'command=', '-p', str(pid)], capture_output=True,
                             text=True, timeout=5).stdout
    except Exception:
        return False
    return 'ffmpeg' in out and '-f oss' in out


def reap_stale_ffmpeg(pid_file, is_ffmpeg=pid_is_ffmpeg):
    '''Stop an ffmpeg left over from a previous run. Returns True if one was stopped.'''
    try:
        with open(pid_file, 'r') as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        pid = 0
    stopped = False
    if pid > 1 and pid != os.getpid() and _pid_alive(pid) and is_ffmpeg(pid):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not _signal_pid(pid, sig):
                break
            stopped = True
            for _ in range(30):
                if not _pid_alive(pid):
                    break
                time.sleep(0.1)
            if not _pid_alive(pid):
                break
    try:
        os.remove(pid_file)
    except OSError:
        pass
    return stopped


def load_json(path, default):
    try:
        with open(path, 'r') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f)
    os.replace(tmp, path)


# ----------------------------------------------------------------- the node

class MusicPlayer(Node):
    id = 'music_player'
    drivers = [
        {'driver': 'ST', 'value': 0, 'uom': 25, 'name': 'Playback'},
        {'driver': 'ARTIST_NO', 'value': 0, 'uom': 56, 'name': 'Artist'},
        {'driver': 'ALBUM_NO', 'value': 0, 'uom': 56, 'name': 'Album'},
        {'driver': 'TRACK_NO', 'value': 0, 'uom': 56, 'name': 'Song'},
        {'driver': 'NOW_NO', 'value': 0, 'uom': 56, 'name': 'Now Playing'},
        {'driver': 'TRK_POS', 'value': 0, 'uom': 58, 'name': 'Position'},
        {'driver': 'TRK_DUR', 'value': 0, 'uom': 58, 'name': 'Length'},
        {'driver': 'SVOL', 'value': 50, 'uom': 51, 'name': 'Volume'},
        {'driver': 'OUTPUT', 'value': 0, 'uom': 25, 'name': 'Output'},
        {'driver': 'SHUFFLE', 'value': 0, 'uom': 25, 'name': 'Shuffle'},
        {'driver': 'REPEAT', 'value': 0, 'uom': 25, 'name': 'Repeat'},
        {'driver': 'SCAN_ST', 'value': 0, 'uom': 25, 'name': 'Music Library'},
        {'driver': 'LIB_TRKS', 'value': 0, 'uom': 56, 'name': 'Songs in Library'},
    ]

    def __init__(self, poly, primary, address, name, ctrl):
        super(MusicPlayer, self).__init__(poly, primary, address, name)
        self._ctrl = ctrl
        self._lock = threading.RLock()
        self._push_lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._fetch_lock = threading.Lock()
        self._editor_key = None
        self._proc = None
        self._token = 0             # identifies the running ffmpeg
        self._gen = 0               # identifies the latest request to start a song
        self._want = False          # the customer wants audio playing
        self._pstate = STOPPED
        self._active_kind = 0
        self._launched = 0.0
        self._restarts = 0
        self._fails = 0
        self._base = 0.0            # where the running ffmpeg started in the song (seconds)
        self._pos = 0.0             # current position in the song (seconds)
        self._dur = 0
        self._lib = {'artists': [], 'total': 0, 'source': ''}
        self._sel_artist = 0        # 1-based, 0 = none
        self._sel_album = 0         # 1-based, 0 = all songs of the artist
        self._sel_names = ('', '')  # artist and album names, to find the selection again after a rescan
        self._queue = []
        self._qi = -1
        self._cur = None            # the song that is playing / paused: {p, n, a, g}
        self._cache = {}            # share path -> {file, dur}
        self._volume = 50
        self._mode = OUT_AUTO
        self._shuffle = False
        self._repeat = REP_OFF
        self._scan = SC_IDLE
        self._scan_msg = None
        self._last_scan = 0.0
        self.host = ''
        self.share = ''
        self.user = ''
        self.password = ''
        self.folder = ''
        self.skip_seconds = 30
        self.jack_match = 'ATE1133'
        pdir = getattr(ctrl, 'persist_dir', None) or os.path.join(os.getcwd(), 'persist')
        self._cache_dir = os.path.join(pdir, 'songs')
        for d in (pdir, self._cache_dir):
            try:
                os.makedirs(d, exist_ok=True)
            except OSError as e:
                LOGGER.error('Cannot create folder %s: %s', d, e)
        self._state_file = os.path.join(pdir, 'music_state.json')
        self._lib_file = os.path.join(pdir, 'library.json')
        self._pid_file = os.path.join(pdir, 'ffmpeg.pid')

    # ---- setup / settings / saved state
    def setup(self, params):
        try:
            if reap_stale_ffmpeg(self._pid_file):
                LOGGER.warning('Stopped an ffmpeg left running by the previous plugin process')
        except Exception as e:
            LOGGER.error('Could not check for a leftover ffmpeg: %s', e)
        self._purge_cache()
        self.apply_params(params)
        self._load_state()
        self._load_library_cache()
        self._publish_lists()
        self.update_drivers()
        if self.configured():
            self.rescan_async()

    def configured(self):
        return bool(self.host and self.share)

    def _source_id(self):
        return '%s|%s|%s' % (self.host.lower(), self.share.lower(), self.folder)

    def apply_params(self, params):
        '''Take in the settings. Returns True when the storage location or login changed.'''
        params = params or {}
        old = (self.host, self.share, self.user, self.password, self.folder)
        self.host = str(params.get('NAS_HOST') or '').strip()
        self.share = str(params.get('SHARE_NAME') or '').strip().strip('/\\')
        self.user = str(params.get('NAS_USER') or '').strip()
        self.password = str(params.get('NAS_PASSWORD') or '')
        self.folder = str(params.get('MUSIC_FOLDER') or '').strip().strip('/\\').replace('\\', '/')
        self.skip_seconds = max(5, min(300, _to_int(params.get('SKIP_SECONDS'), 30) or 30))
        self.jack_match = str(params.get('JACK_NAME_MATCH') or 'ATE1133').strip()
        LOGGER.info('Settings: host=%s share=%r folder=%r user=%s skip=%d jack=%r',
                    self.host or '(empty)', self.share, self.folder, self.user or '(guest)',
                    self.skip_seconds, self.jack_match)
        changed = old != (self.host, self.share, self.user, self.password, self.folder)
        if self.configured():
            self._clear_notice('music_setup')
        else:
            self._notice('music_setup', 'Enter NAS_HOST (the address of your NAS or computer) and SHARE_NAME '
                                        '(the shared folder with your music) in the plugin settings.')
            self._scan = SC_SETUP
        return changed

    def settings_changed(self, params):
        '''Called when the customer saves new settings after startup.'''
        if self.apply_params(params):
            with self._lock:
                self._lib = {'artists': [], 'total': 0, 'source': ''}
                self._sel_artist = self._sel_album = 0
            self._publish_lists()
            self.update_drivers()
            if self.configured():
                self.rescan_async()

    def _load_state(self):
        d = load_json(self._state_file, {})
        if not isinstance(d, dict):
            d = {}
        with self._lock:
            self._volume = max(0, min(100, _to_int(d.get('volume'), 50)))
            m = _to_int(d.get('output'), OUT_AUTO)
            self._mode = m if m in (OUT_AUTO, OUT_BT, OUT_JACK) else OUT_AUTO
            self._shuffle = bool(d.get('shuffle'))
            r = _to_int(d.get('repeat'), REP_OFF)
            self._repeat = r if r in (REP_OFF, REP_ALL, REP_ONE) else REP_OFF
            names = d.get('selection')
            if isinstance(names, list) and len(names) == 2:
                self._sel_names = (str(names[0] or ''), str(names[1] or ''))
            cur = d.get('current')
            if isinstance(cur, dict) and isinstance(cur.get('p'), str):
                self._cur = {'p': cur['p'], 'n': str(cur.get('n') or ''), 'a': str(cur.get('a') or ''),
                             'g': str(cur.get('g') or '')}
                self._pos = float(max(0, _to_int(d.get('pos'), 0) or 0))

    def _save_state(self):
        with self._lock:
            data = {'volume': self._volume, 'output': self._mode, 'shuffle': self._shuffle,
                    'repeat': self._repeat, 'selection': list(self._sel_names),
                    'current': self._cur, 'pos': int(self._pos)}
            try:
                save_json(self._state_file, data)
            except (OSError, TypeError, ValueError) as e:
                LOGGER.error('Could not save the music state: %s', e)

    def _load_library_cache(self):
        d = load_json(self._lib_file, None)
        if not isinstance(d, dict) or d.get('source') != self._source_id() or not valid_library(d):
            return
        with self._lock:
            self._lib = d
            self._scan = SC_DONE
            self._restore_selection()

    def _save_library_cache(self):
        with self._lock:
            lib = dict(self._lib)
        try:
            save_json(self._lib_file, lib)
        except (OSError, TypeError, ValueError) as e:
            LOGGER.error('Could not save the library list: %s', e)

    def _write_pid(self, pid):
        try:
            with open(self._pid_file, 'w') as f:
                f.write(str(pid))
        except OSError as e:
            LOGGER.warning('Could not write %s: %s', self._pid_file, e)

    def _clear_pid(self, pid):
        try:
            with open(self._pid_file, 'r') as f:
                if f.read().strip() != str(pid):
                    return
            os.remove(self._pid_file)
        except OSError:
            pass

    # ---- drivers / notices / editors
    def _set(self, driver, value, text=None, force=False):
        try:
            kw = {}
            if text:
                kw['text'] = text
            if force:
                kw['force'] = True
            self.setDriver(driver, value, **kw)
        except TypeError:
            self.setDriver(driver, value)
        except Exception as e:
            LOGGER.error('setDriver %s failed: %s', driver, e)

    def _set_st(self):
        text = STATE_TEXT.get(self._pstate)
        if self._pstate == PLAYING and self._active_kind in OUT_NAMES:
            text = 'Playing on %s' % OUT_NAMES[self._active_kind]
        self._set('ST', self._pstate, text)

    def _set_state(self, st):
        self._pstate = st
        self._set_st()

    def _set_scan(self, state, msg=None):
        self._scan = state
        self._scan_msg = msg
        self._set('SCAN_ST', state, msg or SC_TEXT.get(state), force=True)

    def _set_pos(self):
        self._set('TRK_POS', int(self._pos), format_time(self._pos))

    def _artist(self, i):
        arts = self._lib['artists']
        return arts[i - 1] if 1 <= i <= len(arts) else None

    def _groups_of(self, artist):
        '''The albums offered for an artist. An artist with a single group has none to choose from.'''
        if not artist or len(artist['groups']) < 2:
            return []
        return artist['groups'][:MAX_ALBUMS]

    def _tracks_of(self, ai, bi):
        '''Songs of artist ai (1-based), album bi (1-based, 0 = every album), each with artist and album names.'''
        a = self._artist(ai)
        if not a:
            return []
        groups = self._groups_of(a)
        if bi and 1 <= bi <= len(groups):
            use = [groups[bi - 1]]
        else:
            use = a['groups']
        return [{'p': t['p'], 'n': t['n'], 'a': a['name'], 'g': g['name']} for g in use for t in g['tracks']]

    def _all_tracks(self):
        return [{'p': t['p'], 'n': t['n'], 'a': a['name'], 'g': g['name']}
                for a in self._lib['artists'] for g in a['groups'] for t in g['tracks']]

    def _restore_selection(self):
        '''Find the saved artist/album again by name (lock held). Numbers move when the library changes.'''
        an, bn = self._sel_names
        self._sel_artist = self._sel_album = 0
        if not an:
            return
        for i, a in enumerate(self._lib['artists'], 1):
            if a['name'] == an:
                self._sel_artist = i
                for j, g in enumerate(self._groups_of(a), 1):
                    if g['name'] == bn:
                        self._sel_album = j
                break

    def _remember_selection(self):
        a = self._artist(self._sel_artist)
        g = None
        if a and self._sel_album:
            groups = self._groups_of(a)
            if 1 <= self._sel_album <= len(groups):
                g = groups[self._sel_album - 1]
        self._sel_names = (a['name'] if a else '', g['name'] if g else '')

    def _cur_title(self):
        c = self._cur
        if not c:
            return None
        return label_safe('%s - %s' % (c['a'], c['n']) if c.get('a') else c['n'])[:90]

    def _cur_track_no(self):
        '''Position of the playing song in the current selection's song list (0 = not in it).'''
        c = self._cur
        if not c:
            return 0
        for i, t in enumerate(self._tracks_of(self._sel_artist, self._sel_album)[:MAX_LIST_TRACKS], 1):
            if t['p'] == c['p']:
                return i
        return 0

    def _update_selection_drivers(self):
        a = self._artist(self._sel_artist)
        groups = self._groups_of(a)
        album = groups[self._sel_album - 1] if (self._sel_album and 1 <= self._sel_album <= len(groups)) else None
        self._set('ARTIST_NO', self._sel_artist if a else 0, a['name'][:80] if a else None)
        self._set('ALBUM_NO', self._sel_album if album else 0, album['name'][:80] if album else 'All songs')
        n = self._cur_track_no()
        tracks = self._tracks_of(self._sel_artist, self._sel_album)
        self._set('TRACK_NO', n, tracks[n - 1]['n'][:80] if n else None)

    def _update_now(self):
        n = self._qi + 1 if (self._cur and 0 <= self._qi < len(self._queue)) else 0
        self._set('NOW_NO', n, self._cur_title() if self._cur else None)
        self._set('TRK_DUR', int(self._dur or 0))
        self._set_pos()
        self._update_selection_drivers()

    def update_drivers(self):
        with self._lock:
            self._set_st()
            self._update_now()
            self._set('SVOL', self._volume)
            self._set('OUTPUT', self._mode)
            self._set('SHUFFLE', 1 if self._shuffle else 0)
            self._set('REPEAT', self._repeat)
            self._set('SCAN_ST', self._scan, self._scan_msg or SC_TEXT.get(self._scan))
            self._set('LIB_TRKS', int(self._lib.get('total') or 0))

    def _notice(self, key, text):
        try:
            self.poly.Notices[key] = text
        except Exception as e:
            LOGGER.warning('Notice failed: %s', e)

    def _clear_notice(self, key):
        try:
            self.poly.Notices.delete(key)
        except Exception:
            pass

    def _flash(self, key, text, seconds=FLASH_SECONDS):
        '''A short message on the configuration page that clears itself.'''
        self._notice(key, text)
        t = threading.Timer(seconds, self._clear_notice, (key,))
        t.daemon = True
        t.start()

    def _editors(self):
        a = self._artist(self._sel_artist)
        albums = [g['name'] for g in self._groups_of(a)]
        tracks = [t['n'] for t in self._tracks_of(self._sel_artist, self._sel_album)[:MAX_LIST_TRACKS]]
        return [choice_editor('ed_artist_sel', [x['name'] for x in self._lib['artists']]),
                choice_editor('ed_album_sel', albums, 'All songs'),
                choice_editor('ed_track_sel', tracks)]

    def _publish_lists(self):
        with self._lock:
            editors = self._editors()
            key = json.dumps(editors, sort_keys=True)
            if key == self._editor_key:
                return
            self._editor_key = key
        # updateJsonProfile(waitResponse) blocks, so never run it on the caller's thread.
        threading.Thread(target=self._send_editors, args=(editors, key), daemon=True).start()

    def _send_editors(self, editors, key):
        with self._push_lock:
            try:
                resp = self.poly.updateJsonProfile({'editors': editors}, {'waitResponse': True})
                LOGGER.info('Choices updated: %s', resp)
            except Exception as e:
                LOGGER.warning('Could not update the music choices: %s', e)
                with self._lock:
                    if self._editor_key == key:
                        self._editor_key = None

    # ---- reading the library
    def rescan_async(self):
        if not self.configured():
            self._flash('music_info', 'Enter NAS_HOST and SHARE_NAME in the plugin settings first.')
            return
        threading.Thread(target=self._scan_worker, daemon=True).start()

    def _scan_worker(self):
        if not self._scan_lock.acquire(blocking=False):
            return                  # a scan is already running
        try:
            with self._lock:
                self._set_scan(SC_BUSY)
            conn = None
            try:
                conn = smb_connect(self.host, self.user, self.password)
                root = self.folder
                lib = scan_library(conn, self.share, root)
            except Exception as e:
                msg = short_error(e)
                LOGGER.error('Could not read the music library from the share: %s', msg)
                with self._lock:
                    self._set_scan(SC_FAIL, 'Failed: %s' % msg[:60])
                self._notice('music_scan', 'Could not read the music share (%s). Check NAS_HOST, SHARE_NAME and '
                                           'that the storage is on; the saved library list is still in use.' % msg)
                return
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            lib['source'] = self._source_id()
            with self._lock:
                self._lib = lib
                self._last_scan = time.time()
                self._restore_selection()
                self._remember_selection()
                self._set_scan(SC_DONE)
                self._set('LIB_TRKS', int(lib['total']))
                if lib['total'] == 0:
                    self._notice('music_scan', 'The share was read, but no music files were found in it. '
                                               'Check SHARE_NAME and MUSIC_FOLDER.')
                else:
                    self._clear_notice('music_scan')
                self._update_selection_drivers()
            LOGGER.info('Library read: %d artists, %d songs', len(lib['artists']), lib['total'])
            self._save_library_cache()
            self._publish_lists()
        finally:
            self._scan_lock.release()

    # ---- copying songs from the share
    def _purge_cache(self, keep=()):
        try:
            names = os.listdir(self._cache_dir)
        except OSError:
            return
        for n in names:
            if n in keep:
                continue
            try:
                os.remove(os.path.join(self._cache_dir, n))
            except OSError:
                pass

    def _trim_cache(self):
        '''Keep only the newest few copied songs (never the one that is playing).'''
        with self._lock:
            cur = self._cur['p'] if self._cur else None
            while len(self._cache) > CACHE_KEEP:
                victim = next((k for k in self._cache if k != cur), None)
                if victim is None:
                    break
                ent = self._cache.pop(victim)
                try:
                    os.remove(ent['file'])
                except OSError:
                    pass

    def _fetch(self, track):
        '''Copy a song from the share (or find the copy already made). Returns {file, dur}. Blocks.'''
        key = track['p']
        with self._fetch_lock:
            with self._lock:
                ent = self._cache.get(key)
            if ent and os.path.exists(ent['file']):
                return ent
            ext = os.path.splitext(key)[1].lower() or '.mp3'
            dest = os.path.join(self._cache_dir, hashlib.md5(key.encode('utf-8')).hexdigest()[:12] + ext)
            part = dest + '.part'
            conn = smb_connect(self.host, self.user, self.password)
            try:
                with open(part, 'wb') as f:
                    conn.retrieveFile(self.share, key, f, timeout=60)
            except Exception:
                try:
                    os.remove(part)
                except OSError:
                    pass
                raise
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            os.replace(part, dest)
            ent = {'file': dest, 'dur': probe_duration(dest)}
            with self._lock:
                self._cache[key] = ent
            self._trim_cache()
            return ent

    def _prefetch(self, gen):
        '''While a song plays, copy the one that follows it.'''
        with self._lock:
            if gen != self._gen or not self._queue:
                return
            n = next_index(self._qi, len(self._queue), self._repeat, True)
            nxt = dict(self._queue[n]) if n is not None else None
        if not nxt:
            return
        try:
            self._fetch(nxt)
        except Exception as e:
            LOGGER.debug('Could not copy the next song ahead of time: %s', e)

    # ---- playing
    def _kill_proc(self):
        with self._lock:
            proc = self._proc
            self._proc = None
            self._token += 1
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            for sig, wait in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    break
                except Exception:
                    try:
                        proc.send_signal(sig)
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    continue
        self._clear_pid(proc.pid)

    def _launch(self):
        '''(Re)start the current song at the current position (lock held). The song is copied
        from the share in a worker thread, so this returns at once.'''
        self._kill_proc()
        self._gen += 1
        gen = self._gen
        track, start = dict(self._cur), float(self._pos)
        self._set_state(STARTING)
        self._update_now()
        threading.Thread(target=self._launch_worker, args=(gen, track, start), daemon=True).start()

    def _launch_worker(self, gen, track, start):
        try:
            ent = self._fetch(track)
        except Exception as e:
            LOGGER.error('Could not copy "%s" from the share: %s', track.get('n'), short_error(e))
            self._on_bad_song(gen, 'Could not get "%s" from the share: %s' % (track.get('n'), short_error(e)))
            return
        with self._lock:
            if gen != self._gen or not self._want:
                return
            dev, kind = resolve_output(self._mode, self.jack_match)
            if not dev:
                self._active_kind = 0
                self._set_state(NO_OUTPUT)
                if self._mode == OUT_BT:
                    why = 'No Bluetooth speaker is connected.'
                elif self._mode == OUT_JACK:
                    why = 'The back earphone jack (USB audio) was not found.'
                else:
                    why = 'No Bluetooth speaker is connected and the back jack was not found.'
                self._notice('music_output', why + ' Playback will resume automatically when one appears.')
                return
            self._clear_notice('music_output')
            ffmpeg = find_ffmpeg()
            if not ffmpeg:
                self._want = False
                self._set_state(ERROR)
                self._notice('music_stream', 'ffmpeg was not found on this system.')
                return
            cmd = build_ffmpeg_cmd(ffmpeg, ent['file'], start, volume_to_gain(self._volume), dev)
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, close_fds=True, start_new_session=True)
            except Exception as e:
                LOGGER.error('Could not start ffmpeg: %s', e)
                self._want = False
                self._set_state(ERROR)
                self._notice('music_stream', 'Could not start playback: %s' % e)
                return
            self._proc = proc
            self._write_pid(proc.pid)
            spawn_watchdog(os.getpid(), proc.pid)
            self._token += 1
            token = self._token
            base = self._base = float(start)
            self._pos = float(start)
            self._dur = ent.get('dur') or 0
            self._active_kind = kind
            self._launched = time.time()
            self._set_state(STARTING)
            self._update_now()
            LOGGER.info('Playing "%s" from %s on %s (%s)', track.get('n'), format_time(base), dev, OUT_NAMES.get(kind))
        threading.Thread(target=self._watch_progress, args=(proc, token, base), daemon=True).start()
        threading.Thread(target=self._watch, args=(proc, token), daemon=True).start()
        t = threading.Timer(2.0, self._mark_playing, (token,))
        t.daemon = True
        t.start()
        threading.Thread(target=self._prefetch, args=(gen,), daemon=True).start()

    def _watch_progress(self, proc, token, base):
        '''Read ffmpeg's -progress lines: out_time_us is how far into the run it is.'''
        try:
            for raw in proc.stdout:
                line = raw.decode('utf-8', 'replace').strip()
                if line.startswith('out_time_us='):
                    us = _to_int(line.split('=', 1)[1])
                    if us is None or us < 0:
                        continue
                    with self._lock:
                        if token != self._token:
                            return
                        self._pos = base + us / 1e6
        except Exception:
            pass

    def _watch(self, proc, token):
        tail = []
        try:
            for raw in proc.stderr:
                line = raw.decode('utf-8', 'replace').strip()
                if line:
                    tail = (tail + [line])[-8:]
                    LOGGER.debug('ffmpeg: %s', line)
        except Exception:
            pass
        rc = proc.wait()
        self._clear_pid(proc.pid)
        self._on_exit(token, rc, list(tail))

    def _mark_playing(self, token):
        with self._lock:
            if token == self._token and self._proc is not None and self._proc.poll() is None:
                self._clear_notice('music_stream')
                self._set_state(PLAYING)

    def _on_exit(self, token, rc, tail):
        with self._lock:
            if token != self._token:
                return              # stopped, paused or replaced on purpose
            self._proc = None
            if not self._want:
                self._set_state(STOPPED)
                return
            if rc == 0:
                self._song_done()
                return
            played = self._pos - self._base
            last = tail[-1] if tail else 'exit code %s' % rc
            gen = self._gen
            if played < 1:
                bad = True          # nothing played: the file itself is the problem
            else:
                bad = False
                if time.time() - self._launched > 60:
                    self._restarts = 0
                self._restarts += 1
                n = self._restarts
        if bad:
            LOGGER.warning('Could not play this song (rc=%s): %s', rc, last)
            self._on_bad_song(gen, 'Could not play "%s": %s' % ((self._cur or {}).get('n'), last))
            return
        LOGGER.warning('Song stopped early (rc=%s, attempt %d): %s', rc, n, last)
        if n <= 3:
            with self._lock:
                self._set_state(STARTING)
            time.sleep(3)
            with self._lock:
                if self._token != token or not self._want or self._proc is not None or gen != self._gen:
                    return
                self._launch()      # carries on from the last known position
        else:
            with self._lock:
                self._want = False
                self._active_kind = 0
                self._set_state(ERROR)
                self._notice('music_stream', 'The song stopped and could not be restarted: %s' % last)
            self._save_state()

    def _on_bad_song(self, gen, message):
        '''A song could not be fetched or played: skip to the next one, or give up after a few in a row.'''
        with self._lock:
            if gen != self._gen or not self._want:
                return
            self._fails += 1
            nxt = next_index(self._qi, len(self._queue), REP_OFF if self._repeat == REP_OFF else REP_ALL, False)
            if self._fails > MAX_FAILS or nxt is None:
                self._want = False
                self._active_kind = 0
                self._set_state(ERROR)
                self._notice('music_stream', message)
                self._save_state()
                return
            self._notice('music_stream', message + ' Skipping to the next song.')
            self._qi = nxt
            self._cur = self._queue[nxt]
            self._pos = 0.0
            self._launch()

    def _song_done(self):
        '''The song played to its end (lock held).'''
        self._fails = 0
        self._restarts = 0
        n = len(self._queue)
        nxt = next_index(self._qi, n, self._repeat, True)
        if nxt is not None and n > 1 and nxt == 0 and self._qi + 1 >= n and self._shuffle and self._repeat == REP_ALL:
            first = self._queue[self._qi]
            random.shuffle(self._queue)
            if self._queue[0]['p'] == first['p'] and n > 1:
                self._queue.append(self._queue.pop(0))    # do not play the same song twice in a row
        if nxt is None:
            self._want = False
            self._active_kind = 0
            self._pos = 0.0
            self._set_state(STOPPED)
            self._update_now()
            self._save_state()
            return
        self._qi = nxt
        self._cur = self._queue[nxt]
        self._pos = 0.0
        self._save_state()
        self._launch()

    def _send_volume(self):
        with self._lock:
            proc = self._proc
            gain = volume_to_gain(self._volume)
        if proc is not None and proc.poll() is None and proc.stdin:
            try:
                proc.stdin.write(('cvolume@v -1 volume %s\n' % gain).encode())
                proc.stdin.flush()
            except Exception as e:
                LOGGER.warning('Live volume change failed: %s', e)

    def poll(self):
        '''Called from the controller's short poll.'''
        with self._lock:
            playing = self._pstate == PLAYING
            if playing:
                self._set_pos()
            want = self._want
            waiting = self._pstate == NO_OUTPUT
            bt_gone = (self._active_kind == OUT_BT and self._proc is not None
                       and find_bluetooth_device() is None)
        if playing:
            self._save_state()
        if not want:
            return
        if waiting:
            with self._lock:
                if self._cur is not None:
                    self._launch()
        elif bt_gone:
            LOGGER.warning('Bluetooth speaker went away; restarting on the available output')
            with self._lock:
                if self._cur is not None:
                    self._launch()

    def long_poll(self):
        '''Called from the controller's long poll: read the library again if it is empty or old.'''
        with self._lock:
            idle = not self._want
            empty = not self._lib['artists']
            stale = (time.time() - self._last_scan) > REFRESH_HOURS * 3600
        if self.configured() and idle and (empty or stale):
            self.rescan_async()

    def shutdown(self):
        with self._lock:
            self._want = False
            self._gen += 1
        self._kill_proc()
        self._save_state()
        self._purge_cache()

    # ---- starting things
    def _start_tracks(self, tracks, start=0, shuffle=None):
        '''Play `tracks` from index `start` (lock held).'''
        if not tracks:
            self._flash('music_info', 'There are no songs to play there.')
            return
        sh = self._shuffle if shuffle is None else shuffle
        self._queue, self._qi = build_queue(tracks, start, sh)
        self._cur = self._queue[self._qi]
        self._pos = 0.0
        self._want = True
        self._restarts = 0
        self._fails = 0
        self._save_state()
        self._launch()

    def _ensure_queue(self):
        '''Make sure the queue holds the current song (lock held), for example after a restart.'''
        cur = self._cur
        if not cur:
            return
        if self._queue and 0 <= self._qi < len(self._queue) and self._queue[self._qi]['p'] == cur['p']:
            return
        tracks = self._tracks_of(self._sel_artist, self._sel_album)
        idx = next((i for i, t in enumerate(tracks) if t['p'] == cur['p']), -1)
        if idx >= 0:
            self._queue, self._qi = build_queue(tracks, idx, self._shuffle)
        else:
            self._queue, self._qi = [cur], 0

    # ---- commands
    def cmd_play(self, command=None):
        with self._lock:
            if self._pstate in (PLAYING, STARTING):
                return
            if self._cur is None:
                tracks = self._tracks_of(self._sel_artist, self._sel_album)
                if not tracks:
                    self._flash('music_info', 'Pick an artist (and album) first, or use Shuffle Whole Library.')
                    return
                self._start_tracks(tracks, 0)
                return
            self._ensure_queue()
            if self._pstate == PAUSED:
                self._pos = max(0.0, self._pos - REWIND_ON_RESUME)
            self._want = True
            self._restarts = 0
            self._fails = 0
            self._launch()

    def cmd_pause(self, command=None):
        with self._lock:
            if self._pstate not in (PLAYING, STARTING):
                return
            self._want = False
            self._gen += 1
            self._kill_proc()
            self._set_state(PAUSED)
            self._set_pos()
        self._save_state()

    def cmd_play_pause(self, command=None):
        with self._lock:
            active = self._pstate in (PLAYING, STARTING)
        if active:
            self.cmd_pause(command)
        else:
            self.cmd_play(command)

    def cmd_stop(self, command=None):
        with self._lock:
            self._want = False
            self._gen += 1
            self._kill_proc()
            self._pos = 0.0
            self._active_kind = 0
            self._set_state(STOPPED)
            self._set_pos()
        self._save_state()

    def _step(self, delta):
        with self._lock:
            if self._cur is None:
                self._flash('music_info', 'Nothing is playing. Pick something and press Play first.')
                return
            self._ensure_queue()
            j = self._qi + delta
            if j < 0:
                j = 0                       # Previous on the first song starts it again
            if j >= len(self._queue):
                if self._repeat == REP_OFF:
                    self._flash('music_info', 'That was the last song in the list.')
                    return
                j = 0
            self._qi = j
            self._cur = self._queue[j]
            self._pos = 0.0
            self._want = True
            self._restarts = 0
            self._fails = 0
            self._save_state()
            self._launch()

    def cmd_next(self, command=None):
        self._step(1)

    def cmd_prev(self, command=None):
        with self._lock:
            if self._cur is not None and self._pos > RESTART_IF_OVER:
                self._ensure_queue()
                self._pos = 0.0
                self._want = True
                self._launch()
                return
        self._step(-1)

    def _seek(self, delta):
        with self._lock:
            if self._cur is None:
                self._flash('music_info', 'Nothing to skip in: play a song first.')
                return
            self._pos = float(max(0.0, self._pos + delta))
            if self._want:
                self._restarts = 0
                self._launch()              # carries on from the new position
            else:
                self._set_pos()
        self._save_state()

    def cmd_skip_fwd(self, command=None):
        self._seek(self.skip_seconds)

    def cmd_skip_back(self, command=None):
        self._seek(-self.skip_seconds)

    def cmd_restart(self, command=None):
        with self._lock:
            if self._cur is None:
                self._flash('music_info', 'Nothing to restart: play a song first.')
                return
            self._ensure_queue()
            self._pos = 0.0
            self._want = True
            self._restarts = 0
            self._launch()

    def cmd_set_artist(self, command=None):
        n = _to_int(_cmd_value(command), 0)
        with self._lock:
            if n is None or not 0 <= n <= len(self._lib['artists']):
                self._flash('music_info', 'Choose an artist from the list (use Rescan Library if the list is empty).')
                return
            self._sel_artist, self._sel_album = n, 0
            self._remember_selection()
            self._update_selection_drivers()
        self._publish_lists()
        self._save_state()

    def cmd_set_album(self, command=None):
        n = _to_int(_cmd_value(command), 0)
        with self._lock:
            a = self._artist(self._sel_artist)
            if not a:
                self._flash('music_info', 'Pick an artist first.')
                return
            if n is None or not 0 <= n <= len(self._groups_of(a)):
                self._flash('music_info', 'Choose an album from the list.')
                return
            self._sel_album = n
            self._remember_selection()
            self._update_selection_drivers()
        self._publish_lists()
        self._save_state()

    def cmd_set_track(self, command=None):
        n = _to_int(_cmd_value(command), 0)
        with self._lock:
            tracks = self._tracks_of(self._sel_artist, self._sel_album)[:MAX_LIST_TRACKS]
            if n is None or not 1 <= n <= len(tracks):
                self._flash('music_info', 'Choose a song from the list (pick an artist first).')
                return
            self._start_tracks(self._tracks_of(self._sel_artist, self._sel_album), n - 1)

    def cmd_play_artist(self, command=None):
        n = _to_int(_cmd_value(command), 0)
        with self._lock:
            if n is None or not 1 <= n <= len(self._lib['artists']):
                self._flash('music_info', 'Choose an artist from the list.')
                return
            self._sel_artist, self._sel_album = n, 0
            self._remember_selection()
            self._start_tracks(self._tracks_of(n, 0), 0)
        self._publish_lists()

    def cmd_play_album(self, command=None):
        n = _to_int(_cmd_value(command), 0)
        with self._lock:
            a = self._artist(self._sel_artist)
            if not a:
                self._flash('music_info', 'Pick an artist first.')
                return
            if n is None or not 0 <= n <= len(self._groups_of(a)):
                self._flash('music_info', 'Choose an album from the list.')
                return
            self._sel_album = n
            self._remember_selection()
            self._start_tracks(self._tracks_of(self._sel_artist, n), 0)
        self._publish_lists()

    def cmd_play_all(self, command=None):
        with self._lock:
            tracks = self._all_tracks()
            if not tracks:
                self._flash('music_info', 'The library is empty. Use Rescan Library.')
                return
            self._start_tracks(tracks, random.randrange(len(tracks)), shuffle=True)

    def cmd_volume(self, command=None):
        v = _to_int(_cmd_value(command))
        if v is None:
            return
        with self._lock:
            self._volume = max(0, min(100, v))
            self._set('SVOL', self._volume)
        self._save_state()
        self._send_volume()

    def cmd_output(self, command=None):
        m = _to_int(_cmd_value(command))
        if m not in OUT_NAMES:
            return
        with self._lock:
            self._mode = m
            self._set('OUTPUT', m)
            active = self._want and self._cur is not None
            if active:
                self._launch()
        self._save_state()

    def cmd_shuffle(self, command=None):
        v = _to_int(_cmd_value(command))
        if v not in (0, 1):
            return
        with self._lock:
            self._shuffle = bool(v)
            self._set('SHUFFLE', v)
        self._save_state()

    def cmd_repeat(self, command=None):
        v = _to_int(_cmd_value(command))
        if v not in (REP_OFF, REP_ALL, REP_ONE):
            return
        with self._lock:
            self._repeat = v
            self._set('REPEAT', v)
        self._save_state()

    def cmd_rescan(self, command=None):
        self.rescan_async()

    commands = {
        'PLAY': cmd_play, 'PLAYPAUSE': cmd_play_pause, 'PAUSE': cmd_pause, 'STOP': cmd_stop,
        'NEXT': cmd_next, 'PREV': cmd_prev, 'SKIPFWD': cmd_skip_fwd, 'SKIPBACK': cmd_skip_back,
        'RESTART': cmd_restart, 'SETARTIST': cmd_set_artist, 'SETALBUM': cmd_set_album,
        'SETTRACK': cmd_set_track, 'PLAYARTIST': cmd_play_artist, 'PLAYALBUM': cmd_play_album,
        'PLAYALL': cmd_play_all, 'SETVOL': cmd_volume, 'SETOUT': cmd_output,
        'SETSHUF': cmd_shuffle, 'SETREP': cmd_repeat, 'RESCAN': cmd_rescan,
    }
