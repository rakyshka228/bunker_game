"use strict";

const socket = io();
const loginPanel = document.getElementById("login-panel");
const gamePanel = document.getElementById("game-panel");
const hostPanel = document.getElementById("host-panel");
const myCardsPanel = document.getElementById("my-cards-panel");
const myCards = document.getElementById("my-cards");
const playersList = document.getElementById("players-list");
const connectionStatus = document.getElementById("connection-status");
const toast = document.getElementById("toast");
const own = { id: null, isHost: false, eliminated: false, cards: [], myVote: null, canVote: false };
let publicState = null;
let toastTimer = null;

function showToast(message, isError) {
  toast.textContent = message;
  toast.classList.toggle("error", Boolean(isError));
  toast.classList.remove("hidden");
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => toast.classList.add("hidden"), 4200);
}

function addText(parent, tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  element.textContent = text;
  parent.appendChild(element);
  return element;
}

function renderList(elementId, values, emptyText) {
  const list = document.getElementById(elementId);
  list.replaceChildren();
  if (!values || values.length === 0) {
    addText(list, "li", "muted", emptyText);
    return;
  }
  values.forEach((value) => addText(list, "li", "", value));
}

function renderMyCards() {
  myCards.replaceChildren();
  const hint = document.getElementById("my-cards-hint");
  const status = document.getElementById("my-status");
  status.textContent = own.eliminated ? "Изгнан" : "В игре";
  status.classList.toggle("eliminated", own.eliminated);
  if (!publicState || !publicState.started) {
    hint.classList.remove("hidden");
    hint.textContent = "Карты будут выданы после начала игры.";
    return;
  }
  hint.classList.add("hidden");

  own.cards.forEach((card) => {
    const article = addText(myCards, "article", "my-card", "");
    addText(article, "div", "card-label", card.label);
    addText(article, "div", "card-value", card.value);
    const actions = addText(article, "div", "card-actions", "");
    if (card.key === "action_card") {
      const useButton = addText(
        actions,
        "button",
        "button button-secondary",
        card.used ? "Использована" : "Использовать карту действия"
      );
      useButton.type = "button";
      useButton.disabled = card.used || own.eliminated;
      useButton.addEventListener("click", () => socket.emit("use_action_card"));
    } else {
      const revealButton = addText(
        actions,
        "button",
        "button button-secondary",
        card.is_revealed ? "Открыта" : "Открыть"
      );
      revealButton.type = "button";
      revealButton.disabled = card.is_revealed || own.eliminated;
      revealButton.addEventListener("click", () => socket.emit("reveal_card", { key: card.key }));
    }
  });
}

function renderPlayers() {
  if (!publicState) return;
  const activeCount = publicState.players.filter((player) => !player.eliminated).length;
  document.getElementById("player-count").textContent = String(publicState.players.length);
  const votingStatus = document.getElementById("voting-status");
  votingStatus.textContent = publicState.voting
    ? `Голосование: ${publicState.votes_cast} / ${publicState.eligible_count} проголосовали`
    : "";
  playersList.replaceChildren();

  publicState.players.forEach((player) => {
    const card = addText(
      playersList,
      "article",
      `player-card${player.eliminated ? " eliminated" : ""}`,
      ""
    );
    const header = addText(card, "div", "player-card-header", "");
    addText(header, "div", "player-name", player.nickname);
    const tags = addText(header, "div", "player-tags", "");
    if (player.is_host) addText(tags, "span", "tag host", "Ведущий");
    addText(tags, "span", `tag${player.eliminated ? " out" : ""}`, player.eliminated ? "Изгнан" : "В игре");

    const cardRows = addText(card, "div", "player-cards", "");
    player.cards.forEach((item) => {
      const row = addText(cardRows, "div", "player-card-row", "");
      addText(row, "span", "label", item.label);
      addText(
        row,
        "span",
        `value${item.is_revealed ? "" : " hidden-value"}`,
        item.value
      );
    });

    const canTarget = publicState.voting
      && own.canVote
      && !player.eliminated
      && player.id !== own.id;
    if (canTarget) {
      const voteButton = addText(card, "button", "button button-secondary vote-button", "Голосовать против");
      voteButton.type = "button";
      voteButton.addEventListener("click", () => socket.emit("vote", { target_id: player.id }));
    } else if (publicState.voting && own.myVote === player.id) {
      addText(card, "div", "voting-status muted", "Ваш голос");
    }
  });

  document.getElementById("start-game").disabled = publicState.started;
  document.getElementById("start-voting").disabled = !publicState.started || publicState.voting || activeCount < 2;
  document.getElementById("finish-voting").disabled = !publicState.voting;
  document.getElementById("reset-game").disabled = !publicState.started;
}

function renderWorld() {
  const world = publicState && publicState.world;
  document.getElementById("catastrophe").textContent = world
    ? world.catastrophe
    : "Ожидание начала игры";
  renderList("bunker-features", world && world.features, "Появятся после старта");
  renderList("bunker-items", world && world.items, "Появятся после старта");
}

socket.on("connect", () => {
  connectionStatus.textContent = "Подключено";
  connectionStatus.className = "connection-status online";
});

socket.on("disconnect", () => {
  connectionStatus.textContent = "Нет соединения";
  connectionStatus.className = "connection-status offline";
});

socket.on("joined", (data) => {
  own.id = data.id;
  own.isHost = data.is_host;
  loginPanel.classList.add("hidden");
  gamePanel.classList.remove("hidden");
  myCardsPanel.classList.remove("hidden");
  hostPanel.classList.toggle("hidden", !own.isHost);
  showToast(data.is_host ? "Вы вошли как ведущий." : "Вы вошли в лобби.", false);
});

socket.on("game_state", (state) => {
  publicState = state;
  renderWorld();
  renderPlayers();
  renderMyCards();
});

socket.on("private_state", (state) => {
  own.isHost = state.is_host;
  own.eliminated = state.eliminated;
  own.cards = state.cards;
  own.myVote = state.my_vote;
  own.canVote = state.can_vote;
  hostPanel.classList.toggle("hidden", !own.isHost);
  if (publicState) {
    renderPlayers();
    renderMyCards();
  }
});

socket.on("game_error", (data) => showToast(data.message, true));
socket.on("game_message", (data) => showToast(data.message, false));

document.getElementById("login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  socket.emit("join_game", {
    nickname: document.getElementById("nickname").value,
    host_key: document.getElementById("host-key").value
  });
});

document.getElementById("start-game").addEventListener("click", () => socket.emit("start_game"));
document.getElementById("start-voting").addEventListener("click", () => socket.emit("start_voting"));
document.getElementById("finish-voting").addEventListener("click", () => socket.emit("finish_voting"));
document.getElementById("reset-game").addEventListener("click", () => socket.emit("reset_game"));
