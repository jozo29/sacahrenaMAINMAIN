from datetime import datetime

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

# Časový formát: "minúty+prírastok", napr. "5+0", "3+2", "15+10"
TC_PATTERN = r"^\d{1,3}\+\d{1,2}$"


def validate_tc(tc: str) -> None:
    """Skontroluje časový formát (minúty 1–60, prírastok 0–60 sekúnd)."""
    minutes, increment = tc.split("+")
    if not (1 <= int(minutes) <= 60 and 0 <= int(increment) <= 60):
        raise HTTPException(
            status_code=400,
            detail="Časový formát: minúty 1–60, prírastok 0–60 s (napr. 5+0)",
        )


# ISO kód krajiny pre vlajku pri mene (napr. "sk") — vykreslí sa z flagcdn.com
FLAG_PATTERN = r"^[a-z]{2}$"


# ---- Používatelia a auth ----

class UserOut(BaseModel):
    """Čo smieme poslať von o používateľovi (nikdy password_hash!)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    elo: int
    flag: str = "sk"
    is_admin: bool = False


class UserRowOut(BaseModel):
    """Riadok v zozname VŠETKÝCH hráčov v lobby."""

    id: int
    username: str
    elo: int
    flag: str = "sk"
    online: bool
    is_friend: bool          # už ste kamaráti
    request_sent: bool       # žiadosť o priateľstvo už čaká na odpoveď
    request_received: bool   # ono ti poslal/a žiadosť — môžeš prijať


class ProfileUpdateIn(BaseModel):
    """Úprava vlastného profilu — bio aj vlajka (obe polia voliteľné:
    null / chýbajúce = bez zmeny)."""

    bio: str | None = Field(default=None, max_length=280)
    flag: str | None = Field(default=None, pattern=FLAG_PATTERN)


class CategoryStats(BaseModel):
    elo: int
    games: int
    wins: int
    losses: int
    draws: int


class ProfileOut(BaseModel):
    """Profil hráča — meno, bio a štatistiky podľa časového formátu."""

    id: int
    username: str
    bio: str
    elo: int
    flag: str = "sk"
    is_admin: bool = False
    bullet: CategoryStats
    blitz: CategoryStats
    rapid: CategoryStats


class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=50)
    password: str = Field(min_length=6)


class LoginIn(BaseModel):
    username: str
    password: str


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


# ---- Kamaráti ----

class FriendOut(BaseModel):
    id: int
    username: str
    elo: int
    flag: str = "sk"
    online: bool


class FriendRequestOut(BaseModel):
    """Prichádzajúca žiadosť o priateľstvo (do notifikačného centra)."""

    friendship_id: int
    user: UserOut


# ---- Výzvy ----

class ChallengeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    from_user_id: int
    to_user_id: int
    status: str
    time_control: str = "10+0"


# ---- Náhodné výzvy (Hrať s randomom) ----

class RandomChallengeOut(BaseModel):
    """Jeden riadok vo verejnom zozname náhodných výziev."""

    id: int
    user_id: int
    username: str
    elo: int
    flag: str = "sk"
    online: bool
    time_control: str = "5+0"


# ---- Partie a ťahy ----

class MoveIn(BaseModel):
    """Ťah od klienta v UCI formáte, napr. 'e2e4'."""

    uci: str = Field(pattern=r"^[a-h][1-8][a-h][1-8][qrbn]?$")


class MoveOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ply: int
    uci: str
    player_id: int | None


class MoveResultOut(BaseModel):
    """Odpoveď na ťah: vlastný ťah + prípadná okamžitá odpoveď bota."""

    your_move: MoveOut
    bot_move: MoveOut | None = None


class GameOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    white_id: int | None
    black_id: int | None
    bot_elo: int | None
    status: str
    time_control: str = "10+0"
    result: str | None = None


class GameDetailOut(GameOut):
    white_username: str | None = None
    black_username: str | None = None
    white_flag: str | None = None
    black_flag: str | None = None
    moves: list[MoveOut] = []


# ---- Chat ----

class ChatIn(BaseModel):
    content: str = Field(min_length=1, max_length=500)


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    from_user_id: int
    to_user_id: int
    content: str
    created_at: datetime


class UnreadOut(BaseModel):
    """Neprečítané správy od jedného hráča (do notifikačného centra)."""

    from_user_id: int
    username: str
    count: int
    last: str


# ---- Admin ----

class AdminUserOut(BaseModel):
    id: int
    username: str
    elo: int
    is_admin: bool
    is_banned: bool
    online: bool
    created_at: datetime