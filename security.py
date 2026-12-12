import os
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from database import get_db
from models import User

SECRET_KEY = os.getenv("SECRET_KEY", "zmen-toto-v-produkcii")
ALGORITHM = "HS256"
TOKEN_DAYS = 7

bearer_scheme = HTTPBearer()  # číta hlavičku: Authorization: Bearer <token>


# ---- Heslá (bcrypt) ----

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))


# ---- JWT tokeny ----

def create_token(user_id: int) -> str:
    payload = {
        "sub": str(user_id),  # sub = „subject“ — id používateľa
        "exp": datetime.now(timezone.utc) + timedelta(days=TOKEN_DAYS),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def decode_token(token: str) -> int | None:
    """Vráti id používateľa, alebo None ak je token neplatný/expirovaný."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        return None


# ---- Dependency: z hlavičky vyrobí prihláseného používateľa ----

def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    user_id = decode_token(credentials.credentials)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Neplatný alebo expirovaný token")
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="Používateľ neexistuje")
    return user