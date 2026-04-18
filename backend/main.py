"""
FastAPI entrypoint.

Serves the frontend files, exposes a REST endpoint for creating/looking up
games, and provides the WebSocket endpoint for real-time gameplay.

Run with:
    uvicorn backend.main:app --reload
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .game_manager import GameManager
from .models import GameConfig
from .websocket_manager import ConnectionManager


# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = FastAPI(title="Supply Chain Simulation")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

connection_manager = ConnectionManager()
game_manager = GameManager(connection_manager)


# Static frontend (index.html, script.js, style.css) sits in ../frontend
BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
FRONTEND_DIR = PROJECT_ROOT / "frontend"


# ---------------------------------------------------------------------------
# REST endpoints
# ---------------------------------------------------------------------------


class CreateGameRequest(BaseModel):
    game_id: Optional[str] = Field(default=None, description="Optional: reuse an ID")
    total_days: int = Field(default=15, ge=3, le=40)
    capital_per_player: int = Field(default=100, ge=10, le=1000)
    phase_timer_seconds: int = Field(default=90, ge=10, le=600)
    base_demand: int = Field(default=70)
    amplitude: int = Field(default=30)
    period: int = Field(default=8, ge=2, le=30)
    noise_min: int = Field(default=-10)
    noise_max: int = Field(default=10)
    max_carryover: int = Field(default=100, ge=0)
    random_seed: int = Field(default=42)


@app.post("/api/games")
async def create_game(req: CreateGameRequest):
    """Create a new game (or reuse an existing id). Returns the id."""
    existing = game_manager.get(req.game_id) if req.game_id else None
    if existing is not None:
        return {"gameId": existing.game_id, "existed": True}

    config = GameConfig(
        total_days=req.total_days,
        capital_per_player=req.capital_per_player,
        phase_timer_seconds=req.phase_timer_seconds,
        base_demand=req.base_demand,
        amplitude=req.amplitude,
        period=req.period,
        noise_min=req.noise_min,
        noise_max=req.noise_max,
        max_carryover=req.max_carryover,
        random_seed=req.random_seed,
    )
    game = await game_manager.get_or_create(req.game_id, config)
    return {"gameId": game.game_id, "existed": False}


@app.get("/api/games/{game_id}/exists")
async def game_exists(game_id: str):
    game = game_manager.get(game_id)
    return {"exists": game is not None, "phase": game.phase.value if game else None}


@app.get("/api/health")
async def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------


@app.websocket("/ws/{game_id}")
async def websocket_endpoint(websocket: WebSocket, game_id: str):
    await websocket.accept()

    player_id: Optional[str] = None
    game = None

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_text(
                    json.dumps({"type": "error", "message": "Invalid JSON."})
                )
                continue

            action = msg.get("action")

            # --- JOIN -------------------------------------------------------
            if action == "join_game":
                name = (msg.get("playerName") or "").strip()
                if not name:
                    await websocket.send_text(
                        json.dumps(
                            {"type": "error", "message": "playerName is required."}
                        )
                    )
                    continue

                # Auto-create game if it doesn't exist yet.
                game = await game_manager.get_or_create(game_id, GameConfig())
                try:
                    new_player_id = GameManager.new_player_id()
                    player, is_new = game.add_or_reconnect_player(new_player_id, name)
                except ValueError as e:
                    await websocket.send_text(
                        json.dumps({"type": "error", "message": str(e)})
                    )
                    continue

                player_id = player.player_id
                await connection_manager.register(
                    websocket=websocket,
                    player_id=player_id,
                    game_id=game.game_id,
                    team_id=player.team_id,
                )

                # Ack to the joining player with their identity.
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "joined",
                            "playerId": player.player_id,
                            "teamId": player.team_id,
                            "role": player.role.value,
                            "name": player.name,
                            "isNew": is_new,
                            "gameId": game.game_id,
                        }
                    )
                )
                # Broadcast new state to everyone in the game.
                await game.broadcast_state()

            # --- START GAME -------------------------------------------------
            elif action == "start_game":
                if game is None or player_id is None:
                    await websocket.send_text(
                        json.dumps(
                            {"type": "error", "message": "Join a game first."}
                        )
                    )
                    continue
                ok = await game.start_game_if_ready(player_id)
                if not ok:
                    await websocket.send_text(
                        json.dumps(
                            {
                                "type": "error",
                                "message": "Cannot start yet. Need at least 2 full teams (4 players each).",
                            }
                        )
                    )
                else:
                    await game.broadcast_state()

            # --- SUBMIT INVESTMENT -----------------------------------------
            elif action == "submit_investment":
                if game is None or player_id is None:
                    await websocket.send_text(
                        json.dumps(
                            {"type": "error", "message": "Join a game first."}
                        )
                    )
                    continue
                amount = msg.get("amount", 0)
                result = await game.submit_investment(player_id, amount)
                await websocket.send_text(
                    json.dumps({"type": "submit_ack", **result})
                )

            # --- NEXT ROUND ACK --------------------------------------------
            elif action == "next_round":
                # The round advances automatically after the results timer.
                # We accept this as a no-op ack (reserved for future use).
                await websocket.send_text(
                    json.dumps({"type": "next_round_ack"})
                )

            # --- CHAT ------------------------------------------------------
            elif action == "chat":
                if game is None or player_id is None:
                    continue
                text = msg.get("text", "")
                await game.post_chat(player_id, text)

            # --- PING ------------------------------------------------------
            elif action == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))

            else:
                await websocket.send_text(
                    json.dumps(
                        {"type": "error", "message": f"Unknown action: {action}"}
                    )
                )

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        try:
            await websocket.send_text(
                json.dumps({"type": "error", "message": f"Server error: {exc}"})
            )
        except Exception:
            pass
    finally:
        if player_id is not None:
            await connection_manager.unregister(player_id)
            if game is not None:
                game.mark_disconnected(player_id)
                await game.broadcast_state()


# ---------------------------------------------------------------------------
# Static frontend
# ---------------------------------------------------------------------------

# Serve /static/* from the frontend directory (script.js, style.css).
if FRONTEND_DIR.exists():
    app.mount(
        "/static",
        StaticFiles(directory=str(FRONTEND_DIR)),
        name="static",
    )


@app.get("/")
async def root_index():
    index_path = FRONTEND_DIR / "index.html"
    if not index_path.exists():
        return JSONResponse(
            {"error": "Frontend not found. Expected at frontend/index.html"},
            status_code=500,
        )
    return FileResponse(str(index_path))


@app.get("/script.js")
async def script_js():
    return FileResponse(str(FRONTEND_DIR / "script.js"))


@app.get("/style.css")
async def style_css():
    return FileResponse(str(FRONTEND_DIR / "style.css"))


# ---------------------------------------------------------------------------
# Dev entrypoint (so `python -m backend.main` works too)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("backend.main:app", host="0.0.0.0", port=port, reload=False)
