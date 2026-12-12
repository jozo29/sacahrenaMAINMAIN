import asyncio
import random

import chess
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

import schemas
from database import get_db
from models import Game, Move, User
from routers.users import tc_category
from security import get_current_user
from ws import manager

router = APIRouter(tags=["games"])


# ============================================================
#  BOT — python-chess + minimax (alpha-beta) podľa HĽBKU ŤAHOV
#  Hĺbka prehľadávania sa odvíja od ELO bota:
#    400–800   → pozrie 1 ťah dopredu a často urobí chybu
#    1200–1600 → 2 ťahy dopredu
#    2000–2400 → 3 ťahy dopredu + vyhodnocuje aj výmeny (quiescence)
# ============================================================

PIECE_VALUE = {
    chess.PAWN: 100,
    chess.KNIGHT: 320,
    chess.BISHOP: 330,
    chess.ROOK: 500,
    chess.QUEEN: 900,
    chess.KING: 0,  # kráľ nemá cenu — nemožno ho vziať
}


def _pst_bonus(piece: chess.Piece, sq: int) -> int:
    """Malé ocenenie pozície — figúry v strede a pešiaky vpred sú cennejšie."""
    f, r = chess.square_file(sq), chess.square_rank(sq)
    center = 3.5 - (abs(f - 3.5) + abs(r - 3.5))  # 0 (roh) … 3.5 (stred)
    t = piece.piece_type
    if t == chess.PAWN:
        adv = r if piece.color == chess.WHITE else 7 - r  # ako ďaleko pešiak postúpil
        return int(center * 4) + adv * adv * 2
    if t == chess.KNIGHT:
        return int(center * 10)  # jazdec v strede je oveľa silnejší
    if t == chess.BISHOP:
        return int(center * 4)
    if t == chess.ROOK:
        return int(center * 2)
    return 0  # kráľovná aj kráľ


def evaluate(board: chess.Board) -> int:
    """Skóre pozície z pohľadu strany, ktorá je PRÁVE NA ŤAHU (negamax).
    Prechádza figúrky cez bitboardy — výrazne rýchlejšie ako piece_map()."""
    if board.is_checkmate():
        return -(100_000 - board.ply())  # mat = strata; čím skôr, tým horšie
    if board.is_stalemate() or board.is_insufficient_material():
        return 0  # pat a nemý materiál = remíza
    score = 0
    for sq in chess.scan_reversed(board.occupied):  # všetky obsadené políčka
        piece = board.piece_at(sq)
        v = PIECE_VALUE[piece.piece_type] + _pst_bonus(piece, sq)
        score += v if piece.color == chess.WHITE else -v
    return score if board.turn == chess.WHITE else -score


QUIESCE_MAX = 4  # po zámenách dohrávame najviac 4 hĺbky — inak by to počítalo veľmi dlho


def quiesce(board: chess.Board, alpha: int, beta: int, qdepth: int = QUIESCE_MAX) -> int:
    """Na konci prehľadávania dohrá len zámeny — bot tak nevisí figúru
    'o ťah ďalej' (typická chyba jednoduchých botov).
    generate_legal_captures() vygeneruje iba zámeny = oveľa rýchlejšie."""
    stand = evaluate(board)
    if stand >= beta:
        return beta
    if stand > alpha:
        alpha = stand
    if qdepth == 0:
        return alpha
    for m in board.generate_legal_captures():
        board.push(m)
        score = -quiesce(board, -beta, -alpha, qdepth - 1)
        board.pop()
        if score >= beta:
            return beta
        if score > alpha:
            alpha = score
    return alpha


def search(board: chess.Board, depth: int, alpha: int, beta: int) -> int:
    """Minimax s alfa-beta orezávaním. Vracia najlepšie skóre pre stranu na ťahu."""
    if depth == 0 or board.is_game_over():
        return quiesce(board, alpha, beta)
    # zámeny prehľadávame prvé → alfa-beta oreže viac vetiev = rýchlejšie
    # (triedime len v hlbších úrovniach; pri listoch to nestojí za to)
    if depth >= 2:
        moves = sorted(board.legal_moves, key=lambda m: not board.is_capture(m))
    else:
        moves = board.legal_moves
    best = -(10 ** 9)
    for m in moves:
        board.push(m)
        best = max(best, -search(board, depth - 1, -beta, -alpha))
        board.pop()
        if best > alpha:
            alpha = best
        if alpha >= beta:
            break  # orez: súper tu má už lepšiu voľbu, ďalej hľadať nemá zmysel
    return best


def bot_settings(elo: int) -> tuple[int, int, int]:
    """ELO → (hĺbka ťahov, % blúdenia, šum bodov).
    Nižšie ELO = menej hĺbky + viac náhodných chýb, vyššie = hlbšie premýšľa."""
    if elo <= 500:
        return 1, 45, 120
    if elo <= 800:
        return 1, 25, 80
    if elo <= 1200:
        return 2, 15, 50
    if elo <= 1600:
        return 2, 6, 25
    if elo <= 2000:
        return 3, 2, 10
    return 3, 0, 0


def bot_choose_move(board: chess.Board, elo: int) -> str | None:
    """Vyberie botov ťah. Vráti ho v UCI formáte (napr. 'e2e4', 'e7e8q')."""
    legal = list(board.legal_moves)
    if not legal:
        return None
    depth, blunder_pct, noise = bot_settings(elo)

    # slabí boti občas zahrajú úplne náhodný ťah ( ako by sa pomýlil )
    if random.randint(1, 100) <= blunder_pct:
        return random.choice(legal).uci()

    scored: list[tuple[int, str]] = []
    for m in legal:
        board.push(m)
        score = -search(board, depth - 1, -(10 ** 9), 10 ** 9)
        board.pop()
        score += random.randint(-noise, noise)  # šum = variabilita ťahov
        scored.append((score, m.uci()))

    scored.sort(key=lambda p: p[0], reverse=True)
    best = scored[0][0]
    top = [uci for s, uci in scored if s >= best - 15]  # vyberaj z podobne dobrých
    return random.choice(top)


# ============================================================
#  POMOCNÉ FUNKCIE
# ============================================================

def _rebuild_board(moves: list[Move]) -> chess.Board:
    """Z uložených ťahov v DB poskladá aktuálnu pozíciu partie."""
    board = chess.Board()
    for m in moves:
        board.push(chess.Move.from_uci(m.uci))
    return board


def _result_if_over(board: chess.Board) -> tuple[str, str] | None:
    """Ak je partia skončená, vráti (výsledok, dôvod), inak None."""
    if board.is_checkmate():
        # matovaný je ten, kto je na ťahu
        return ("black_win", "checkmate") if board.turn == chess.WHITE else ("white_win", "checkmate")
    if board.is_stalemate():
        return ("draw", "stalemate")
    if board.is_insufficient_material():
        return ("draw", "insufficient")
    if board.halfmove_clock >= 100:  # 50 ťahov bez zámeny a bez ťahu pešiakom
        return ("draw", "fifty")
    return None


def _elo_update(ra: int, rb: int, score: float) -> int:
    """Elo vzorec: očakávaný výsledok + K-faktor 32 (ako FIDE).
    score: 1 = výhra, 0.5 = remíza, 0 = prehra."""
    expected = 1.0 / (1.0 + 10 ** ((rb - ra) / 400.0))
    return round(ra + 32 * (score - expected))


def _rate_player(db: Session, player_id: int, opponent_rating: int, result: str, tc: str) -> None:
    """Prepočíta ELO hráča po skončenej partii — celkové aj podľa kategórie.
    result sa pozerá z pohľadu HRÁČA: win | loss | draw."""
    player = db.get(User, player_id)
    if player is None:
        return
    score = {"win": 1.0, "draw": 0.5, "loss": 0.0}[result]

    player.elo = _elo_update(player.elo, opponent_rating, score)
    cat = tc_category(tc)
    if cat == "bullet":
        player.elo_bullet = _elo_update(player.elo_bullet, opponent_rating, score)
    elif cat == "blitz":
        player.elo_blitz = _elo_update(player.elo_blitz, opponent_rating, score)
    else:
        player.elo_rapid = _elo_update(player.elo_rapid, opponent_rating, score)


async def _finish_game(db: Session, game: Game, result: str, reason: str) -> None:
    """Ukončí partiu, uloží výsledok, prepočíta ELO a pošle ho obom hráčom."""
    game.status = "finished"
    game.result = result

    # ---- prepočet ELO (celkové + podľa časového formátu) ----
    # výsledok z pohľadu bieleho: win / loss / draw
    white_outcome = {"white_win": "win", "black_win": "loss", "draw": "draw"}[result]

    if game.bot_elo is not None:
        # partia s botom: ráta sa len hráč (bot nemá účet), súperovo ELO = ELO bota
        human_id = game.white_id or game.black_id
        human_outcome = white_outcome if game.white_id is not None else (
            {"win": "loss", "loss": "win", "draw": "draw"}[white_outcome]
        )
        if human_id is not None:
            _rate_player(db, human_id, game.bot_elo, human_outcome, game.time_control)
    else:
        # partia medzi hráčmi — ELO sa mení obom podľa ich aktuálnych hodnôt
        white_user = db.get(User, game.white_id) if game.white_id else None
        black_user = db.get(User, game.black_id) if game.black_id else None
        w_rating = white_user.elo if white_user else 800
        b_rating = black_user.elo if black_user else 800
        if white_user:
            _rate_player(db, white_user.id, b_rating, white_outcome, game.time_control)
        if black_user:
            black_outcome = {"win": "loss", "loss": "win", "draw": "draw"}[white_outcome]
            _rate_player(db, black_user.id, w_rating, black_outcome, game.time_control)

    db.commit()
    db.refresh(game)
    for uid in (game.white_id, game.black_id):
        if uid is not None:
            await manager.notify(
                uid,
                {"type": "game_over", "game_id": game.id, "reason": reason, "result": result},
            )


# ============================================================
#  ENDPOINTY
# ============================================================

@router.post("/bot/{elo}", response_model=schemas.GameOut, status_code=201)
async def create_bot_game(
    elo: int,
    tc: str = Query(default="10+0", pattern=schemas.TC_PATTERN),
    color: str = Query(default="white", pattern="^(white|black|random)$"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Hrať s botom — vytvorí partiu so zadaným ELO, časom a farbou
    (napr. POST /bot/1200?tc=5+0&color=black). Ak hráš čiernym, bot (biely)
    hneď urobí svoj prvý ťah."""
    schemas.validate_tc(tc)
    if not 400 <= elo <= 2800:
        raise HTTPException(status_code=400, detail="ELO musí byť medzi 400 a 2800")
    if color == "random":
        color = random.choice(["white", "black"])

    if color == "black":  # hráč čierny → biely je bot
        game = Game(white_id=None, black_id=user.id, bot_elo=elo, time_control=tc)
    else:  # hráč biely (predvolené)
        game = Game(white_id=user.id, bot_elo=elo, time_control=tc)
    db.add(game)
    db.commit()
    db.refresh(game)

    if game.white_id is None:  # bot je biely → hneď otvorí partiu
        first = await asyncio.to_thread(bot_choose_move, chess.Board(), elo)
        if first:
            db.add(Move(game_id=game.id, player_id=None, ply=1, uci=first))
            db.commit()
    return game


@router.get("/games/{game_id}", response_model=schemas.GameDetailOut)
def get_game(
    game_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Detail partie vrátane všetkých ťahov (po načítaní stránky / obnovení)."""
    game = db.get(Game, game_id)
    if game is None:
        raise HTTPException(status_code=404, detail="Partia neexistuje")
    if user.id not in (game.white_id, game.black_id):
        raise HTTPException(status_code=403, detail="Nie si účastníkom tejto partie")

    moves = db.query(Move).filter(Move.game_id == game_id).order_by(Move.ply).all()

    white_user = db.get(User, game.white_id) if game.white_id else None
    black_user = db.get(User, game.black_id) if game.black_id else None
    return schemas.GameDetailOut(
        id=game.id,
        white_id=game.white_id,
        black_id=game.black_id,
        bot_elo=game.bot_elo,
        status=game.status,
        time_control=game.time_control,
        result=game.result,
        white_username=white_user.username if white_user else None,
        black_username=black_user.username if black_user else None,
        white_flag=white_user.flag if white_user else None,
        black_flag=black_user.flag if black_user else None,
        moves=[schemas.MoveOut.model_validate(m) for m in moves],
    )


@router.post("/games/{game_id}/moves", response_model=schemas.MoveResultOut, status_code=201)
async def play_move(
    game_id: int,
    data: schemas.MoveIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Hráč ťahol — server skontroluje legálnosť ťahu python-chess, uloží ho,
    u kamaráta ho pošle súperovi a proti botu hneď vypočíta odpoveď."""
    game = db.get(Game, game_id)
    if game is None or game.status != "active":
        raise HTTPException(status_code=404, detail="Partia neexistuje alebo je ukončená")
    if user.id not in (game.white_id, game.black_id):
        raise HTTPException(status_code=403, detail="Nie si účastníkom tejto partie")

    moves = db.query(Move).filter(Move.game_id == game_id).order_by(Move.ply).all()
    board = _rebuild_board(moves)

    # 1) som na ťahu? biely začína, potom sa strieda
    my_color = chess.WHITE if user.id == game.white_id else chess.BLACK
    if board.turn != my_color:
        raise HTTPException(status_code=400, detail="Teraz nie si na ťahu")

    # 2) je ťah vôbec legálny? (python-chess pozná aj šach, pat, povýšenie…)
    move = chess.Move.from_uci(data.uci)
    if move not in board.legal_moves:
        raise HTTPException(status_code=400, detail="Nelegálny ťah")
    board.push(move)

    my_move = Move(game_id=game_id, player_id=user.id, ply=len(moves) + 1, uci=data.uci)
    db.add(my_move)
    db.commit()
    db.refresh(my_move)

    # 3) končil tento ťah partiu? (mat, pat, 50 ťahov…)
    over = _result_if_over(board)
    if over:
        await _finish_game(db, game, over[0], over[1])
        return schemas.MoveResultOut(your_move=schemas.MoveOut.model_validate(my_move))

    # ---- partia s kamarátom → ťah v reálnom čase cez WebSocket ----
    if game.bot_elo is None:
        opponent_id = game.black_id if user.id == game.white_id else game.white_id
        if opponent_id is not None:
            await manager.notify(
                opponent_id,
                {"type": "move", "game_id": game_id, "ply": my_move.ply, "uci": data.uci},
            )
        return schemas.MoveResultOut(your_move=schemas.MoveOut.model_validate(my_move))

    # ---- partia s botom → bot premýšľa (vo vlákne, neblokuje server) ----
    bot_uci = await asyncio.to_thread(bot_choose_move, board, game.bot_elo)
    if bot_uci is None:
        return schemas.MoveResultOut(your_move=schemas.MoveOut.model_validate(my_move))

    board.push(chess.Move.from_uci(bot_uci))
    bot_move = Move(game_id=game_id, player_id=None, ply=my_move.ply + 1, uci=bot_uci)
    db.add(bot_move)
    db.commit()
    db.refresh(bot_move)

    over = _result_if_over(board)
    if over:
        await _finish_game(db, game, over[0], over[1])

    return schemas.MoveResultOut(
        your_move=schemas.MoveOut.model_validate(my_move),
        bot_move=schemas.MoveOut.model_validate(bot_move),
    )


@router.post("/games/{game_id}/resign", response_model=schemas.GameOut)
async def resign_game(
    game_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Vzdanie sa — hráč uzavrie partiu, vyhráva súper."""
    game = db.get(Game, game_id)
    if game is None or game.status != "active":
        raise HTTPException(status_code=404, detail="Partia neexistuje alebo je ukončená")
    if user.id not in (game.white_id, game.black_id):
        raise HTTPException(status_code=403, detail="Nie si účastníkom tejto partie")

    result = "black_win" if user.id == game.white_id else "white_win"
    await _finish_game(db, game, result, "resign")
    return game


@router.post("/games/{game_id}/timeout", response_model=schemas.GameOut)
async def flag_timeout(
    game_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Vypršanie času — klient nahlási, že niektorým hodinám dobehol čas.

    Prehráva ten, kto je PRÁVE NA ŤAHU (jeho hodiny bežali). Server to nečíta
    z klienta, ale z uložených ťahov — tak sa nedá podviesť."""
    game = db.get(Game, game_id)
    if game is None or game.status != "active":
        raise HTTPException(status_code=404, detail="Partia neexistuje alebo je ukončená")
    if user.id not in (game.white_id, game.black_id):
        raise HTTPException(status_code=403, detail="Nie si účastníkom tejto partie")

    moves = db.query(Move).filter(Move.game_id == game_id).order_by(Move.ply).all()
    board = _rebuild_board(moves)

    loser_id = game.white_id if board.turn == chess.WHITE else game.black_id
    if loser_id is None:
        # na ťahu by bol bot — bot čas nestráca, vyhráva teda hráč, ktorý hlásil
        result = "white_win" if user.id == game.white_id else "black_win"
    else:
        result = "black_win" if loser_id == game.white_id else "white_win"

    await _finish_game(db, game, result, "timeout")
    db.refresh(game)
    return game