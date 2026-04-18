"""
Data models for the Supply Chain Simulation game.

Strictly follows the System Design Document. All constants (level tiers,
costs, capacities) are defined here so the rest of the code consumes them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class Phase(str, Enum):
    LOBBY = "LOBBY"
    DEMAND_REVEAL = "DEMAND_REVEAL"
    INVESTMENT = "INVESTMENT"
    PROCESSING = "PROCESSING"
    RESULTS = "RESULTS"
    GAME_OVER = "GAME_OVER"


class Role(str, Enum):
    SUPPLIER = "SUPPLIER"
    MANUFACTURING = "MANUFACTURING"
    TRANSPORT = "TRANSPORT"
    SALES = "SALES"


# Slot index in a team -> role. Deterministic assignment.
ROLE_BY_SLOT: List[Role] = [
    Role.SUPPLIER,
    Role.MANUFACTURING,
    Role.TRANSPORT,
    Role.SALES,
]


# ---------------------------------------------------------------------------
# Level progression tables (1-indexed for readability; index 0 is unused)
# ---------------------------------------------------------------------------
# From Section 7.1 / 7.2 of the design document.

LEVEL_BASE_CAPACITY: List[Optional[int]] = [None, 50, 65, 80, 95, 110]
LEVEL_EFFICIENCY: List[Optional[float]] = [None, 1.00, 1.10, 1.20, 1.30, 1.40]
LEVEL_CUMULATIVE_COST: List[Optional[int]] = [None, 0, 50, 130, 250, 420]
MAX_LEVEL: int = 5
PLAYERS_PER_TEAM: int = 4


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class GameConfig:
    total_days: int = 15
    capital_per_player: int = 100
    phase_timer_seconds: int = 90
    base_demand: int = 70
    amplitude: int = 30
    period: int = 8
    noise_min: int = -10
    noise_max: int = 10
    max_carryover: int = 100
    random_seed: int = 42
    demand_reveal_pause_seconds: float = 3.0
    results_display_seconds: float = 8.0
    processing_pause_seconds: float = 1.5


# ---------------------------------------------------------------------------
# Role stats
# ---------------------------------------------------------------------------


@dataclass
class RoleStats:
    """Per-player role stats. Follows Section 3.4 of the design document."""

    level: int = 1
    total_invested: int = 0

    @property
    def base_capacity(self) -> int:
        return int(LEVEL_BASE_CAPACITY[self.level])

    @property
    def efficiency_multiplier(self) -> float:
        return float(LEVEL_EFFICIENCY[self.level])

    @property
    def current_capacity(self) -> float:
        """currentCapacity = baseCapacity * efficiencyMultiplier (Section 3.4)."""
        return self.base_capacity * self.efficiency_multiplier

    @property
    def effective_capacity(self) -> int:
        """Effective capacity floored to int (Table 7 shows floored values)."""
        return int(self.current_capacity)

    @property
    def upgrade_cost(self) -> int:
        """Cumulative cost required to reach the next level (0 if at max)."""
        if self.level >= MAX_LEVEL:
            return 0
        return int(LEVEL_CUMULATIVE_COST[self.level + 1])

    @property
    def is_max_level(self) -> bool:
        return self.level >= MAX_LEVEL

    def to_dict(self) -> Dict:
        return {
            "level": self.level,
            "totalInvested": self.total_invested,
            "baseCapacity": self.base_capacity,
            "efficiencyMultiplier": round(self.efficiency_multiplier, 2),
            "currentCapacity": round(self.current_capacity, 2),
            "effectiveCapacity": self.effective_capacity,
            "upgradeCost": self.upgrade_cost,
            "isMaxLevel": self.is_max_level,
            "nextThreshold": (
                LEVEL_CUMULATIVE_COST[self.level + 1] if self.level < MAX_LEVEL else None
            ),
        }


# ---------------------------------------------------------------------------
# Player
# ---------------------------------------------------------------------------


@dataclass
class Player:
    """State for one player. Section 3.3 of the design document."""

    player_id: str
    name: str
    team_id: str
    role: Role
    capital_this_round: int = 0
    stats: RoleStats = field(default_factory=RoleStats)
    connected: bool = True
    submitted: bool = False
    investment_this_round: int = 0

    def to_dict(self, include_private: bool = False) -> Dict:
        """include_private reveals capital / submission fields. Those are only
        shown to the owning player and their teammates."""
        data = {
            "playerId": self.player_id,
            "name": self.name,
            "teamId": self.team_id,
            "role": self.role.value,
            "connected": self.connected,
            "submitted": self.submitted,
            "stats": self.stats.to_dict(),
        }
        if include_private:
            data["capitalThisRound"] = self.capital_this_round
            data["investmentThisRound"] = self.investment_this_round
        return data


# ---------------------------------------------------------------------------
# Round result
# ---------------------------------------------------------------------------


@dataclass
class RoundResult:
    """Section 3.5 of the design document."""

    day: int
    demand: int
    units_produced: int
    units_sold: int
    excess_units: int
    unmet_demand: int
    bottleneck_role: str
    total_investment_cost: int
    round_score: int
    capacities: Dict[str, int]
    sales_efficiency: float
    imbalance_applied: bool

    def to_dict(self) -> Dict:
        return {
            "day": self.day,
            "demand": self.demand,
            "unitsProduced": self.units_produced,
            "unitsSold": self.units_sold,
            "excessUnits": self.excess_units,
            "unmetDemand": self.unmet_demand,
            "bottleneckRole": self.bottleneck_role,
            "totalInvestmentCost": self.total_investment_cost,
            "roundScore": self.round_score,
            "capacities": self.capacities,
            "salesEfficiency": round(self.sales_efficiency, 2),
            "imbalanceApplied": self.imbalance_applied,
        }


# ---------------------------------------------------------------------------
# Team
# ---------------------------------------------------------------------------


@dataclass
class Team:
    """Section 3.2 of the design document."""

    team_id: str
    name: str
    players: Dict[str, Player] = field(default_factory=dict)
    cumulative_score: int = 0
    round_history: List[RoundResult] = field(default_factory=list)
    negative_rounds: int = 0
    total_invested: int = 0

    @property
    def is_full(self) -> bool:
        return len(self.players) >= PLAYERS_PER_TEAM

    def get_player_by_role(self, role: Role) -> Optional[Player]:
        for p in self.players.values():
            if p.role == role:
                return p
        return None

    def to_dict(self, include_private_for: Optional[str] = None) -> Dict:
        """include_private_for is a team_id: players on that team see their own
        capital/investments."""
        include_private = include_private_for == self.team_id
        return {
            "teamId": self.team_id,
            "name": self.name,
            "isFull": self.is_full,
            "cumulativeScore": self.cumulative_score,
            "negativeRounds": self.negative_rounds,
            "totalInvested": self.total_invested,
            "players": [p.to_dict(include_private) for p in self.players.values()],
            "roundHistory": [r.to_dict() for r in self.round_history],
        }
