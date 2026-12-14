import security
from database import Base, engine
from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sqlalchemy import text
from routers import admin, auth, challenges, chat, friends, games, random, users
from ws import manager

# Pri štarte vytvorí tabuľky podľa models.py (nové tabuľky, napr. messages).
# (v poriadnej produkcii by si neskôr použil migrácie — Alembic).
Base.metadata.create_all(bind=engine)


# Mini-migrácia: ak databáza vznikla so staršou verziou projektu, doplní nové
# stĺpce. PostgreSQL to zvláda priamo ("ADD COLUMN IF NOT EXISTS"); keď stĺpec
# už existuje, chyba sa potichu ignoruje. Tak nemusíš v Neonu nič meniť ručne.
def run_migrations() -> None:
    statements = [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_banned BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS bio VARCHAR(280) NOT NULL DEFAULT ''",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS elo_bullet INTEGER NOT NULL DEFAULT 800",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS elo_blitz INTEGER NOT NULL DEFAULT 800",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS elo_rapid INTEGER NOT NULL DEFAULT 800",
        "ALTER TABLE games ADD COLUMN IF NOT EXISTS time_control VARCHAR(10) NOT NULL DEFAULT '10+0'",
        "ALTER TABLE games ADD COLUMN IF NOT EXISTS result VARCHAR(20)",
        "ALTER TABLE challenges ADD COLUMN IF NOT EXISTS time_control VARCHAR(10) NOT NULL DEFAULT '10+0'",
        "ALTER TABLE friendships ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'accepted'",
        "ALTER TABLE messages ADD COLUMN IF NOT EXISTS is_read BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS flag VARCHAR(2) NOT NULL DEFAULT 'sk'",
    ]
    with engine.connect() as conn:
        for statement in statements:
            try:
                conn.execute(text(statement))
                conn.commit()
            except Exception:
                pass  # stĺpec už existuje (alebo beží SQLite) — pokojne ignoruj


run_migrations()

app = FastAPI(title="ŠachArena API", version="2.0.0")

# CORS — dovoľí stránke index.html volať tento server z prehliadača.
# V produkcii nahraď "*" konkrétnou doménou, napr. "https://sacharena.sk".
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(friends.router)
app.include_router(users.router)
app.include_router(challenges.router)
app.include_router(games.router)
app.include_router(chat.router)
app.include_router(random.router)
app.include_router(admin.router)


@app.get("/")
def root():
    # Hlavná stránka — samotná hra (index.html leží vedľa main.py).
    return FileResponse("index.html")


@app.get("/health")
def health():
    # Rýchla kontrola, že server žije (tu sa teraz zobrazí ten JSON).
    return {"app": "ŠachArena API", "status": "ok", "version": "2.0.0"}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, token: str = Query(...)):
    """Jedno WebSocket spojenie na prihláseného hráča.

    Cez toto spojenie tečú: výzvy, prijatie výzvy (game_id), ťahy,
    chatové správy a upozornenia pre admina.
    Token sa posiela ako query parameter, lebo prehliadačový WebSocket
    nedovoľuje nastaviť hlavičku Authorization.
    """
    user_id = security.decode_token(token)
    if user_id is None:
        await websocket.close(code=1008)  # neplatný token
        return

    await manager.connect(user_id, websocket)
    try:
        while True:
            # Klient nič neposiela — tento riadok len drží spojenie otvorené.
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(user_id)
        # hráč odišiel zo stránky → jeho verejné výzvy (Hrať s randomom)
        # už nikto nemôže prijať, takže ich zo zoznamu stiahneme
        await random.purge_user_entries(user_id)
