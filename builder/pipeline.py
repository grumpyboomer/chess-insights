"""Chess insights pipeline: Stockfish evals + chess.com metadata -> SQLite, CSVs, app data JSON.
Pure Python (no external chess library)."""
import json, math, sqlite3, csv, re, sys, os
from collections import defaultdict, Counter
from datetime import datetime, timezone, timedelta
try:
    import brilliant, wintr
except ImportError:  # run from another folder
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import brilliant, wintr

T = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!?{~}(^)[_]@#$,./&-*++="
VAL = {'p': 1, 'n': 3, 'b': 3, 'r': 5, 'q': 9, 'k': 100}
PNAME = {'p': 'Pawn', 'n': 'Knight', 'b': 'Bishop', 'r': 'Rook', 'q': 'Queen', 'k': 'King'}
PIECES = 'pnbrqk'
RIYADH = timezone(timedelta(hours=3))
MATE = 10000
# 'wintr': every move classified with WintrChess's rules (expected-points loss, no Miss class).
# 'chesscom': chess.com-style win-chance thresholds plus Miss.
CLASSIFIER = os.environ.get('CLASSIFIER', 'chesscom')   # 'chesscom' (Dec 2026 report), 'wintr' (calibrated Oct 2026), 'lichess'
# chess.com's model, fitted on 177 of its Game Reviews (Dec 2026): expected points (EP) on a logistic curve whose slope
# grows with the mover's rating (brilliant.rating_k), and EP-loss bands. CC_K is the middle of that curve, for the
# places that judge a position without a player (the Trainer's "just as good" moves, the Tricky check).
CC_K = 0.0035
CC_BANDS = ((0.02, 'Excellent'), (0.05, 'Good'), (0.10, 'Inaccuracy'))   # >= 0.10: Mistake
CC_BLUNDER = 0.30       # a Mistake this large that also loses material, or allows a mate, is a Blunder
CC_GREAT_GAP, CC_GREAT_SECOND = 0.09, 0.67   # Great: the second-best move is this much worse, and not itself this good
CC_MISS_GIFT, CC_MISS_BACK = 0.10, 0.20   # Miss: the opponent's error gave you >= 0.10 EP, and you end no more than 0.20 below where you were before it
# Tricky (report 4.5): a Good move or Inaccuracy that sets a hard problem (a sacrifice or a tactical threat; not a retreat or
# a simple recapture) that most players at the replying player's rating would get wrong. "Most players" comes from Maia-2,
# a model of human moves by rating (insights_builder.tricky_pass): the share of its predicted replies that hold (lose
# < 0.10 EP against Stockfish's best reply) must be below TRICKY_P.
TRICKY_P = 0.5
TRICKY_V = 1             # bump to recompute every saved Tricky check
TRICKY_CAND = []         # filled by run(): (cache key, ply index, replying player's rating, mover's rating, time class)
ALT_CAND = []           # filled by run(): (cache key, ply index) of your mistakes and blunders, the Trainer's positions
ALT_LOSS = 0.02          # another move is "just as good" in the Trainer when it loses under 2 points of win chance against the best one
CONTEST = (15, 85)       # a position still in the balance: the mover's win chance (%). Mistakes barely register outside it
LOST, WON = 10, 90       # win chance (%) at which a position counts as lost / won, for comebacks and painful losses
ELO_K = 16               # chess.com's usual rating step (median over 4,600 of this player's rated games: 16.2)
DATA_FMT = 4             # bump when app_data.json or the detail files change shape, so an update rebuilds them
EP_K, EP_SHIFT = 0.002, 400   # expected-points curve, calibrated to chess.com reviews (see classification)


def decode_tcn(n):
    mv = []
    for i in range(0, len(n) - 1, 2):
        f, t = T.index(n[i]), T.index(n[i + 1])
        pr = ''
        if f > 63:
            return None
        if t > 63:
            pr = "qnrbkp"[(t - 64) // 3]
            t = f + (-8 if f < 16 else 8) + ((t - 1) % 3) - 1
        mv.append((f, t, pr))
    return mv


def sqname(i):
    return 'abcdefgh'[i % 8] + str(i // 8 + 1)


def color_of(p):
    return None if p is None else ('w' if p.isupper() else 'b')


KN = [(1, 2), (2, 1), (-1, 2), (-2, 1), (1, -2), (2, -1), (-1, -2), (-2, -1)]
KG = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)]
DIAG = [(1, 1), (1, -1), (-1, 1), (-1, -1)]
ORTH = [(1, 0), (-1, 0), (0, 1), (0, -1)]


def on(f, r):
    return 0 <= f < 8 and 0 <= r < 8


class Board:
    def __init__(self):
        b = [None] * 64
        back = 'RNBQKBNR'
        for f in range(8):
            b[f] = back[f]; b[8 + f] = 'P'; b[48 + f] = 'p'; b[56 + f] = back[f].lower()
        self.b = b

    def copy(self):
        c = Board.__new__(Board); c.b = self.b[:]; return c

    def apply(self, f, t, pr):
        b = self.b
        p = b[f]
        info = {'piece': p.lower() if p else None, 'capture': None, 'castle': None, 'promo': pr or None}
        if p is None:
            info['bad'] = True
            return info
        low = p.lower()
        cap = b[t]
        if low == 'p' and (f % 8) != (t % 8) and b[t] is None:
            ep = t + (-8 if p == 'P' else 8)
            cap = b[ep]; b[ep] = None
        if low == 'k' and abs(f - t) == 2:
            if t > f:
                b[f + 1] = b[f + 3]; b[f + 3] = None; info['castle'] = 'O-O'
            else:
                b[f - 1] = b[f - 4]; b[f - 4] = None; info['castle'] = 'O-O-O'
        b[t] = (pr.upper() if p == 'P' else pr) if pr else p
        b[f] = None
        info['capture'] = cap.lower() if cap else None
        return info

    def attacks_from(self, s):
        """Squares attacked by the piece on s."""
        b = self.b; p = b[s]
        if p is None:
            return []
        f, r = s % 8, s // 8
        low = p.lower(); out = []
        if low == 'p':
            dr = 1 if p == 'P' else -1
            for df in (-1, 1):
                if on(f + df, r + dr): out.append((r + dr) * 8 + f + df)
        elif low == 'n':
            for df, dr in KN:
                if on(f + df, r + dr): out.append((r + dr) * 8 + f + df)
        elif low == 'k':
            for df, dr in KG:
                if on(f + df, r + dr): out.append((r + dr) * 8 + f + df)
        else:
            dirs = (DIAG if low == 'b' else ORTH if low == 'r' else DIAG + ORTH)
            for df, dr in dirs:
                ff, rr = f + df, r + dr
                while on(ff, rr):
                    q = rr * 8 + ff; out.append(q)
                    if b[q] is not None: break
                    ff += df; rr += dr
        return out

    def attackers(self, s, col):
        res = []
        for q in range(64):
            p = self.b[q]
            if p is not None and color_of(p) == col and s in self.attacks_from(q):
                res.append(q)
        return res

    def king(self, col):
        k = 'K' if col == 'w' else 'k'
        return self.b.index(k) if k in self.b else -1

    def hanging(self, s):
        """Piece on s can be won: attacked and undefended, or attacked by a cheaper piece."""
        p = self.b[s]
        if p is None or p.lower() == 'k':
            return False
        col = color_of(p); opp = 'b' if col == 'w' else 'w'
        att = self.attackers(s, opp)
        if not att:
            return False
        defs = self.attackers(s, col)
        if not defs:
            return True
        return min(VAL[self.b[a].lower()] for a in att) < VAL[p.lower()]

    def fork_by(self, s):
        """Piece on s attacks >=2 enemy targets worth more than it, or undefended, or the king."""
        p = self.b[s]
        if p is None:
            return False
        col = color_of(p); opp = 'b' if col == 'w' else 'w'
        v = VAL[p.lower()]
        tg = 0
        for q in self.attacks_from(s):
            x = self.b[q]
            if x is None or color_of(x) != opp:
                continue
            xl = x.lower()
            if xl == 'k' or VAL[xl] > v or (VAL[xl] >= 3 and not self.attackers(q, opp)):
                tg += 1
        return tg >= 2

    def pin_by(self, s):
        """Sliding piece on s pins an enemy piece against a more valuable one (or the king)."""
        p = self.b[s]
        if p is None or p.lower() not in 'brq':
            return False
        col = color_of(p); opp = 'b' if col == 'w' else 'w'
        f, r = s % 8, s // 8
        low = p.lower()
        dirs = (DIAG if low == 'b' else ORTH if low == 'r' else DIAG + ORTH)
        for df, dr in dirs:
            ff, rr = f + df, r + dr; first = None
            while on(ff, rr):
                q = rr * 8 + ff; x = self.b[q]
                if x is not None:
                    if color_of(x) != opp: break
                    if first is None:
                        first = x
                    else:
                        if (x.lower() == 'k' or VAL[x.lower()] > VAL[first.lower()]) and first.lower() != 'k':
                            return True
                        break
                ff += df; rr += dr
        return False

    def new_pins(self, s, before):
        """Squares of enemy pieces (not pawns) that the slider on s pins now but weren't pinned by it before the move."""
        return self.pinned_pieces(s) - before

    def pinned_pieces(self, s):
        p = self.b[s]; out = set()
        if p is None or p.lower() not in 'brq':
            return out
        col = color_of(p); low = p.lower(); f, r = s % 8, s // 8
        for df, dr in (DIAG if low == 'b' else ORTH if low == 'r' else DIAG + ORTH):
            ff, rr = f + df, r + dr; first = None
            while on(ff, rr):
                q = rr * 8 + ff; x = self.b[q]
                if x is not None:
                    if color_of(x) == col: break
                    if first is None:
                        first = q
                    else:
                        a = self.b[first].lower()
                        if a not in 'pk' and (x.lower() == 'k' or VAL[x.lower()] > VAL[a]):
                            out.add(first)
                        break
                ff += df; rr += dr
        return out

    def npm(self):
        return sum(VAL[p.lower()] for p in self.b if p and p.lower() in 'nbrq')


def fen_board(b):
    rows = []
    for r in range(7, -1, -1):
        row = ''; e = 0
        for f in range(8):
            p = b.b[r * 8 + f]
            if p is None:
                e += 1
            else:
                if e: row += str(e); e = 0
                row += p
        if e: row += str(e)
        rows.append(row)
    return '/'.join(rows)


def in_check(b, col):
    k = b.king(col)
    return k >= 0 and bool(b.attackers(k, 'b' if col == 'w' else 'w'))


def to_san(b, f, t, pr, mate=False):
    """SAN for a legal move on board b (position before the move)."""
    p = b.b[f]
    if p is None:
        return '?'
    col = color_of(p); low = p.lower()
    if low == 'k' and abs(f - t) == 2:
        s = 'O-O' if t > f else 'O-O-O'
    else:
        cap = b.b[t] is not None or (low == 'p' and (f % 8) != (t % 8))
        if low == 'p':
            s = ('abcdefgh'[f % 8] + 'x' if cap else '') + sqname(t) + ('=' + pr.upper() if pr else '')
        else:
            others = []
            for q in range(64):
                if q != f and b.b[q] == p and t in b.attacks_from(q):
                    bb = b.copy(); bb.apply(q, t, '')
                    if not in_check(bb, col):
                        others.append(q)
            dis = ''
            if others:
                if all(q % 8 != f % 8 for q in others): dis = 'abcdefgh'[f % 8]
                elif all(q // 8 != f // 8 for q in others): dis = str(f // 8 + 1)
                else: dis = sqname(f)
            s = low.upper() + dis + ('x' if cap else '') + sqname(t)
    nb = b.copy(); nb.apply(f, t, pr)
    if mate:
        s += '#'
    elif in_check(nb, 'b' if col == 'w' else 'w'):
        s += '+'
    return s


def wp(cp):
    cp = max(-1000, min(1000, cp))
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


# Per-move accuracy is Lichess's formula. Averaged over a game it runs ~14 points above chess.com's accuracy, so game,
# phase, piece and move-number accuracies are rescaled to chess.com's scale: a straight line through "perfect play = 100",
# fitted on this player's chess.com-reviewed games from 2022 on (408 games, half of them within 3.6 points). A free
# line fits those games a hair better but tops out at 95 and squeezes good and bad games towards the middle.
ACC_SCALE, ACC_SHIFT = 1.95, -95.0


def cal_acc(mean_acc):
    return None if mean_acc is None else round(max(0.0, min(100.0, ACC_SCALE * mean_acc + ACC_SHIFT)), 2)


def cal_sum(total, n):  # a sum of per-move accuracies over n moves, rescaled the same way
    return round(ACC_SCALE * total + ACC_SHIFT * n, 1)


def move_acc(drop):
    return max(0.0, min(100.0, 103.1668 * math.exp(-0.04354 * drop) - 3.1669))


def book_plies(eco_url):
    """Plies in chess.com's named opening line (moves encoded at the end of the ECO URL)."""
    slug = (eco_url or '').split('/openings/')[-1]
    toks = slug.split('-')
    ply = 0; seen = False
    for t in toks:
        m = re.match(r'^(\d+)(\.\.\.|\.)(.*)$', t)
        if m:
            n = int(m.group(1)); black = m.group(2) == '...'
            ply = 2 * n if black else 2 * n - 1
            seen = True
            if not m.group(3):
                ply -= 1  # number with no move after it
        elif seen and re.match(r'^(O-O(-O)?|[KQRBN]?[a-h]?[1-8]?x?[a-h][1-8](=[QRBN])?)[+#]?$', t):
            ply += 1
    return ply if seen else 0


def sq_index(s):
    return 'abcdefgh'.index(s[0]) + 8 * (int(s[1]) - 1)


_BOOK = {}
START = 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq'   # chess.com sends the starting position with every game
# openings.tsv names a few openings twice; chess.com and most books say Petrov, not Russian Game
FAMILY = {'Englund Gambit Complex': 'Englund Gambit', 'Englund Gambit Complex Declined': 'Englund Gambit Declined', 'Giuoco Piano': 'Italian Game',
          "King's Pawn": "King's Pawn Game", "King's Pawn Opening": "King's Pawn Game", 'Russian Game': "Petrov's Defense"}


def opening_book():
    """{(position, side to move): (ECO code, name)} for every line in openings.tsv, the one book used for both sites."""
    if not _BOOK:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'openings.tsv'), encoding='utf-8') as fh:
            for line in fh:
                if line.startswith('#') or not line.strip(): continue
                eco, name, moves = line.rstrip('\n').split('\t')
                b = Board(); ms = moves.split()
                for u in ms: b.apply(sq_index(u[:2]), sq_index(u[2:4]), u[4:])
                _BOOK.setdefault((tuple(b.b), len(ms) % 2), (eco, name))
    return _BOOK


def find_opening(mv):
    """(ECO code, opening family, plies until the last position in the book, full name with the variation), found by position, so move order doesn't matter."""
    book, b, hit = opening_book(), Board(), ('', None, 0, None)
    for k, (f, t, pr) in enumerate(mv[:36]):
        b.apply(f, t, pr); x = book.get((tuple(b.b), (k + 1) % 2))
        if x:
            fam = re.split(r'[:,]', x[1])[0]; f2 = FAMILY.get(fam, fam); hit = (x[0], f2, k + 1, f2 + x[1][len(fam):])
    return hit


def phase_of(k, npm):
    if npm <= 26:
        return 'Endgame'
    return 'Opening' if k < 24 else 'Middlegame'


def pack_acc(vals):
    """Per-move accuracies (0-100, None = position already decided) as one character each, to keep the page's data small:
    91 levels from '#' up, skipping the backslash; a space means "left out". The page undoes it in eachMn()."""
    out = []
    for v in vals:
        if v is None:
            out.append(' '); continue
        c = 35 + round(max(0.0, min(100.0, v)) * 0.9)
        out.append(chr(c + 1 if c >= 92 else c))
    return ''.join(out).rstrip()


def pre_game_ratings(games_raw, skip):
    """chess.com reports both ratings after the game. Your rating before it is the one after your previous rated game at
    that speed; the opponent's is worked back with the usual Elo step (it reproduces your own changes to within a point)."""
    out, last = {}, {}
    for g in sorted(games_raw, key=lambda g: g[9] or 0):
        gid, tc, rules, res, my, opp = g[0], g[2], g[3], g[5], g[7], g[8]
        if rules != 'chess' or gid in skip or not my:
            continue
        before, last[tc] = last.get(tc), my
        S = {'W': 1.0, 'D': 0.5, 'L': 0.0}[res]
        if before is None:
            before = my
        o = opp
        for _ in range(3):
            if not opp: break
            o = opp + ELO_K * (S - 1 / (1 + 10 ** ((o - before) / 400)))
        out[gid] = (before, round(o) if opp else None)
    return out


def draw_kind(mv):
    """How a Lichess game with the bare status "draw" ended, from its moves: repetition, 50-move rule, insufficient
    material, or else agreed."""
    b = Board(); seen = Counter(); half = 0; rights = {'e1': 'KQ', 'h1': 'K', 'a1': 'Q', 'e8': 'kq', 'h8': 'k', 'a8': 'q'}; cr = 'KQkq'
    def key(turn, ep):
        return (tuple(b.b), turn, cr, ep)
    seen[key(0, None)] += 1; k = key(0, None)
    for i, (f, t, pr) in enumerate(mv):
        info = b.apply(f, t, pr)
        half = 0 if info['piece'] == 'p' or info['capture'] else half + 1
        for sq in (sqname(f), sqname(t)):
            for c in rights.get(sq, ''): cr = cr.replace(c, '')
        ep = None
        if info['piece'] == 'p' and abs(f - t) == 16:   # only counts when a pawn can really take
            foe = 'p' if i % 2 == 0 else 'P'
            if any(on(t % 8 + d, t // 8) and b.b[t + d] == foe for d in (-1, 1)): ep = (f + t) // 2
        k = key((i + 1) % 2, ep); seen[k] += 1
    if seen[k] >= 3:
        return 'repetition'
    if half >= 100:
        return '50move'
    left = [(p.lower(), (q % 8 + q // 8) % 2) for q, p in enumerate(b.b) if p and p.lower() != 'k']
    if len(left) == 0 or (len(left) == 1 and left[0][0] in 'nb') or (all(p == 'b' for p, _ in left) and len({c for _, c in left}) == 1):
        return 'insufficient'
    return 'agreed'


def swing(E, W, me, n, up):
    """[moves you had to play in a lost (or, up=True, won) position, shortest forced mate on the board then or 0]"""
    cnt, mate = 0, 0
    for k in range(me, n, 2):
        w = W[k] if me == 0 else 100 - W[k]
        if (w >= WON) if up else (w <= LOST):
            cnt += 1
        e = (E[k] if me == 0 else -E[k]) * (1 if up else -1)
        if e >= MATE - 50:
            mate = min(mate or 99, max(1, MATE - e))
    return [cnt, mate]


def shape_of(W, winner):
    """Classify a game's win% curve (White POV) into one of 7 shapes. winner: 1 White, -1 Black, 0 draw."""
    w = W[4:]
    if w and ((max(w) >= 95 and winner != 1) or (min(w) <= 5 and winner != -1)):
        return 'Giveaway'
    if len(W) < 12:
        return 'Sudden'
    drops = []
    for k in range(len(W) - 1):
        s = 1 if k % 2 == 0 else -1
        before = W[k] if s == 1 else 100 - W[k]
        after = W[k + 1] if s == 1 else 100 - W[k + 1]
        drops.append(before - after)
    big = sum(1 for d in drops if d >= 15)
    # lead changes between clearly winning states
    state = 0; changes = 0
    for x in w:
        st = 1 if x >= 75 else -1 if x <= 25 else 0
        if st != 0:
            if state != 0 and st != state:
                changes += 1
            state = st
    if changes >= 2 or (big >= 5 and changes >= 1):
        return 'Wild'
    if changes == 1:
        return 'Sharp'
    near = sum(1 for x in w if 35 <= x <= 65) / len(w)
    if near >= 0.85 and big == 0:
        return 'Balanced'
    first_big = next((k for k, d in enumerate(drops) if d >= 15), None)
    if first_big is not None and big <= 2:
        pre = W[4:first_big + 1] or [50]
        if all(35 <= x <= 65 for x in pre):
            return 'Sudden'
    # smooth: one side reached 70 and never fell back below 55 afterwards
    for k, x in enumerate(w):
        if x >= 70 and all(y >= 55 for y in w[k:]):
            return 'Smooth'
        if x <= 30 and all(y <= 45 for y in w[k:]):
            return 'Smooth'
    return 'Intense'


CATQ = {'Superbrilliant', 'Brilliant', 'Great', 'Tricky', 'Miss', 'Blunder', 'Mistake'}
CAT_CAP = {'Superbrilliant': 100000, 'Brilliant': 100000, 'Great': 100000, 'Tricky': 100000, 'Miss': 400, 'Blunder': 400, 'Mistake': 300}
QCODE = {'Brilliant': '!', 'Great': 'G', 'Best': 'S', 'Excellent': 'E', 'Good': 'D', 'Book': 'K', 'Inaccuracy': 'I', 'Mistake': 'M', 'Miss': 'X', 'Blunder': 'U', 'Superbrilliant': '$', 'Tricky': 'T'}
# Superbrilliant and Tricky are appended last so the older class positions in every q array stay the same
QUAL = ['Brilliant', 'Great', 'Best', 'Excellent', 'Good', 'Book', 'Inaccuracy', 'Mistake', 'Miss', 'Blunder', 'Superbrilliant', 'Tricky']
TACT = ['fork', 'pin', 'mate', 'freepiece']


def brilliant_plies(mv, E, best, mpv, book, ratings, me, count):
    """Ply indexes of a game's Brilliant moves. count: chess.com's own number for side `me`, or None when it isn't known."""
    scores = ({}, {})
    board = Board()
    for k, (f, t, pr) in enumerate(mv):
        s = k % 2; sign = 1 if s == 0 else -1; col = 'wb'[s]; ck = brilliant.rating_k(ratings[s])
        nb = board.copy(); nb.apply(f, t, pr)
        e0, e1 = sign * E[k], sign * E[k + 1]
        if k >= book and e1 < MATE and brilliant.worth_scoring(e0, e1, ck):
            mp = (mpv or {}).get(str(k))
            row = brilliant.features(board.b, nb.b, (f, t, pr), col, e0, e1, sign * mp[1] if mp and mp[1] is not None else None,
                                     k < len(best) and best[k] == sqname(f) + sqname(t) + (pr or ''), k, ratings[s])
            if row:
                scores[s][k] = brilliant.score(row)
        board = nb
    return brilliant.choose(scores[me], count) | brilliant.choose(scores[1 - me])


def run(analysis_path, meta_path, outdir, only=None):
    """only: a set of cache keys ('cc:<id>', 'li:<id>') to classify, just to collect TRICKY_CAND for them."""
    A = json.load(open(analysis_path))
    M = json.load(open(meta_path))
    meta = {m['id']: m for m in M['meta']}
    countries = {k.lower(): v for k, v in M['countries'].items()}
    games_raw = A['games']; analysis = A['analysis']
    games = []; moves_rows = []; events = []; catalog = []
    TRICKY_CAND.clear(); ALT_CAND.clear()
    pre = pre_game_ratings(games_raw, {m['id'] for m in M['meta'] if m.get('manual') or not m.get('rated', True)})
    # Book depth for opening links with no moves in them: the shortest known
    # line of the same name with moves, minus one ply.
    name_of = lambda u: re.split(r'-\d', (u or '').split('/openings/')[-1])[0]
    base_ply = {}
    for mm in M['meta']:
        bpv = book_plies(mm.get('ecoUrl', ''))
        if bpv:
            nm = name_of(mm.get('ecoUrl', ''))
            base_ply[nm] = min(base_ply.get(nm, 99), bpv)
    def book_depth(u):
        bpv = book_plies(u)
        if bpv:
            return bpv
        nm = (u or '').split('/openings/')[-1]
        cands = [v for k2, v in base_ply.items() if k2.startswith(nm)]
        return max(1, min(cands) - 1) if cands else 0
    jobs = []
    for g in games_raw:
        gid, tcn, tc, rules, col, res, how, my, opp, et, fam, tcs, cc_acc, setup, url = g
        rec = analysis.get(gid)
        m = meta.get(gid, {})
        end = datetime.fromtimestamp(et, RIYADH)
        base = {
            'id': gid, 'site': m.get('site', 'Chess.com'), 'url': url, 'end_ts': et, 'date': end.strftime('%Y-%m-%d'), 'hour': end.hour, 'weekday': end.strftime('%a'),
            'time_class': tc, 'time_control': tcs, 'rules': rules, 'rated': bool(m.get('rated', True)), 'color': 'White' if col == 'w' else 'Black',
            'result': res, 'how': how, 'my_rating': my, 'opp_rating': opp, 'opponent': m.get('opp', ''),
            'opp_country': countries.get((m.get('opp') or '').lower()), 'opening': fam or 'Unknown', 'eco': m.get('eco', ''), 'eco_url': m.get('ecoUrl', ''),
            'chesscom_accuracy': cc_acc, 'analyzed': False,
        }
        if gid in pre: base['my_pre'], base['opp_pre'] = pre[gid]
        if m.get('manual'): base['added'] = True   # added by hand on the site, until chess.com/Lichess sends it
        mv = [tuple(x) for x in decode_tcn(tcn)] if tcn and rules == 'chess' else []
        if mv and (setup or START).startswith(START): base['eco'], base['opening'], base['bk'], base['var'] = find_opening(mv)
        if not rec or rules != 'chess':
            games.append(base); continue
        try:
            bt, inc = (tcs.split('+') + ['0'])[:2]; bt = float(bt); inc = float(inc)
        except Exception:
            bt, inc = None, 0.0
        jobs.append((base, mv, rec['e'], rec['b'], 0 if col == 'w' else 1, m.get('clocks') or [], bt, inc,
                     book_depth(m.get('ecoUrl', '')), (A.get('mpv') or {}).get(gid) or {}, 'cc:' + gid, rec))
    # ---- Lichess games ----
    L = A.get('lichess') or {}
    lme = (L.get('user') or '').lower()
    lflags = L.get('flags') or {}
    SPEED = {'ultraBullet': 'bullet', 'bullet': 'bullet', 'blitz': 'blitz', 'rapid': 'rapid', 'classical': 'rapid', 'correspondence': 'daily'}
    HOW = {'mate': 'checkmated', 'resign': 'resigned', 'outoftime': 'timeout', 'timeout': 'abandoned', 'stalemate': 'stalemate', 'draw': 'draw'}
    for lg in L.get('games', []):
        rec = (L.get('analysis') or {}).get(lg['id'])
        pw, pb = lg['players']['white'], lg['players']['black']
        col = 'w' if (pw.get('user') or {}).get('id') == lme else 'b'
        mine, theirs = (pw, pb) if col == 'w' else (pb, pw)
        win = lg.get('winner')
        res = 'D' if not win else ('W' if win[0] == col else 'L')
        et = int((lg.get('lastMoveAt') or lg['createdAt']) / 1000)
        end = datetime.fromtimestamp(et, RIYADH)
        clk = lg.get('clock') or {}
        tcs = f"{clk.get('initial')}+{clk.get('increment')}" if clk else ''
        op = (lg.get('opening') or {})
        flag = (lflags.get((theirs.get('user') or {}).get('id') or '') or '')[:2].upper()
        base = {
            'id': 'li-' + lg['id'], 'site': 'Lichess', 'url': f"https://lichess.org/{lg['id']}" + ('/black' if col == 'b' else ''), 'end_ts': et,
            'date': end.strftime('%Y-%m-%d'), 'hour': end.hour, 'weekday': end.strftime('%a'),
            'time_class': SPEED.get(lg['speed'], lg['speed']), 'time_control': tcs, 'rules': 'chess', 'rated': bool(lg.get('rated')),
            'color': 'White' if col == 'w' else 'Black', 'result': res, 'how': HOW.get(lg['status'], lg['status']),
            # Lichess gives ratings before the game plus the change; chess.com gives them after the game. Keep "after"
            # for your rating (current rating, peaks, history) and "before" for comparing with the opponent.
            'my_rating': (mine.get('rating') or 0) + (mine.get('ratingDiff') or 0) if mine.get('rating') else None,
            'my_pre': mine.get('rating'), 'prov': bool(mine.get('provisional')),
            'opp_rating': theirs.get('rating'), 'opponent': (theirs.get('user') or {}).get('name', 'Anonymous'),
            'opp_country': flag if re.match(r'^[A-Z]{2}$', flag) else None, 'opening': (op.get('name') or 'Unknown').split(':')[0],
            'eco': op.get('eco', ''), 'eco_url': f"https://lichess.org/opening/{(op.get('name') or '').replace(' ', '_')}" if op.get('name') else '',
            'chesscom_accuracy': None, 'analyzed': False,
        }
        mv = [(sq_index(u[:2]), sq_index(u[2:4]), u[4:]) for u in lg['uci']]
        if res == 'D':   # Lichess only says "draw" (or that the time ran out, against too little material to win)
            if base['how'] == 'draw': base['how'] = draw_kind(mv)
            elif base['how'] == 'timeout': base['how'] = 'timevsinsufficient'
        if mv: base['eco'], base['opening'], base['bk'], base['var'] = find_opening(mv)
        if not rec:
            games.append(base); continue
        clocks = [c / 100 for c in (lg.get('clocks') or [])]
        jobs.append((base, mv, rec['e'], rec['b'], 0 if col == 'w' else 1, clocks, float(clk['initial']) if clk else None,
                     float(clk.get('increment', 0)) if clk else 0.0, int(op.get('ply') or 0), rec.get('mpv') or {}, 'li:' + lg['id'], rec))
    for base, mv, Eraw, B, me, clocks, bt, inc, bp, mpv, ckey, crec in jobs:
        gid = base['id']
        if only is not None and ckey not in only:
            continue
        tk = crec.get('tk') if crec.get('tkv') == TRICKY_V else None
        r_me = base.get('my_pre') or base.get('my_rating') or 1500; r_opp = base.get('opp_rating') or 1500
        prev_to = prev_cap = None   # where the last move landed, and the same if it captured something
        E = [0 if v is None else v for v in Eraw]
        n = len(mv)
        if n == 0 or len(E) != n + 1:
            games.append(base); continue
        W = [wp(e) for e in E]
        board = Board()
        brill = brilliant_plies(mv, E, B, mpv, bp, (r_me, r_opp) if me == 0 else (r_opp, r_me), me, brilliant.known_count(gid)) if CLASSIFIER == 'chesscom' else ()
        d_san, d_cls, d_best, d_tk, d_tac, d_alt = [], [], [], {}, [], {}
        stats = {s: {'acc': [], 'cpl': [], 'q': Counter(), 'piece_n': Counter(), 'piece_acc': defaultdict(float),
                     'phase_n': Counter(), 'phase_acc': defaultdict(float),
                     't_opp': Counter(), 't_found': Counter(), 'hang': Counter(), 'free_opp': 0, 'free_taken': 0,
                     'time': [], 'castle': None, 'castle_ply': None, 'mn': [], 'phc_n': Counter(), 'phc_acc': defaultdict(float), 'phc_bl': Counter()} for s in (0, 1)}
        prev_drop = [0.0, 0.0]
        for k, (f, t, pr) in enumerate(mv):
            s = k % 2
            sign = 1 if s == 0 else -1
            S = stats[s]
            colS = 'w' if s == 0 else 'b'
            e_before = sign * E[k]; e_after = sign * E[k + 1]
            w_before = W[k] if s == 0 else 100 - W[k]
            w_after = W[k + 1] if s == 0 else 100 - W[k + 1]
            drop = max(0.0, w_before - w_after)
            acc = move_acc(drop)
            cpl = max(0, max(-1000, min(1000, e_before)) - max(-1000, min(1000, e_after)))
            npm_k = board.npm()
            ph = phase_of(k, npm_k)
            played = sqname(f) + sqname(t) + (pr or '')
            best = B[k] if k < len(B) else None
            if best and not re.match(r'^[a-h][1-8][a-h][1-8]', best):
                best = None
            is_best = best == played
            # --- tactics opportunities, judged on the position before the move ---
            flags = {}
            if best and re.match(r'^[a-h][1-8][a-h][1-8]', best):
                bf = 'abcdefgh'.index(best[0]) + 8 * (int(best[1]) - 1)
                bt_ = 'abcdefgh'.index(best[2]) + 8 * (int(best[3]) - 1)
                bb = board.copy(); bi = bb.apply(bf, bt_, best[4:] or '')
                best_fork = (not bi.get('bad')) and bb.fork_by(bt_)
                # a pin worth finding: a quiet move that newly pins a piece (not a pawn) to something more valuable
                best_pin = (not bi.get('bad')) and not bi['capture'] and bool(bb.new_pins(bt_, board.pinned_pieces(bf)))
            else:
                best_fork = best_pin = False
            # free pieces of the opponent, capturable now
            opp_col = 'b' if colS == 'w' else 'w'
            free_sq = [q for q in range(64) if board.b[q] and color_of(board.b[q]) == opp_col and board.b[q].lower() in 'nbrq' and board.hanging(q)]
            best_takes_free = bool(best and re.match(r'^[a-h][1-8][a-h][1-8]', best)) and sq_index(best[2:4]) in free_sq
            mate_avail = e_before >= MATE - 50
            # --- play the move ---
            nb = board.copy(); info = nb.apply(f, t, pr)
            played_fork = nb.fork_by(t); played_pin = nb.pin_by(t)
            tac = lambda i, ok: d_tac.append((k + 1) * 8 + i * 2 + int(ok)) if s == me else None   # for the page's lists
            if best_fork:
                S['t_opp']['fork'] += 1
                ok = played_fork and drop < 5
                if ok: S['t_found']['fork'] += 1
                events.append((gid, k, s, 'fork', ok)); tac(0, ok)
            if best_pin:
                S['t_opp']['pin'] += 1
                ok = drop < 5 and not info['capture'] and bool(nb.new_pins(t, board.pinned_pieces(f)))
                if ok: S['t_found']['pin'] += 1
                events.append((gid, k, s, 'pin', ok)); tac(1, ok)
            if mate_avail:
                S['t_opp']['mate'] += 1
                ok = e_after >= MATE - 50
                if ok: S['t_found']['mate'] += 1
                events.append((gid, k, s, 'mate', ok)); tac(2, ok)
            if best_takes_free and sq_index(best[2:4]) != prev_cap:   # taking back where they just took isn't a find
                S['t_opp']['freepiece'] += 1
                ok = t in free_sq and drop < 5
                if ok: S['t_found']['freepiece'] += 1
                events.append((gid, k, s, 'freepiece', ok)); tac(3, ok)
            # my own pieces left hanging (and it cost something)
            hung = None
            if drop >= 10:
                own = [q for q in range(64) if nb.b[q] and color_of(nb.b[q]) == colS and nb.b[q].lower() in 'pnbrq' and nb.hanging(q)]
                if own:
                    hung = max((nb.b[q].lower() for q in own), key=lambda x: VAL[x])
                    S['hang'][hung] += 1
            # sacrifice: after the move, one of my pieces (knight or better) is en prise that
            # wasn't before, and the move didn't win material of at least that value
            before_hang = {q2 for q2 in range(64) if board.b[q2] and color_of(board.b[q2]) == colS and board.b[q2].lower() in 'nbrq' and board.hanging(q2)}
            after_hang = [q2 for q2 in range(64) if nb.b[q2] and color_of(nb.b[q2]) == colS and nb.b[q2].lower() in 'nbrq' and nb.hanging(q2)
                          and not (q2 == t and f in before_hang) and q2 not in before_hang]
            sac_val = max((VAL[nb.b[q2].lower()] for q2 in after_hang), default=0)
            sac = sac_val >= 3 and VAL.get(info['capture'] or 'x', 0) < sac_val
            # only-move check from the MultiPV-2 pass: gap between best and second-best for the mover
            gap = None
            mp = mpv.get(str(k)) if mpv else None
            if mp and mp[0] is not None and mp[1] is not None:
                gap = (wp(sign * mp[0]) - wp(sign * mp[1]))
            opp_err = prev_drop[1 - s]
            # --- Great / Brilliant / Forced: WintrChess rules (ported in wintr.py) ---
            mate_before = abs(E[k]) >= MATE - 50
            mate_after_any = abs(E[k + 1]) >= MATE - 50
            second_cp = sign * mp[1] if mp and mp[1] is not None else None
            after_cp = sign * E[k + 1]
            forced = wintr.is_forced(board.b, colS)
            checkmate = mate_after_any and after_cp >= MATE - 1
            candidate = wintr.critical_candidate(board.b, colS, second_cp, after_cp, pr, not mate_after_any)
            cap_type = info['capture']
            # --- point loss, with WintrChess's handling of mate scores ---
            q = None
            if mate_before and mate_after_any:
                pb, pa = sign * E[k], after_cp          # mover's view; +ve = mover mates
                if pb > 0 and pa < 0:
                    q = 'Mistake' if (MATE - abs(pa)) > 3 else 'Blunder'
                else:
                    mb, ma = MATE - abs(pb), MATE - abs(pa)   # moves to mate
                    loss = (ma - mb) if pb > 0 else (mb - ma)
                    if pb < 0:   # being mated: chess.com flags letting the mate come 2+ moves sooner
                        q = 'Best' if loss <= 0 else 'Excellent' if loss < 2 else 'Inaccuracy'
                    else:
                        q = 'Best' if loss < 0 or pb > 0 and ma <= mb - 1 else 'Excellent' if loss < 2 else 'Good' if loss < 7 else 'Inaccuracy'
            elif mate_before and not mate_after_any:
                q = 'Excellent' if after_cp >= 800 else 'Good' if after_cp >= 400 else 'Inaccuracy' if after_cp >= 200 else 'Mistake' if after_cp >= 0 else 'Blunder'
            elif not mate_before and mate_after_any:
                mate_in = MATE - abs(after_cp)
                q = 'Best' if after_cp > 0 else 'Blunder' if mate_in <= 2 else 'Mistake' if mate_in <= 5 else 'Inaccuracy'
            # --- classification ---
            if CLASSIFIER == 'chesscom':
                # EP loss vs the engine's best move on the mover's own curve. Mistake from 0.10; Blunder when it is large
                # and loses material or allows a mate; Miss when it lets the opponent's error go. Book and Forced override.
                ck = brilliant.rating_k(r_me if s == me else r_opp)
                cep = lambda cp: (1.0 if cp > 0 else 0.0) if abs(cp) >= MATE - 50 else brilliant.win(cp, ck)
                ep_b, ep_a = cep(sign * E[k]), cep(after_cp)
                loss = max(0.0, ep_b - ep_a)
                if k < bp:
                    q = 'Book'
                elif forced or checkmate or is_best:
                    q = 'Best'
                elif q is None or q in ('Inaccuracy', 'Mistake', 'Blunder'):
                    if not (mate_before and mate_after_any and ep_b == ep_a):   # both mates for the same side: keep the mate rule above
                        q = next((lab for cut, lab in CC_BANDS if loss < cut), 'Mistake') if loss > 0.0005 else 'Best'
                    if q in ('Mistake', 'Blunder'):
                        q = 'Mistake'
                        if loss >= CC_BLUNDER:
                            mate_against = mate_after_any and after_cp < 0
                            rep_ = B[k + 1] if k + 1 < len(B) else None
                            tactic = False
                            if rep_ and re.match(r'^[a-h][1-8][a-h][1-8]', rep_):
                                rf, rt = sq_index(rep_[:2]), sq_index(rep_[2:4])
                                tgt = nb.b[rt]
                                if tgt and color_of(tgt) == colS and tgt.lower() != 'k':
                                    tactic = True          # the best reply wins material straight away
                                else:
                                    rb = nb.copy(); ri = rb.apply(rf, rt, rep_[4:] or '')
                                    tactic = (not ri.get('bad')) and (rb.fork_by(rt) or in_check(rb, colS))
                            own_hang = any(nb.b[q2] and color_of(nb.b[q2]) == colS and nb.b[q2].lower() in 'pnbrq' and nb.hanging(q2) for q2 in range(64))
                            if mate_against or tactic or own_hang:
                                q = 'Blunder'      # otherwise a big drop with no material or mate behind it
                        if k and ep_b - cep(sign * E[k - 1]) >= CC_MISS_GIFT and ep_a >= cep(sign * E[k - 1]) - CC_MISS_BACK:
                            q = 'Miss'             # the opponent erred and you let it go
            elif CLASSIFIER == 'wintr':
                # WintrChess (shared/src/lib/reporter/classify.ts): forced, theory, checkmate, top move = best,
                # otherwise mate rules above or expected-points loss (gradient 0.0035). No "Miss" class.
                if k < bp:
                    q = 'Book'
                elif forced or checkmate or is_best:
                    q = 'Best'
                elif q is None:
                    # Expected-points curve calibrated to chess.com: WintrChess uses 1/(1+e^(-0.0035 cp)) with
                    # cut-offs 1 / 4.5 / 8 / 12 / 22%, which keeps 99% of chess.com's good moves good but flags only
                    # 62% of its bad ones. chess.com is stricter when you are already worse and more lenient when
                    # winning, so the curve is flatter (0.002) and centred 4 pawns towards the losing side. Fitted
                    # on 30 chess.com-reviewed games and checked game by game on held-out games:
                    # 92% of good moves stay good, 88% of bad moves are flagged.
                    ep = lambda cp: 1 / (1 + math.exp(-EP_K * max(-5000, min(5000, cp + EP_SHIFT))))
                    loss = max(0.0, ep(sign * E[k]) - ep(after_cp))
                    q = ('Best' if loss < 0.002 else 'Excellent' if loss < 0.015 else 'Good' if loss < 0.025
                         else 'Inaccuracy' if loss < 0.06 else 'Mistake' if loss < 0.24 else 'Blunder')
            elif k < bp:
                q = 'Book'
            elif forced or checkmate:
                q = 'Best'
            elif q is None or q in ('Mistake', 'Blunder', 'Inaccuracy'):
                if q is None:
                    if opp_err >= 10 and w_before >= 65 and drop >= 10:
                        q = 'Miss'      # opponent erred, you had a winning chance, you let it go
                    elif is_best:
                        q = 'Best'
                    elif drop >= 20:
                        q = 'Blunder'
                    elif drop >= 10:
                        q = 'Mistake'
                    elif drop >= 5:
                        q = 'Inaccuracy'
                    elif drop < 0.5:
                        q = 'Best'
                    elif drop < 2:
                        q = 'Excellent'
                    else:
                        q = 'Good'
            cc_mode = CLASSIFIER == 'chesscom'
            if q == 'Best' and is_best and k >= bp and not forced and not checkmate:
                if cc_mode:
                    # Great: the only good move. Not a recapture, not simply taking a free piece, not while mating or clearly worse
                    if (second_cp is not None and t != prev_cap and -150 <= sign * E[k] < MATE - 50
                            and ep_b - cep(second_cp) >= CC_GREAT_GAP and cep(second_cp) < CC_GREAT_SECOND
                            and not (cap_type and t in free_sq)):
                        q = 'Great'
                else:
                    second_loss = (wp(sign * mp[0]) - wp(sign * mp[1])) if mp and mp[0] is not None and mp[1] is not None and abs(mp[1]) < MATE - 50 else (
                        100.0 if mp and mp[1] is not None and sign * mp[1] <= -(MATE - 50) else None)
                    if wintr.is_critical(board.b, (f, t, pr, cap_type), colS, candidate, after_cp >= MATE - 50, second_loss, wintr.GREAT_GAP):
                        q = 'Great'
            if cc_mode:
                if k in brill:
                    q = 'Brilliant'
            # Brilliant and Superbrilliant for CLASSIFIER=wintr and lichess: WintrChess's rule (classify.ts + classification/brilliant.ts,
            # ported in wintr.py). Superbrilliant: also the top move, and the second-best loses at least GREAT_GAP points of win chance.
            elif (k >= bp and not forced and not (in_check(nb, opp_col) and not wintr.legal_moves(nb.b, opp_col))
                    and (is_best or wintr.point_loss_best(E[k], E[k + 1], colS))
                    and wintr.is_brilliant(board.b, nb.b, (f, t, pr, cap_type), colS, candidate)):
                sl2 = (wp(sign * mp[0]) - wp(sign * mp[1])) if mp and mp[0] is not None and mp[1] is not None and abs(mp[1]) < MATE - 50 else (
                    100.0 if mp and mp[1] is not None and sign * mp[1] <= -(MATE - 50) else None)
                q = 'Superbrilliant' if (is_best and sl2 is not None and sl2 >= wintr.GREAT_GAP) else 'Brilliant'
            # Tricky: a Good move or Inaccuracy that sets a problem, judged by the human-move model's replies
            tr = None
            if cc_mode and q in ('Good', 'Inaccuracy') and k >= bp and not forced and k + 1 < n + 1:
                fr_r, to_r = f // 8, t // 8
                retreat = (info['piece'] or 'p') not in 'pk' and (to_r < fr_r if colS == 'w' else to_r > fr_r)
                recapture = bool(info['capture']) and t == prev_to
                gives_check = in_check(nb, opp_col)
                was_hanging = {q2 for q2 in range(64) if board.b[q2] and color_of(board.b[q2]) == opp_col and board.b[q2].lower() in 'nbrq' and board.hanging(q2)}
                new_target = any(nb.b[q2] and color_of(nb.b[q2]) == opp_col and nb.b[q2].lower() in 'nbrq' and nb.hanging(q2) and q2 not in was_hanging for q2 in range(64))
                threat = gives_check or played_fork or played_pin or new_target
                if (sac or threat) and not recapture and not (retreat and not gives_check):
                    TRICKY_CAND.append((ckey, k, r_opp if s == me else r_me, r_me if s == me else r_opp, base['time_class']))
                    tr = tk.get(str(k)) if tk else None
                    if tr and tr[0] is not None and tr[0] < TRICKY_P:
                        q = 'Tricky'
                        d_tk[str(k)] = tr
            prev_drop[s] = drop; prev_to = t; prev_cap = t if info['capture'] else None
            if s == me and q in CATQ:
                mate_after = abs(E[k + 1]) == MATE
                try:
                    b_san = None
                    if best and re.match(r'^[a-h][1-8][a-h][1-8]', best):
                        b_san = to_san(board, sq_index(best[:2]), sq_index(best[2:4]), best[4:])
                    catalog.append({'g': gid, 'ts': base['end_ts'], 'ply': k + 1, 'q': q, 'fen': fen_board(board), 'turn': colS,
                                    'uci': played, 'san': to_san(board, f, t, pr, mate_after), 'best': best if not is_best else None, 'best_san': b_san if not is_best else None,
                                    'eb': E[k], 'ea': E[k + 1], 'wb': round(w_before, 1), 'wa': round(w_after, 1), 'phase': ph, 'mn': k // 2 + 1,
                                    **({'tk': tr[:3]} if q == 'Tricky' else {})})
                except Exception:
                    pass
            S['q'][q] += 1
            S['acc'].append(acc); S['cpl'].append(cpl)
            pc = info['piece'] or 'p'
            S['piece_n'][pc] += 1; S['piece_acc'][pc] += acc
            S['phase_n'][ph] += 1; S['phase_acc'][ph] += acc
            mn = k // 2 + 1
            contested = CONTEST[0] <= w_before <= CONTEST[1]
            S['mn'].append(acc if contested else None)
            if contested:
                S['phc_n'][ph] += 1; S['phc_acc'][ph] += acc; S['phc_bl'][ph] += q == 'Blunder'
            if s == me and q in ('Mistake', 'Blunder') and best and not is_best and e_before >= -300:   # same rule as the Trainer page
                ALT_CAND.append((ckey, k))
                al = (crec.get('alt') or {}).get(str(k))
                if al: d_alt[str(k)] = ' '.join(al)
            if info['castle'] and S['castle'] is None:
                S['castle'] = info['castle']; S['castle_ply'] = k; S['castle_phase'] = ph
            spent = None
            if k < len(clocks) and bt is not None:
                prevc = clocks[k - 2] if k >= 2 else bt
                spent = max(0.0, round(prevc - clocks[k] + (inc if k >= 2 else 0), 1))
                S['time'].append(spent)
            moves_rows.append({'game_id': gid, 'ply': k + 1, 'move_number': mn, 'side': 'White' if s == 0 else 'Black', 'is_me': int(s == me),
                               'uci': played, 'piece': PNAME[pc], 'capture': PNAME[info['capture']] if info['capture'] else '', 'castle': info['castle'] or '',
                               'best_move': best or '', 'is_best': int(is_best), 'eval_before_cp': E[k], 'eval_after_cp': E[k + 1],
                               'winpct_before': round(w_before, 1), 'winpct_after': round(w_after, 1), 'winpct_drop': round(drop, 1),
                               'accuracy': round(acc, 1), 'cpl': cpl, 'classification': q, 'phase': ph,
                               'clock_after_s': clocks[k] if k < len(clocks) else None, 'time_spent_s': spent, 'left_hanging': PNAME[hung] if hung else ''})
            d_san.append(to_san(board, f, t, pr, abs(E[k + 1]) >= MATE - 50 and sign * E[k + 1] > 0 and not wintr.legal_moves(nb.b, opp_col)))
            d_cls.append(QCODE[q]); d_best.append(best or '')
            board = nb
        end_phase = phase_of(n - 1, board.npm())
        shape = shape_of(W, 0 if base['result'] == 'D' else 1 if (base['result'] == 'W') == (me == 0) else -1)
        mineS, oppS = stats[me], stats[1 - me]
        mean = lambda a: round(sum(a) / len(a), 2) if a else None
        # first to leave book
        left_first = None; my_book = None
        bk = base.pop('bk', 0)   # measured in the shared book; bp (the site's own line) only decides which moves are classed Book
        if bk and bk < n:
            left_first = 'me' if bk % 2 == me else 'opp'
            my_book = sum(1 for k in range(bk) if k % 2 == me)

        def pack(S):
            return {
                'acc': cal_acc(mean(S['acc'])), 'acpl': mean(S['cpl']), 'n': len(S['acc']),
                'q': [S['q'][x] for x in QUAL],
                'pn': [S['piece_n'][x] for x in PIECES], 'pa': [cal_sum(S['piece_acc'][x], S['piece_n'][x]) for x in PIECES],
                'phn': [S['phase_n'][x] for x in ('Opening', 'Middlegame', 'Endgame')],
                'pha': [cal_sum(S['phase_acc'][x], S['phase_n'][x]) for x in ('Opening', 'Middlegame', 'Endgame')],
                'to': [S['t_opp'][x] for x in TACT], 'tf': [S['t_found'][x] for x in TACT],
                'hang': [S['hang'][x] for x in 'pnbrq'],
                'castle': S['castle'], 'castle_phase': S.get('castle_phase'),
                'tpm': mean(S['time']),
                'mn': pack_acc(S['mn']),   # one character per move, positions still in the balance only
                'phc': [v for x in ('Opening', 'Middlegame', 'Endgame') for v in (S['phc_n'][x], cal_sum(S['phc_acc'][x], S['phc_n'][x]), S['phc_bl'][x])],
            }
        mp, op_ = pack(mineS), pack(oppS)
        base['detail'] = {'san': ' '.join(d_san), 'uci': ' '.join(x[0] for x in [(sqname(f2) + sqname(t2) + p2,) for f2, t2, p2 in mv]),
                          'ev': [max(-MATE, min(MATE, int(v))) for v in E], 'cls': ''.join(d_cls), 'best': ' '.join(b2 or '-' for b2 in d_best)}
        if d_tk:  # Tricky moves: [share of likely replies that hold, Maia-2's top reply, its probability, whether it holds]
            base['detail']['tk'] = d_tk
        if d_tac:   # your tactics: ply * 8 + motif index (TACT) * 2 + found
            base['detail']['tac'] = d_tac
        if d_alt:   # Trainer: other moves that are just as good as Stockfish's first choice, by ply index
            base['detail']['alt'] = d_alt
        if clocks:  # remaining clock after each move, for the game review's player clocks
            base['detail'].update({'clk': [round(float(c), 1) for c in clocks[:n]], 'clk0': bt, 'inc': inc})
        base.update({'analyzed': True, 'plies': n, 'shape': shape, 'end_phase': end_phase, 'book_plies': bk,
                     'left_book_first': left_first, 'my_book_moves': my_book, 'me': mp, 'opp': op_,
                     'best_winpct': round(max((W[k] if me == 0 else 100 - W[k]) for k in range(min(10, n), n + 1)), 1) if n > 10 else None,
                     'worst_winpct': round(min((W[k] if me == 0 else 100 - W[k]) for k in range(min(10, n), n + 1)), 1) if n > 10 else None})
        end_w = W[n] if me == 0 else 100 - W[n]
        if base['result'] == 'W' and end_w >= 50:   # a comeback is won on the board: a flag win from a lost position isn't one
            base['low'] = swing(E, W, me, n, False)
        elif base['result'] == 'L':
            base['high'] = swing(E, W, me, n, True)
        games.append(base)
    catalog.sort(key=lambda c: -c['ts'])
    keep = Counter(); cat = []
    for c in catalog:
        if keep[c['q']] < CAT_CAP[c['q']]:
            keep[c['q']] += 1; c.pop('ts'); cat.append(c)
    return games, moves_rows, events, M.get('stats', {}), cat


def write_outputs(games, moves_rows, events, stats, outdir):
    os.makedirs(outdir, exist_ok=True)
    # --- SQLite ---
    dbp = os.path.join(outdir, 'abdh2005_chess.db')
    if os.path.exists(dbp): os.remove(dbp)
    con = sqlite3.connect(dbp)
    gcols = ['id', 'site', 'url', 'date', 'hour', 'weekday', 'time_class', 'time_control', 'rules', 'rated', 'color', 'result', 'how', 'my_rating', 'opp_rating',
             'opponent', 'opp_country', 'opening', 'eco', 'chesscom_accuracy', 'analyzed', 'plies', 'shape', 'end_phase', 'book_plies', 'left_book_first',
             'my_book_moves', 'best_winpct', 'worst_winpct']
    extra = ['my_accuracy', 'opp_accuracy', 'my_acpl', 'opp_acpl', 'my_blunders', 'my_mistakes', 'my_inaccuracies', 'opp_blunders', 'my_castle', 'my_castle_phase', 'opp_castle', 'my_avg_time_per_move']
    con.execute('CREATE TABLE games (' + ','.join(c + (' PRIMARY KEY' if c == 'id' else '') for c in gcols + extra) + ')')
    grows = []
    for g in games:
        r = [g.get(c) for c in gcols]
        if g.get('analyzed'):
            me, op = g['me'], g['opp']
            qi = {x: i for i, x in enumerate(QUAL)}
            r += [me['acc'], op['acc'], me['acpl'], op['acpl'], me['q'][qi['Blunder']] + me['q'][qi['Miss']], me['q'][qi['Mistake']], me['q'][qi['Inaccuracy']],
                  op['q'][qi['Blunder']] + op['q'][qi['Miss']], me['castle'], me['castle_phase'], op['castle'], me['tpm']]
        else:
            r += [None] * len(extra)
        grows.append(r)
    con.executemany('INSERT INTO games VALUES (' + ','.join('?' * len(gcols + extra)) + ')', grows)
    mcols = list(moves_rows[0].keys()) if moves_rows else []
    if mcols:
        con.execute('CREATE TABLE moves (' + ','.join(mcols) + ')')
        con.executemany('INSERT INTO moves VALUES (' + ','.join('?' * len(mcols)) + ')', [[m[c] for c in mcols] for m in moves_rows])
        con.execute('CREATE INDEX moves_game ON moves(game_id)')
    con.execute('CREATE TABLE tactics (game_id, ply, side, motif, found)')
    con.executemany('INSERT INTO tactics VALUES (?,?,?,?,?)', [(g, k + 1, 'White' if s == 0 else 'Black', mo, int(ok)) for g, k, s, mo, ok in events])
    con.commit(); con.close()
    # --- CSVs ---
    with open(os.path.join(outdir, 'abdh2005_games.csv'), 'w', newline='') as fh:
        w = csv.writer(fh); w.writerow(gcols + extra); w.writerows(grows)
    if mcols:
        with open(os.path.join(outdir, 'abdh2005_moves.csv'), 'w', newline='') as fh:
            w = csv.DictWriter(fh, mcols); w.writeheader(); w.writerows(moves_rows)
    return dbp


CC_URL = 'https://www.chess.com/game/live/'


def app_data(games, stats):
    """Compact per-game rows for the page; everything is added up there. Empty fields are left out."""
    G = []
    for g in games:
        if g['rules'] != 'chess':
            continue
        row = {k: g[k] for k in ('id', 'site', 'url', 'end_ts', 'date', 'hour', 'weekday', 'time_class', 'rated', 'color', 'result', 'how', 'my_rating', 'opp_rating',
                                 'opponent', 'opp_country', 'opening', 'eco', 'plies', 'shape', 'end_phase', 'book_plies', 'left_book_first',
                                 'my_book_moves', 'low', 'high', 'analyzed', 'my_pre', 'opp_pre', 'prov', 'added', 'var') if g.get(k) not in (None, '')}
        if row.get('url') == CC_URL + g['id']: del row['url']   # the page rebuilds it from the id
        if row.get('var') == row.get('opening'): row.pop('var', None)   # no variation: the family name says it all
        if not row.get('prov'): row.pop('prov', None)
        for a, b in (('low', 0), ('high', 0)):
            if row.get(a) and not row[a][b]: del row[a]
        if g.get('analyzed'):
            row['me'], row['op'] = ({k: v for k, v in x.items() if k != 'acpl' and v is not None} for x in (g['me'], g['opp']))
        G.append(row)
    return {'fmt': DATA_FMT, 'games': G, 'stats': stats, 'qual': QUAL, 'tact': TACT, 'acc_fit': [ACC_SCALE, ACC_SHIFT]}


def detail_data(games):
    return {g['id']: g['detail'] for g in games if g.get('detail')}


RECENT_DAYS = 200   # enough for "Last 3 months" compared with the 3 before; the page opens on the last 7 days


def write_recent(app, outdir):
    """The newest games only (recent.json), so the page can show itself before the whole archive has arrived."""
    G = app['games']
    cut = max((g['end_ts'] for g in G), default=0) - RECENT_DAYS * 86400
    n = {'cc': 0, 'li': 0, 'ins': 0, 'tc': defaultdict(int)}
    for g in G:
        n['cc' if g['site'] == 'Chess.com' else 'li'] += 1
        if g.get('analyzed'):
            n['tc'][g['time_class']] += 1; n['ins'] += g.get('plies', 0) >= 20
    with open(os.path.join(outdir, 'recent.json'), 'w') as fh:
        json.dump({**app, 'games': [g for g in G if g['end_ts'] >= cut], 'part': {'from': cut, 'n': n}}, fh, separators=(',', ':'))


def write_detail_months(app, detail, outdir):
    """The move-by-move data, one file per month (detail/2026-12.json), so the page only loads the months it needs."""
    d = os.path.join(outdir, 'detail'); os.makedirs(d, exist_ok=True)
    for f in os.listdir(d):
        if f.endswith('.json'): os.remove(os.path.join(d, f))
    by = defaultdict(dict)
    for g in app['games']:
        if g['id'] in detail: by[g['date'][:7]][g['id']] = detail[g['id']]
    for m, x in by.items():
        with open(os.path.join(d, m + '.json'), 'w') as fh:
            json.dump(x, fh, separators=(',', ':'))
    return sorted(by)


if __name__ == '__main__':
    a, m, out = sys.argv[1:4]
    games, moves_rows, events, stats, cat = run(a, m, out)
    dbp = write_outputs(games, moves_rows, events, stats, out)
    ad = app_data(games, stats)
    if len(sys.argv) > 4:
        mp = json.load(open(sys.argv[4]))
        ad['map'] = {'topo': mp['topo'], 'codes': mp['codes']}
    ad['months'] = write_detail_months(ad, detail_data(games), out)
    json.dump(ad, open(os.path.join(out, 'app_data.json'), 'w'), separators=(',', ':'))
    json.dump(detail_data(games), open(os.path.join(out, 'detail.json'), 'w'), separators=(',', ':'))
    an = [g for g in games if g.get('analyzed')]
    print('games', len(games), 'analyzed', len(an), 'moves', len(moves_rows), 'events', len(events))
    print('shapes', Counter(g['shape'] for g in an).most_common())
    print('end phase', Counter(g['end_phase'] for g in an).most_common())
