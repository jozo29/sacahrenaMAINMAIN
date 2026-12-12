from fastapi import WebSocket


class ConnectionManager:
    """Drží WebSocket pripojenia všetkých prihlásených hráčov.

    Kľúč = id používateľa. Vďaka tomu vieme:
      - kto je online (is_online) → zelená bodka v sidebar,
      - poslať správu konkrétnemu hráčovi (notify) → výzvy, ťahy aj chat.
    Pozn.: funguje pri jednom procese servera; pre viac strojov by si
    neskôr použil Redis pub/sub.
    """

    def __init__(self) -> None:
        self.active: dict[int, WebSocket] = {}

    def is_online(self, user_id: int) -> bool:
        return user_id in self.active

    async def connect(self, user_id: int, websocket: WebSocket) -> None:
        await websocket.accept()
        self.active[user_id] = websocket

    def disconnect(self, user_id: int) -> None:
        self.active.pop(user_id, None)

    async def notify(self, user_id: int, payload: dict) -> None:
        """Pošle správu hráčovi, ak je online. Ak nie je, správa sa zahodí."""
        websocket = self.active.get(user_id)
        if websocket is None:
            return
        try:
            await websocket.send_json(payload)
        except Exception:
            self.disconnect(user_id)

    async def broadcast(self, payload: dict) -> None:
        """Pošle správu VŠETKým online hráčom — používa sa pri zmenách
        zoznamu náhodných výziev (Hrať s randomom), aby si každý hneď videl
        aktuálny zoznam, keď má obrazovku otvorenú."""
        for user_id, websocket in list(self.active.items()):
            try:
                await websocket.send_json(payload)
            except Exception:
                self.disconnect(user_id)


# jediná inštancia pre celú aplikáciu
manager = ConnectionManager()