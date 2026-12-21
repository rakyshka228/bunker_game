"use strict";

const socket = io();
const authPanel = document.getElementById("auth-panel");
const hubPanel = document.getElementById("hub-panel");
const gamePanel = document.getElementById("game-panel");
const hostPanel = document.getElementById("host-panel");
const myCards = document.getElementById("my-cards");
const playersList = document.getElementById("players-list");
const connectionStatus = document.getElementById("connection-status");
const toast = document.getElementById("toast");
const authError = document.getElementById("auth-error");
const packEditor = document.getElementById("pack-editor");
const profileModal = document.getElementById("profile-modal");
const settingsModal = document.getElementById("settings-modal");
document.body.appendChild(profileModal);
document.body.appendChild(settingsModal);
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
let restoringGuestSession = false;
let serverReady = false;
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

const actionCategories = {
  biology: "Биология",
  body_build: "Телосложение",
  health: "Здоровье",
  profession: "Профессия",
  hobby: "Хобби",
  human_trait: "Человеческая черта",
  phobia: "Фобия",
  baggage_hands: "Багаж в руках",
  baggage_large: "Крупный инвентарь",
  fact: "Факт"
};
const playerCategoryOrder = Object.keys(actionCategories);
let currentRoomCode = null;
let playerView = localStorage.getItem("bunker_player_view") === "table" ? "table" : "cards";

const themeDefaults = {
  dark:   { background: "#0b111b", surface: "#121b29", raised: "#182436", text: "#edf3fa", accent: "#55d6a5", border: "#26364b" },
  light:  { background: "#edf2f7", surface: "#ffffff", raised: "#e3eaf2", text: "#172334", accent: "#16865f", border: "#c8d3df" },
  purple: { background: "#130f1c", surface: "#21192e", raised: "#30233f", text: "#f3eafa", accent: "#c28aff", border: "#4b385e" },
  forest: { background: "#0d1713", surface: "#14241c", raised: "#203629", text: "#eaf4ec", accent: "#8bd49a", border: "#31513d" }
};
const themeStorageKey = "bunker_theme_settings";
const themeColorIds = {
  background: "theme-background",
  surface: "theme-surface",
  raised: "theme-raised",
  text: "theme-text",
  accent: "theme-accent",
  border: "theme-border"
};

function validHexColor(value) {
  return typeof value === "string" && /^#[0-9a-fA-F]{6}$/.test(value);
}

function applyThemeColors(colors, themeName = "custom") {
  const root = document.documentElement;
  Object.entries(themeColorIds).forEach(([key, id]) => {
    const value = colors[key];
    if (validHexColor(value)) {
      root.style.setProperty(`--${key === "raised" ? "surface-raised" : key}`, value);
      const picker = document.getElementById(id);
      if (picker) picker.value = value;
    }
  });
  root.dataset.theme = themeName;
  const themeColor = document.querySelector('meta[name="theme-color"]');
  if (themeColor && validHexColor(colors.background)) themeColor.content = colors.background;
}

function saveTheme(themeName, colors) {
  localStorage.setItem(themeStorageKey, JSON.stringify({ theme: themeName, colors }));
  const status = document.getElementById("theme-save-status");
  if (status) status.textContent = "Оформление сохранено";
}

function loadTheme() {
  let saved = null;
  try {
    saved = JSON.parse(localStorage.getItem(themeStorageKey) || "null");
  } catch (_) {
    saved = null;
  }
  const themeName = saved && ["dark", "light", "purple", "forest", "custom"].includes(saved.theme)
    ? saved.theme : "dark";
  const colors = saved && saved.colors ? saved.colors : themeDefaults[themeName];
  applyThemeColors(colors, themeName);
  const preset = document.getElementById("theme-preset");
  if (preset) preset.value = themeName;
}

function selectTheme(themeName) {
  const colors = themeDefaults[themeName];
  if (!colors) return;
  applyThemeColors(colors, themeName);
  saveTheme(themeName, colors);
  const preset = document.getElementById("theme-preset");
  if (preset) preset.value = themeName;
}

function initThemeSettings() {
  loadTheme();
  const preset = document.getElementById("theme-preset");
  if (preset) {
    preset.addEventListener("change", () => {
      if (themeDefaults[preset.value]) {
        selectTheme(preset.value);
      } else {
        document.documentElement.dataset.theme = "custom";
        const colors = Object.fromEntries(
          Object.entries(themeColorIds).map(([key, id]) => [key, document.getElementById(id).value])
        );
        saveTheme("custom", colors);
      }
    });
  }
  Object.entries(themeColorIds).forEach(([key, id]) => {
    const picker = document.getElementById(id);
    if (!picker) return;
    picker.addEventListener("input", () => {
      document.documentElement.dataset.theme = "custom";
      if (preset) preset.value = "custom";
      const property = key === "raised" ? "surface-raised" : key;
      document.documentElement.style.setProperty(`--${property}`, picker.value);
      const colors = Object.fromEntries(
        Object.entries(themeColorIds).map(([name, pickerId]) => [name, document.getElementById(pickerId).value])
      );
      saveTheme("custom", colors);
    });
  });
  document.getElementById("reset-theme")?.addEventListener("click", () => selectTheme("dark"));
}

initThemeSettings();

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
  hubPanel.classList.add("hidden");
  gamePanel.classList.add("hidden");
  document.getElementById("header-account").classList.add("hidden");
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

function renderBunkerItems(values) {
  const list = document.getElementById("bunker-items");
  list.replaceChildren();
  if (!values || values.length === 0) {
    addText(list, "li", "muted", "Появятся после старта");
    return;
  }
  values.forEach((entry) => {
    const item = addText(list, "li", "bunker-item", "");
    const name = addText(
      item,
      "span",
      "bunker-item-name",
      typeof entry === "string" ? entry : entry.value
    );
    if (typeof entry !== "string") setTooltip(name, entry.description);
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
  element.addEventListener("click", (event) => {
    if (!window.matchMedia("(max-width: 768px)").matches) return;
    event.stopPropagation();
    configureTooltipPlacement(element);
    document.querySelectorAll(".tooltip-open").forEach((openElement) => {
      if (openElement !== element) openElement.classList.remove("tooltip-open");
    });
    element.classList.toggle("tooltip-open");
  });
}

function configureTooltipPlacement(element) {
  if (!element) return;
  const rect = element.getBoundingClientRect();
  const estimatedTooltipWidth = Math.min(340, window.innerWidth - 20);
  const fitsRight = rect.left + estimatedTooltipWidth <= window.innerWidth - 10;
  element.classList.toggle("tooltip-align-right", !fitsRight);
  if (element.closest(".player-table-cell")) {
    const width = Math.min(340, window.innerWidth - 24);
    const left = Math.max(12, Math.min(rect.left, window.innerWidth - width - 12));
    const charactersPerLine = Math.max(24, Math.floor(width / 8));
    const lineCount = Math.ceil((element.dataset.tooltip || "").length / charactersPerLine);
    const height = Math.min(window.innerHeight - 24, Math.max(52, lineCount * 20 + 24));
    const top = rect.bottom + height + 8 <= window.innerHeight - 12
      ? rect.bottom + 8
      : Math.max(12, rect.top - height - 8);
    element.style.setProperty("--tooltip-left", `${left}px`);
    element.style.setProperty("--tooltip-top", `${top}px`);
  }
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
  document.getElementById("header-nickname").textContent = account.nickname;
  document.getElementById("header-avatar").textContent = account.nickname.slice(0, 1).toUpperCase();
  document.getElementById("account-email").textContent = account.is_guest
    ? "Гостевой вход — профиль и статистика не сохраняются"
    : account.email;
  document.getElementById("header-account").classList.remove("hidden");
  document.getElementById("open-own-profile").classList.toggle("hidden", account.is_guest);
  document.getElementById("new-pack").classList.toggle("hidden", account.is_guest);
  document.getElementById("hub-games").textContent = account.stats
    ? String(account.stats.games_played)
    : "—";
  document.getElementById("hub-wins").textContent = account.stats
    ? String(account.stats.games_won === undefined ? "—" : account.stats.games_won)
    : "—";
  if (!account.is_guest && viewingProfileId === account.id) {
    renderProfileStats(account.stats);
  }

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
  renderBunkerItems(world && world.items);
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

function playerCard(player, category) {
  return player && player.cards.find((card) => card.key === category);
}

function livePlayers() {
  return publicState
    ? publicState.players.filter((player) => !player.eliminated)
    : [];
}

function actionNeighbors() {
  const living = livePlayers();
  const ownIndex = living.findIndex((player) => player.id === own.id);
  if (ownIndex < 0 || living.length < 2) return [];
  return [...new Set([
    living[(ownIndex - 1 + living.length) % living.length].id,
    living[(ownIndex + 1) % living.length].id
  ])];
}

function openBaggageItems(player, category) {
  const card = playerCard(player, category);
  return card && card.is_revealed && Array.isArray(card.items) ? card.items : [];
}

function categoryChoices(effect) {
  const candidates = Object.entries(actionCategories);
  if (effect.category !== "choice") return [];
  const living = livePlayers();
  return candidates.filter(([category]) => {
    if (effect.type === "circle_shift") {
      return living.filter((player) => {
        const card = playerCard(player, category);
        return card && card.is_revealed;
      }).length > 1;
    }
    if (effect.type === "swap_open") {
      return living.some((player) => player.id !== own.id);
    }
    if (effect.target === "even" || effect.target === "odd") {
      return living.some((player, index) => {
        const positionMatches = ((index + 1) % 2 === 0) === (effect.target === "even");
        const card = playerCard(player, category);
        return positionMatches && card && card.is_revealed;
      });
    }
    return living.some((player) => {
      const card = playerCard(player, category);
      return card && card.is_revealed;
    });
  });
}

function actionTargets(effect, category, baggageCategory) {
  if (!publicState) return [];
  const living = livePlayers();
  const mode = effect.target || "single";
  let candidates = living;
  if (mode === "neighbor") {
    const neighborIds = actionNeighbors();
    candidates = living.filter((player) => neighborIds.includes(player.id));
  } else if (mode === "self") {
    candidates = living.filter((player) => player.id === own.id);
  } else if (mode === "even" || mode === "odd" || mode === "global") {
    return [];
  }

  if (["immunity", "mute_vote", "extra_against", "veto"].includes(effect.type)
      && !publicState.voting) {
    return [];
  }
  if (effect.type === "mute_vote") {
    candidates = candidates.filter((player) => player.connected);
  }
  if (effect.type === "reroll_open" || effect.type === "redraw") {
    candidates = candidates.filter((player) => {
      const card = playerCard(player, category);
      return card && card.is_revealed;
    });
  } else if (effect.type === "swap_open" || effect.type === "swap") {
    candidates = candidates.filter((player) => player.id !== own.id);
  } else if (effect.type === "force_reveal") {
    candidates = candidates.filter((player) => {
      if (effect.category === "random_closed") {
        return Object.keys(actionCategories).some((key) => {
          const card = playerCard(player, key);
          return card && !card.is_revealed;
        });
      }
      const card = playerCard(player, category);
      return card && !card.is_revealed;
    });
  } else if (effect.type === "steal_neighbor" || effect.type === "dice_steal") {
    candidates = candidates.filter((player) => {
      if (player.id === own.id) return false;
      const categories = baggageCategory
        ? [baggageCategory]
        : ["baggage_hands", "baggage_large"];
      return categories.some((key) => openBaggageItems(player, key).length > 0);
    });
  } else if (effect.type === "steal") {
    candidates = candidates.filter((player) => {
      const card = playerCard(player, category);
      return player.id !== own.id && card && card.is_revealed;
    });
  }
  return candidates;
}

function createActionControls(card, container) {
  const effect = card.effect || {};
  const controls = {};
  const mode = effect.target || "single";
  const needsTarget = mode === "single" || mode === "neighbor";
  const needsCategory =
    effect.category === "choice" ||
    effect.category === "baggage" ||
    effect.type === "steal_neighbor" ||
    effect.type === "dice_steal";

  if (needsCategory) {
    controls.category = document.createElement("select");
    controls.category.className = "action-target";
    controls.category.setAttribute("aria-label", "Категория карты действия");
    addOption(controls.category, "", "Выберите категорию");
    const choices = effect.category === "baggage"
      ? [["baggage_hands", actionCategories.baggage_hands], ["baggage_large", actionCategories.baggage_large]]
      : categoryChoices(effect);
    choices.forEach(([key, label]) => addOption(controls.category, key, label));
    container.appendChild(controls.category);
  }

  if (needsTarget) {
    controls.target = document.createElement("select");
    controls.target.className = "action-target";
    controls.target.setAttribute("aria-label", "Выберите игрока для карты действия");
    addOption(controls.target, "", "Выберите игрока");
    container.appendChild(controls.target);
  }

  if (effect.type === "steal_neighbor" || effect.type === "dice_steal") {
    controls.item = document.createElement("select");
    controls.item.className = "action-target";
    controls.item.setAttribute("aria-label", "Выберите вскрытый предмет");
    addOption(controls.item, "", "Выберите вскрытый предмет");
    container.appendChild(controls.item);
  }

  if (effect.type === "dice_steal") {
    controls.bet = document.createElement("select");
    controls.bet.className = "action-target";
    controls.bet.setAttribute("aria-label", "Выберите чёт или нечёт");
    addOption(controls.bet, "", "Ставка");
    addOption(controls.bet, "even", "Чётное");
    addOption(controls.bet, "odd", "Нечётное");
    container.appendChild(controls.bet);
  }

  function refreshTargets() {
    if (!controls.target) return;
    const previous = controls.target.value;
    controls.target.replaceChildren();
    addOption(controls.target, "", "Выберите игрока");
    const selectedCategory = controls.category ? controls.category.value : effect.category;
    actionTargets(effect, selectedCategory, selectedCategory).forEach((player) => {
      addOption(controls.target, player.id, player.nickname);
    });
    if ([...controls.target.options].some((option) => option.value === previous)) {
      controls.target.value = previous;
    }
    refreshItems();
  }

  function refreshItems() {
    if (!controls.item) return;
    controls.item.replaceChildren();
    addOption(controls.item, "", "Выберите вскрытый предмет");
    const target = livePlayers().find((player) => player.id === (controls.target && controls.target.value));
    const selectedCategory = controls.category && controls.category.value;
    const categories = selectedCategory && selectedCategory !== "baggage"
      ? [selectedCategory]
      : ["baggage_hands", "baggage_large"];
    categories.forEach((category) => {
      openBaggageItems(target, category).forEach((item, index) => {
        addOption(
          controls.item,
          `${category}:${index}`,
          `${item.value} — ${actionCategories[category]}`
        );
      });
    });
  }

  if (controls.category) controls.category.addEventListener("change", refreshTargets);
  if (controls.target) controls.target.addEventListener("change", refreshItems);
  refreshTargets();

  const needsVoting = ["double_vote", "immunity", "mute_vote", "extra_against", "veto"]
    .includes(effect.type);
  function readinessMessage() {
    if (!serverReady) {
      return "Нет соединения с сервером.";
    }
    if (needsVoting && !publicState.voting) {
      return "Эта карта действует только во время голосования.";
    }
    if (needsCategory && !controls.category.value) {
      return controls.category.options.length > 1
        ? "Выберите категорию."
        : "Нет подходящих категорий для этой карты.";
    }
    if (needsTarget) {
      if (!controls.target.value) {
        return controls.target.options.length > 1
          ? "Выберите игрока."
          : "Нет подходящих игроков для этой карты.";
      }
      const selectedCategory = controls.category ? controls.category.value : effect.category;
      const candidates = actionTargets(effect, selectedCategory, selectedCategory);
      if (!candidates.some((player) => player.id === controls.target.value)) {
        return "Выбранный игрок больше не подходит; выберите другого.";
      }
    }
    if (controls.item && !controls.item.value) {
      return controls.item.options.length > 1
        ? "Выберите предмет."
        : "Нет подходящих вскрытых предметов.";
    }
    if (controls.bet && !controls.bet.value) return "Выберите чёт или нечёт.";
    return "";
  }

  function ready() {
    return !readinessMessage();
  }

  function payload() {
    const result = {};
    if (controls.category) result.category = controls.category.value;
    if (controls.target) result.target_id = controls.target.value;
    if (controls.bet) result.bet = controls.bet.value;
    if (controls.item && controls.item.value) {
      const [category, index] = controls.item.value.split(":");
      if (effect.type === "steal_neighbor" || effect.type === "dice_steal") {
        result.category = category;
      }
      result.item_index = Number(index);
    }
    return result;
  }

  return {
    inputs: Object.values(controls),
    ready,
    readinessMessage,
    payload
  };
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
  if (!match || age === null) return;
  const bodyBuild = cards.find((card) => card.key === "body_build");
  const description = bodyBuild && bodyBuild.description
    ? `Телосложение: ${bodyBuild.description}`
    : "";
  const height = `Рост: ${heightTooltip(age, Number(match[1]))}`;
  setTooltip(element, [description, height].filter(Boolean).join("\n"));
}

function renderMyCards() {
  myCards.replaceChildren();
  const hint = document.getElementById("my-cards-hint");
  const status = document.getElementById("my-status");
  const registrationStatus = document.getElementById("my-registration-status");
  status.textContent = own.eliminated ? "Изгнан" : "В игре";
  status.classList.toggle("eliminated", own.eliminated);
  registrationStatus.classList.toggle("hidden", !account || !account.is_guest);
  if (!publicState || !publicState.started) {
    hint.classList.remove("hidden");
    hint.textContent = "Карты будут выданы после начала игры.";
    return;
  }
  hint.classList.add("hidden");

  const actionCardCount = own.cards.filter(
    (card) => typeof card.key === "string" && card.key.startsWith("action_card_")
  ).length;
  if (actionCardCount !== 2) {
    addText(
      myCards,
      "p",
      "action-cards-warning",
      `Ошибка раздачи: сервер передал ${actionCardCount} из 2 карт действия.`
    );
  }

  own.cards.forEach((card) => {
    const article = addText(myCards, "article", "my-card", "");
    addText(article, "div", "card-label", card.label);
    const value = addText(article, "div", "card-value", card.value);
    setTooltip(value, card.description);
    applyHeightTooltip(value, own.cards);
    const actions = addText(article, "div", "card-actions", "");
    if (card.key.startsWith("action_card_")) {
      const controls = createActionControls(card, actions);
      const targetMode = (card.effect && card.effect.target) || "single";
      const requiresPlayer = targetMode === "single" || targetMode === "neighbor";
      const actionStatus = addText(actions, "small", "muted action-card-status", "");
      const useButton = addText(
        actions,
        "button",
        "button button-secondary",
        card.used ? "Использована" : requiresPlayer ? "Применить к игроку" : "Применить"
      );
      useButton.type = "button";
      const updateUseButton = () => {
        useButton.disabled =
          card.used ||
          own.eliminated ||
          !serverReady ||
          !card.effect ||
          !publicState.started ||
          !controls.ready();
        const statusMessage = card.used
          ? ""
          : card.effect
            ? controls.readinessMessage()
            : "Эффект этой карты не настроен.";
        actionStatus.textContent = statusMessage;
        actionStatus.classList.toggle("hidden", !statusMessage);
      };
      controls.inputs.forEach((control) => {
        control.addEventListener("change", updateUseButton);
      });
      updateUseButton();
      useButton.addEventListener("click", () => {
        if (!serverReady) {
          showToast("Нет соединения с сервером.", true);
          return;
        }
        if (!controls.ready()) {
          showToast(controls.readinessMessage(), true);
          return;
        }
        socket.emit("use_action_card", {
          card_key: card.key,
          ...controls.payload()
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
  if (!publicState) return;
  [
    "replace-player",
    "skill-player",
    "health-player",
    "gender-player",
    "swap-source",
    "swap-target",
    "transfer-source",
    "transfer-target",
    "item-player",
    "vote-player",
    "new-host"
  ].forEach((id) => {
    const transferSelect = document.getElementById(id);
    if (!transferSelect) return;
    const previous = transferSelect.value;
    transferSelect.replaceChildren();
    publicState.players.forEach((player) => {
      addOption(
        transferSelect,
        player.id,
        `${player.nickname}${player.eliminated ? " (изгнан)" : ""}`
      );
    });
    if ([...transferSelect.options].some((option) => option.value === previous)) {
      transferSelect.value = previous;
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
  playersList.classList.toggle("players-list-table", playerView === "table");
  if (playerView === "table") {
    const header = addText(playersList, "div", "player-table-header", "");
    addText(header, "span", "player-table-profile-heading", "Игрок");
    playerCategoryOrder.forEach((key) => addText(header, "span", "", actionCategories[key]));
    publicState.players.forEach((player, index) => renderPlayerTableRow(player, index));
  } else {
    publicState.players.forEach((player) => renderPlayerCard(player));
  }

  renderAdminPlayerSelect();
  document.getElementById("admin-capacity-value").textContent = String(
    publicState.configured_capacity === null
      ? publicState.capacity
      : publicState.configured_capacity
  );
  document.getElementById("start-game").disabled = publicState.started
    || publicState.players.length < 2
    || publicState.players.length > 15;
  document.getElementById("start-voting").disabled =
    !publicState.started || publicState.voting || aliveCount < 2;
  document.getElementById("finish-voting").disabled = !publicState.voting;
  document.getElementById("reset-game").disabled = !publicState.started;
}

function renderPlayerTags(parent, player) {
  const tags = addText(parent, "div", "player-tags", "");
  if (player.is_host) addText(tags, "span", "tag host", "Ведущий");
  if (player.is_guest) addText(tags, "span", "tag guest", "Не зарегистрирован");
  if (!player.connected) addText(tags, "span", "tag", "Не в сети");
  const modifiers = publicState.vote_modifiers || {};
  if (publicState.voting && (modifiers.double_vote || []).includes(player.id)) {
    addText(tags, "span", "tag host", "2 голоса");
  }
  if (publicState.voting && (modifiers.muted || []).includes(player.id)) {
    addText(tags, "span", "tag out", "Без голоса");
  }
  if (publicState.voting && (modifiers.extra_against || []).includes(player.id)) {
    addText(tags, "span", "tag out", "+1 против");
  }
  if (publicState.voting && (modifiers.immune || []).includes(player.id)) {
    addText(tags, "span", "tag host", "Иммунитет");
  }
  if (publicState.voting && (modifiers.veto || []).includes(player.id)) {
    addText(tags, "span", "tag host", "Вето");
  }
  addText(
    tags,
    "span",
    `tag${player.eliminated ? " out" : ""}`,
    player.eliminated ? "Изгнан" : "В игре"
  );
}

function renderPlayerVoteControl(parent, player) {
  const modifiers = publicState.vote_modifiers || {};
  const canTarget = publicState.voting
    && own.canVote
    && !player.eliminated
    && player.id !== own.id
    && !(modifiers.immune || []).includes(player.id);
  if (canTarget) {
    const voteButton = addText(parent, "button", "button button-secondary vote-button", "Голосовать против");
    voteButton.type = "button";
    voteButton.addEventListener("click", () => socket.emit("vote", { target_id: player.id }));
  } else if (publicState.voting && own.myVote === player.id) {
    addText(parent, "div", "voting-status muted", "Ваш голос");
  }
}

function renderAdminExpelControl(parent, player) {
  if (!own.isHost || !publicState.started || player.eliminated) return;
  const button = addText(parent, "button", "button button-danger admin-expel-button", "Изгнать вручную");
  button.type = "button";
  button.addEventListener("click", () => {
    socket.emit("admin_expel_player", { player_id: player.id });
  });
}

function createPlayerProfile(parent, player, index) {
  const profile = addText(parent, "div", "player-table-profile", "");
  addText(profile, "span", "player-table-number", String(index + 1));
  addText(profile, "span", "profile-avatar", player.nickname.slice(0, 1).toUpperCase());
  const identity = addText(profile, "div", "player-table-identity", "");
  const profileLink = addText(identity, "button", "player-name player-profile-link", player.nickname);
  profileLink.type = "button";
  profileLink.disabled = player.is_guest;
  if (!player.is_guest) profileLink.addEventListener("click", () => openProfile(player.id));
  addText(identity, "span", `tag${player.is_host ? " host" : ""}`, player.is_host ? "Ведущий" : "Пользователь");
  if (player.is_guest) addText(identity, "span", "tag guest", "Не зарегистрирован");
  renderPlayerVoteControl(identity, player);
  renderAdminExpelControl(identity, player);
  return profile;
}

function renderPlayerCard(player) {
  const card = addText(
    playersList,
    "article",
    `player-card${player.eliminated ? " eliminated" : ""}${player.connected ? "" : " offline"}`,
    ""
  );
  const header = addText(card, "div", "player-card-header", "");
  const profileLink = addText(header, "button", "player-name player-profile-link", player.nickname);
  profileLink.type = "button";
  profileLink.disabled = player.is_guest;
  if (!player.is_guest) profileLink.addEventListener("click", () => openProfile(player.id));
  renderPlayerTags(header, player);
  renderAdminExpelControl(header, player);
  const cardRows = addText(card, "div", "player-cards", "");
  const cards = [...player.cards].sort((a, b) => {
    const aIndex = playerCategoryOrder.indexOf(a.key);
    const bIndex = playerCategoryOrder.indexOf(b.key);
    return (aIndex < 0 ? playerCategoryOrder.length : aIndex)
      - (bIndex < 0 ? playerCategoryOrder.length : bIndex);
  });
  cards.forEach((item) => {
    const row = addText(cardRows, "div", "player-card-row", "");
    addText(row, "span", "label", item.label);
    const value = addText(
      row,
      "span",
      `value${item.is_revealed ? "" : " hidden-value"}`,
      item.is_revealed ? item.value : "Не открыта"
    );
    if (item.is_revealed) {
      setTooltip(value, item.description);
      if (item.key === "body_build") applyHeightTooltip(value, player.cards);
    }
  });
  renderPlayerVoteControl(card, player);
}

function renderPlayerTableRow(player, index) {
  const row = addText(
    playersList,
    "article",
    `player-table-row${player.eliminated ? " eliminated" : ""}${player.connected ? "" : " offline"}`,
    ""
  );
  createPlayerProfile(row, player, index);
  playerCategoryOrder.forEach((key) => {
    const cell = addText(row, "div", "player-table-cell", "");
    const item = player.cards.find((card) => card.key === key);
    const value = addText(
      cell,
      "span",
      item && item.is_revealed ? "value" : "value hidden-value",
      item && item.is_revealed ? item.value : "—"
    );
    if (item && item.is_revealed) {
      setTooltip(value, item.description);
      if (key === "body_build") applyHeightTooltip(value, player.cards);
    }
  });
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

function showHub() {
  authPanel.classList.add("hidden");
  gamePanel.classList.add("hidden");
  hubPanel.classList.remove("hidden");
  document.getElementById("header-account").classList.toggle("hidden", !account);
  currentRoomCode = null;
  document.getElementById("current-room-code").textContent = "—";
  socket.emit("list_rooms");
}

function showRoom(code) {
  authPanel.classList.add("hidden");
  hubPanel.classList.add("hidden");
  gamePanel.classList.remove("hidden");
  document.getElementById("header-account").classList.remove("hidden");
  currentRoomCode = code || currentRoomCode;
  document.getElementById("current-room-code").textContent = currentRoomCode || "—";
}

function closeHostPanel() {
  hostPanel.classList.remove("drawer-open");
  document.getElementById("host-panel-backdrop").classList.add("hidden");
}

function openHostPanel() {
  if (!own.isHost) return;
  hostPanel.classList.remove("hidden");
  hostPanel.classList.add("drawer-open");
  document.getElementById("host-panel-backdrop").classList.remove("hidden");
}

function renderHubRooms(data) {
  const list = document.getElementById("active-rooms");
  list.replaceChildren();
  const roomList = data && Array.isArray(data.rooms) ? data.rooms : [];
  if (!roomList.length) {
    addText(list, "p", "muted", "Пока нет активных комнат. Создайте первую.");
    return;
  }
  roomList.forEach((room) => {
    const item = addText(list, "article", "active-room", "");
    const details = addText(item, "div", "active-room-details", "");
    addText(details, "strong", "", `Комната ${room.code}`);
    addText(
      details,
      "span",
      "muted",
      `Ведущий: ${room.host} · Игроков: ${room.players_count}/15${room.started ? " · Игра началась" : ""}`
    );
    const join = addText(
      item,
      "button",
      "button button-secondary",
      room.started ? "Игра началась" : "Присоединиться"
    );
    join.type = "button";
    join.disabled = !room.can_join;
    join.addEventListener("click", () => {
      socket.emit("join_game_room", { code: room.code });
    });
  });
}

socket.on("connect", () => {
  serverReady = false;
  connectionStatus.textContent = "Подключено";
  connectionStatus.className = "connection-status online";
  const token = localStorage.getItem("bunker_session");
  if (token) {
    restoringSession = true;
    socket.emit("restore_session", { token });
  } else if (localStorage.getItem("bunker_guest_session")) {
    restoringGuestSession = true;
    socket.emit("guest_login", {
      token: localStorage.getItem("bunker_guest_session")
    });
  } else {
    showAuth("login");
  }
});

socket.on("disconnect", () => {
  serverReady = false;
  connectionStatus.textContent = "Нет соединения";
  connectionStatus.className = "connection-status offline";
  if (publicState && own.cards.length) renderMyCards();
});

socket.on("authenticated", (data) => {
  restoringSession = false;
  restoringGuestSession = false;
  if (data.account.is_guest) {
    localStorage.removeItem("bunker_session");
    localStorage.setItem("bunker_guest_session", data.token);
  } else {
    localStorage.setItem("bunker_session", data.token);
    localStorage.removeItem("bunker_guest_session");
  }
  own.id = data.account.id;
  own.nickname = data.account.nickname;
  own.isHost = data.is_host;
  account = data.account;
  authError.classList.add("hidden");
  authPanel.classList.add("hidden");
  hubPanel.classList.remove("hidden");
  gamePanel.classList.add("hidden");
  hostPanel.classList.toggle("hidden", !own.isHost);
  renderAccount();
  showHub();
});

socket.on("account_data", updateAccountData);
socket.on("profile_data", renderProfile);
socket.on("hub_state", renderHubRooms);
socket.on("room_joined", (data) => {
  showRoom(data.code);
});
socket.on("room_left", () => {
  publicState = null;
  own.cards = [];
  own.isHost = false;
  own.eliminated = false;
  hostPanel.classList.add("hidden");
  document.getElementById("host-panel-button").classList.add("hidden");
  closeHostPanel();
  showHub();
});
socket.on("logged_out", () => {
  localStorage.removeItem("bunker_session");
  localStorage.removeItem("bunker_guest_session");
  account = null;
  publicState = null;
  own.id = null;
  own.nickname = "";
  document.getElementById("header-account").classList.add("hidden");
  document.getElementById("host-panel-button").classList.add("hidden");
  closeHostPanel();
  showAuth("login");
});

socket.on("auth_error", (data) => {
  if (restoringSession) {
    localStorage.removeItem("bunker_session");
    restoringSession = false;
    showAuth("login");
  }
  if (restoringGuestSession) {
    localStorage.removeItem("bunker_guest_session");
    restoringGuestSession = false;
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
  serverReady = socket.connected;
  own.isHost = state.is_host;
  own.eliminated = state.eliminated;
  own.cards = state.cards;
  own.myVote = state.my_vote;
  own.canVote = state.can_vote;
  hostPanel.classList.toggle("hidden", !own.isHost);
  document.getElementById("host-panel-button").classList.toggle("hidden", !own.isHost);
  if (!own.isHost) closeHostPanel();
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

document.getElementById("guest-login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  socket.emit("guest_login", {
    nickname: document.getElementById("guest-nickname").value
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
  socket.emit("logout");
});

document.getElementById("create-room").addEventListener("click", () => {
  socket.emit("create_room");
});
document.getElementById("join-room-form").addEventListener("submit", (event) => {
  event.preventDefault();
  socket.emit("join_game_room", { code: document.getElementById("room-code").value });
});
document.getElementById("refresh-rooms").addEventListener("click", () => {
  socket.emit("list_rooms");
});
document.getElementById("leave-room").addEventListener("click", () => {
  socket.emit("leave_game_room");
});

document.querySelectorAll("[data-password-toggle]").forEach((button) => {
  button.addEventListener("click", () => {
    const input = document.getElementById(button.dataset.passwordToggle);
    const showing = input.type === "password";
    input.type = showing ? "text" : "password";
    button.setAttribute("aria-label", showing ? "Скрыть пароль" : "Показать пароль");
  });
});

document.querySelectorAll(".help-badge").forEach((badge) => {
  badge.addEventListener("click", (event) => {
    if (!window.matchMedia("(max-width: 768px)").matches) return;
    event.stopPropagation();
    document.querySelectorAll(".tooltip-open").forEach((openElement) => {
      if (openElement !== badge) openElement.classList.remove("tooltip-open");
    });
    badge.classList.toggle("tooltip-open");
  });
});

document.getElementById("settings-button").addEventListener("click", () => {
  settingsModal.classList.remove("hidden");
});
document.getElementById("host-panel-button").addEventListener("click", openHostPanel);
document.getElementById("close-host-panel").addEventListener("click", closeHostPanel);
document.getElementById("host-panel-backdrop").addEventListener("click", closeHostPanel);
document.getElementById("close-settings").addEventListener("click", () => {
  settingsModal.classList.add("hidden");
});
settingsModal.addEventListener("click", (event) => {
  if (event.target === settingsModal) settingsModal.classList.add("hidden");
});
document.querySelectorAll('input[name="player-view"]').forEach((input) => {
  input.checked = input.value === playerView;
  input.addEventListener("change", () => {
    if (!input.checked) return;
    playerView = input.value;
    localStorage.setItem("bunker_player_view", playerView);
    renderPlayers();
  });
});

document.addEventListener("click", (event) => {
  if (window.matchMedia("(max-width: 768px)").matches
      && !event.target.closest(".tooltip-trigger, .help-badge")) {
    document.querySelectorAll(".tooltip-open").forEach((element) => {
      element.classList.remove("tooltip-open");
    });
  }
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
  if (event.key === "Escape") {
    closeHostPanel();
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
document.getElementById("capacity-minus").addEventListener("click", () => {
  socket.emit("admin_adjust_capacity", { delta: -1 });
});
document.getElementById("capacity-plus").addEventListener("click", () => {
  socket.emit("admin_adjust_capacity", { delta: 1 });
});
document.getElementById("replace-card").addEventListener("click", () => {
  socket.emit("admin_replace_card", {
    player_id: document.getElementById("replace-player").value,
    category: document.getElementById("replace-category").value,
    mode: document.getElementById("replace-mode").value,
    value: document.getElementById("replace-value").value
  });
});
document.getElementById("set-skill-rank").addEventListener("click", () => {
  socket.emit("admin_set_skill_rank", {
    player_id: document.getElementById("skill-player").value,
    category: document.getElementById("skill-category").value,
    rank: document.getElementById("skill-rank").value
  });
});
document.getElementById("edit-health").addEventListener("click", () => {
  socket.emit("admin_edit_health", {
    player_id: document.getElementById("health-player").value,
    operation: document.getElementById("health-operation").value,
    severity: document.getElementById("health-severity").value,
    value: document.getElementById("health-value").value
  });
});
document.getElementById("toggle-gender").addEventListener("click", () => {
  socket.emit("admin_toggle_gender", {
    player_id: document.getElementById("gender-player").value
  });
});
document.getElementById("swap-cards").addEventListener("click", () => {
  socket.emit("admin_swap_cards", {
    source_id: document.getElementById("swap-source").value,
    target_id: document.getElementById("swap-target").value,
    category: document.getElementById("swap-category").value
  });
});
document.getElementById("add-card-item").addEventListener("click", () => {
  socket.emit("admin_add_card_item", {
    player_id: document.getElementById("item-player").value,
    category: document.getElementById("item-category").value,
    value: document.getElementById("item-value").value
  });
});
document.getElementById("remove-card-item").addEventListener("click", () => {
  socket.emit("admin_remove_card_item", {
    player_id: document.getElementById("item-player").value,
    category: document.getElementById("item-category").value,
    index: document.getElementById("remove-index").value
  });
});
document.getElementById("apply-vote-operation").addEventListener("click", () => {
  socket.emit("admin_vote_modifier", {
    player_id: document.getElementById("vote-player").value,
    operation: document.getElementById("vote-operation").value
  });
});
document.getElementById("edit-bunker").addEventListener("click", () => {
  socket.emit("admin_edit_bunker", {
    kind: document.getElementById("bunker-kind").value,
    operation: document.getElementById("bunker-operation").value,
    index: document.getElementById("bunker-index").value,
    value: document.getElementById("bunker-value").value,
    description: document.getElementById("bunker-description").value
  });
});
document.getElementById("set-host").addEventListener("click", () => {
  socket.emit("admin_set_host", {
    player_id: document.getElementById("new-host").value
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
