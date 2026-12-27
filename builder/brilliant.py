"""Brilliant moves, trained on Chess.com's own labels (Dec 2026).

A gradient-boosted tree model (brilliant_model.json, plain numbers) scores how likely Chess.com is to call a move
Brilliant. It was trained on brilliants and look-alikes from streamers' and other players' games whose exact Chess.com
labels are known, and on the player's own games whose Brilliant count is known. Where Chess.com's own Brilliant count for a game is known (chesscom_brilliants.json, read from the
panel it shows after a game, your side only), that count decides how many there are and the score only picks which moves.
Boards are wintr.py's lists of 64 FEN characters; no chess library needed."""
import json, math, os
import wintr

HERE = os.path.dirname(os.path.abspath(__file__))
V = {'p': 1, 'n': 3, 'b': 3, 'r': 5, 'q': 9, 'k': 0}
SEARCH_V = dict(V, k=100)
CUT = 0.45          # score a move needs when Chess.com's count isn't known
MIN_SCORE = 0.01    # with a known count, moves below this are never picked
FEATURES = ('e0 e1 e2 mx sac cap of bal npm oppm moved washang newh off npre npost trapB trapA un unB dang att def w chk0 chk1 '
            'n pc k best promo loss second after gap net').split()


def rating_k(rating):
    """Slope of Chess.com's win-chance curve. Fitted on reviewed games rated 1300 to 3600; below that it is the same line carried on."""
    return min(0.0072, max(0.0025, 0.0045 + ((rating or 1400) - 1400) * 0.00275 / 1000))


def win(cp, k):
    return 1 / (1 + math.exp(-k * max(-3000, min(3000, cp))))


def material(b, c):
    return sum(V[p.lower()] * (1 if wintr.col(p) == c else -1) for p in b if p)


def captures_on(b, sq, by):
    """Legal captures on a square, one per kind of capturing piece, cheapest first."""
    seen = {}
    for q in range(64):
        p = b[q]
        if p is None or wintr.col(p) != by or sq not in wintr.targets(b, q):
            continue
        lo = p.lower()
        if lo not in seen and not wintr.in_check(wintr.make(b, (q, sq, 'q' if lo == 'p' and sq // 8 in (0, 7) else '')), by):
            seen[lo] = q
    return sorted(seen.items(), key=lambda t: SEARCH_V[t[0]])


def see(b, sq, by):
    """Best net material `by` can win by capturing on sq (either side may stop)."""
    best = 0
    for lo, q in captures_on(b, sq, by)[:2]:
        promo = 'q' if lo == 'p' and sq // 8 in (0, 7) else ''
        gain = SEARCH_V[b[sq].lower()] + (8 if promo else 0) - see(wintr.make(b, (q, sq, promo)), sq, wintr.opp(by))
        best = max(best, gain)
    return best


def capture_search(b, c, alpha, beta, depth):
    """Most material the side to move can win with captures alone; it may stop at any time."""
    best = 0
    if best >= beta or depth == 0:
        return best
    alpha = max(alpha, best); moves = []
    for q in range(64):
        p = b[q]
        if p is None or wintr.col(p) != c:
            continue
        for t in wintr.targets(b, q):
            if b[t] is not None and wintr.col(b[t]) != c and b[t].lower() != 'k':
                moves.append((V[b[t].lower()] * 10 - SEARCH_V[p.lower()] / 10, q, t))
    for _, q, t in sorted(moves, reverse=True):
        promo = 'q' if b[q].lower() == 'p' and t // 8 in (0, 7) else ''
        nb = wintr.make(b, (q, t, promo))
        if wintr.in_check(nb, c):
            continue
        gain = V[b[t].lower()] + (8 if promo else 0)
        best = max(best, gain - capture_search(nb, wintr.opp(c), gain - beta, gain - alpha, depth - 1))
        if best >= beta:
            return best
        alpha = max(alpha, best)
    return best


def offered(b, c):
    """{square: material the opponent can win there} for c's pieces (knight or better)."""
    out = {}
    for q in range(64):
        if b[q] and wintr.col(b[q]) == c and b[q].lower() in 'nbrq':
            x = see(b, q, wintr.opp(c))
            if x > 0:
                out[q] = x
    return out


def after_accepting(before_mat, b, c, post):
    """c's material against before the move, if the opponent takes the offered piece and the captures play out (their best case)."""
    worst = 99
    for sq, v in post.items():
        if v < 2:
            continue
        for q in range(64):
            p = b[q]
            if p is None or wintr.col(p) == c or sq not in wintr.targets(b, q):
                continue
            nb = wintr.make(b, (q, sq, 'q' if p.lower() == 'p' and sq // 8 in (0, 7) else ''))
            if wintr.in_check(nb, wintr.opp(c)):
                continue
            base = material(nb, c) - before_mat; mate = None
            for m in wintr.legal_moves(nb, c):
                n2 = wintr.make(nb, m)
                if wintr.in_check(n2, wintr.opp(c)) and not wintr.legal_moves(n2, wintr.opp(c)):
                    mate = max(mate or 0, V[nb[m[1]].lower()] if nb[m[1]] else 0)
            worst = min(worst, base + mate + 1 if mate is not None else base + capture_search(nb, c, -99, 99, 5))
    return worst


def features(b, nb, move, c, e0, e1, e2, is_best, k, rating):
    """Numbers the model reads, or None when the move offers no piece (never Brilliant).
    b / nb: board before / after; e0, e1, e2: evaluation of the best move, after the move, and of the second-best move
    (the mover's view, centipawns, mates near +-10000); k: ply index."""
    f, t, pr = move
    o = wintr.opp(c)
    if b[t]:
        cap_type = b[t].lower()
    else:
        cap_type = 'p' if b[f].lower() == 'p' and f % 8 != t % 8 else None
    cap = V[cap_type] if cap_type else 0
    post = offered(nb, c); mx = max(post.values(), default=0)
    if mx < 2 or mx - cap < 1:
        return None
    chk0 = wintr.in_check(b, c); chk1 = wintr.in_check(nb, o)
    pre = {} if chk0 else offered(b, c)
    n = len(wintr.legal_moves(b, c))
    big = [s for s, v in post.items() if v >= 2 and v - cap >= 1]
    moved = t in big
    bal = material(b, c)
    of = after_accepting(bal, nb, c, post)
    npm = sum(V[p.lower()] for p in b if p and p.lower() != 'p')
    oppm = sum(V[p.lower()] for p in b if p and p.lower() != 'p' and wintr.col(p) == o)
    before_unsafe = wintr.unsafe_pieces(b, c); unsafe = wintr.unsafe_pieces(nb, c, (f, t, cap_type))
    top = max(big, key=lambda s: post[s])
    attackers = [V[nb[q].lower()] or 10 for q in range(64) if nb[q] and wintr.col(nb[q]) == o and top in wintr.targets(nb, q)]
    s_white = 1 if c == 'w' else -1
    cand = wintr.critical_candidate(b, c, e2, e1, pr, abs(e1) < 9950)
    w = bool(n > 1 and not pr and (is_best or wintr.point_loss_best(s_white * e0, s_white * e1, c))
             and wintr.is_brilliant(b, nb, (f, t, pr, cap_type), c, cand))
    kk = rating_k(rating); second = e2 if e2 is not None else e0
    row = dict(e0=e0, e1=e1, e2=e2 if e2 is not None else -9999, mx=mx, sac=mx - cap, cap=cap, of=of, bal=bal, npm=npm, oppm=oppm,
               moved=moved, washang=(pre.get(f, 0) if moved else max((pre.get(s, 0) for s in big), default=0)) >= 2,
               newh=any(s != t and pre.get(s, 0) < 2 for s in big), off=max(V[nb[s].lower()] for s in big),
               npre=sum(v >= 2 for v in pre.values()), npost=sum(v >= 2 for v in post.values()),
               trapB=sum(wintr.is_piece_trapped(b, q) for q in before_unsafe), trapA=sum(wintr.is_piece_trapped(nb, q) for q in unsafe),
               un=len(unsafe), unB=len(before_unsafe),
               dang=bool(unsafe) and all(wintr.has_danger_levels(nb, q, wintr.attacking_moves(nb, q, False)) for q in unsafe),
               att=min(attackers, default=0), w=w, chk0=chk0, chk1=chk1, n=n, pc='pnbrqk'.index(b[f].lower()) + 1, k=k, best=bool(is_best),
               promo=bool(pr), loss=win(e0, kk) - win(e1, kk), second=win(second, kk), after=win(e1, kk), gap=win(e1, kk) - win(second, kk), net=of + bal)
    row['def'] = sum(1 for q in range(64) if nb[q] and wintr.col(nb[q]) == c and top in wintr.targets(nb, q))
    return [float(row[x]) for x in FEATURES]


_MODEL = None


def model():
    global _MODEL
    if _MODEL is None:
        _MODEL = json.load(open(os.path.join(HERE, 'brilliant_model.json')))
        if _MODEL['features'] != FEATURES:
            raise ValueError('brilliant_model.json was trained on other features')
    return _MODEL


def score(row):
    """0 to 1. Each forest is a list of trees; a tree is a list of nodes [feature, threshold, left, right], leaves [value]."""
    m = model(); out = 0.0
    for forest in m['forests']:
        s = forest['base']
        for tree in forest['trees']:
            node = tree[0]
            while len(node) > 1:
                node = tree[node[2] if row[node[0]] <= node[1] else node[3]]
            s += node[0]
        out += 1 / (1 + math.exp(-s))
    return out / len(m['forests'])


_COUNTS = None


def known_count(game_id):
    """Chess.com's number of Brilliants for your side of this game, or None when it hasn't been read."""
    global _COUNTS
    if _COUNTS is None:
        p = os.path.join(HERE, 'chesscom_brilliants.json')
        _COUNTS = json.load(open(p))['games'] if os.path.exists(p) else {}
    return _COUNTS.get(str(game_id))


def choose(scores, count=None):
    """scores: {ply: score} of one side. Returns the plies that are Brilliant."""
    if count is None:
        return {k for k, s in scores.items() if s > CUT}
    return set(sorted((k for k, s in scores.items() if s > MIN_SCORE), key=lambda k: -scores[k])[:count])


def worth_scoring(e0, e1, k):
    """The model has only ever seen brilliants that keep most of the win chance and don't leave you clearly worse."""
    return e1 >= -100 and win(e0, k) - win(e1, k) < 0.12
