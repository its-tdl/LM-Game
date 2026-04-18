/* ==========================================================
   Supply Chain Simulation — frontend logic
   ---------------------------------------------------------- */

const ROLES_ORDER = ["SUPPLIER", "MANUFACTURING", "TRANSPORT", "SALES"];

const state = {
  ws: null,
  gameId: null,
  playerId: null,
  teamId: null,
  role: null,
  name: null,
  lastState: null,
  submittedThisRound: false,
};

const els = {
  screens: {
    join: document.getElementById("screen-join"),
    lobby: document.getElementById("screen-lobby"),
    game: document.getElementById("screen-game"),
    gameover: document.getElementById("screen-gameover"),
  },
};

// ----------------------------------------------------------
// Join screen
// ----------------------------------------------------------

document.getElementById("btn-join").addEventListener("click", onJoinClicked);
document.getElementById("input-name").addEventListener("keydown", (e) => {
  if (e.key === "Enter") onJoinClicked();
});
document.getElementById("input-game-id").addEventListener("keydown", (e) => {
  if (e.key === "Enter") onJoinClicked();
});

function onJoinClicked() {
  const name = document.getElementById("input-name").value.trim();
  const gameIdInput = document.getElementById("input-game-id").value.trim().toUpperCase();
  hideError("join-error");

  if (!name) return showError("join-error", "Please enter your name.");

  if (gameIdInput) {
    connectWebSocket(gameIdInput, name);
  } else {
    // Create new game first via REST, then connect.
    fetch("/api/games", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    })
      .then((r) => r.json())
      .then((data) => {
        if (!data.gameId) throw new Error("Could not create game.");
        connectWebSocket(data.gameId, name);
      })
      .catch((err) => showError("join-error", err.message));
  }
}

// ----------------------------------------------------------
// WebSocket
// ----------------------------------------------------------

function connectWebSocket(gameId, name) {
  const scheme = window.location.protocol === "https:" ? "wss" : "ws";
  const host = window.location.host;
  const url = `${scheme}://${host}/ws/${encodeURIComponent(gameId)}`;
  const ws = new WebSocket(url);

  ws.addEventListener("open", () => {
    ws.send(JSON.stringify({ action: "join_game", playerName: name }));
    state.ws = ws;
    state.name = name;
  });

  ws.addEventListener("message", (ev) => {
    let msg;
    try {
      msg = JSON.parse(ev.data);
    } catch (err) {
      return;
    }
    handleServerMessage(msg);
  });

  ws.addEventListener("close", () => {
    toast("Connection closed. Refresh the page to rejoin.");
  });

  ws.addEventListener("error", () => {
    showError("join-error", "WebSocket error. Is the server running?");
  });
}

function send(action, extra = {}) {
  if (!state.ws || state.ws.readyState !== WebSocket.OPEN) return;
  state.ws.send(JSON.stringify({ action, ...extra }));
}

// ----------------------------------------------------------
// Message dispatch
// ----------------------------------------------------------

function handleServerMessage(msg) {
  if (!msg || !msg.type) return;
  switch (msg.type) {
    case "joined":
      state.playerId = msg.playerId;
      state.teamId = msg.teamId;
      state.role = msg.role;
      state.gameId = msg.gameId;
      showScreen("lobby");
      toast(`Joined ${msg.gameId} as ${msg.role} on ${msg.teamId.replace("_", " ")}`);
      break;

    case "game_state":
      state.lastState = msg;
      renderState(msg);
      break;

    case "phase_change":
      // Visual ping. The full state will follow.
      break;

    case "timer_update":
      updateTimer(msg.secondsLeft);
      break;

    case "round_result":
      renderRoundResult(msg.result);
      state.submittedThisRound = false;
      break;

    case "chat_message":
      if (msg) appendChatMessage(msg);
      break;

    case "submit_ack":
      if (msg.ok) {
        toast(`Invested ${msg.accepted}.`);
        state.submittedThisRound = true;
      } else {
        showError("invest-error", msg.error);
      }
      break;

    case "error":
      toast(msg.message);
      break;
  }
}

// ----------------------------------------------------------
// Rendering
// ----------------------------------------------------------

function renderState(s) {
  // Pick which top-level screen to show
  if (s.phase === "LOBBY") showScreen("lobby");
  else if (s.phase === "GAME_OVER") showScreen("gameover");
  else showScreen("game");

  if (s.phase === "LOBBY") {
    renderLobby(s);
  } else if (s.phase === "GAME_OVER") {
    renderGameOver(s);
  } else {
    renderGame(s);
  }
}

// --------- lobby ----------

function renderLobby(s) {
  document.getElementById("lobby-game-id").textContent = s.gameId;
  document.getElementById("lobby-full-teams").textContent = `${s.numFullTeams} full team${s.numFullTeams === 1 ? "" : "s"}`;
  const you = findYou(s);
  if (you) {
    document.getElementById("lobby-you").innerHTML =
      `You: <strong>${escapeHtml(you.name)}</strong> · <span class="role-pill role-${you.role}">${you.role}</span>`;
  }

  const container = document.getElementById("lobby-teams");
  container.innerHTML = "";
  s.teams.forEach((team) => {
    const card = document.createElement("div");
    card.className = "team-card" + (team.teamId === s.viewerTeamId ? " you" : "");
    const heading = document.createElement("div");
    heading.className = "team-card-head";
    heading.innerHTML = `<h3>${escapeHtml(team.name)}</h3><span class="muted small">${team.playerCount}/4</span>`;
    card.appendChild(heading);

    // Build a 4-slot layout by role order so empty slots are visible.
    const byRole = {};
    if (team.players) team.players.forEach((p) => (byRole[p.role] = p));
    ROLES_ORDER.forEach((role) => {
      const slot = document.createElement("div");
      const p = byRole[role];
      if (p) {
        const isYou = p.playerId === s.viewerPlayerId;
        slot.className = "slot" + (isYou ? " you" : "");
        slot.innerHTML = `
          <span><span class="member-status-dot ${p.connected ? "" : "off"}"></span>${escapeHtml(p.name)}${isYou ? " (you)" : ""}</span>
          <span class="role-pill role-${role}">${role}</span>
        `;
      } else {
        slot.className = "slot empty";
        slot.innerHTML = `<span>Waiting…</span><span class="role-pill role-${role}">${role}</span>`;
      }
      card.appendChild(slot);
    });

    container.appendChild(card);
  });

  const btn = document.getElementById("btn-start");
  btn.disabled = !s.canStart;
  btn.onclick = () => send("start_game");
}

// --------- game ----------

function renderGame(s) {
  const you = findYou(s);
  if (!you) return;

  // Top bar
  const phaseTag = document.getElementById("game-phase");
  phaseTag.textContent = s.phase;
  phaseTag.className = "tag phase-" + s.phase;
  document.getElementById("game-day").textContent = s.currentDay;
  document.getElementById("game-total-days").textContent = s.totalDays;
  document.getElementById("game-id-tag").textContent = "Game " + s.gameId;
  document.getElementById("game-you-name").textContent = you.name;
  document.getElementById("game-you-role").textContent = you.role;
  document.getElementById("game-you-role").className = "role-" + you.role;
  const teamName = (s.teams.find((t) => t.teamId === s.viewerTeamId) || {}).name || s.viewerTeamId;
  document.getElementById("game-you-team").textContent = teamName;
  updateTimer(s.timerSecondsLeft);

  // Demand
  const dBig = document.getElementById("demand-big");
  const dSub = document.getElementById("demand-sub");
  if (s.demandToday != null) {
    dBig.textContent = s.demandToday;
    dSub.textContent = `Day ${s.currentDay} — plan your investments now.`;
  } else {
    dBig.textContent = "—";
    dSub.textContent = "Waiting for today's demand…";
  }

  // Your role
  const stats = you.stats;
  document.getElementById("you-role-name").textContent = you.role;
  document.getElementById("you-role-name").className = "role-name role-" + you.role;
  document.getElementById("you-role-level").textContent = "Lv " + stats.level + (stats.isMaxLevel ? " (MAX)" : "");
  document.getElementById("you-base").textContent = stats.baseCapacity;
  document.getElementById("you-eff").textContent = stats.efficiencyMultiplier.toFixed(2) + "×";
  document.getElementById("you-effective").textContent = stats.effectiveCapacity;
  document.getElementById("you-total-invested").textContent = stats.totalInvested;
  document.getElementById("you-next-cost").textContent = stats.nextThreshold == null ? "—" : stats.nextThreshold;

  // Capital + invest controls
  const capital = you.capitalThisRound ?? 0;
  document.getElementById("you-capital").textContent = capital;
  const slider = document.getElementById("invest-slider");
  const input = document.getElementById("invest-input");
  const btn = document.getElementById("btn-invest");

  slider.max = capital;
  input.max = capital;
  if (Number(slider.value) > capital) slider.value = capital;
  if (Number(input.value) > capital) input.value = capital;

  // Disable investing outside the investment phase, at max level, or after submit.
  const canInvest = s.phase === "INVESTMENT" && !you.submitted && !stats.isMaxLevel && capital > 0;
  slider.disabled = !canInvest;
  input.disabled = !canInvest;
  btn.disabled = !canInvest;

  if (you.submitted && s.phase === "INVESTMENT") {
    btn.textContent = "Waiting for teammates…";
  } else if (stats.isMaxLevel) {
    btn.textContent = "Max level reached";
  } else if (s.phase !== "INVESTMENT") {
    btn.textContent = "Investment closed";
  } else {
    btn.textContent = "Submit Investment";
  }

  // Hint
  const hint = document.getElementById("invest-hint");
  if (stats.isMaxLevel) hint.textContent = "You are at max level. Further investment is blocked.";
  else hint.textContent = `Unspent capital carries over (up to ${s.config.maxCarryover}). Next upgrade at total ${stats.nextThreshold}.`;

  // Your team panel (roles + levels)
  const viewerTeam = s.teams.find((t) => t.teamId === s.viewerTeamId);
  renderTeamPanel(viewerTeam, s.viewerPlayerId);

  // Leaderboard (all teams visible during game)
  renderLeaderboard(s.leaderboard, s.viewerTeamId);

  // History (your team only)
  renderHistory(viewerTeam);

  // Chat
  renderChat(s.chat || []);
}

function renderTeamPanel(team, viewerPlayerId) {
  const container = document.getElementById("team-players");
  container.innerHTML = "";
  if (!team || !team.players) return;

  const byRole = {};
  team.players.forEach((p) => (byRole[p.role] = p));

  ROLES_ORDER.forEach((role) => {
    const p = byRole[role];
    const card = document.createElement("div");
    card.className = "member";
    if (p && p.playerId === viewerPlayerId) card.classList.add("you");
    if (!p) {
      card.innerHTML = `<div class="member-top"><span class="member-name muted">(empty)</span><span class="role-pill role-${role}">${role}</span></div>`;
      container.appendChild(card);
      return;
    }
    const sub = p.submitted ? '<span class="member-submitted">SUBMITTED</span>' : "";
    const stats = p.stats;
    card.innerHTML = `
      <div class="member-top">
        <span class="member-name"><span class="member-status-dot ${p.connected ? "" : "off"}"></span>${escapeHtml(p.name)}</span>
        <span class="role-pill role-${role}">${role}</span>
      </div>
      <div class="member-stats">
        Lv ${stats.level} · Base ${stats.baseCapacity} · Eff ${stats.efficiencyMultiplier.toFixed(2)}× · <strong>${stats.effectiveCapacity}</strong>
      </div>
      <div class="member-stats">Invested total: ${stats.totalInvested} ${sub}</div>
    `;
    container.appendChild(card);
  });
}

function renderLeaderboard(rows, viewerTeamId) {
  const tbody = document.getElementById("leaderboard-body");
  tbody.innerHTML = "";
  rows.forEach((row, i) => {
    const tr = document.createElement("tr");
    if (row.teamId === viewerTeamId) tr.className = "you";
    tr.innerHTML = `<td>${i + 1}</td><td>${escapeHtml(row.name)}</td><td class="score">${row.cumulativeScore}</td>`;
    tbody.appendChild(tr);
  });
}

function renderHistory(team) {
  const tbody = document.getElementById("history-body");
  tbody.innerHTML = "";
  if (!team || !team.roundHistory) return;
  team.roundHistory.slice().reverse().forEach((r) => {
    const tr = document.createElement("tr");
    const scoreCls = r.roundScore >= 0 ? "pos" : "neg";
    tr.innerHTML = `
      <td>${r.day}</td>
      <td>${r.demand}</td>
      <td>${r.unitsProduced}</td>
      <td>${r.unitsSold}</td>
      <td style="color:${r.roundScore >= 0 ? 'var(--good)' : 'var(--bad)'}">${r.roundScore}</td>
    `;
    tbody.appendChild(tr);
  });
}

function renderRoundResult(r) {
  const card = document.getElementById("result-card");
  card.classList.remove("empty");
  card.innerHTML = `
    <div>Day <strong>${r.day}</strong> — Demand <strong>${r.demand}</strong> · Bottleneck <strong class="role-${r.bottleneckRole}">${r.bottleneckRole}</strong>${r.imbalanceApplied ? " · <em>imbalance penalty applied</em>" : ""}</div>
    <div class="result-grid">
      <div class="result-item"><div class="label">Produced</div><div class="value">${r.unitsProduced}</div></div>
      <div class="result-item pos"><div class="label">Sold</div><div class="value">+${r.unitsSold}</div></div>
      <div class="result-item neg"><div class="label">Unmet</div><div class="value">-${r.unmetDemand * 2}</div></div>
      <div class="result-item neg"><div class="label">Excess</div><div class="value">-${r.excessUnits}</div></div>
    </div>
    <div class="bottleneck-bar">
      Capacities: Supplier <strong>${r.capacities.SUPPLIER}</strong> · Manufacturing <strong>${r.capacities.MANUFACTURING}</strong> · Transport <strong>${r.capacities.TRANSPORT}</strong> · Sales eff <strong>${r.salesEfficiency}×</strong>
    </div>
    <div class="bottleneck-bar" style="margin-top:6px">Round score: <strong style="color:${r.roundScore >= 0 ? 'var(--good)' : 'var(--bad)'}">${r.roundScore}</strong> · Team spent <strong>${r.totalInvestmentCost}</strong> this round</div>
  `;
}

// --------- chat ----------

function renderChat(messages) {
  const box = document.getElementById("chat-box");
  // Re-render only if count changed, to avoid wiping selection.
  if (box.dataset.count === String(messages.length)) return;
  box.dataset.count = String(messages.length);
  box.innerHTML = "";
  messages.forEach(appendChatMessage);
  box.scrollTop = box.scrollHeight;
}

function appendChatMessage(m) {
  const box = document.getElementById("chat-box");
  const line = document.createElement("div");
  line.className = "chat-msg";
  line.innerHTML = `<span class="who role-${m.role}">${escapeHtml(m.playerName)}:</span>${escapeHtml(m.text)}`;
  box.appendChild(line);
  box.scrollTop = box.scrollHeight;
}

document.getElementById("chat-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const input = document.getElementById("chat-input");
  const text = input.value.trim();
  if (!text) return;
  send("chat", { text });
  input.value = "";
});

// --------- game over ----------

function renderGameOver(s) {
  const you = findYou(s);
  const winnerIds = s.winnerTeamIds || [];
  const winningTeams = s.teams.filter((t) => winnerIds.includes(t.teamId));
  const youWon = you && winnerIds.includes(you.teamId);
  const winnerLine = document.getElementById("gameover-winner");
  if (winningTeams.length === 0) {
    winnerLine.textContent = "No winner.";
  } else if (winningTeams.length === 1) {
    winnerLine.innerHTML = `${youWon ? "🏆 Your team won! — " : ""}<strong>${escapeHtml(winningTeams[0].name)}</strong> wins with ${winningTeams[0].cumulativeScore} points.`;
  } else {
    winnerLine.innerHTML = `Co-winners: <strong>${winningTeams.map((t) => escapeHtml(t.name)).join(", ")}</strong> (${winningTeams[0].cumulativeScore} pts each).`;
  }
  const tbody = document.getElementById("final-leaderboard");
  tbody.innerHTML = "";
  s.leaderboard.forEach((row, i) => {
    const tr = document.createElement("tr");
    if (you && row.teamId === you.teamId) tr.className = "you";
    tr.innerHTML = `<td>${i + 1}</td><td>${escapeHtml(row.name)}</td><td class="score">${row.cumulativeScore}</td><td>${row.negativeRounds}</td><td>${row.totalInvested}</td>`;
    tbody.appendChild(tr);
  });
}

// ----------------------------------------------------------
// Invest controls
// ----------------------------------------------------------

const slider = document.getElementById("invest-slider");
const numInput = document.getElementById("invest-input");

slider.addEventListener("input", () => {
  numInput.value = slider.value;
});
numInput.addEventListener("input", () => {
  slider.value = numInput.value || 0;
});

document.getElementById("btn-invest").addEventListener("click", () => {
  hideError("invest-error");
  const amount = Math.max(0, parseInt(numInput.value || "0", 10));
  send("submit_investment", { amount });
});

// ----------------------------------------------------------
// Timer display
// ----------------------------------------------------------

function updateTimer(secondsLeft) {
  const el = document.getElementById("game-timer");
  if (secondsLeft == null || secondsLeft <= 0) {
    el.textContent = "--";
  } else {
    const mm = Math.floor(secondsLeft / 60);
    const ss = secondsLeft % 60;
    el.textContent = `${mm}:${ss.toString().padStart(2, "0")}`;
  }
}

// ----------------------------------------------------------
// Helpers
// ----------------------------------------------------------

function findYou(s) {
  const t = (s.teams || []).find((x) => x.teamId === s.viewerTeamId);
  if (!t || !t.players) return null;
  return t.players.find((p) => p.playerId === s.viewerPlayerId);
}

function showScreen(name) {
  Object.entries(els.screens).forEach(([k, el]) => {
    el.classList.toggle("active", k === name);
  });
}

function showError(id, message) {
  const box = document.getElementById(id);
  box.textContent = message;
  box.classList.remove("hidden");
}

function hideError(id) {
  const box = document.getElementById(id);
  box.classList.add("hidden");
  box.textContent = "";
}

let toastTimer = null;
function toast(text) {
  const el = document.getElementById("toast");
  el.textContent = text;
  el.classList.remove("hidden");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 3000);
}

function escapeHtml(s) {
  if (s == null) return "";
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}
