# Chess Insights (online updater)

Analyses every chess.com (abdh2005) and Lichess (abdulrahmanhendawy20) game with Stockfish and publishes the Insights site on GitHub Pages.

- **Runs by itself.** The schedule asks GitHub for a run every 10 minutes, but GitHub starts scheduled runs late or skips them when it's busy, so in practice the site updates every few hours. Only new games are fetched and analysed. When games are waiting, the ↻ Update button says how many.
- **Updates on time:** let an outside timer (such as cron-job.org) start the workflow: `POST https://api.github.com/repos/<username>/chess-insights/actions/workflows/update.yml/dispatches` with the body `{"ref":"main"}` and a fine-grained token that has only *Actions: read and write* on this repository.
- **Update now:** Actions → *Update Chess Insights* → **Run workflow** (or the ↻ Update button on the site).
- **Site:** `https://<username>.github.io/chess-insights/` `#games/<id>/<half-move>` opens one game at one move. `ux.html`, the old second version, sends its links here.
- **Files:** `app_data.json` has every game's stats; `recent.json` is its newest part (200 days), which the page loads first so it opens quickly; each game's moves, evaluations and clocks are in `detail/<month>.json`, loaded only when a page needs them.
- Saved engine analysis lives on the `data` branch (one commit, overwritten each run). `seed/` is the starting copy used only if that branch is missing.
- `builder/` is the same builder that runs on the laptop (`python insights_builder.py`).

## The game board

One board for review and analysis, built like the analysis boards on Lichess and chess.com (`ChessBoard` and `viewerCard` in `app_template.html`).

- **Review**: step through the game with the keys, the move list or the evaluation graph. Each move has its class, the better move as a green arrow, clocks and a coach line.
- **Your own moves**: drag any piece (or tap it, then a square). The move starts a side line that is listed under the game move it replaces; lines can branch and be deleted. Right-drag draws arrows.
- **Stockfish 19 in the browser** (`builder/sf/`): a switch, evaluation, depth, one to five lines whose moves can be clicked or hovered for a preview, and a "Deeper" button. Every move you try is graded with the review's rules.
- **Play from here**: play the position out against Stockfish at four levels; your moves are graded as you go.
- **Fix your mistakes**: goes back to each of your mistakes in the game and asks for a better move.
- **Performance**: a game rating ("played like") for both players, phase accuracies, where the game ranks among your games, and the biggest swing. Constants: `PERF_K`.

**Import game** (`PAGES.import`): paste a PGN or a FEN (or load a .pgn file) to open it on the same board with Stockfish. Imports are kept in the browser's localStorage only and never touch the stats. "Analyse on Lichess" posts the PGN to Lichess's `/api/import` (like the chess.com extension) and opens the imported game; if Lichess refuses, it opens the moves on Lichess's analysis board instead.

d3 and topojson are served with the site from `builder/lib/`, so the page needs no other server to draw its charts.

On phones and narrow windows the section list is a sliding menu on the left (the ☰ button).

**Tricky moves** (chess.com's class for practical traps): a Good move or Inaccuracy that sacrifices or threatens something, where [Maia-2](https://github.com/CSSLab/maia2), a model of how people play at each rating, predicts most players at the replier's rating would answer wrongly. Stockfish judges each likely reply. Runs once per game (pass 3 in `insights_builder.tricky_pass`, rules in `pipeline.py` under `TRICKY_P`); the online updater installs Maia-2 and CPU-only PyTorch when it needs them. Without Maia-2 the builder skips the class.

## How some numbers are worked out

- **Move classes** follow chess.com's Game Review labels, fitted on 177 of its reviews (constants `CC_*` in `pipeline.py`). Win chance uses a curve that gets steeper with the mover's rating (`brilliant.rating_k`). chess.com reviews with its own private engine and this site with Stockfish, so labels near a boundary will differ.
- **Brilliant** comes from a small tree model (`builder/brilliant.py`, numbers in `brilliant_model.json`) trained on moves chess.com labelled Brilliant and similar moves it didn't. `builder/chesscom_brilliants.json` holds chess.com's own Brilliant count for some of your games; there the model only picks which moves they are. Games not in that file, and all opponents' moves, rely on the model alone.
- **Ratings before the game**: chess.com only publishes ratings after the game, so the builder works them back with the Elo formula (`pre_game_ratings`). Rating gaps and rating changes use them.
- **Positions still in the balance**: accuracy by phase and move number, and mistakes by clock, count only positions with a 15–85% win chance (`CONTEST`). In a decided game almost any move scores well.
- **Accuracy**: Lichess's per-move formula on a line fitted to the games chess.com reviewed (`ACC_SCALE`, `ACC_SHIFT`), so perfect play is 100. Half the games land within about 4 points of chess.com's number.
- **Openings**: names and book depth come from one book for both sites, `builder/openings.tsv` (the lichess-org/chess-openings list, public domain), matched by position so move order doesn't matter.
- **Free pieces**: a piece the opponent left en prise, not one they had just taken with (that is a trade), and the capture has to be close to the best move.
- **My rating filter**: your own rating going into each game (not your opponent's), in 200-point ranges or a custom one. Chess.com and Lichess ratings aren't on the same scale, so pick one site when comparing ranges.
- **Lists behind a chart** show the games the chart counted: analysed games of 10+ moves for most, every game for results and records.
- **Pins**: a quiet move that newly pins a piece (not a pawn) to something more valuable.
- **Trainer**: moves less than 2 points of win chance worse than Stockfish's first choice are accepted too. They are worked out once per position (`insights_builder.alt_pass`).

Elsewhere: the Trainer uses the same board; Highlights has a checkmate gallery and a longest-think record.
