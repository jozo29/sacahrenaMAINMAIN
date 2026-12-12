from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database import Base


def now() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    """Hráč — prihlásený používateľ."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(200))  # NIKDY neukladaj heslo v čistom texte
    # Vlajka pri mene — ISO kód krajiny (napr. "sk", "cz"), mení sa v profile
    flag: Mapped[str] = mapped_column(String(2), default="sk")
    elo: Mapped[int] = mapped_column(Integer, default=1200)
    # ELO rozdelené podľa časového formátu (ako na chess.com)
    elo_bullet: Mapped[int] = mapped_column(Integer, default=800)  # rýchle partie (do 3 min)
    elo_blitz: Mapped[int] = mapped_column(Integer, default=800)   # blitz (3–9 minút)
    elo_rapid: Mapped[int] = mapped_column(Integer, default=800)   # rýchla/klasika (10+ minút)
    # Krátky popis hráča, ktorý si môže upraviť vo svojom profile
    bio: Mapped[str] = mapped_column(String(280), default="")
    # TAJNÁ FUNKCIA: meno zakončené ".admin" (napr. jozo.admin) = admin účet
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    # Admin môže účet zablokovať — zablokovaný sa nemôže prihlásiť
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Friendship(Base):
    """Vzťah medzi hráčmi. status: pending (čaká na prijatie) | accepted (kamaráti).

    Žiadosť uložíme ako JEDEN riadok (user_id = žiadateľ, friend_id = adresát).
    Po prijatí vznikne druhý riadok v opačnom smere — starý kód počítal
    s dvoma riadkami naraz, preto je tu jednoduchá pomocná funkcia are_friends()."""

    __tablename__ = "friendships"
    __table_args__ = (UniqueConstraint("user_id", "friend_id", name="uq_friendship"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    friend_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | accepted
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Challenge(Base):
    """Výzva na partiu (tlačidlo „Vyzvať“). status: pending | accepted | declined."""

    __tablename__ = "challenges"

    id: Mapped[int] = mapped_column(primary_key=True)
    from_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    to_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    time_control: Mapped[str] = mapped_column(String(10), default="10+0")  # napr. "5+0"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Game(Base):
    """Partia. Ak bot_elo nie je null, je to partia proti botu (súper nie je užívateľ)."""

    __tablename__ = "games"

    id: Mapped[int] = mapped_column(primary_key=True)
    white_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    black_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    bot_elo: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | finished
    time_control: Mapped[str] = mapped_column(String(10), default="10+0")  # napr. "5+0"
    result: Mapped[str | None] = mapped_column(String(20), nullable=True)  # white_win | black_win | draw
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class RandomChallenge(Base):
    """Verejná výzva v zozname „Hrať s randomom".

    Hráč sa vloží do zoznamu (jedna výzva na hráča — unique user_id)
    a KTOKOĽvek ju môže prijať, aj keď nie je jeho kamarát.
    Po prijatí sa výzva zmaže a vznikne partia s náhodnými farbami.
    """

    __tablename__ = "random_challenges"
    __table_args__ = (UniqueConstraint("user_id", name="uq_random_user"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    time_control: Mapped[str] = mapped_column(String(10), default="5+0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Message(Base):
    """Súkromná správa medzi kamarátmi (chat)."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    from_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    to_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    content: Mapped[str] = mapped_column(String(500))
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)  # pre neprečítané odznaky
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Move(Base):
    """Jeden ťah v partii. uci formát: napr. 'e2e4', 'g1f3', povýšenie 'e7e8q'."""

    __tablename__ = "moves"

    id: Mapped[int] = mapped_column(primary_key=True)
    game_id: Mapped[int] = mapped_column(ForeignKey("games.id"), index=True)
    player_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)  # null = ťah bota
    ply: Mapped[int] = mapped_column(Integer)  # poradové číslo ťahu (1 = biely začína)
    uci: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)