from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

import schemas
from database import get_db
from models import Challenge, Friendship, Game, Message, Move, User
from security import get_current_user
from ws import manager

router = APIRouter(prefix="/admin", tags=["admin"])


def get_admin_user(user: User = Depends(get_current_user)) -> User:
    """Dependency: pustí ďalej len admina, ostatným vráti 403."""
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Táto funkcia je len pre adminov")
    return user


@router.get("/users", response_model=list[schemas.AdminUserOut])
def list_users(admin: User = Depends(get_admin_user), db: Session = Depends(get_db)):
    """Zoznam VŠETKých hráčov — ELO, online status, blokácie, dátum registrácie."""
    users = db.query(User).order_by(User.id).all()
    return [
        schemas.AdminUserOut(
            id=u.id,
            username=u.username,
            elo=u.elo,
            is_admin=u.is_admin,
            is_banned=u.is_banned,
            online=manager.is_online(u.id),
            created_at=u.created_at,
        )
        for u in users
    ]


async def _set_ban(db: Session, admin: User, user_id: int, banned: bool) -> schemas.AdminUserOut:
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Používateľ neexistuje")
    if target.is_admin:
        raise HTTPException(status_code=400, detail="Iných adminov nemožno blokovať")
    if target.id == admin.id:
        raise HTTPException(status_code=400, detail="Sám seba nemožno blokovať")

    target.is_banned = banned
    db.commit()
    db.refresh(target)

    if banned:  # ak je online, okamžite ho odhlásime
        await manager.notify(target.id, {"type": "banned"})

    return schemas.AdminUserOut(
        id=target.id,
        username=target.username,
        elo=target.elo,
        is_admin=target.is_admin,
        is_banned=target.is_banned,
        online=manager.is_online(target.id),
        created_at=target.created_at,
    )


@router.post("/users/{user_id}/ban", response_model=schemas.AdminUserOut)
async def ban_user(
    user_id: int,
    admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """Zablokuje hráča — nemôže sa prihlásiť (dostane aj WS upozornenie)."""
    return await _set_ban(db, admin, user_id, banned=True)


@router.post("/users/{user_id}/unban", response_model=schemas.AdminUserOut)
async def unban_user(
    user_id: int,
    admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """Odblokuje hráča."""
    return await _set_ban(db, admin, user_id, banned=False)


@router.delete("/users/{user_id}", status_code=204)
async def delete_user(
    user_id: int,
    admin: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """Zmaže účet — aj všetky jeho partie, výzvy, kamarátstva a správy."""
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Používateľ neexistuje")
    if target.is_admin:
        raise HTTPException(status_code=400, detail="Iných adminov nemožno mazať")
    if target.id == admin.id:
        raise HTTPException(status_code=400, detail="Sám seba nemožno zmazať")

    # najprv zmažeme riadky, ktoré sa na účet odkazujú (kvôli cudzím kľúčom)
    db.query(Move).filter(Move.player_id == user_id).delete(synchronize_session=False)
    db.query(Message).filter(Message.from_user_id == user_id).delete(synchronize_session=False)
    db.query(Message).filter(Message.to_user_id == user_id).delete(synchronize_session=False)
    db.query(Friendship).filter(Friendship.user_id == user_id).delete(synchronize_session=False)
    db.query(Friendship).filter(Friendship.friend_id == user_id).delete(synchronize_session=False)
    db.query(Challenge).filter(Challenge.from_user_id == user_id).delete(synchronize_session=False)
    db.query(Challenge).filter(Challenge.to_user_id == user_id).delete(synchronize_session=False)
    db.query(Game).filter(or_(Game.white_id == user_id, Game.black_id == user_id)).delete(
        synchronize_session=False
    )

    db.delete(target)
    db.commit()

    await manager.notify(user_id, {"type": "account_deleted"})
    manager.disconnect(user_id)