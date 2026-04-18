"""
Game engine.

This module contains:

* DemandGenerator       - pre-generates the sine+noise demand sequence.
* ProductionCalculator  - pure function implementing Section 4 of the spec.
* Scorer                - pure function implementing Section 5 of the spec.
* Game                  - owns all state + runs the asynchronous phase loop.
* GameManager           - owns all games in memory.
"""

from __future__ import annotations

import asyncio
import math
import random
import string
import time
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .models import (
    LEVEL_CUMULATIVE_COST,
    MAX_LEVEL,
    PLAYERS_PER_TEAM,
    ROLE_BY_SLOT,
    GameConfig,
    Phase,
    Player,
    Role,
    RoleStats,
    RoundResult,
    Team,
)
from .websocket_manager import ConnectionManager


# ---------------------------------------------------------------------------
# Demand generation (Section 8 of the design document)
# ---------------------------------------------------------------------------


class DemandGenerator:
    @staticmethod
    def generate(config: GameConfig) -> List[int]:
        """Pre-generate the full demand sequence using the seeded RNG.

        Formula (Section 8.1):
            demand(day) = baseDemand
                        + amplitude * sin(2*pi*day/period)
                        + noise(seed, day)

        For the first 3 rounds, demand is clamped to [50, 70] (Section 8.3).
        """
        rng = random.Random(config.random_seed)
        sequence: List[int] = []
        for day in range(1, config.total_days + 1):
            sine_component = config.amplitude * math.sin(
                2 * math.pi * day / config.period
            )
            noise = rng.randint(config.noise_min, config.noise_max)
            raw = config.base_demand + sine_component + noise
            demand = int(round(raw))
            if day <= 3:
                # Narrower range for the first 3 rounds so teams can stabilise.
                demand = max(50, min(70, demand))
            sequence.append(demand)
        return sequence


# ---------------------------------------------------------------------------
# Production calculator (Section 4)
# ---------------------------------------------------------------------------


@dataclass
class ProductionResult:
    units_produced: int
    units_sold: int
    excess_units: int
    unmet_demand: int
    bottleneck_role: str
    capacities: Dict[str, int]
    sales_efficiency: float
    imbalance_applied: bool


class ProductionCalculator:
    @staticmethod
    def compute(
        supplier_cap: int,
        manufacturing_cap: int,
        transport_cap: int,
        sales_efficiency: float,
        demand: int,
    ) -> ProductionResult:
        """Implements Section 4.2 of the design document.

        The bottleneck is the MINIMUM of supplier, manufacturing, transport.
        Sales does NOT contribute to the bottleneck; it determines the cap on
        unitsSold through salesEfficiency.
        """
        capacities = {
            Role.SUPPLIER.value: int(supplier_cap),
            Role.MANUFACTURING.value: int(manufacturing_cap),
            Role.TRANSPORT.value: int(transport_cap),
        }

        # Step A+B: bottleneck (Supplier, Manufacturing, Transport only)
        min_cap = min(capacities.values())
        max_cap = max(capacities.values())
        bottleneck_role = min(capacities, key=capacities.get)

        units_produced_f: float = float(min_cap)
        imbalance_applied = False
        if min_cap > 0 and max_cap > 1.5 * min_cap:
            units_produced_f = units_produced_f * 0.9
            imbalance_applied = True

        # Step D: floor to int
        units_produced = int(math.floor(units_produced_f))

        # Step C: sales and excess / unmet
        sales_cap = int(math.floor(demand * sales_efficiency))
        units_sold = min(units_produced, sales_cap)
        excess_units = max(0, units_produced - demand)
        unmet_demand = max(0, demand - units_produced)

        return ProductionResult(
            units_produced=units_produced,
            units_sold=units_sold,
            excess_units=excess_units,
            unmet_demand=unmet_demand,
            bottleneck_role=bottleneck_role,
            capacities=capacities,
            sales_efficiency=sales_efficiency,
            imbalance_applied=imbalance_applied,
        )


# ---------------------------------------------------------------------------
# Scorer (Section 5)
# ---------------------------------------------------------------------------


class Scorer:
    @staticmethod
    def round_score(units_sold: int, unmet_demand: int, excess_units: int) -> int:
        """Section 5.1 formula:
            roundScore = (+1 * unitsSold) + (-2 * unmetDemand) + (-1 * excessUnits)
        """
        return (1 * units_sold) + (-2 * unmet_demand) + (-1 * excess_units)


# ---------------------------------------------------------------------------
# Level-up helper (Section 7.3)
# ---------------------------------------------------------------------------


def apply_level_ups(stats: RoleStats) -> int:
    """Advance the player's level if totalInvested crosses thresholds.

    Supports skipping multiple levels (Section 7.3) with remainder carrying
    toward the following level. Returns how many levels were gained.
    """
    gained = 0
    while stats.level < MAX_LEVEL and stats.total_invested >= (
        LEVEL_CUMULATIVE_COST[stats.level + 1] or 0
    ):
        stats.level += 1
        gained += 1
    return gained


# ---------------------------------------------------------------------------
# Game
# ---------------------------------------------------------------------------


class Game:
    def __init__(
        self,
        game_id: str,
        config: GameConfig,
        connection_manager: ConnectionManager,
    ) -> None:
        self.game_id = game_id
        self.config = config
        self._cm = connection_manager

        self.phase: Phase = Phase.LOBBY
        self.current_day: int = 0
        self.demand_sequence: List[int] = DemandGenerator.generate(config)

        # Teams (team_id -> Team) and flat player map (player_id -> Player)
        self.teams: Dict[str, Team] = {}
        self.players: Dict[str, Player] = {}
        # Maps player name -> player_id within this game, for reconnection.
        self._name_index: Dict[str, str] = {}

        # Phase-4 coordination
        self._investment_event = asyncio.Event()
        self.timer_seconds_left: int = 0
        self._phase_deadline: float = 0.0
        self._loop_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._chat: List[dict] = []

    # ---------------------------------------------------------------- roster

    def add_or_reconnect_player(
        self, player_id: str, name: str
    ) -> Tuple[Player, bool]:
        """Add a new player or reconnect an existing one by name.

        Returns (player, is_new).
        """
        name = name.strip()
        if not name:
            raise ValueError("Name cannot be empty.")
        if len(name) > 30:
            raise ValueError("Name must be at most 30 characters.")

        # Reconnect path: a player with this name already exists in this game.
        existing_id = self._name_index.get(name.lower())
        if existing_id and existing_id in self.players:
            player = self.players[existing_id]
            player.connected = True
            return player, False

        # New player path. Only allowed during the LOBBY phase.
        if self.phase != Phase.LOBBY:
            raise ValueError("Game already in progress. Cannot join mid-game.")

        # Find a team with an open slot, in creation order.
        team = None
        for t in self.teams.values():
            if not t.is_full:
                team = t
                break
        if team is None:
            team_number = len(self.teams) + 1
            team = Team(team_id=f"team_{team_number}", name=f"Team {team_number}")
            self.teams[team.team_id] = team

        slot_index = len(team.players)
        role = ROLE_BY_SLOT[slot_index]
        player = Player(
            player_id=player_id,
            name=name,
            team_id=team.team_id,
            role=role,
            capital_this_round=0,
            stats=RoleStats(),
        )
        team.players[player_id] = player
        self.players[player_id] = player
        self._name_index[name.lower()] = player_id
        return player, True

    def mark_disconnected(self, player_id: str) -> None:
        player = self.players.get(player_id)
        if player is None:
            return
        player.connected = False
        if self.phase == Phase.INVESTMENT and not player.submitted:
            # A disconnected player contributes 0 and must not block the timer.
            player.investment_this_round = 0
            player.submitted = True
            if self._all_submitted():
                self._investment_event.set()

    # ------------------------------------------------------- gameplay state

    @property
    def num_full_teams(self) -> int:
        return sum(1 for t in self.teams.values() if t.is_full)

    @property
    def can_start(self) -> bool:
        return self.phase == Phase.LOBBY and self.num_full_teams >= 2

    def _all_submitted(self) -> bool:
        return all(p.submitted for p in self.players.values()) and len(self.players) > 0

    # --------------------------------------------------------- snapshotting

    def snapshot_for_player(self, player_id: str) -> dict:
        """Build the full game state payload for a specific player.

        The snapshot is tailored: only the requesting player's team sees
        capital / investments. Cross-team capacities and scores are visible
        only during GAME_OVER per the spec (Section 9.4 + 2.1).
        """
        viewer = self.players.get(player_id)
        viewer_team_id = viewer.team_id if viewer else None

        # Leaderboard: team names + scores (not individual investments).
        leaderboard = sorted(
            (
                {
                    "teamId": t.team_id,
                    "name": t.name,
                    "cumulativeScore": t.cumulative_score,
                    "negativeRounds": t.negative_rounds,
                    "totalInvested": t.total_invested,
                    "isFull": t.is_full,
                    "playerCount": len(t.players),
                }
                for t in self.teams.values()
            ),
            key=lambda row: row["cumulativeScore"],
            reverse=True,
        )

        teams_payload = []
        for t in self.teams.values():
            if self.phase == Phase.GAME_OVER:
                # Reveal everything at game over for post-game analysis.
                teams_payload.append(
                    {
                        **t.to_dict(include_private_for=viewer_team_id),
                        "revealed": True,
                    }
                )
            elif t.team_id == viewer_team_id:
                teams_payload.append(
                    {
                        **t.to_dict(include_private_for=viewer_team_id),
                        "revealed": True,
                    }
                )
            else:
                # Hide other teams' internals during the game.
                teams_payload.append(
                    {
                        "teamId": t.team_id,
                        "name": t.name,
                        "isFull": t.is_full,
                        "playerCount": len(t.players),
                        "cumulativeScore": t.cumulative_score,
                        "revealed": False,
                    }
                )

        today_demand = None
        if self.phase in (Phase.DEMAND_REVEAL, Phase.INVESTMENT, Phase.PROCESSING,
                          Phase.RESULTS, Phase.GAME_OVER):
            if 0 < self.current_day <= len(self.demand_sequence):
                today_demand = self.demand_sequence[self.current_day - 1]

        winner = None
        tiebreaker_note = None
        if self.phase == Phase.GAME_OVER and self.teams:
            winners = self._determine_winners()
            winner = [t.team_id for t in winners]
            if len(winners) > 1:
                tiebreaker_note = "Co-winners (tied on all tiebreakers)."

        return {
            "type": "game_state",
            "gameId": self.game_id,
            "phase": self.phase.value,
            "currentDay": self.current_day,
            "totalDays": self.config.total_days,
            "timerSecondsLeft": self.timer_seconds_left,
            "demandToday": today_demand,
            "canStart": self.can_start,
            "numFullTeams": self.num_full_teams,
            "viewerPlayerId": player_id,
            "viewerTeamId": viewer_team_id,
            "teams": teams_payload,
            "leaderboard": leaderboard,
            "config": {
                "capitalPerPlayer": self.config.capital_per_player,
                "phaseTimerSeconds": self.config.phase_timer_seconds,
                "totalDays": self.config.total_days,
                "playersPerTeam": PLAYERS_PER_TEAM,
                "maxCarryover": self.config.max_carryover,
            },
            "chat": self._chat_for(viewer_team_id),
            "winnerTeamIds": winner,
            "tiebreakerNote": tiebreaker_note,
        }

    async def broadcast_state(self) -> None:
        await self._cm.broadcast_to_game(
            self.game_id,
            message={},
            per_player=lambda pid: self.snapshot_for_player(pid),
        )

    async def broadcast_timer(self) -> None:
        payload = {
            "type": "timer_update",
            "phase": self.phase.value,
            "secondsLeft": self.timer_seconds_left,
        }
        await self._cm.broadcast_to_game(self.game_id, payload)

    # ------------------------------------------------------------- chat

    def _chat_for(self, team_id: Optional[str]) -> List[dict]:
        if team_id is None:
            return []
        return [m for m in self._chat if m["teamId"] == team_id][-100:]

    async def post_chat(self, player_id: str, text: str) -> None:
        player = self.players.get(player_id)
        if player is None:
            return
        text = text.strip()[:200]
        if not text:
            return
        entry = {
            "teamId": player.team_id,
            "playerName": player.name,
            "role": player.role.value,
            "text": text,
            "ts": time.time(),
        }
        self._chat.append(entry)
        # Send only to teammates.
        message = {"type": "chat_message", **entry}
        await self._cm.broadcast_to_game(
            self.game_id,
            message=message,
            per_player=lambda pid: (
                message if self.players.get(pid) and self.players[pid].team_id == player.team_id
                else None
            ),
        )

    # -------------------------------------------------------- start / run

    async def start_game_if_ready(self, requester_id: str) -> bool:
        async with self._lock:
            if not self.can_start:
                return False
            # Prune partial teams: teams without 4 players cannot play.
            self._prune_partial_teams()
            if self._loop_task and not self._loop_task.done():
                return False
            self._loop_task = asyncio.create_task(self._run_loop())
        return True

    def _prune_partial_teams(self) -> None:
        partial_team_ids = [
            tid for tid, t in self.teams.items() if not t.is_full
        ]
        for tid in partial_team_ids:
            team = self.teams.pop(tid)
            for pid, p in list(team.players.items()):
                self.players.pop(pid, None)
                self._name_index.pop(p.name.lower(), None)

    async def _run_loop(self) -> None:
        try:
            while True:
                self.current_day += 1
                if self.current_day > self.config.total_days:
                    self.phase = Phase.GAME_OVER
                    await self.broadcast_state()
                    return

                # Grant capital (with carryover) and reset per-round flags.
                self._start_of_day()

                # Phase 2: Demand reveal
                self.phase = Phase.DEMAND_REVEAL
                await self._notify_phase_change()
                await self.broadcast_state()
                await asyncio.sleep(self.config.demand_reveal_pause_seconds)

                # Phase 3+4: Investment (timed)
                await self._phase_investment()

                # Phase 5: Processing
                self.phase = Phase.PROCESSING
                self.timer_seconds_left = 0
                await self._notify_phase_change()
                await self.broadcast_state()
                await asyncio.sleep(self.config.processing_pause_seconds)
                self._process_round()

                # Phase 6: Results
                self.phase = Phase.RESULTS
                await self._notify_phase_change()
                await self._broadcast_round_results()
                await self.broadcast_state()
                await asyncio.sleep(self.config.results_display_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Fatal error: end the game so no one gets stuck.
            self.phase = Phase.GAME_OVER
            await self._cm.broadcast_to_game(
                self.game_id,
                {"type": "error", "message": f"Game error: {exc}"},
            )
            await self.broadcast_state()

    async def _notify_phase_change(self) -> None:
        payload = {
            "type": "phase_change",
            "phase": self.phase.value,
            "currentDay": self.current_day,
            "totalDays": self.config.total_days,
        }
        await self._cm.broadcast_to_game(self.game_id, payload)

    def _start_of_day(self) -> None:
        """Phase 1: increment day handled by loop; here we grant capital."""
        for p in self.players.values():
            carryover = min(p.capital_this_round, self.config.max_carryover)
            p.capital_this_round = carryover + self.config.capital_per_player
            p.submitted = False
            p.investment_this_round = 0

    async def _phase_investment(self) -> None:
        self.phase = Phase.INVESTMENT
        self.timer_seconds_left = self.config.phase_timer_seconds
        self._phase_deadline = time.monotonic() + self.config.phase_timer_seconds
        self._investment_event.clear()
        await self._notify_phase_change()
        await self.broadcast_state()

        # Run ticker concurrently with a "wait for all submitted" event.
        ticker = asyncio.create_task(self._tick_timer())
        waiter = asyncio.create_task(self._investment_event.wait())
        done, pending = await asyncio.wait(
            {ticker, waiter}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        # Auto-submit anyone who never submitted (disconnect or timeout).
        for p in self.players.values():
            if not p.submitted:
                p.investment_this_round = 0
                p.submitted = True

        self.timer_seconds_left = 0
        await self.broadcast_timer()

    async def _tick_timer(self) -> None:
        while True:
            remaining = int(math.ceil(self._phase_deadline - time.monotonic()))
            if remaining <= 0:
                self.timer_seconds_left = 0
                await self.broadcast_timer()
                return
            self.timer_seconds_left = remaining
            await self.broadcast_timer()
            # Wake up every second OR when the event is set (whichever is first).
            try:
                await asyncio.wait_for(self._investment_event.wait(), timeout=1.0)
                # Event fired: everyone submitted; stop the ticker.
                return
            except asyncio.TimeoutError:
                continue

    # -------------------------------------------------------- investments

    async def submit_investment(self, player_id: str, amount: int) -> dict:
        async with self._lock:
            player = self.players.get(player_id)
            if player is None:
                return {"ok": False, "error": "Unknown player."}
            if self.phase != Phase.INVESTMENT:
                return {"ok": False, "error": "Not in the investment phase."}
            if player.submitted:
                return {"ok": False, "error": "You already submitted this round."}

            try:
                amount = int(amount)
            except (TypeError, ValueError):
                return {"ok": False, "error": "Invalid investment amount."}

            # Clamp to [0, capital_this_round]
            if amount < 0:
                amount = 0
            if amount > player.capital_this_round:
                amount = player.capital_this_round

            # Max-level block: investment accepted but has no effect, and costs
            # NOTHING (per Section 9.1 the UI should prevent this, but we also
            # enforce server-side to avoid wasting capital).
            if player.stats.is_max_level:
                amount = 0

            # Apply (immediately, per Section 2.1 step 3)
            player.capital_this_round -= amount
            player.investment_this_round = amount
            player.stats.total_invested += amount
            apply_level_ups(player.stats)
            player.submitted = True

            if self._all_submitted():
                self._investment_event.set()

        # Broadcast updated state to everyone (outside lock to avoid deadlock).
        await self.broadcast_state()
        return {
            "ok": True,
            "accepted": amount,
            "stats": player.stats.to_dict(),
            "capitalRemaining": player.capital_this_round,
        }

    # --------------------------------------------------------- processing

    def _process_round(self) -> None:
        demand = self.demand_sequence[self.current_day - 1]
        for team in self.teams.values():
            supplier = team.get_player_by_role(Role.SUPPLIER)
            manufacturing = team.get_player_by_role(Role.MANUFACTURING)
            transport = team.get_player_by_role(Role.TRANSPORT)
            sales = team.get_player_by_role(Role.SALES)

            if not all((supplier, manufacturing, transport, sales)):
                # Shouldn't happen after _prune_partial_teams, but be safe.
                continue

            prod = ProductionCalculator.compute(
                supplier_cap=supplier.stats.effective_capacity,
                manufacturing_cap=manufacturing.stats.effective_capacity,
                transport_cap=transport.stats.effective_capacity,
                sales_efficiency=sales.stats.efficiency_multiplier,
                demand=demand,
            )

            total_investment_cost = sum(
                p.investment_this_round for p in team.players.values()
            )
            round_score = Scorer.round_score(
                units_sold=prod.units_sold,
                unmet_demand=prod.unmet_demand,
                excess_units=prod.excess_units,
            )

            team.cumulative_score += round_score
            if round_score < 0:
                team.negative_rounds += 1
            team.total_invested += total_investment_cost

            result = RoundResult(
                day=self.current_day,
                demand=demand,
                units_produced=prod.units_produced,
                units_sold=prod.units_sold,
                excess_units=prod.excess_units,
                unmet_demand=prod.unmet_demand,
                bottleneck_role=prod.bottleneck_role,
                total_investment_cost=total_investment_cost,
                round_score=round_score,
                capacities=prod.capacities,
                sales_efficiency=prod.sales_efficiency,
                imbalance_applied=prod.imbalance_applied,
            )
            team.round_history.append(result)

    async def _broadcast_round_results(self) -> None:
        """Send the latest RoundResult to each player (only their team's)."""
        def per_player(pid: str) -> Optional[dict]:
            player = self.players.get(pid)
            if player is None:
                return None
            team = self.teams.get(player.team_id)
            if team is None or not team.round_history:
                return None
            latest = team.round_history[-1]
            return {
                "type": "round_result",
                "teamId": team.team_id,
                "result": latest.to_dict(),
                "cumulativeScore": team.cumulative_score,
                "day": self.current_day,
            }

        await self._cm.broadcast_to_game(
            self.game_id, message={}, per_player=per_player
        )

    # ---------------------------------------------------- winner computation

    def _determine_winners(self) -> List[Team]:
        """Section 5.5: highest cumulative score, then fewer negative rounds,
        then lower total investment. If still tied -> co-winners."""
        if not self.teams:
            return []
        teams = list(self.teams.values())
        teams.sort(
            key=lambda t: (
                -t.cumulative_score,
                t.negative_rounds,
                t.total_invested,
            )
        )
        top = teams[0]
        winners = [
            t
            for t in teams
            if t.cumulative_score == top.cumulative_score
            and t.negative_rounds == top.negative_rounds
            and t.total_invested == top.total_invested
        ]
        return winners


# ---------------------------------------------------------------------------
# Game manager
# ---------------------------------------------------------------------------


class GameManager:
    def __init__(self, connection_manager: ConnectionManager) -> None:
        self._games: Dict[str, Game] = {}
        self._cm = connection_manager
        self._lock = asyncio.Lock()

    async def get_or_create(
        self, game_id: Optional[str], config: Optional[GameConfig] = None
    ) -> Game:
        async with self._lock:
            if game_id and game_id in self._games:
                return self._games[game_id]
            game_id = game_id or self._new_game_id()
            config = config or GameConfig()
            game = Game(
                game_id=game_id, config=config, connection_manager=self._cm
            )
            self._games[game_id] = game
            return game

    def get(self, game_id: str) -> Optional[Game]:
        return self._games.get(game_id)

    @staticmethod
    def _new_game_id() -> str:
        # 6-char uppercase alphanumeric, easy to share in class.
        alphabet = string.ascii_uppercase + string.digits
        return "".join(random.choice(alphabet) for _ in range(6))

    @staticmethod
    def new_player_id() -> str:
        return uuid.uuid4().hex[:12]
