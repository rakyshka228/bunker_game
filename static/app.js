"use strict";

const socket = io();
const authPanel = document.getElementById("auth-panel");
const gamePanel = document.getElementById("game-panel");
const hostPanel = document.getElementById("host-panel");
const myCards = document.getElementById("my-cards");
const playersList = document.getElementById("players-list");
const connectionStatus = document.getElementById("connection-status");
const toast = document.getElementById("toast");
const authError = document.getElementById("auth-error");
const packEditor = document.getElementById("pack-editor");
const profileModal = document.getElementById("profile-modal");
const own = {
  id: null,
  nickname: "",
  isHost: false,
  eliminated: false,
  cards: [],
  myVote: null,
  canVote: false
};
let publicState = null;
let account = null;
let editingPackId = null;
let pendingEmail = "";
let toastTimer = null;
let restoringSession = false;
let viewingProfileId = null;

const emptyPack = {
  catastrophes: [],
  bunker_features: [],
  bunker_items: [],
  bunker_food: [],
  bunker_problems: [],
  professions: [],
  health: [],
  biology: [],
  human_traits: [],
  body_build: [],
  hobbies: [],
  phobias: [],
  baggage: [],
  facts: [],
  action_cards: [],
  events: []
};

const tooltipText = {
  "login-email": "Почта, подтвержденная при регистрации.",
  "login-password": "Код подтверждения нужен при регистрации; при входе используйте пароль.",
  "register-nickname": "Никнейм должен быть уникальным среди всех аккаунтов.",
  "register-password": "Используйте не менее 8 символов.",
  "pack-select": "Выберите базовый пак или один из паков, сохраненных в вашем аккаунте.",
  "pack-json": "Описывайте карточки по категориям. Формат и примеры указаны в README.",
  "timer-seconds": "Таймер принимает от 1 до 86400 секунд.",
  "admin-category": "Сервер добавит новый элемент к этой характеристике.",
  "change-card": "Добавление раскрывается всем игрокам сразу.",
  "add-card": "Добавленная характеристика сразу видна всем участникам.",
  "roll-d6": "Шестигранный кубик: результат от 1 до 6.",
  "roll-d20": "Двадцатигранный кубик: результат от 1 до 20."
};

Object.entries(tooltipText).forEach(([id, text]) => {
  const element = document.getElementById(id);
  if (!element) return;
  setTooltip(element, text);
});

function showToast(message, isError) {
  toast.textContent = message;
  toast.classList.toggle("error", Boolean(isError));
  toast.classList.remove("hidden");
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => toast.classList.add("hidden"), 4500);
}

function showAuth(view) {
  authPanel.classList.remove("hidden");
  gamePanel.classList.add("hidden");
  document.getElementById("auth-login").classList.toggle("hidden", view !== "login");
  document.getElementById("auth-register").classList.toggle("hidden", view !== "register");
  document.getElementById("auth-verification").classList.toggle("hidden", view !== "verify");
}

function showAuthError(message) {
  authError.textContent = message;
  authError.classList.remove("hidden");
  showToast(message, true);
}

function addText(parent, tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  element.textContent = text;
  parent.appendChild(element);
  return element;
}

function addOption(select, value, label) {
  const option = document.createElement("option");
  option.value = value;
  option.textContent = label;
  select.appendChild(option);
  return option;
}

function renderList(elementId, values, emptyText) {
  const list = document.getElementById(elementId);
  list.replaceChildren();
  if (!values || values.length === 0) {
    addText(list, "li", "muted", emptyText);
    return;
  }
  values.forEach((entry) => {
    const value = typeof entry === "string" ? entry : entry.value;
    const item = addText(list, "li", "", value);
    if (typeof entry !== "string") setTooltip(item, entry.description);
  });
}

function setTooltip(element, description) {
  if (typeof description !== "string" || !description.trim()) {
    delete element.dataset.tooltip;
    element.classList.remove("tooltip-trigger");
    element.removeAttribute("title");
    return;
  }
  element.dataset.tooltip = description
    .replace(/\r\n?/g, "\n")
    .replace(/\\r\\n|\\n|\\r/g, "\n");
  element.classList.add("tooltip-trigger");
  element.tabIndex = 0;
  configureTooltipPlacement(element);
  element.addEventListener("mouseenter", () => configureTooltipPlacement(element));
  element.addEventListener("focus", () => configureTooltipPlacement(element));
}

function configureTooltipPlacement(element) {
  if (!element) return;
  const rect = element.getBoundingClientRect();
  const estimatedTooltipWidth = Math.min(340, window.innerWidth - 20);
  const fitsRight = rect.left + estimatedTooltipWidth <= window.innerWidth - 10;
  element.classList.toggle("tooltip-align-right", !fitsRight);
}

function formatTime(seconds) {
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remainder = seconds % 60;
  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`;
  }
  return `${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`;
}

function renderAccount() {
  if (!account) return;
  document.getElementById("account-nickname").textContent = account.nickname;
  document.getElementById("account-email").textContent = account.email;
  if (viewingProfileId === account.id) renderProfileStats(account.stats);

  const select = document.getElementById("pack-select");
  const selected = publicState ? publicState.selected_pack_id : "base";
  select.replaceChildren();
  addOption(select, "base", "Базовый пак");
  account.packs.forEach((pack) => addOption(select, pack.id, pack.name));
  select.value = [...select.options].some((option) => option.value === selected)
    ? selected
    : "base";
}

function renderProfileStats(stats) {
  document.getElementById("stat-games").textContent = String(stats.games_played);
  document.getElementById("stat-expelled").textContent = String(stats.games_expelled);
  document.getElementById("stat-revealed").textContent = String(stats.cards_revealed);
  document.getElementById("stat-actions").textContent = String(stats.actions_used);
  document.getElementById("stat-votes").textContent = String(stats.votes_cast);
}

function renderProfile(profile) {
  viewingProfileId = profile.id;
  document.getElementById("profile-nickname").textContent = profile.nickname;
  document.getElementById("profile-description").textContent =
    profile.description || "Описание профиля пока не добавлено.";
  document.getElementById("profile-description-editor").classList.toggle(
    "hidden",
    profile.id !== own.id
  );
  if (profile.id === own.id) {
    document.getElementById("profile-description-input").value = profile.description || "";
  }
  renderProfileStats(profile.stats);
  profileModal.classList.remove("hidden");
}

function openProfile(playerId) {
  profileModal.classList.remove("hidden");
  document.getElementById("profile-nickname").textContent = "Загрузка профиля…";
  document.getElementById("profile-description").textContent = "";
  document.getElementById("profile-description-editor").classList.add("hidden");
  socket.emit("get_profile", { player_id: playerId });
}

function closeProfile() {
  profileModal.classList.add("hidden");
  viewingProfileId = null;
}

function updateTimer(seconds) {
  document.getElementById("timer-display").textContent = seconds > 0
    ? formatTime(seconds)
    : "Не запущен";
}

function renderWorld() {
  const world = publicState && publicState.world;
  const catastrophe = document.getElementById("catastrophe");
  const catastropheDescription = document.getElementById("catastrophe-description");
  catastrophe.textContent = world
    ? world.catastrophe.value
    : "Ожидание начала игры";
  catastropheDescription.textContent = world
    ? world.catastrophe.description
    : "";
  catastropheDescription.classList.toggle(
    "hidden",
    !world || !world.catastrophe.description
  );
  setTooltip(catastrophe, "");
  const features = document.getElementById("bunker-features");
  features.replaceChildren();
  if (!world || !world.features || world.features.length === 0) {
    addText(features, "li", "muted", "Появится после старта");
  } else {
    world.features.forEach((feature) => {
      const item = addText(features, "li", "bunker-feature", "");
      addText(item, "strong", "bunker-feature-name", feature.value);
      if (feature.description) {
        addText(item, "span", "bunker-feature-description", feature.description);
      }
    });
  }
  renderList("bunker-items", world && world.items, "Появятся после старта");
  const food = document.getElementById("bunker-food");
  food.replaceChildren();
  if (!world) {
    addText(food, "span", "muted", "Появится после старта");
  } else {
    addText(food, "strong", "bunker-feature-name", world.food.value);
    if (world.food.description) {
      addText(food, "span", "bunker-feature-description", world.food.description);
    }
  }
  document.getElementById("selected-pack-name").textContent = publicState
    ? publicState.selected_pack_name
    : "Базовый пак";

  if (publicState && publicState.started) {
    const alive = publicState.players.filter((player) => !player.eliminated).length;
    const occupied = alive + publicState.occupied_seats;
    const available = Math.max(0, publicState.capacity - occupied);
    document.getElementById("seat-count").textContent =
      `${occupied} занято / ${publicState.capacity}; свободно ${available}`;
  } else {
    document.getElementById("seat-count").textContent = "До начала партии";
  }
  updateTimer(publicState ? publicState.timer_remaining : 0);
  const die = publicState && publicState.last_die;
  document.getElementById("dice-result").textContent = die
    ? `${die.nickname}: ${die.result} / D${die.sides}`
    : "—";
  renderEvents();
}

function renderEvents() {
  if (!publicState) return;
  document.getElementById("event-seat-status").textContent = publicState.started
    ? `События заняли ${publicState.occupied_seats} мест`
    : "";
  const occupants = document.getElementById("occupants-list");
  occupants.replaceChildren();
  publicState.occupants.forEach((occupant) => {
    const item = addText(occupants, "article", "occupant-card", "");
    const content = addText(item, "div", "occupant-content", "");
    const title = addText(content, "strong", "", `${occupant.name} — ${occupant.seats} место`);
    setTooltip(title, occupant.description);
    if (own.isHost) {
      const remove = addText(item, "button", "button button-danger", "Выселить");
      remove.type = "button";
      remove.addEventListener("click", () => {
        socket.emit("admin_remove_occupant", { id: occupant.id });
      });
    }
  });
  const problems = document.getElementById("active-problems");
  problems.replaceChildren();
  (publicState.active_problems || []).forEach((problem) => {
    const item = addText(problems, "article", "occupant-card", "");
    const content = addText(item, "div", "occupant-content", "");
    const title = addText(content, "strong", "", problem.name);
    setTooltip(title, problem.description);
    if (own.isHost) {
      const resolve = addText(item, "button", "button button-primary", "Починить / Решить");
      resolve.type = "button";
      resolve.addEventListener("click", () => {
        socket.emit("admin_resolve_problem", { id: problem.id });
      });
    }
  });
  renderList("event-log", publicState.event_log, "Событий пока нет.");
}

function createActionTargetSelect(card) {
  const select = document.createElement("select");
  select.className = "action-target";
  select.setAttribute("aria-label", "Выберите игрока для карты действия");
  addOption(select, "", "Цель действия");
  if (!publicState) return select;
  const effectType = card.effect && card.effect.type;
  const category = card.effect && card.effect.category;
  publicState.players.forEach((player) => {
    if (player.eliminated) return;
    if (effectType === "swap" || effectType === "steal") {
      if (player.id === own.id) return;
    }
    if (category) {
      const targetCard = player.cards.find((item) => item.key === category);
      if (!targetCard) return;
      if (effectType === "redraw" || effectType === "swap" || effectType === "steal") {
        if (!targetCard.is_revealed) return;
      }
      if (effectType === "force_reveal" && targetCard.is_revealed) return;
    }
    addOption(select, player.id, player.nickname);
  });
  return select;
}

function heightTooltip(age, height) {
  if (!Number.isFinite(height) || !Number.isFinite(age)) return "";
  if (height < 150) return age >= 16 ? "Карлик" : "Низкий / Ребенок";
  if (height <= 159) return "Полтораха";
  if (height <= 179) return "Нормальный";
  if (height <= 194) return "Высокий";
  if (height <= 204) return "Гигант";
  return "Аномалия";
}

function getCardAge(cards) {
  const biology = cards.find((card) => card.key === "biology");
  if (!biology) return null;
  const match = String(biology.value).match(/Возраст:\s*(\d+)/);
  return match ? Number(match[1]) : null;
}

function applyHeightTooltip(element, cards) {
  const match = String(element.textContent).match(/Рост:\s*(\d+)\s*см/);
  const age = getCardAge(cards);
  if (match && age !== null) setTooltip(element, heightTooltip(age, Number(match[1])));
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
    const value = addText(article, "div", "card-value", card.value);
    setTooltip(value, card.description);
    applyHeightTooltip(value, own.cards);
    const actions = addText(article, "div", "card-actions", "");
    if (card.key.startsWith("action_card_")) {
      const target = createActionTargetSelect(card);
      actions.appendChild(target);
      const useButton = addText(
        actions,
        "button",
        "button button-secondary",
        card.used ? "Использована" : "Применить к игроку"
      );
      useButton.type = "button";
      useButton.disabled =
        card.used ||
        own.eliminated ||
        !card.effect ||
        target.options.length <= 1;
      useButton.addEventListener("click", () => {
        if (!target.value) {
          showToast("Сначала выберите игрока для действия.", true);
          return;
        }
        socket.emit("use_action_card", {
          card_key: card.key,
          target_id: target.value
        });
      });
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

function renderAdminPlayerSelect() {
  const select = document.getElementById("admin-player");
  const previous = select.value;
  select.replaceChildren();
  if (!publicState) return;
  publicState.players.forEach((player) => {
    addOption(select, player.id, `${player.nickname}${player.eliminated ? " (изгнан)" : ""}`);
  });
  if ([...select.options].some((option) => option.value === previous)) {
    select.value = previous;
  }
  ["transfer-source", "transfer-target"].forEach((id) => {
    const transferSelect = document.getElementById(id);
    const transferPrevious = transferSelect.value;
    transferSelect.replaceChildren();
    publicState.players.forEach((player) => {
      addOption(
        transferSelect,
        player.id,
        `${player.nickname}${player.eliminated ? " (изгнан)" : ""}`
      );
    });
    if ([...transferSelect.options].some((option) => option.value === transferPrevious)) {
      transferSelect.value = transferPrevious;
    }
  });
}

function renderPlayers() {
  if (!publicState) return;
  const aliveCount = publicState.players.filter((player) => !player.eliminated).length;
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
      `player-card${player.eliminated ? " eliminated" : ""}${player.connected ? "" : " offline"}`,
      ""
    );
    const header = addText(card, "div", "player-card-header", "");
    const profileLink = addText(header, "button", "player-name player-profile-link", player.nickname);
    profileLink.type = "button";
    profileLink.addEventListener("click", () => openProfile(player.id));
    const tags = addText(header, "div", "player-tags", "");
    if (player.is_host) addText(tags, "span", "tag host", "Ведущий");
    if (!player.connected) addText(tags, "span", "tag", "Не в сети");
    addText(
      tags,
      "span",
      `tag${player.eliminated ? " out" : ""}`,
      player.eliminated ? "Изгнан" : "В игре"
    );

    const cardRows = addText(card, "div", "player-cards", "");
    player.cards.forEach((item) => {
      const row = addText(cardRows, "div", "player-card-row", "");
      addText(row, "span", "label", item.label);
      const value = addText(
        row,
        "span",
        `value${item.is_revealed ? "" : " hidden-value"}`,
        item.value
      );
      if (item.is_revealed) {
        setTooltip(value, item.description);
        if (item.key === "body_build") {
          applyHeightTooltip(value, player.cards);
        }
      }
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

  renderAdminPlayerSelect();
  document.getElementById("start-game").disabled = publicState.started
    || publicState.players.length < 2
    || publicState.players.length > 15;
  document.getElementById("start-voting").disabled =
    !publicState.started || publicState.voting || aliveCount < 2;
  document.getElementById("finish-voting").disabled = !publicState.voting;
  document.getElementById("reset-game").disabled = !publicState.started;
}

function renderAll() {
  renderWorld();
  renderPlayers();
  renderMyCards();
  renderEvents();
}

function renderPackEditor(data) {
  editingPackId = data.id === "base" ? null : data.id;
  document.getElementById("pack-name").value = data.name || "";
  document.getElementById("pack-name").readOnly = data.id === "base";
  document.getElementById("pack-json").value = JSON.stringify(data.data, null, 2);
  document.getElementById("save-pack").classList.toggle("hidden", data.id === "base");
  document.getElementById("delete-pack").classList.toggle("hidden", data.id === "base");
  packEditor.classList.remove("hidden");
}

function updateAccountData(data) {
  account = data;
  renderAccount();
}

socket.on("connect", () => {
  connectionStatus.textContent = "Подключено";
  connectionStatus.className = "connection-status online";
  const token = localStorage.getItem("bunker_session");
  if (token) {
    restoringSession = true;
    socket.emit("restore_session", { token });
  } else {
    showAuth("login");
  }
});

socket.on("disconnect", () => {
  connectionStatus.textContent = "Нет соединения";
  connectionStatus.className = "connection-status offline";
});

socket.on("authenticated", (data) => {
  restoringSession = false;
  localStorage.setItem("bunker_session", data.token);
  own.id = data.account.id;
  own.nickname = data.account.nickname;
  own.isHost = data.is_host;
  account = data.account;
  authError.classList.add("hidden");
  authPanel.classList.add("hidden");
  gamePanel.classList.remove("hidden");
  hostPanel.classList.toggle("hidden", !own.isHost);
  renderAccount();
  renderAll();
});

socket.on("account_data", updateAccountData);
socket.on("profile_data", renderProfile);

socket.on("auth_error", (data) => {
  if (restoringSession) {
    localStorage.removeItem("bunker_session");
    restoringSession = false;
    showAuth("login");
  }
  showAuthError(data.message);
});

socket.on("verification_sent", (data) => {
  pendingEmail = data.email;
  document.getElementById("auth-error").classList.add("hidden");
  showAuth("verify");
  showToast("Код отправлен на " + data.email, false);
});

socket.on("game_error", (data) => showToast(data.message, true));
socket.on("game_message", (data) => showToast(data.message, false));
socket.on("game_state", (state) => {
  publicState = state;
  if (account) renderAccount();
  renderAll();
});
socket.on("private_state", (state) => {
  own.isHost = state.is_host;
  own.eliminated = state.eliminated;
  own.cards = state.cards;
  own.myVote = state.my_vote;
  own.canVote = state.can_vote;
  hostPanel.classList.toggle("hidden", !own.isHost);
  renderPlayers();
  renderMyCards();
});
socket.on("timer_tick", (data) => updateTimer(data.remaining));
socket.on("pack_editor_data", renderPackEditor);

document.getElementById("show-register").addEventListener("click", () => {
  authError.classList.add("hidden");
  showAuth("register");
});
document.getElementById("show-login").addEventListener("click", () => {
  authError.classList.add("hidden");
  showAuth("login");
});
document.getElementById("back-to-register").addEventListener("click", () => showAuth("register"));

document.getElementById("login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  socket.emit("login_request", {
    email: document.getElementById("login-email").value,
    password: document.getElementById("login-password").value
  });
});

document.getElementById("register-form").addEventListener("submit", (event) => {
  event.preventDefault();
  socket.emit("register_request", {
    nickname: document.getElementById("register-nickname").value,
    email: document.getElementById("register-email").value,
    password: document.getElementById("register-password").value
  });
});

document.getElementById("verify-form").addEventListener("submit", (event) => {
  event.preventDefault();
  socket.emit("register_verify", {
    email: pendingEmail,
    code: document.getElementById("verify-code").value
  });
});

document.getElementById("logout").addEventListener("click", () => {
  localStorage.removeItem("bunker_session");
  socket.emit("logout");
  window.setTimeout(() => window.location.reload(), 150);
});

document.getElementById("open-own-profile").addEventListener("click", () => {
  if (own.id) openProfile(own.id);
});
document.getElementById("close-profile").addEventListener("click", closeProfile);
profileModal.addEventListener("click", (event) => {
  if (event.target === profileModal) closeProfile();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !profileModal.classList.contains("hidden")) {
    closeProfile();
  }
});
document.getElementById("save-profile").addEventListener("click", () => {
  socket.emit("update_profile", {
    description: document.getElementById("profile-description-input").value
  });
});

document.getElementById("pack-select").addEventListener("change", (event) => {
  socket.emit("select_pack", { id: event.target.value });
});

document.getElementById("new-pack").addEventListener("click", () => {
  editingPackId = null;
  document.getElementById("pack-name").value = "";
  document.getElementById("pack-name").readOnly = false;
  document.getElementById("pack-json").value = JSON.stringify(emptyPack, null, 2);
  document.getElementById("save-pack").classList.remove("hidden");
  document.getElementById("delete-pack").classList.add("hidden");
  packEditor.classList.remove("hidden");
});

document.getElementById("save-pack").addEventListener("click", () => {
  let data;
  try {
    data = JSON.parse(document.getElementById("pack-json").value);
  } catch (error) {
    showToast("Проверьте синтаксис JSON в редакторе пака.", true);
    return;
  }
  const payload = {
    id: editingPackId,
    name: document.getElementById("pack-name").value,
    data
  };
  socket.emit(editingPackId ? "save_pack" : "create_pack", payload);
});

document.getElementById("delete-pack").addEventListener("click", () => {
  if (editingPackId && window.confirm("Удалить этот пак без возможности восстановления?")) {
    socket.emit("delete_pack", { id: editingPackId });
    packEditor.classList.add("hidden");
  }
});
document.getElementById("close-pack-editor").addEventListener("click", () => {
  packEditor.classList.add("hidden");
});

document.getElementById("start-game").addEventListener("click", () => socket.emit("start_game"));
document.getElementById("start-voting").addEventListener("click", () => socket.emit("start_voting"));
document.getElementById("finish-voting").addEventListener("click", () => socket.emit("finish_voting"));
document.getElementById("reset-game").addEventListener("click", () => socket.emit("reset_game"));
document.getElementById("start-timer").addEventListener("click", () => {
  socket.emit("admin_start_timer", {
    seconds: document.getElementById("timer-seconds").value
  });
});
document.getElementById("stop-timer").addEventListener("click", () => socket.emit("admin_stop_timer"));
document.getElementById("roll-d6").addEventListener("click", () => socket.emit("admin_roll_dice", { sides: 6 }));
document.getElementById("roll-d20").addEventListener("click", () => socket.emit("admin_roll_dice", { sides: 20 }));
document.getElementById("change-card").addEventListener("click", () => {
  socket.emit("admin_change_card", {
    player_id: document.getElementById("admin-player").value,
    category: document.getElementById("admin-category").value,
    mode: document.getElementById("admin-add-mode").value,
    manual_value: document.getElementById("admin-add-value").value
  });
});
document.getElementById("transfer-card").addEventListener("click", () => {
  socket.emit("admin_transfer_card", {
    source_id: document.getElementById("transfer-source").value,
    target_id: document.getElementById("transfer-target").value,
    category: document.getElementById("transfer-category").value,
    element_index: document.getElementById("transfer-index").value
  });
});

const skillScaleHelp = document.getElementById("skill-scale-help");
if (skillScaleHelp) {
  configureTooltipPlacement(skillScaleHelp);
  skillScaleHelp.addEventListener("mouseenter", () => configureTooltipPlacement(skillScaleHelp));
  skillScaleHelp.addEventListener("focus", () => configureTooltipPlacement(skillScaleHelp));
}

window.addEventListener("resize", () => {
  document.querySelectorAll(".tooltip-trigger, .help-badge").forEach((element) => {
    configureTooltipPlacement(element);
  });
});
