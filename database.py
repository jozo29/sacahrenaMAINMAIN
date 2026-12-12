import os

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

# Načíta .env súbor z project foldera (tam je adresa na Neon).
load_dotenv()

# Adresa databázy — berie sa z .env (Neon). Ak .env chýba, padne na lokálny SQLite.
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./chess.db")

# Neon dashboard dá adresu vo tvare postgresql://...
# SQLAlchemy pre náš ovládač psycopg potrebuje tvar postgresql+psycopg://...
# Tento riadok to opraví automaticky, takže môžeš vložiť adresu z Neonu tak, ako je.
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    """Základná trieda — každý model v models.py z nej dedí."""


def get_db():
    """FastAPI dependency: otvorí session a na konci požiadavky ju zatvorí."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()