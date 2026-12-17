import asyncio
import random
import time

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

# Ponuky remízy, ktoré čakajú na odpoveď súpera: {game_id: id hráča, ktorý ponúkol}.
# Uchovávajú sa v pamäti procesu — sú krátkodobé, takže po reštarte servera
# jednoducho „vyprchajú“ (hráč si ich môže poslať znova).
_draw_offers: dict[int, int] = {}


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


def _build_pst() -> dict[int, list[int]]:
    """Predpočíta tabuľku ocenenia pozície (piece-square table) pre každý
    typ figúrky — 64 hodnôt z pohľadu BIELEHO. Pri vyhodnocovaní sa potom
    len číta z tabuľky (žiadne počítanie) → výrazne rýchlejšie vyhodnotenie.
    Hodnoty sú rovnaké ako kedysi v _pst_bonus: stred = dobré, pešiak vpred = dobré."""
    pst: dict[int, list[int]] = {}
    for t in (chess.PAWN, chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN):
        table = [0] * 64
        for sq in range(64):
            f, r = chess.square_file(sq), chess.square_rank(sq)
            center = 3.5 - (abs(f - 3.5) + abs(r - 3.5))
            if t == chess.PAWN:
                adv = r  # ako ďaleko biely pešiak postúpil
                table[sq] = int(center * 4) + adv * adv * 2
            elif t == chess.KNIGHT:
                table[sq] = int(center * 10)
            elif t == chess.BISHOP:
                table[sq] = int(center * 4)
            elif t == chess.ROOK:
                table[sq] = int(center * 2)
        pst[t] = table
    return pst


PST = _build_pst()


def _material(board: chess.Board) -> int:
    """Rýchle skóre z materiálu + tabuľky pozícii (žiadne kontroly matu/patu —
    na to slúži evaluate, ktorý sa volá len vo výnimočných situáciách)."""
    score = 0
    for t in (chess.PAWN, chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN):
        pst = PST[t]
        base = PIECE_VALUE[t]
        for sq in chess.scan_reversed(board.pieces_mask(t, chess.WHITE)):
            score += base + pst[sq]
        for sq in chess.scan_reversed(board.pieces_mask(t, chess.BLACK)):
            score -= base + pst[sq ^ 56]   # zrkadlovo pre čiernu
    return score if board.turn == chess.WHITE else -score


def evaluate(board: chess.Board) -> int:
    """Skóre pozície z pohľadu strany, ktorá je PRÁVE NA ŤAHU (negamax).
    Volá sa LEN na koncových pozíciách (bez legálneho ťahu) — preto si môže
    dovoliť drahé kontroly matu a patu."""
    if board.is_checkmate():
        return -(100_000 - board.ply())  # mat = strata; čím skôr, tým horšie
    if board.is_stalemate() or board.is_insufficient_material():
        return 0  # pat a nemý materiál = remíza
    return _material(board)


QUIESCE_MAX = 4  # po zámenách dohrávame najviac 4 hĺbky — inak by to počítalo veľmi dlho

ROOT_MARGIN = 60  # o koľko bodov horšie ťahy sa na koreni orezávajú (nemôžu vyhrať)


# ============================================================
#  ČASOVÝ LIMIT BOTA — silný bot nikdy nepremýšľa donekonečna.
#  Aby ťahy proti silným botom netrvali dlho, počas prehľadávania
#  počítame uzly a každých 2048 skontrolujeme, či nebežíme nad rozpočet.
# ============================================================

class _BotTimeout(Exception):
    """Vnútorný signál — botovi vypršal čas na premýšľanie."""


_nodes = {"count": 0, "deadline": 0.0}


def _check_time() -> None:
    _nodes["count"] += 1
    if _nodes["count"] < 2048:
        return
    _nodes["count"] = 0
    if time.monotonic() > _nodes["deadline"]:
        raise _BotTimeout()


def quiesce(board: chess.Board, alpha: int, beta: int, qdepth: int = QUIESCE_MAX) -> int:
    """Na konci prehľadávania dohrá len zámeny — bot tak nevisí figúru
    'o ťah ďalej' (typická chyba jednoduchých botov).
    generate_legal_captures() vygeneruje iba zámeny = oveľa rýchlejšie."""
    _check_time()
    if board.is_checkmate():
        return -(100_000 - board.ply())
    stand = _material(board)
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
    _check_time()
    if depth == 0:
        return quiesce(board, alpha, beta)
    # zámeny prehľadávame prvé → alfa-beta oreže viac vetiev = rýchlejšie.
    # Delenie na zámeny/ostatné cez masky je rýchlejšie než is_capture() po ťahu.
    if depth >= 2:
        occ_opp = board.occupied_co[not board.turn]
        moves = list(board.generate_legal_moves(chess.BB_ALL, occ_opp))
        moves += [m for m in board.generate_legal_moves(chess.BB_ALL, ~occ_opp & chess.BB_ALL)]
    else:
        moves = list(board.legal_moves)
    if not moves:
        return evaluate(board)  # žiadny legálny ťah → mat alebo pat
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


def bot_budget(elo: int) -> float:
    """Maximálny čas na jeden ťah (sekundy) — tvrdý strop, bot nikdy
    nenesie dlho. Silné boti sa pokúšajú o hĺbku 3; keď ju nestihnú,
    hladko padnú na hĺbku 2 (výsledok z predchádzajúceho prehlbovenia),
    takže ťah nikdy nečaká dlho než ho server pošle."""
    if elo <= 800:
        return 0.5
    if elo <= 1600:
        return 0.7
    if elo <= 2000:
        return 0.9
    return 1.0


def _root_search(board: chess.Board, depth: int, order: list[str]) -> list[tuple[int, str]]:
    """Ohodnotí koreňové ťahy na danej hĺbke.

    Rýchly trik: ťahy, ktoré sú zjavne horšie (o viac než ROOT_MARGIN
    bodov) než doterajší najlepší, sa vyhodnotia len s orezaným oknom —
    alfa-beta ich vyradí lacno a hlbšie vetvy vôbec nepoíta. Ťahy, ktoré
    sú „blízko vrchu“, dostanú presné skóre (plné okno), takže výber
    z podobne dobrých ťahov naďalej funguje presne.
    (Pôvodná verzia počítala každý ťah plným oknom = oveľa pomalšie.)"""
    scored: list[tuple[int, str]] = []
    alpha = -(10 ** 9)          # doterajšie najlepšie skóre na koreni
    for uci in order:
        m = chess.Move.from_uci(uci)
        board.push(m)
        if alpha == -(10 ** 9):
            # prvý ťah plným oknom (ešte nieto čím orezávať)
            score = -search(board, depth - 1, -(10 ** 9), 10 ** 9)
        else:
            # okno (alpha - ROOT_MARGIN, +nekonečno): buď presné skóre,
            # alebo dôkaz, že ťah je horší o viac než ROOT_MARGIN
            score = -search(board, depth - 1, -(10 ** 9), -(alpha - ROOT_MARGIN))
        board.pop()
        scored.append((score, uci))
        if score > alpha:
            alpha = score
    scored.sort(key=lambda p: -p[0])
    return scored


def bot_choose_move(board: chess.Board, elo: int) -> str | None:
    """Vyberie botov ťah. Vráti ho v UCI formáte (napr. 'e2e4', 'e7e8q').

    Premýšľa iteratívnym prehĺbením: najprv rýchla hĺbka 1 (výsledok má
    hneď), a pokiaľ zostáva čas, prepočíta hlbšie — poradie ťahov z
    predchádzajúcej hĺbky výrazne urýchli alfa-beta orezy. Čas je stroho
    obmedzený (bot_budget), takže ťah nikdy trvá dlho."""
    legal = list(board.legal_moves)
    if not legal:
        return None
    depth, blunder_pct, noise = bot_settings(elo)

    # slabí boti občas zahrajú úplne náhodný ťah ( ako by sa pomýlil )
    if random.randint(1, 100) <= blunder_pct:
        return random.choice(legal).uci()

    fen = board.fen()          # záloha — čas môže vypršať aj uprostred rekurzie
    deadline = time.monotonic() + bot_budget(elo)
    _nodes["count"] = 0
    _nodes["deadline"] = deadline

    order = [m.uci() for m in legal]
    best: list[tuple[int, str]] | None = None
    for d in range(1, depth + 1):
        try:
            scored = _root_search(board, d, order)
        except _BotTimeout:
            break                       # čas vypršal → použije predchádzajúcu hĺbku
        best = scored
        order = [uci for _, uci in scored]  # najlepší prvý → rýchlejšie orezy
        if time.monotonic() >= deadline - 0.05:
            break

    if best is None:
        # extrémne zahustená pozícia a ani hĺbka 1 nestihla → rýchly odhad
        greedy = []
        for m in legal:
            board.push(m)
            greedy.append((-evaluate(board), m.uci()))
            board.pop()
        greedy.sort(key=lambda p: -p[0])
        best = greedy

    board.set_fen(fen)         # vždy obnov pôvodnú pozíciu (istota)

    if noise:
        best = [(s + random.randint(-noise, noise), uci) for s, uci in best]
        best.sort(key=lambda p: -p[0])
    top_score = best[0][0]
    top = [uci for s, uci in best if s >= top_score - 15]  # vyberaj z podobne dobrých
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


async def _finish_game(db: Session, game: Game, result: str, reason: str) -> dict[int, dict]:
    """Ukončí partiu, uloží výsledok, prepočíta ELO a pošle ho obom hráčom.
    Každý hráč dostane svoje nové ELO aj s rozdielom (delta), aby ho
    frontend ukázal hneď — v lobby aj na okne konca party — bez refreshu.

    Vráti slovník {user_id: payload} — tie isté dáta sa vložia aj do HTTP
    odpovede (ťah / vzdanie sa / čas), takže sa koniec party dozvie aj
    hráč, ktorému práve padol WebSocket."""
    game.status = "finished"
    game.result = result
    _draw_offers.pop(game.id, None)   # partia skončila — ponuka remízy už je zbytočná

    # ---- prepočet ELO (celkové + podľa časového formátu) ----
    # výsledok z pohľadu bieleho: win / loss / draw
    white_outcome = {"white_win": "win", "black_win": "loss", "draw": "draw"}[result]

    # hráči, ktorých sa koniec party týka (pri botovi len človek)
    involved: list[User] = []
    if game.bot_elo is not None:
        human_id = game.white_id or game.black_id
        if human_id is not None:
            u = db.get(User, human_id)
            if u is not None:
                involved.append(u)
    else:
        for uid in (game.white_id, game.black_id):
            if uid is not None:
                u = db.get(User, uid)
                if u is not None:
                    involved.append(u)

    # ELO pred prepočtom — z neho rátame rozdiel (delta) pre frontend
    before = {u.id: {"elo": u.elo, "bullet": u.elo_bullet,
                     "blitz": u.elo_blitz, "rapid": u.elo_rapid}
              for u in involved}

    if game.bot_elo is not None:
        # partia s botom: ráta sa len hráč (bot nemá účet), súperovo ELO = ELO bota
        human_outcome = white_outcome if game.white_id is not None else (
            {"win": "loss", "loss": "win", "draw": "draw"}[white_outcome]
        )
        if game.white_id is not None or game.black_id is not None:
            _rate_player(db, game.white_id or game.black_id, game.bot_elo,
                         human_outcome, game.time_control)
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

    # každému hráčovi osobne: jeho nové ELO + rozdiel (celkové aj podľa formátu)
    cat = tc_category(game.time_control)
    payloads: dict[int, dict] = {}
    for u in involved:
        db.refresh(u)
        b = before[u.id]
        payload = {
            "type": "game_over",
            "game_id": game.id,
            "reason": reason,
            "result": result,
            "elo": u.elo,
            "elo_delta": u.elo - b["elo"],
            "cat": cat,
            "cat_elo": getattr(u, "elo_" + cat),
            "cat_delta": getattr(u, "elo_" + cat) - b[cat],
        }
        payloads[u.id] = payload
        await manager.notify(u.id, payload)
    return payloads


# ============================================================
#  ENDPOINTY
# ============================================================

def _user_active_game(db: Session, user_id: int) -> Game | None:
    """Bežiaca (neukončená) partia hráča — kvôli kontrole, že hráč
    neštartuje/prijme ďalšiu partiu, kým jednu hrá."""
    return (
        db.query(Game)
        .filter(
            Game.status == "active",
            (Game.white_id == user_id) | (Game.black_id == user_id),
        )
        .order_by(Game.id.desc())
        .first()
    )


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
    if _user_active_game(db, user.id) is not None:
        raise HTTPException(
            status_code=400,
            detail="Už hráš jednu partiu — najprv ju dohraj alebo sa vzdaj.",
        )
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


@router.get("/games/active", response_model=schemas.GameOut | None)
def my_active_game(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Bežiaca partia prihláseného hráča. Frontend ju volá po pripojení
    WebSocketu a každých pár sekúnd — keď prijatá výzva/refresh/výpadok
    spojenia prebehol "mimo okna", šachovnica sa sama otvorí."""
    return _user_active_game(db, user.id)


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
    _draw_offers.pop(game_id, None)   # pozícia sa zmenila — čakajúca ponuka remízy zruší sa

    # 3) končil tento ťah partiu? (mat, pat, 50 ťahov…)
    over = _result_if_over(board)
    if over:
        payloads = await _finish_game(db, game, over[0], over[1])
        go = payloads.get(user.id)
        return schemas.MoveResultOut(
            your_move=schemas.MoveOut.model_validate(my_move),
            game_over=schemas.GameOverOut(**go) if go else None,
        )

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
        payloads = await _finish_game(db, game, over[0], over[1])
        go = payloads.get(user.id)
        return schemas.MoveResultOut(
            your_move=schemas.MoveOut.model_validate(my_move),
            bot_move=schemas.MoveOut.model_validate(bot_move),
            game_over=schemas.GameOverOut(**go) if go else None,
        )

    return schemas.MoveResultOut(
        your_move=schemas.MoveOut.model_validate(my_move),
        bot_move=schemas.MoveOut.model_validate(bot_move),
    )


@router.post("/games/{game_id}/draw/offer", response_model=schemas.GameOut)
async def offer_draw(
    game_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Ponúknutie remízy — súperovi cez WebSocket príde otázka, ktorú môže
    prijať (partia končí remízou) alebo odmietnuť. Funguje len v partii
    medzi dvoma hráčmi (proti botu remízu ponúknuť nemôžeš)."""
    game = db.get(Game, game_id)
    if game is None or game.status != "active":
        raise HTTPException(status_code=404, detail="Partia neexistuje alebo je ukončená")
    if user.id not in (game.white_id, game.black_id):
        raise HTTPException(status_code=403, detail="Nie si účastníkom tejto partie")
    if game.bot_elo is not None:
        raise HTTPException(status_code=400, detail="Remízu možno ponúknuť len v partii s hráčom")

    opponent_id = game.black_id if user.id == game.white_id else game.white_id
    _draw_offers[game_id] = user.id
    await manager.notify(
        opponent_id,
        {"type": "draw_offer", "game_id": game_id, "by": user.username},
    )
    return game


@router.post("/games/{game_id}/draw/accept", response_model=schemas.GameOut)
async def accept_draw(
    game_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Prijatie ponuky remízy — partia sa uzavrie dohodou, ELO sa pripočíta
    obom hráčom (remíza = 0,5 bodu)."""
    game = db.get(Game, game_id)
    if game is None or game.status != "active":
        raise HTTPException(status_code=404, detail="Partia neexistuje alebo je ukončená")
    if user.id not in (game.white_id, game.black_id):
        raise HTTPException(status_code=403, detail="Nie si účastníkom tejto partie")

    offerer = _draw_offers.get(game_id)
    if offerer is None or offerer == user.id:
        raise HTTPException(status_code=400, detail="Súper ti teraz žiadnu remízu neponúka")

    payloads = await _finish_game(db, game, "draw", "agreement")
    out = schemas.GameOut.model_validate(game)
    go = payloads.get(user.id)
    if go:
        out.game_over = schemas.GameOverOut(**go)
    return out


@router.post("/games/{game_id}/draw/decline", response_model=schemas.GameOut)
async def decline_draw(
    game_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Odmietnutie ponuky remízy — hra pokračuje, ponuknutý hráč sa to
    dozvie cez WebSocket."""
    game = db.get(Game, game_id)
    if game is None or game.status != "active":
        raise HTTPException(status_code=404, detail="Partia neexistuje alebo je ukončená")
    if user.id not in (game.white_id, game.black_id):
        raise HTTPException(status_code=403, detail="Nie si účastníkom tejto partie")

    offerer = _draw_offers.get(game_id)
    if offerer is None or offerer == user.id:
        raise HTTPException(status_code=400, detail="Žiadna ponuka remízy sa nedá odmietnuť")

    _draw_offers.pop(game_id, None)
    await manager.notify(offerer, {"type": "draw_declined", "game_id": game_id, "by": user.username})
    return game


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
    payloads = await _finish_game(db, game, result, "resign")
    out = schemas.GameOut.model_validate(game)
    go = payloads.get(user.id)
    if go:
        out.game_over = schemas.GameOverOut(**go)
    return out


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

    payloads = await _finish_game(db, game, result, "timeout")
    db.refresh(game)
    out = schemas.GameOut.model_validate(game)
    go = payloads.get(user.id)
    if go:
        out.game_over = schemas.GameOverOut(**go)
    return out
