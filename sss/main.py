import io
import base64
from typing import Dict, List
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
import qrcode

app = FastAPI()
templates = Jinja2Templates(directory="templates")


def make_qr_base64(url: str) -> str:
    qr = qrcode.QRCode(box_size=6, border=2)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0f172a", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def get_public_base_url(request: Request) -> str:
    forwarded_proto = request.headers.get("x-forwarded-proto")
    forwarded_host = request.headers.get("x-forwarded-host")

    if forwarded_host:
        proto = (forwarded_proto or request.url.scheme or "https").split(",")[0].strip()
        host = forwarded_host.split(",")[0].strip()
        return f"{proto}://{host}".rstrip("/")

    base_url = str(request.base_url).rstrip("/")
    if "onrender.com" in base_url and base_url.startswith("http://"):
        base_url = base_url.replace("http://", "https://", 1)
    return base_url


class GameState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.team_names = {"pros": "1-ТОП: ЖИ Пайдасы", "cons": "2-ТОП: ЖИ Зияны"}
        self.items: List[dict] = []
        self.next_id: int = 1
        self.duration_sec: int = 180
        self.remaining_sec: int = 180
        self.running: bool = False
        self.finished: bool = False
        self.seen_texts = set()

    def scores(self) -> Dict[str, int]:
        return {
            "pros": sum(1 for x in self.items if x["side"] == "pros"),
            "cons": sum(1 for x in self.items if x["side"] == "cons"),
        }

    def snapshot(self) -> dict:
        return {
            "type": "state",
            "team_names": self.team_names,
            "items": self.items,
            "scores": self.scores(),
            "duration_sec": self.duration_sec,
            "remaining_sec": self.remaining_sec,
            "running": self.running,
            "finished": self.finished,
        }


state = GameState()


class ConnectionManager:
    def __init__(self):
        self.active: List[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active.append(ws)

    def disconnect(self, ws: WebSocket):
        if ws in self.active:
            self.active.remove(ws)

    async def broadcast(self, payload: dict):
        dead = []
        for ws in self.active:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


manager = ConnectionManager()


@app.get("/", response_class=HTMLResponse)
@app.get("/board", response_class=HTMLResponse)
async def board_page(request: Request):
    base_url = get_public_base_url(request)
    pros_url = f"{base_url}/play/pros"
    cons_url = f"{base_url}/play/cons"
    return templates.TemplateResponse(
        request,
        "board.html",
        context={
            "pros_url": pros_url,
            "cons_url": cons_url,
            "pros_qr": make_qr_base64(pros_url),
            "cons_qr": make_qr_base64(cons_url),
        },
    )


@app.get("/play/{side}", response_class=HTMLResponse)
async def phone_page(request: Request, side: str):
    if side not in ("pros", "cons"):
        side = "pros"
    return templates.TemplateResponse(
        request,
        "phone.html",
        context={"side": side},
    )


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await manager.connect(ws)
    await ws.send_json(state.snapshot())
    try:
        while True:
            data = await ws.receive_json()
            action = data.get("action")

            if action == "submit_idea":
                if state.finished:
                    await ws.send_json({"type": "error", "message": "Уақыт аяқталды!"})
                    continue
                side = data.get("side")
                text = (data.get("text") or "").strip()
                author = (data.get("author") or "").strip()
                if side not in ("pros", "cons") or not text:
                    await ws.send_json({"type": "error", "message": "Мәтін бос болмасын."})
                    continue
                key = f"{side}:{text.lower()}"
                if key in state.seen_texts:
                    await ws.send_json({"type": "error", "message": "Бұл пікір бұрын жазылған!"})
                    continue
                state.seen_texts.add(key)
                item_id = state.next_id
                state.next_id += 1
                state.items.insert(
                    0,
                    {
                        "id": item_id,
                        "side": side,
                        "text": text,
                        "author": author,
                    },
                )
                await manager.broadcast(state.snapshot())

            elif action == "tick":
                if state.running and not state.finished:
                    state.remaining_sec = max(0, state.remaining_sec - 1)
                    if state.remaining_sec == 0:
                        state.running = False
                        state.finished = True
                    await manager.broadcast(state.snapshot())

            elif action == "start_timer":
                if state.remaining_sec <= 0:
                    state.remaining_sec = state.duration_sec
                state.finished = False
                state.running = True
                await manager.broadcast(state.snapshot())

            elif action == "pause_timer":
                state.running = False
                await manager.broadcast(state.snapshot())

            elif action == "set_duration":
                minutes = max(1, min(60, int(data.get("minutes", 3))))
                state.running = False
                state.finished = False
                state.duration_sec = minutes * 60
                state.remaining_sec = state.duration_sec
                await manager.broadcast(state.snapshot())

            elif action == "reset_game":
                minutes = state.duration_sec // 60 or 3
                state.reset()
                state.duration_sec = minutes * 60
                state.remaining_sec = minutes * 60
                await manager.broadcast(state.snapshot())

            elif action == "finish_game":
                state.running = False
                state.finished = True
                await manager.broadcast(state.snapshot())

            elif action == "delete_item":
                item_id = data.get("id")
                state.items = [x for x in state.items if x["id"] != item_id]
                await manager.broadcast(state.snapshot())

    except WebSocketDisconnect:
        manager.disconnect(ws)