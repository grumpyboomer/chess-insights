"""Games added by hand from the site's Import tab ("Add to my games"): one PGN file each in games/ at the repo root.

Each becomes a chess.com-shaped game tuple (id "m-<hash>") so it is analysed and counted like the others.
They are read fresh on every build and never stored in sources.json, so the chess.com/Lichess fetch is
unaffected. A hand-added game is dropped as soon as the same game (same colour, same moves) arrives from
chess.com or Lichess, so it is never counted twice.
"""
import glob, hashlib, os, re
from datetime import datetime

import pipeline

GAMES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'games')
_T = pipeline.T


def encode_tcn(uci):
    out = []
    for u in uci:
        f, t, pr = pipeline.sq_index(u[:2]), pipeline.sq_index(u[2:4]), u[4:]
        if pr:
            t = 64 + 3 * 'qnrbkp'.index(pr) + (t % 8 - f % 8) + 1
        out.append(_T[f] + _T[t])
    return ''.join(out)


def headers(pgn):
    return {k: v for k, v in re.findall(r'\[\s*(\w+)\s+"((?:[^"\\]|\\.)*)"\s*\]', pgn)}


def movetext(pgn):
    body = re.sub(r'\[\s*\w+\s+"(?:[^"\\]|\\.)*"\s*\]', ' ', pgn)
    body = re.sub(r'\{[^}]*\}', ' ', body); body = re.sub(r';[^\n]*', ' ', body)
    while re.search(r'\([^()]*\)', body):
        body = re.sub(r'\([^()]*\)', ' ', body)
    sans = []
    for tok in body.split():
        tok = re.sub(r'^\d+\.+', '', tok)
        if not tok or tok.startswith('$') or tok in ('1-0', '0-1', '1/2-1/2', '*') or re.match(r'^\d+\.*$', tok):
            continue
        tok = tok.replace('0-0-0', 'O-O-O').replace('0-0', 'O-O')
        sans.append(tok)
    return sans


def time_class(tc):
    if not tc or tc == '-':
        return 'rapid'
    if '/' in tc:
        return 'daily'
    try:
        base, inc = (tc.split('+') + ['0'])[:2]; est = float(base) + 40 * float(inc)
    except ValueError:
        return 'rapid'
    return 'bullet' if est < 180 else 'blitz' if est < 600 else 'rapid'


def how_of(term, res, last_san):
    t = (term or '').lower()
    for k, v in (('checkmate', 'checkmated'), ('resign', 'resigned'), ('abandon', 'abandoned'), ('time', 'timeout'),
                 ('stalemate', 'stalemate'), ('repetition', 'repetition'), ('insufficient', 'insufficient'), ('agree', 'agreed'), ('50', '50move')):
        if k in t:
            return v
    if last_san.endswith('#'):
        return 'checkmated'
    return 'agreed' if res == 'D' else 'resigned'


def parse(path, me_names):
    pgn = open(path, encoding='utf-8', errors='replace').read()
    hd = headers(pgn); sans = movetext(pgn)
    if not sans:
        raise ValueError('no moves')
    if hd.get('FEN') or hd.get('SetUp') == '1':
        raise ValueError('set-up positions are not counted')
    uci = __import__('insights_builder').san_to_uci_list(sans)
    w, b = hd.get('White', '').strip(), hd.get('Black', '').strip()
    col = {'White': 'w', 'Black': 'b'}.get(hd.get('InsightsColor', ''))
    if not col:
        col = 'w' if w.lower() in me_names else 'b' if b.lower() in me_names else None
    if not col:
        raise ValueError('neither player is you (add [InsightsColor "White"] or "Black")')
    R = hd.get('Result', '*')
    res = 'D' if R == '1/2-1/2' else ('W' if (R == '1-0') == (col == 'w') else 'L') if R in ('1-0', '0-1') else None
    if not res:
        raise ValueError('unfinished game')
    d = (hd.get('UTCDate') or hd.get('Date') or '').replace('.', '-')
    tm = hd.get('UTCTime') or hd.get('EndTime') or ''
    try:
        if hd.get('UTCDate') and re.match(r'^\d\d:\d\d:\d\d$', tm):
            et = int(datetime.strptime(d + ' ' + tm + ' +0000', '%Y-%m-%d %H:%M:%S %z').timestamp())
        else:
            et = int(datetime.strptime(d + ' 12:00 +0300', '%Y-%m-%d %H:%M %z').timestamp())
    except ValueError:
        et = int(os.path.getmtime(path))
    n = lambda s: int(s) if (s or '').isdigit() and int(s) > 0 else None
    my, opp = (n(hd.get('WhiteElo')), n(hd.get('BlackElo'))) if col == 'w' else (n(hd.get('BlackElo')), n(hd.get('WhiteElo')))
    site_h = (hd.get('Link') or '') + ' ' + (hd.get('Site') or '')
    url = next((u for u in re.findall(r'https?://\S+', site_h)), '')
    site = 'Lichess' if 'lichess' in site_h.lower() else 'Chess.com'
    gid = 'm-' + hashlib.sha1((col + ' '.join(uci)).encode()).hexdigest()[:12]
    tcs = hd.get('TimeControl', '')
    tup = [gid, encode_tcn(uci), time_class(tcs), 'chess', col, res, how_of(hd.get('Termination'), res, sans[-1]), my, opp, et,
           hd.get('Opening') or __import__('insights_builder').fam(hd.get('ECOUrl')),
           tcs, None, '', url]
    meta = {'id': gid, 'rated': hd.get('Rated', 'true').lower() not in ('false', 'no', '0'), 'opp': b if col == 'w' else w,
            'eco': hd.get('ECO', ''), 'ecoUrl': hd.get('ECOUrl', ''), 'termination': hd.get('Termination', ''), 'clocks': [], 'tc': tcs,
            'site': site, 'manual': True}
    return tup, meta, uci


def load(me_names, real_keys, log=print):
    """Hand-added games not yet seen from chess.com/Lichess.
    real_keys: {(colour, 'uci uci ...'): [end_ts, ...]} of the fetched games; a match within 3 days is the same game."""
    out, seen = [], set()
    for p in sorted(glob.glob(os.path.join(GAMES_DIR, '*.pgn'))):
        try:
            tup, meta, uci = parse(p, me_names)
        except Exception as e:
            log(f'Added game {os.path.basename(p)} skipped: {e}'); continue
        if tup[0] in seen:
            continue
        seen.add(tup[0])
        if any(abs(t - tup[9]) < 3 * 86400 for t in real_keys.get((tup[4], ' '.join(uci)), ())):
            log(f'Added game {os.path.basename(p)} is now in the chess.com/Lichess download: using that copy'); continue
        out.append((tup, meta))
    return out
