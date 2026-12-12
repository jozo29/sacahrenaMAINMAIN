from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

import schemas
from database import get_db
from models import Message, User
from routers.friends import are_friends
from security import get_current_user
from ws import manager

router = APIRouter(prefix="/chat", tags=["chat"])


@router.get("/unread", response_model=list[schemas.UnreadOut])
def unread(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Neprečítané správy zoskupené odosielateľom (odznak v notifikáciách)."""
    rows = (
        db.query(
            Message.from_user_id,
            func.count(Message.id).label("cnt"),
            func.max(Message.created_at).label("last_time"),
        )
        .filter(Message.to_user_id == user.id, Message.is_read == False)  # noqa: E712
        .group_by(Message.from_user_id)
        .all()
    )
    out = []
    for sender_id, cnt, _last in rows:
        sender = db.get(User, sender_id)
        if sender is None:
            continue
        last = (
            db.query(Message)
            .filter(Message.from_user_id == sender_id, Message.to_user_id == user.id)
            .order_by(Message.created_at.desc())
            .first()
        )
        out.append(
            schemas.UnreadOut(
                from_user_id=sender_id,
                username=sender.username,
                count=cnt,
                last=last.content if last else "",
            )
        )
    out.sort(key=lambda r: -r.count)
    return out


@router.get("/{user_id}", response_model=list[schemas.MessageOut])
def history(
    user_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """História chatu s kamarátom (posledných 200 správ). Zároveň označí
    jeho správy ako prečítané — odznak v notifikáciách tým zmizne."""
    if db.get(User, user_id) is None:
        raise HTTPException(status_code=404, detail="Tento používateľ neexistuje")
    if not are_friends(db, user.id, user_id):
        raise HTTPException(status_code=403, detail="Chat je len medzi kamarátmi")

    # jeho správy mi označ ako prečítané
    db.query(Message).filter(
        Message.from_user_id == user_id,
        Message.to_user_id == user.id,
        Message.is_read == False,  # noqa: E712
    ).update({"is_read": True}, synchronize_session=False)

    messages = (
        db.query(Message)
        .filter(
            or_(
                (Message.from_user_id == user.id) & (Message.to_user_id == user_id),
                (Message.from_user_id == user_id) & (Message.to_user_id == user.id),
            )
        )
        .order_by(Message.created_at.desc())
        .limit(200)
        .all()
    )
    db.commit()
    return list(reversed(messages))


@router.post("/{user_id}", response_model=schemas.MessageOut, status_code=201)
async def send(
    user_id: int,
    data: schemas.ChatIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Pošle správu kamarátovi — uloží ju do databázy a ak je online,
    doručí mu ju okamžite cez WebSocket."""
    friend = db.get(User, user_id)
    if friend is None:
        raise HTTPException(status_code=404, detail="Tento používateľ neexistuje")
    if not are_friends(db, user.id, user_id):
        raise HTTPException(status_code=403, detail="Chat je len medzi kamarátmi")

    msg = Message(from_user_id=user.id, to_user_id=user_id, content=data.content.strip())
    db.add(msg)
    db.commit()
    db.refresh(msg)

    await manager.notify(
        user_id,
        {
            "type": "chat",
            "from_id": user.id,
            "from": user.username,
            "content": msg.content,
        },
    )
    return msg