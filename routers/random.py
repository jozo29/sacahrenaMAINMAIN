import random as random_module

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

import schemas
from database import get_db
from models import Game, RandomChallenge, User
from security import get_current_user
from ws import manager

router = APIRouter(prefix="/random", tags=["random"])


async def broadcast_pool(action: str, username: str = "", tc: str = "") -> None:
    """Oznámi všetkým online hráčom zmenu vo verejnom zozname výziev,
    aby mala každá otvorená obrazovka „Hrať s randomom" čerstvé dáta."""
    await manager.broadcast({"type": "random_pool", "action": action,
                             "username": username, "time_control": tc})


async def purge_user_entries(user_id: int) -> None:
    """Vymaže všetky hráčove verejné výzvy — volá sa pri odpojení od servera.
    Bez toho by v zozname viseli výzvy hráčov, ktorí už nie sú online."""
    from database import SessionLocal

    with SessionLocal() as db:
        rows = db.query(RandomChallenge).filter(RandomChallenge.user_id == user_id).all()
        if not rows:
            return
        db.query(RandomChallenge).filter(RandomChallenge.user_id == user_id).delete()
        db.commit()
    await broadcast_pool("remove")


def _out(db: Session, entry: RandomChallenge) -> schemas.RandomChallengeOut:
    author = db.get(User, entry.user_id)
    return schemas.RandomChallengeOut(
        id=entry.id,
        user_id=entry.user_id,
        username=author.username if author else "?",
        elo=author.elo if author else 800,
        flag=author.flag if author else "sk",
        online=manager.is_online(entry.user_id),
        time_control=entry.time_control,
    )


@router.get("", response_model=list[schemas.RandomChallengeOut])
def list_pool(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Celý verejný zoznam náhodných výziev — najnovšie navrchu."""
    entries = db.query(RandomChallenge).order_by(RandomChallenge.created_at.desc()).all()
    return [_out(db, e) for e in entries]


@router.post("", response_model=schemas.RandomChallengeOut, status_code=201)
async def join_pool(
    tc: str = Query(default="5+0", pattern=schemas.TC_PATTERN),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Vhodí hráča do zoznamu náhodných výziev (jedna výzva na hráča —
    opakované volanie len zmení časový formát)."""
    schemas.validate_tc(tc)
    entry = (
        db.query(RandomChallenge)
        .filter(RandomChallenge.user_id == user.id)
        .first()
    )
    if entry is None:
        entry = RandomChallenge(user_id=user.id, time_control=tc)
        db.add(entry)
    else:
        entry.time_control = tc
    db.commit()
    db.refresh(entry)

    await broadcast_pool("add", user.username, tc)
    return _out(db, entry)


@router.delete("", status_code=204)
async def leave_pool(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Stiahne hráčovu výzvu zo zoznamu (idempotentné — aj keď tam nie je)."""
    deleted = (
        db.query(RandomChallenge)
        .filter(RandomChallenge.user_id == user.id)
        .delete()
    )
    db.commit()
    if deleted:
        await broadcast_pool("remove")


@router.post("/{entry_id}/accept", response_model=schemas.GameOut)
async def accept_random(
    entry_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Prijme cudziu výzvu zo zoznamu — netreba byť kamaráti.
    Farby sa vylosujú náhodne, výzva sa hneď zmaže a jej autor
    dostane cez WebSocket game_id, takže obaja rovno hrajú."""
    entry = db.get(RandomChallenge, entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Táto výzva už nie je v zozname")
    if entry.user_id == user.id:
        raise HTTPException(status_code=400, detail="Svoju vlastnú výzvu nemôžeš prijať")

    author = db.get(User, entry.user_id)
    if author is None or author.is_banned:
        db.delete(entry)
        db.commit()
        await broadcast_pool("remove")
        raise HTTPException(status_code=404, detail="Táto výzva už nie je v zozname")

    # jediné miesto, kde sa farby losujú — autor výzvy nemá žiadnu výhodu
    author_is_white = random_module.choice([True, False])
    if author_is_white:
        game = Game(white_id=author.id, black_id=user.id, time_control=entry.time_control)
    else:
        game = Game(white_id=user.id, black_id=author.id, time_control=entry.time_control)
    db.add(game)
    db.delete(entry)
    db.commit()
    db.refresh(game)

    await manager.notify(
        author.id,
        {
            "type": "random_accepted",
            "game_id": game.id,
            "opponent": user.username,
            "time_control": game.time_control,
        },
    )
    await broadcast_pool("remove")
    return game