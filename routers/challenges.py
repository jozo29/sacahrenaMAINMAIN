from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

import schemas
from database import get_db
from models import Challenge, Game, User
from security import get_current_user
from ws import manager

router = APIRouter(prefix="/challenges", tags=["challenges"])


@router.post("/{to_user_id}", response_model=schemas.ChallengeOut, status_code=201)
async def send_challenge(
    to_user_id: int,
    tc: str = Query(default="10+0", pattern=schemas.TC_PATTERN),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Tlačidlo „Vyzvať“ — uloží výzvu (aj s časovým formátom) a ak je súper online,
    hneď mu ju pošle cez WebSocket."""
    schemas.validate_tc(tc)
    if to_user_id == user.id:
        raise HTTPException(status_code=400, detail="Sám seba nemôžeš vyzvať")
    target = db.get(User, to_user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Tento používateľ neexistuje")

    pending = (
        db.query(Challenge)
        .filter(
            Challenge.from_user_id == user.id,
            Challenge.to_user_id == to_user_id,
            Challenge.status == "pending",
        )
        .first()
    )
    if pending:
        raise HTTPException(status_code=400, detail="Výzva tomuto hráčovi už visí")

    challenge = Challenge(from_user_id=user.id, to_user_id=to_user_id, time_control=tc)
    db.add(challenge)
    db.commit()
    db.refresh(challenge)

    await manager.notify(
        to_user_id,
        {
            "type": "challenge",
            "challenge_id": challenge.id,
            "from": user.username,
            "time_control": tc,
        },
    )
    return challenge


@router.get("", response_model=list[schemas.ChallengeOut])
def my_challenges(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Moje nevyriešené výzvy (prichádzajúce aj odchádzajúce)."""
    return (
        db.query(Challenge)
        .filter(
            (Challenge.to_user_id == user.id) | (Challenge.from_user_id == user.id),
            Challenge.status == "pending",
        )
        .all()
    )


def _active_game(db: Session, user_id: int) -> Game | None:
    """Bežiaca (neukončená) partia hráča — čiže práve hrá."""
    return (
        db.query(Game)
        .filter(
            Game.status == "active",
            (Game.white_id == user_id) | (Game.black_id == user_id),
        )
        .order_by(Game.id.desc())
        .first()
    )


@router.post("/{challenge_id}/accept", response_model=schemas.GameOut)
async def accept_challenge(
    challenge_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Prijatie výzvy — vznikne partia (vyzývateľ hrá bielym) a súper dostane game_id.
    Počas bežiacej partie nie je možné výzvu prijať (ani keď hrá vyzývateľ)."""
    challenge = db.get(Challenge, challenge_id)
    if challenge is None or challenge.to_user_id != user.id:
        raise HTTPException(status_code=404, detail="Výzva neexistuje")
    if challenge.status != "pending":
        raise HTTPException(status_code=400, detail="Táto výzva už bola vyriešená")
    if _active_game(db, user.id) is not None:
        raise HTTPException(
            status_code=400,
            detail="Práve hráš inú partiu — výzvu prijmeš, až keď ju dohraš.",
        )
    if _active_game(db, challenge.from_user_id) is not None:
        raise HTTPException(
            status_code=400,
            detail="Hráč, ktorý ťa vyzval, práve hrá inú partiu — skús to neskôr.",
        )

    challenge.status = "accepted"
    game = Game(
        white_id=challenge.from_user_id,
        black_id=challenge.to_user_id,
        time_control=challenge.time_control,
    )
    db.add(game)
    db.commit()
    db.refresh(game)

    await manager.notify(
        challenge.from_user_id,
        {
            "type": "challenge_accepted",
            "game_id": game.id,
            "opponent": user.username,
            "time_control": game.time_control,
        },
    )
    return game


@router.post("/{challenge_id}/decline", response_model=schemas.ChallengeOut)
async def decline_challenge(
    challenge_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    challenge = db.get(Challenge, challenge_id)
    if challenge is None or challenge.to_user_id != user.id:
        raise HTTPException(status_code=404, detail="Výzva neexistuje")
    if challenge.status != "pending":
        raise HTTPException(status_code=400, detail="Táto výzva už bola vyriešená")

    challenge.status = "declined"
    db.commit()
    await manager.notify(challenge.from_user_id, {"type": "challenge_declined", "by": user.username})
    return challenge
