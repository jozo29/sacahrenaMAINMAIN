import os

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

import schemas
from database import get_db
from models import User
from security import create_token, get_current_user, hash_password, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])

# TAJNÁ FUNKCIA: meno zakončené týmto reťazcom založí ADMIN účet.
# Pri registrácii napríklad napíšeš "jozo.admin" → budeš admin.
# TIP: zmeň si ho na vlastné tajné zakončenie, napr. ".boss" alebo ".sach".
ADMIN_SUFFIX = os.getenv("ADMIN_SUFFIX", ".admin")


@router.post("/register", response_model=schemas.Token)
def register(data: schemas.RegisterIn, db: Session = Depends(get_db)):
    """Registrácia — založí hráča a rovno vráti token (nemusí sa hneď prihlasovať)."""
    if db.query(User).filter(User.username == data.username).first():
        raise HTTPException(status_code=400, detail="Používateľ s týmto menom už existuje")

    user = User(
        username=data.username,
        password_hash=hash_password(data.password),
        is_admin=data.username.lower().endswith(ADMIN_SUFFIX),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return schemas.Token(access_token=create_token(user.id), user=schemas.UserOut.model_validate(user))


@router.post("/login", response_model=schemas.Token)
def login(data: schemas.LoginIn, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.username == data.username).first()
    if user is None or not verify_password(data.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Nesprávne meno alebo heslo")
    if user.is_banned:
        raise HTTPException(status_code=403, detail="Tvoj účet bol zablokovaný adminom")
    return schemas.Token(access_token=create_token(user.id), user=schemas.UserOut.model_validate(user))


@router.get("/me", response_model=schemas.UserOut)
def me(user: User = Depends(get_current_user)):
    """Kto som? — frontend týmto overí uložený token po načítaní stránky."""
    return user