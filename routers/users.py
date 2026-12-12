from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

import schemas
from database import get_db
from models import Friendship, Game, User
from security import get_current_user
from ws import manager

router = APIRouter(prefix="/users", tags=["users"])


def tc_category(tc: str) -> str:
    """Časový formát → kategória. Bullet do 3 min, blitz 3–9 min, rýchla 10+ min."""
    try:
        minutes = int(tc.split("+")[0])
    except (ValueError, IndexError):
        return "rapid"
    if minutes < 3:
        return "bullet"
    if minutes < 10:
        return "blitz"
    return "rapid"


def _category_stats(db: Session, user_id: int) -> dict[str, schemas.CategoryStats]:
    """Vyhodnotí vyhraté/prehrané/remizované partie podľa časového formátu.
    Štatistiky sa počítajú priamo z tabuľky games — žiadna extra tabuľka."""
    base = {"elo": 800, "games": 0, "wins": 0, "losses": 0, "draws": 0}
    stats = {"bullet": dict(base), "blitz": dict(base), "rapid": dict(base)}

    games = (
        db.query(Game)
        .filter(
            Game.status == "finished",
            Game.result.isnot(None),
            or_(Game.white_id == user_id, Game.black_id == user_id),
        )
        .all()
    )
    for g in games:
        cat = tc_category(g.time_control)
        s = stats.get(cat)
        if s is None:
            continue
        s["games"] += 1
        if g.result == "draw":
            s["draws"] += 1
        elif (g.result == "white_win") == (g.white_id == user_id):
            s["wins"] += 1
        else:
            s["losses"] += 1
    return {k: schemas.CategoryStats(**v) for k, v in stats.items()}


@router.get("", response_model=list[schemas.UserRowOut])
def list_users(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Všetky účty v lobby — online hore, potom podľa ELO.
    S každým riadkom prídu aj vlajky: kamarát? žiadosť odoslaná? žiadosť prišla?"""
    users = db.query(User).filter(User.is_banned == False).all()  # noqa: E712
    accepted = {
        f.friend_id
        for f in db.query(Friendship)
        .filter(Friendship.user_id == user.id, Friendship.status == "accepted")
        .all()
    }
    sent = {
        f.friend_id
        for f in db.query(Friendship)
        .filter(Friendship.user_id == user.id, Friendship.status == "pending")
        .all()
    }
    received = {
        f.user_id
        for f in db.query(Friendship)
        .filter(Friendship.friend_id == user.id, Friendship.status == "pending")
        .all()
    }

    rows = []
    for u in users:
        if u.id == user.id:
            continue  # seba do zoznamu nedávam
        rows.append(
            schemas.UserRowOut(
                id=u.id,
                username=u.username,
                elo=u.elo,
                flag=u.flag,
                online=manager.is_online(u.id),
                is_friend=u.id in accepted,
                request_sent=u.id in sent,
                request_received=u.id in received,
            )
        )
    rows.sort(key=lambda r: (not r.online, -r.elo, r.username.lower()))
    return rows


@router.get("/{user_id}/profile", response_model=schemas.ProfileOut)
def get_profile(user_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Profil hráča: meno, bio, vlajka a ELO + počty hier podľa časového formátu."""
    target = db.get(User, user_id)
    if target is None or target.is_banned:
        raise HTTPException(status_code=404, detail="Používateľ neexistuje")
    stats = _category_stats(db, user_id)
    stats["bullet"].elo = target.elo_bullet
    stats["blitz"].elo = target.elo_blitz
    stats["rapid"].elo = target.elo_rapid
    return schemas.ProfileOut(
        id=target.id,
        username=target.username,
        bio=target.bio or "",
        elo=target.elo,
        flag=target.flag,
        is_admin=target.is_admin,
        bullet=stats["bullet"],
        blitz=stats["blitz"],
        rapid=stats["rapid"],
    )


@router.put("/me", response_model=schemas.ProfileOut)
def update_me(data: schemas.ProfileUpdateIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Úprava vlastného profilu — bio aj vlajka pri mene.
    Pole, ktoré príde ako null, sa nemení."""
    if data.bio is not None:
        user.bio = data.bio.strip()
    if data.flag is not None:
        user.flag = data.flag
    db.commit()
    db.refresh(user)
    stats = _category_stats(db, user.id)
    stats["bullet"].elo = user.elo_bullet
    stats["blitz"].elo = user.elo_blitz
    stats["rapid"].elo = user.elo_rapid
    return schemas.ProfileOut(
        id=user.id,
        username=user.username,
        bio=user.bio,
        elo=user.elo,
        flag=user.flag,
        is_admin=user.is_admin,
        bullet=stats["bullet"],
        blitz=stats["blitz"],
        rapid=stats["rapid"],
    )