"""Brilliant / Great (critical) / Forced detection, ported line for line to plain Python from WintrChess
(github.com/WintrCat/wintrchess, shared/src/lib/reporter, GPL-3.0): classification/brilliant.ts,
utils/pieceSafety.ts, attackers.ts, defenders.ts, dangerLevels.ts, pieceTrapped.ts, criticalMove.ts.
Board = list of 64 FEN chars (None for empty), square 0 = a1. Castling and en passant are ignored: they
never change whether a piece is safe. Checked move by move against WintrChess's own TypeScript (with
chess.js 1.4.0) on the saved games: see the Dec 2026 note in the classification calibration doc."""

GREAT_GAP = 8  # points of win chance the second-best move must lose (WintrChess uses 10; 8 matched chess.com better on 30 reviewed games)
VAL = {'p': 1, 'n': 3, 'b': 3, 'r': 5, 'q': 9, 'k': float('inf')}
KN = [(1, 2), (2, 1), (-1, 2), (-2, 1), (1, -2), (2, -1), (-1, -2), (-2, -1)]
KG = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)]
DG = [(1, 1), (1, -1), (-1, 1), (-1, -1)]
OR = [(1, 0), (-1, 0), (0, 1), (0, -1)]


def col(p):
    return None if p is None else ('w' if p.isupper() else 'b')


def opp(c):
    return 'b' if c == 'w' else 'w'


def on(f, r):
    return 0 <= f < 8 and 0 <= r < 8


def targets(b, s):
    """Squares the piece on s attacks (pawn: diagonal captures only)."""
    p = b[s]; f, r = s % 8, s // 8; lo = p.lower(); out = []
    if lo == 'p':
        dr = 1 if p == 'P' else -1
        for df in (-1, 1):
            if on(f + df, r + dr): out.append((r + dr) * 8 + f + df)
    elif lo == 'n' or lo == 'k':
        for df, dr in (KN if lo == 'n' else KG):
            if on(f + df, r + dr): out.append((r + dr) * 8 + f + df)
    else:
        for df, dr in (DG if lo == 'b' else OR if lo == 'r' else DG + OR):
            ff, rr = f + df, r + dr
            while on(ff, rr):
                q = rr * 8 + ff; out.append(q)
                if b[q] is not None: break
                ff += df; rr += dr
    return out


def attacked(b, s, by):
    for q in range(64):
        p = b[q]
        if p is not None and col(p) == by and s in targets(b, q):
            return True
    return False


def king_sq(b, c):
    k = 'K' if c == 'w' else 'k'
    try:
        return b.index(k)
    except ValueError:
        return -1


def in_check(b, c):
    k = king_sq(b, c)
    return k >= 0 and attacked(b, k, opp(c))


def make(b, m):
    """m = (from, to, promo). Returns new board."""
    f, t, pr = m
    nb = b[:]
    p = nb[f]
    if p.lower() == 'p' and (f % 8) != (t % 8) and nb[t] is None:  # en passant
        nb[t + (-8 if p == 'P' else 8)] = None
    nb[t] = (pr.upper() if p == 'P' else pr) if pr else p
    nb[f] = None
    return nb


def pseudo_moves(b, c, frm=None):
    out = []
    for s in ([frm] if frm is not None else range(64)):
        p = b[s]
        if p is None or col(p) != c:
            continue
        lo = p.lower(); f, r = s % 8, s // 8
        if lo == 'p':
            dr = 1 if c == 'w' else -1; last = 7 if c == 'w' else 0
            one = s + 8 * dr
            if 0 <= one < 64 and b[one] is None:
                out += [(s, one, x) for x in ('q', 'r', 'b', 'n')] if one // 8 == last else [(s, one, '')]
                start = 1 if c == 'w' else 6
                two = s + 16 * dr
                if r == start and b[two] is None:
                    out.append((s, two, ''))
            for t in targets(b, s):
                if b[t] is not None and col(b[t]) != c:
                    out += [(s, t, x) for x in ('q', 'r', 'b', 'n')] if t // 8 == last else [(s, t, '')]
        else:
            for t in targets(b, s):
                if b[t] is None or col(b[t]) != c:
                    out.append((s, t, ''))
    return out


def legal_moves(b, c, frm=None):
    return [m for m in pseudo_moves(b, c, frm) if (b[m[1]] is None or b[m[1]].lower() != 'k') and not in_check(make(b, m), c)]


def gives_mate(b, c):
    """Does colour c have a move that checkmates?"""
    for m in legal_moves(b, c):
        nb = make(b, m)
        if in_check(nb, opp(c)) and not legal_moves(nb, opp(c)):
            return True
    return False


# ---------------------------------------------------------------- attackers / defenders
# An attacking move is (from, to, piece, promotion, legal). WintrChess lists the legal captures of the piece by the
# other side (chess.js generates one per promotion piece, so a promoting pawn capture counts four times), in chess.js's
# square order (a8 .. h1), and adds the enemy king's attack as an illegal entry when the king can't legally take.
ORDER = [r * 8 + f for r in range(7, -1, -1) for f in range(8)]


def direct_attacking_moves(b, sq):
    piece = b[sq]; a = opp(col(piece))
    moves = []
    king_from = None
    for q in ORDER:
        p = b[q]
        if p is None or col(p) != a or sq not in targets(b, q):
            continue
        lo = p.lower()
        if lo == 'k':
            king_from = q
        promos = ('q', 'r', 'b', 'n') if lo == 'p' and sq // 8 in (0, 7) else ('',)
        for pr in promos:
            if not in_check(make(b, (q, sq, pr)), a):
                moves.append((q, sq, lo, pr, True))
    if king_from is not None and not any(m[2] == 'k' for m in moves):
        moves.append((king_from, sq, 'k', '', False))
    return moves


def attacking_moves(b, sq, transitive=True):
    moves = direct_attacking_moves(b, sq)
    if not transitive:
        return moves
    frontier = [(b, m[0], m[2]) for m in moves]
    while frontier:
        tb, fsq, ftype = frontier.pop()
        if ftype == 'k':   # a king cannot be at the front of a battery
            continue
        old = [m for m in direct_attacking_moves(tb, sq) if m[0] != fsq]
        nb = tb[:]; nb[fsq] = None
        new = direct_attacking_moves(nb, sq)
        revealed = [m for m in old if m not in new] + [m for m in new if m not in old]
        moves += revealed
        frontier += [(nb, m[0], m[2]) for m in revealed]
    return moves


def defending_moves(b, sq, transitive=True):
    """Smallest set of recaptures over every legal capture of the piece; with no attackers, the attackers
    of the same piece with its colour flipped."""
    piece = b[sq]
    best = None
    for (fq, tq, _pt, pr, legal) in attacking_moves(b, sq, False):
        if not legal:   # chess.js refuses the king's illegal capture
            continue
        rec = attacking_moves(make(b, (fq, tq, pr)), tq, transitive)
        if best is None or len(rec) < len(best):
            best = rec
    if best is not None:
        return best
    nb = b[:]; nb[sq] = piece.swapcase()
    return attacking_moves(nb, sq, transitive)


def is_piece_safe(b, sq, played=None):
    """played = (from, to, captured_type or None)."""
    piece = b[sq]; pt = piece.lower()
    direct = [m[2] for m in attacking_moves(b, sq, False)]
    attackers = [m[2] for m in attacking_moves(b, sq)]
    defenders = [m[2] for m in defending_moves(b, sq)]
    # favourable, decimal sacrifices (rook for two pieces etc.) are safe
    if (played and played[2] and pt == 'r' and VAL[played[2]] == VAL['n'] and len(attackers) == 1
            and defenders and VAL[attackers[0]] == VAL['n']):
        return True
    if any(VAL[a] < VAL[pt] for a in direct):
        return False
    if len(attackers) <= len(defenders):
        return True
    if not direct:
        return True
    low = min(direct, key=lambda a: VAL[a])
    if VAL[pt] < VAL[low] and any(VAL[d] < VAL[low] for d in defenders):
        return True
    if 'p' in defenders:
        return True
    return False


def unsafe_pieces(b, c, played=None):
    capv = VAL[played[2]] if played and played[2] else 0
    # attacked() is only a shortcut: a piece nothing attacks is always safe
    return [q for q in range(64) if b[q] is not None and col(b[q]) == c and b[q].lower() not in 'pk'
            and VAL[b[q].lower()] > capv and attacked(b, q, opp(c)) and not is_piece_safe(b, q, played)]


# ---------------------------------------------------------------- danger levels / trapped
def _relative_unsafe_attacks(b, threatened_sq, threatened_type, c, played=None):
    out = []
    for q in unsafe_pieces(b, c, played):
        if q != threatened_sq and VAL[b[q].lower()] >= VAL[threatened_type]:
            out += attacking_moves(b, q, False)
    return out


def _play(b, move, mover):
    """The acting move as chess.js plays it, or None when it is illegal (WintrChess's try/catch)."""
    f, t, pr = move[0], move[1], (move[3] if len(move) > 3 else move[2] if len(move) == 3 else '')
    if b[f] is None or col(b[f]) != mover:
        return None
    nb = make(b, (f, t, pr))
    if in_check(nb, mover):
        return None
    return nb


def move_creates_greater_threat(b, threatened_sq, threatened_type, move, mover):
    prev = _relative_unsafe_attacks(b, threatened_sq, threatened_type, mover)
    nb = _play(b, move, mover)
    if nb is None:
        return False
    cap = b[move[1]].lower() if b[move[1]] else None
    rel = _relative_unsafe_attacks(nb, threatened_sq, threatened_type, mover, (move[0], move[1], cap))
    if [m for m in rel if m not in prev]:
        return True
    return VAL[threatened_type] < VAL['q'] and gives_mate(nb, opp(mover))


def move_leaves_greater_threat(b, threatened_sq, threatened_type, move, mover):
    nb = _play(b, move, mover)
    if nb is None:
        return False
    if _relative_unsafe_attacks(nb, threatened_sq, threatened_type, mover):
        return True
    return VAL[threatened_type] < VAL['q'] and gives_mate(nb, opp(mover))


def has_danger_levels(b, sq, acting_moves, mode='leaves'):
    t = b[sq].lower()
    fn = move_creates_greater_threat if mode == 'creates' else move_leaves_greater_threat
    return all(fn(b, sq, t, m, opp(col(b[sq]))) for m in acting_moves)


def piece_moves(b, sq):
    """chess.js moves({square}) with the piece's side to move: legal moves, captures of the king included."""
    c = col(b[sq])
    return [m for m in pseudo_moves(b, c, sq) if not in_check(make(b, m), c)]


def is_piece_trapped(b, sq, danger=True):
    """Unsafe where it stands and on every square it can move to (or moving it allows a bigger counter-threat)."""
    piece = b[sq]; c = col(piece)
    if is_piece_safe(b, sq):
        return False
    for m in piece_moves(b, sq):
        if b[m[1]] is not None and b[m[1]].lower() == 'k':
            return False
        if danger and move_creates_greater_threat(b, sq, piece.lower(), m, c):
            continue
        cap = b[m[1]].lower() if b[m[1]] else None
        if is_piece_safe(make(b, m), m[1], (m[0], m[1], cap)):
            return False
    return True


# ---------------------------------------------------------------- classifications
def is_forced(b, c):
    return len(legal_moves(b, c)) <= 1


def critical_candidate(prev_b, c, second_cp, after_cp, promo, after_is_cp=True):
    """WintrChess isMoveCriticalCandidate. second_cp / after_cp from the mover's view."""
    if second_cp is not None:
        if abs(second_cp) < MATE - 50 and second_cp >= 700:   # a mate score is not a centipawn one
            return False
    elif after_is_cp and after_cp >= 700:
        return False
    if after_cp < 0:
        return False
    if promo == 'q':
        return False
    if in_check(prev_b, c):
        return False
    return True


MATE = 10000


def _wev(v):
    """Saved score (white's view, mate in n = +-(10000 - n)) -> WintrChess Evaluation (type, value)."""
    if abs(v) >= MATE - 50:
        return ('mate', (1 if v > 0 else -1) * (MATE - abs(v)))
    return ('cp', v)


def point_loss_best(before, after, c):
    """WintrChess pointLossClassify(...) == BEST, for a move that isn't the engine's top move.
    before / after: saved scores (white's view) of the positions before and after the move."""
    sg = 1 if c == 'w' else -1
    (pt, pv), (ct, cv) = _wev(before), _wev(after)
    prev_subj, subj = pv * sg, cv * sg
    if pt == 'mate' and ct == 'mate':
        if prev_subj > 0 and subj < 0:
            return False
        mate_loss = (cv - pv) * sg
        return mate_loss < 0 or (mate_loss == 0 and subj < 0)
    if pt == 'mate':
        return False
    if ct == 'mate':
        return subj > 0
    ep = lambda v: 1 / (1 + __import__('math').exp(-0.0035 * v))
    loss = max(0.0, (ep(pv) - ep(cv)) * sg)
    return loss < 0.01


def is_brilliant(prev_b, cur_b, move, c, candidate):
    """WintrChess considerBrilliantClassification. move = (from, to, promo, captured_type)."""
    if not candidate or move[2]:
        return False
    played = (move[0], move[1], move[3])
    unsafe = unsafe_pieces(cur_b, c, played)
    if not unsafe:
        return False
    prev_unsafe = unsafe_pieces(prev_b, c)
    # moving a piece to safety (fewer unsafe pieces than before) is not a sacrifice
    if not in_check(cur_b, opp(c)) and len(unsafe) < len(prev_unsafe):
        return False
    # every unsafe piece can be taken only by allowing an equal or bigger counter-threat
    if all(has_danger_levels(cur_b, q, attacking_moves(cur_b, q, False)) for q in unsafe):
        return False
    prev_trapped = [q for q in prev_unsafe if is_piece_trapped(prev_b, q)]
    trapped = [q for q in unsafe if is_piece_trapped(cur_b, q)]
    if len(trapped) == len(unsafe) or move[0] in prev_trapped or len(trapped) < len(prev_trapped):
        return False
    return True


def is_critical(prev_b, move, c, candidate, mate_for_mover_after, second_loss_pts, gap=None):
    """second_loss_pts: expected-points loss (0-100) of the second-best move vs the best."""
    if not candidate or mate_for_mover_after:
        return False
    if move[3]:
        cap_sq = move[1]
        if prev_b[cap_sq] is not None and not is_piece_safe(prev_b, cap_sq):
            return False
    if second_loss_pts is None:
        return False
    return second_loss_pts >= (GREAT_GAP if gap is None else gap)
