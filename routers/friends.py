from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

import schemas
from database import get_db
from models import Friendship, User
from security import get_current_user
from ws import manager

router = APIRouter(prefix="/friends", tags=["friends"])


def are_friends(db: Session, a_id: int, b_id: int) -> bool:
    """Kamaráti = existuje accepted riadok v oboch smeroch (stačí jeden)."""
    row = (
        db.query(Friendship)
        .filter(Friendship.user_id == a_id, Friendship.friend_id == b_id)
        .first()
    )
    return row is not None and row.status == "accepted"


def _out(db: Session, friend: User) -> schemas.FriendOut:
    return schemas.FriendOut(
        id=friend.id, username=friend.username, elo=friend.elo,
        flag=friend.flag, online=manager.is_online(friend.id),
    )


@router.get("", response_model=list[schemas.FriendOut])
def list_friends(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Zoznam kamarátov (prijaté priateľstvá) + online status."""
    rows = (
        db.query(Friendship)
        .filter(Friendship.user_id == user.id, Friendship.status == "accepted")
        .all()
    )
    friends = []
    for row in rows:
        friend = db.get(User, row.friend_id)
        if friend is not None and not friend.is_banned:
            friends.append(_out(db, friend))
    friends.sort(key=lambda f: (not f.online, f.username.lower()))
    return friends


@router.get("/requests", response_model=list[schemas.FriendRequestOut])
def incoming_requests(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Žiadosti o priateľstvo, ktoré na mňa čakajú (notifikácie)."""
    rows = (
        db.query(Friendship)
        .filter(Friendship.friend_id == user.id, Friendship.status == "pending")
        .all()
    )
    out = []
    for row in rows:
        sender = db.get(User, row.user_id)
        if sender is not None and not sender.is_banned:
            out.append(schemas.FriendRequestOut(
                friendship_id=row.id, user=schemas.UserOut.model_validate(sender)))
    return out


@router.post("/{user_id}", status_code=201)
async def send_request(
    user_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Pošle žiadosť o priateľstvo. Ak súper už žiadosť poslal, priateľstvo vznikne hneď."""
    if user_id == user.id:
        raise HTTPException(status_code=400, detail="Sám seba nemôžeš pridať medzi kamarátov")
    target = db.get(User, user_id)
    if target is None or target.is_banned:
        raise HTTPException(status_code=404, detail="Používateľ neexistuje")
    if are_friends(db, user.id, user_id):
        raise HTTPException(status_code=400, detail="Už ste kamaráti")

    # ono mi už poslal žiadosť? → priateľstvo schválim za neho (žiadna čakacia doba)
    reverse = (
        db.query(Friendship)
        .filter(Friendship.user_id == user_id, Friendship.friend_id == user.id)
        .first()
    )
    if reverse and reverse.status == "pending":
        reverse.status = "accepted"
        mine = (
            db.query(Friendship)
            .filter(Friendship.user_id == user.id, Friendship.friend_id == user_id)
            .first()
        )
        if mine is None:
            mine = Friendship(user_id=user.id, friend_id=user_id, status="accepted")
            db.add(mine)
        else:
            mine.status = "accepted"
        db.commit()
        await manager.notify(user_id, {"type": "friend_accepted", "from": user.username})
        return {"status": "accepted"}

    mine = (
        db.query(Friendship)
        .filter(Friendship.user_id == user.id, Friendship.friend_id == user_id)
        .first()
    )
    if mine and mine.status == "pending":
        raise HTTPException(status_code=400, detail="Žiadosť už bola odoslaná, čaká na odpoveď")
    if mine:
        mine.status = "pending"
    else:
        db.add(Friendship(user_id=user.id, friend_id=user_id, status="pending"))
    db.commit()

    await manager.notify(
        user_id,
        {"type": "friend_request", "from": user.username, "from_id": user.id},
    )
    return {"status": "pending"}


@router.post("/{user_id}/accept", status_code=200)
async def accept_request(
    user_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Prijme žiadosť od hráča user_id — vznikne vzťah v oboch smeroch."""
    row = (
        db.query(Friendship)
        .filter(
            Friendship.user_id == user_id,
            Friendship.friend_id == user.id,
            Friendship.status == "pending",
        )
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Žiadosť od tohto hráča neexistuje")

    row.status = "accepted"
    reverse = (
        db.query(Friendship)
        .filter(Friendship.user_id == user.id, Friendship.friend_id == user_id)
        .first()
    )
    if reverse is None:
        db.add(Friendship(user_id=user.id, friend_id=user_id, status="accepted"))
    else:
        reverse.status = "accepted"
    db.commit()

    sender = db.get(User, user_id)
    await manager.notify(
        user_id, {"type": "friend_accepted", "from": user.username})
    return _out(db, sender)


@router.post("/{user_id}/decline", status_code=204)
def decline_request(
    user_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Odmietne žiadosť — riadok žiadosti sa zmaže."""
    row = (
        db.query(Friendship)
        .filter(
            Friendship.user_id == user_id,
            Friendship.friend_id == user.id,
            Friendship.status == "pending",
        )
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Žiadosť od tohto hráča neexistuje")
    db.delete(row)
    db.commit()


@router.delete("/{user_id}", status_code=204)
def remove_friend(
    user_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Odstráni kamaráta (aj jeho žiadosti) — zmaže vzťah v oboch smeroch."""
    removed = 0
    for f, t in ((user.id, user_id), (user_id, user.id)):
        row = (
            db.query(Friendship)
            .filter(Friendship.user_id == f, Friendship.friend_id == t)
            .first()
        )
        if row is not None:
            db.delete(row)
            removed += 1
    if removed == 0:
        raise HTTPException(status_code=404, detail="Toto priateľstvo neexistuje")
    db.commit()