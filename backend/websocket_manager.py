"""
WebSocket connection manager.

Tracks every open connection and provides targeted broadcast helpers
(per-player, per-team, per-game).
"""

from __future__ import annotations

import asyncio
import json
from typing import Dict, Optional, Set

from fastapi import WebSocket


class ConnectionManager:
    def __init__(self) -> None:
        # player_id -> WebSocket
        self._sockets: Dict[str, WebSocket] = {}
        # game_id -> set of player_ids
        self._game_players: Dict[str, Set[str]] = {}
        # player_id -> (game_id, team_id)
        self._player_meta: Dict[str, Dict[str, str]] = {}
        self._lock = asyncio.Lock()

    async def register(
        self,
        websocket: WebSocket,
        player_id: str,
        game_id: str,
        team_id: str,
    ) -> None:
        async with self._lock:
            # If the same player reconnects, close the old socket first.
            old = self._sockets.get(player_id)
            if old is not None and old is not websocket:
                try:
                    await old.close()
                except Exception:
                    pass
            self._sockets[player_id] = websocket
            self._player_meta[player_id] = {"gameId": game_id, "teamId": team_id}
            self._game_players.setdefault(game_id, set()).add(player_id)

    async def unregister(self, player_id: str) -> Optional[str]:
        """Remove a player's socket. Returns game_id if the player was tracked."""
        async with self._lock:
            meta = self._player_meta.pop(player_id, None)
            self._sockets.pop(player_id, None)
            if meta is None:
                return None
            game_id = meta["gameId"]
            players = self._game_players.get(game_id)
            if players is not None:
                players.discard(player_id)
                if not players:
                    self._game_players.pop(game_id, None)
            return game_id

    def is_connected(self, player_id: str) -> bool:
        return player_id in self._sockets

    def players_in_game(self, game_id: str) -> Set[str]:
        return set(self._game_players.get(game_id, set()))

    async def send_personal(self, player_id: str, message: dict) -> None:
        ws = self._sockets.get(player_id)
        if ws is None:
            return
        try:
            await ws.send_text(json.dumps(message))
        except Exception:
            # Drop the socket silently; the WS endpoint loop will clean up.
            pass

    async def broadcast_to_game(
        self,
        game_id: str,
        message: dict,
        per_player: Optional[callable] = None,
    ) -> None:
        """Broadcast a message to every connected player in a game.

        If per_player is provided, it is called as per_player(player_id) and
        must return the dict to send to that specific player. Otherwise the
        same `message` is sent to everyone.
        """
        targets = list(self._game_players.get(game_id, set()))
        coros = []
        for pid in targets:
            payload = per_player(pid) if per_player else message
            if payload is None:
                continue
            coros.append(self.send_personal(pid, payload))
        if coros:
            await asyncio.gather(*coros, return_exceptions=True)
