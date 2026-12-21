import hashlib
import hmac
import json
import math
import os
import random
import re
import secrets
import smtplib
import sqlite3
import ssl
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from email.message import EmailMessage
from pathlib import Path

from flask import Flask, has_request_context, render_template, request
from flask_socketio import SocketIO, emit, join_room as enter_socket_room, leave_room
from werkzeug.security import check_password_hash, generate_password_hash

from storage import database, initialize


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
MAX_PLAYERS = 15
BIOLOGY_AGE_MIN = 6
BIOLOGY_AGE_MAX = 100
BODY_HEIGHT_MIN = 120
BODY_HEIGHT_MAX = 210
DURATION_YEARS_MIN = 0
DURATION_YEARS_MAX = 5
DURATION_MONTHS_MIN = 0
DURATION_MONTHS_MAX = 11
DURATION_DAYS_MIN = 1
DURATION_DAYS_MAX = 30
EMPTY_DATA_TEXT = "Данные не заполнены (проверьте {filename})"
PACK_FILES = {
    "catastrophes": "catastrophes.json",
    "bunker_features": "bunker_features.json",
    "bunker_items": "bunker_items.json",
    "bunker_food": "bunker_food.json",
    "bunker_problems": "bunker_problems.json",
    "body_build": "body_build.json",
    "professions": "professions.json",
    "health": "health.json",
    "biology": "biology.json",
    "human_traits": "human_traits.json",
    "hobbies": "hobbies.json",
    "phobias": "phobias.json",
    "baggage": "baggage.json",
    "facts": "facts.json",
    "action_cards": "action_cards.json",
    "events": "events.json",
}
PLAYER_CATEGORIES = {
    "biology": ("Биология", "biology"),
    "body_build": ("Телосложение", "body_build"),
    "health": ("Здоровье", "health"),
    "profession": ("Профессия", "professions"),
    "hobby": ("Хобби", "hobbies"),
    "human_trait": ("Человеческая черта", "human_traits"),
    "phobia": ("Фобия", "phobias"),
    "baggage_hands": ("Багаж в руках", "baggage"),
    "baggage_large": ("Крупный инвентарь", "baggage"),
    "fact": ("Факт", "facts"),
}
ACTION_CARD_KEYS = ("action_card_1", "action_card_2")
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ACTION_EFFECT_TYPES = {
    "reroll_open",
    "swap_open",
    "steal_neighbor",
    "infect_neighbor",
    "immunity",
    "force_reveal",
    "double_vote",
    "mute_vote",
    "extra_against",
    "veto",
    "dice_steal",
    "dice_health",
    "circle_shift",
    "bunker_reroll_item",
    "bunker_add_problem",
    "redraw",
    "swap",
    "steal",
}
ACTION_TARGETS = {"single", "self", "neighbor", "even", "odd", "global"}

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config["TEMPLATES_AUTO_RELOAD"] = True


def static_asset_version(filename):
    return (BASE_DIR / "static" / filename).stat().st_mtime_ns


app.jinja_env.globals["static_asset_version"] = static_asset_version
socketio = SocketIO(app, cors_allowed_origins="*")
initialize()

state_lock = threading.RLock()
players = {}
socket_users = {}
socket_identities = {}
guest_sessions = {}
rooms = {}
room_codes = {}
account_rooms = {}
socket_rooms = {}
active_room_context = ContextVar("bunker_active_room", default=None)


def new_game_state():
    return {
        "started": False,
        "world": None,
        "player_order": [],
        "voting": False,
        "eligible_voters": [],
        "votes": {},
        "vote_modifiers": {
            "double_vote": set(),
            "muted": set(),
            "extra_against": [],
            "immune": set(),
            "veto": set(),
        },
        "selected_pack_id": "base",
        "selected_pack_owner": None,
        "selected_pack_name": "Базовый пак",
        "pack_data": None,
        "capacity": 0,
        "configured_capacity": None,
        "occupants": [],
        "active_problems": [],
        "event_log": [],
        "timer": None,
        "timer_version": 0,
        "last_die": None,
    }


game = new_game_state()


@contextmanager
def room_state_context(room_id):
    global game, players
    previous_game, previous_players = game, players
    room = rooms.get(room_id) if room_id else None
    if room_id and room is None:
        raise ValueError("Комната больше не существует.")
    token = active_room_context.set(room_id)
    if room:
        game, players = room["game"], room["players"]
    else:
        game, players = new_game_state(), {}
    try:
        yield room
    finally:
        if room:
            room["game"], room["players"] = game, players
        game, players = previous_game, previous_players
        active_room_context.reset(token)


def current_room_id():
    room_id = active_room_context.get()
    if room_id:
        return room_id
    if has_request_context():
        return socket_rooms.get(request.sid)
    return None


def public_room_list():
    result = []
    for room in rooms.values():
        state = room["game"]
        players_in_room = room["players"]
        host = next(
            (player["nickname"] for player in players_in_room.values() if player["is_host"]),
            "Ведущий не назначен",
        )
        result.append(
            {
                "code": room["code"],
                "host": host,
                "players_count": len(players_in_room),
                "started": state["started"],
                "can_join": not state["started"] and len(players_in_room) < MAX_PLAYERS,
            }
        )
    return sorted(result, key=lambda room: room["code"])


def send_hub_state(sid=None):
    with state_lock:
        payload = {"rooms": public_room_list()}
        if sid:
            socketio.emit("hub_state", payload, to=sid)
            return
        for target_sid in socket_users:
            socketio.emit("hub_state", payload, to=target_sid)


def game_synchronized(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        with state_lock:
            room_id = socket_rooms.get(request.sid)
            if room_id not in rooms:
                room_id = None
            with room_state_context(room_id):
                return handler(*args, **kwargs)

    return wrapped


def hash_secret(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hash_verification_code(code):
    return hash_secret("{}:{}".format(app.config["SECRET_KEY"], code))


def load_json_list(filename):
    path = DATA_DIR / filename
    with path.open("r", encoding="utf-8") as data_file:
        source = data_file.read()
    try:
        value = json.loads(source)
    except json.JSONDecodeError as error:
        raise ValueError("{}: {}".format(filename, error)) from error
    if not isinstance(value, list):
        raise ValueError("{} должен содержать JSON-массив".format(filename))
    return value


def load_base_pack():
    return {key: load_json_list(filename) for key, filename in PACK_FILES.items()}


def validate_pack_data(value):
    if not isinstance(value, dict):
        raise ValueError("Пак должен быть JSON-объектом.")
    if set(value) - set(PACK_FILES):
        raise ValueError("В паке есть неизвестные категории.")
    result = {key: value.get(key, []) for key in PACK_FILES}
    for key, items in result.items():
        if not isinstance(items, list):
            raise ValueError("Категория {} должна быть массивом.".format(key))
        for item in items:
            if isinstance(item, dict) and "min_age" in item:
                min_age = item["min_age"]
                if isinstance(min_age, bool) or not isinstance(min_age, int) or min_age < 0:
                    raise ValueError(
                        "Поле min_age в категории {} должно быть целым числом не меньше 0.".format(
                            key
                        )
                    )

    for card in result["action_cards"]:
        if not isinstance(card, dict):
            continue
        effect = card.get("effect")
        if effect is None:
            continue
        if isinstance(effect, dict):
            effect_type = effect.get("type")
            category = effect.get("category")
            if not isinstance(effect_type, str) or effect_type not in {
                "redraw",
                "swap",
                "steal",
                "force_reveal",
            }:
                raise ValueError(
                    "Тип эффекта старой карты должен быть redraw, swap, steal или force_reveal."
                )
            if not isinstance(category, str) or category not in PLAYER_CATEGORIES:
                raise ValueError("У эффекта указана неизвестная характеристика.")
            continue
        if not isinstance(effect, str) or effect not in ACTION_EFFECT_TYPES:
            raise ValueError(
                "У карты указан неизвестный эффект."
            )
        target = card.get("target")
        if not isinstance(target, str) or target not in ACTION_TARGETS:
            raise ValueError("У эффекта указана неизвестная цель.")
        if "category" not in card:
            raise ValueError("У карты действия должно быть указано поле category.")
        category = card.get("category")
        allowed_categories = set(PLAYER_CATEGORIES) | {
            "choice",
            "random_closed",
            "baggage",
            "bunker_items",
            "bunker_problems",
        }
        if category is not None and (
            not isinstance(category, str) or category not in allowed_categories
        ):
            raise ValueError("У эффекта указана неизвестная характеристика.")

    for event in result["events"]:
        if not isinstance(event, dict):
            continue
        chance = event.get("chance", 0)
        if not isinstance(chance, int) or not 0 <= chance <= 100:
            raise ValueError("Шанс события должен быть целым числом от 0 до 100.")
        if event.get("type", "announcement") not in {"announcement", "occupant"}:
            raise ValueError("Тип события должен быть announcement или occupant.")
    return result


def get_owned_pack(owner_id, pack_id):
    with database() as connection:
        row = connection.execute(
            "SELECT id, name, data_json FROM packs WHERE id = ? AND owner_id = ?",
            (pack_id, owner_id),
        ).fetchone()
    if not row:
        raise ValueError("Пак не найден в вашем аккаунте.")
    try:
        data = json.loads(row["data_json"])
    except json.JSONDecodeError as error:
        raise ValueError(
            "Сохранённый пак «{}»: {}".format(row["name"], error)
        ) from error
    return row["id"], row["name"], validate_pack_data(data)


def get_pack_for_game():
    if game["selected_pack_id"] == "base":
        return "base", "Базовый пак", load_base_pack()
    if not game["selected_pack_owner"]:
        raise ValueError("Не удалось определить владельца выбранного пака.")
    return get_owned_pack(
        game["selected_pack_owner"], game["selected_pack_id"]
    )


def format_random_duration(years, months, extra_days):
    def russian_unit(value, forms):
        if value % 10 == 1 and value % 100 != 11:
            return forms[0]
        if 2 <= value % 10 <= 4 and not 12 <= value % 100 <= 14:
            return forms[1]
        return forms[2]

    parts = []
    if years:
        parts.append("{} {}".format(years, russian_unit(years, ("год", "года", "лет"))))
    if months:
        parts.append("{} {}".format(months, russian_unit(months, ("месяц", "месяца", "месяцев"))))
    if extra_days:
        parts.append("{} {}".format(extra_days, russian_unit(extra_days, ("день", "дня", "дней"))))
    return " ".join(parts) if parts else "0 дней"


def generate_random_duration_fields(prefix):
    return {
        "{}_years".format(prefix): secrets.randbelow(
            DURATION_YEARS_MAX - DURATION_YEARS_MIN + 1
        ) + DURATION_YEARS_MIN,
        "{}_months".format(prefix): secrets.randbelow(
            DURATION_MONTHS_MAX - DURATION_MONTHS_MIN + 1
        ) + DURATION_MONTHS_MIN,
        "{}_extra_days".format(prefix): secrets.randbelow(
            DURATION_DAYS_MAX - DURATION_DAYS_MIN + 1
        ) + DURATION_DAYS_MIN,
    }


def generate_world_card(items, filename, prefix):
    if not items:
        return {
            "value": EMPTY_DATA_TEXT.format(filename=filename),
            "description": "",
        }
    value = dict(secrets.choice(items))
    value.update(generate_random_duration_fields(prefix))
    return card_content(value)


def display_card(value):
    if isinstance(value, dict):
        title = value.get("name") or value.get("title") or value.get("text")
        parts = []
        if title:
            parts.append(str(title))
        if "duration_years" in value or "duration_months" in value or "duration_extra_days" in value:
            duration = format_random_duration(
                int(value.get("duration_years", 0)),
                int(value.get("duration_months", 0)),
                int(value.get("duration_extra_days", DURATION_DAYS_MIN)),
            )
            parts.append("Прожить в бункере: {}".format(duration))
        if "food_years" in value or "food_months" in value or "food_extra_days" in value:
            duration = format_random_duration(
                int(value.get("food_years", 0)),
                int(value.get("food_months", 0)),
                int(value.get("food_extra_days", DURATION_DAYS_MIN)),
            )
            return "{}: {}".format(title or "Запас", duration)
        field_labels = {
            "gender": "Пол",
            "age": "Возраст",
            "experience": "Стаж",
            "features": "Особенности",
            "height_cm": "Рост",
            "severity": "Степень болезни",
            "duration": "Прожить в бункере",
            "duration_days": "Прожить в бункере",
            "duration_years": "Прожить в бункере",
            "duration_months": "Прожить в бункере",
            "duration_extra_days": "Прожить в бункере",
            "food_days": "Запас еды",
            "food_years": "Запас еды",
            "food_months": "Запас еды",
            "food_extra_days": "Запас еды",
        }
        excluded = {
            "name",
            "title",
            "description",
            "effect",
            "target",
            "category",
            "chance",
            "type",
            "seats",
            "size",
            "weight",
            "text",
            "min_age",
            "duration_years",
            "duration_months",
            "duration_extra_days",
            "food_years",
            "food_months",
            "food_extra_days",
        }
        ordered_fields = [
            (index, key, item)
            for index, (key, item) in enumerate(value.items())
            if key not in excluded
        ]
        biology_order = {
            "gender": 0,
            "age": 1,
            "experience": 2,
            "features": 3,
        }
        ordered_fields.sort(
            key=lambda entry: (
                0 if entry[1] in biology_order else 1,
                biology_order.get(entry[1], entry[0]),
            )
        )
        for _, key, item in ordered_fields:
            if key in {"duration", "duration_days", "food_days"} and isinstance(
                item, (int, float)
            ):
                formatted_item = "{} дней".format(item)
            elif key == "height_cm":
                formatted_item = "{} см".format(item)
            else:
                formatted_item = (
                    item
                    if isinstance(item, str)
                    else json.dumps(item, ensure_ascii=False)
                )
            parts.append(
                "{}: {}".format(field_labels.get(key, key), formatted_item)
            )
        return " — ".join(parts) if parts else json.dumps(value, ensure_ascii=False)
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def card_content(value, category=None):
    if category == "biology" and isinstance(value, dict):
        value = dict(value)
        if "age" not in value:
            value["age"] = generate_age()
    if category == "health":
        if isinstance(value, dict):
            value = dict(value)
        else:
            value = {"name": str(value)}
        name = value.get("name") or value.get("title")
        if name and not is_healthy_card_name(name):
            value["severity"] = secrets.choice(HEALTH_SEVERITIES)
    description = value.get("description", "") if isinstance(value, dict) else ""
    return {
        "value": display_card(value),
        "description": str(description) if description else "",
    }


def generate_age():
    return secrets.randbelow(BIOLOGY_AGE_MAX - BIOLOGY_AGE_MIN + 1) + BIOLOGY_AGE_MIN


def generate_height(age):
    if 6 <= age <= 9:
        minimum, maximum = 110, 145
    elif 10 <= age <= 13:
        minimum, maximum = 110, 168
    elif 14 <= age <= 16:
        minimum, maximum = 110, 188
    else:
        minimum, maximum = 110, 212
    return secrets.randbelow(maximum - minimum + 1) + minimum


def generate_body_build(age, items=None):
    value = {}
    eligible_items = filter_cards_by_age(items or [], age)
    if eligible_items:
        raw = secrets.choice(eligible_items)
        if isinstance(raw, dict):
            value = dict(raw)
        elif isinstance(raw, str):
            value = {"name": raw}
    value["height_cm"] = generate_height(age)
    return card_content(value)


PROFESSION_LEVELS = ("Стажёр", "Любитель", "Опытный", "Эксперт", "Мастер")
HOBBY_LEVELS = ("Новичок", "Любитель", "Опытный", "Эксперт", "Гуру")
SKILL_LEVEL_WEIGHTS = (35, 35, 15, 10, 5)
HEALTH_SEVERITIES = ("Лёгкая", "Средняя", "Тяжёлая", "Критическая")


def is_healthy_card_name(name):
    normalized = re.sub(r"\s+", " ", str(name or "").strip().casefold())
    return normalized in {
        "идеальное здоровье",
        "идеально здоров",
        "идеально здорова",
        "идеально здоровы",
        "полностью здоров",
        "полностью здорова",
        "полностью здоровы",
        "здоров",
        "здорова",
        "здоровы",
    }


def generate_skill_level(age, category):
    if category == "profession":
        if age < 14:
            return random.choices(
                ("Стажёр", "Любитель"),
                weights=(60, 40),
                k=1,
            )[0]
        return random.choices(
            PROFESSION_LEVELS,
            weights=SKILL_LEVEL_WEIGHTS,
            k=1,
        )[0]
    return random.choices(
        HOBBY_LEVELS,
        weights=SKILL_LEVEL_WEIGHTS,
        k=1,
    )[0]


def filter_cards_by_age(items, age):
    return [
        item
        for item in items
        if not isinstance(item, dict) or item.get("min_age", 0) <= age
    ]


def player_age(player):
    biology = player["cards"].get("biology")
    match = re.search(r"Возраст:\s*(\d+)", biology["value"]) if biology else None
    return int(match.group(1)) if match else generate_age()


def player_card_content(category, items, age, filename):
    if category == "health" and random.random() < 0.30:
        healthy = next(
            (
                item
                for item in items
                if is_healthy_card_name(
                    item.get("name") or item.get("title") if isinstance(item, dict) else item
                )
            ),
            {"name": "Идеально здоров"},
        )
        return card_content(healthy, category)

    eligible_items = filter_cards_by_age(items, age)
    if not eligible_items:
        return {
            "value": EMPTY_DATA_TEXT.format(filename=filename),
            "description": "",
        }

    if category == "health":
        eligible_items = [
            item
            for item in eligible_items
            if not is_healthy_card_name(
                item.get("name") or item.get("title") if isinstance(item, dict) else item
            )
        ]
        if not eligible_items:
            return {
                "value": EMPTY_DATA_TEXT.format(filename=filename),
                "description": "",
            }

    chosen = secrets.choice(eligible_items)
    if category == "biology":
        raw = dict(chosen) if isinstance(chosen, dict) else {"text": str(chosen)}
        raw["age"] = age
        return card_content(raw, category)

    if category in {"profession", "hobby"}:
        raw = dict(chosen) if isinstance(chosen, dict) else {"name": str(chosen)}
        level = generate_skill_level(age, category)
        name = raw.get("name") or raw.get("title") or raw.get("text") or "Без названия"
        raw["name"] = "{} ({})".format(name, level)
        return card_content(raw, category)

    return card_content(chosen, category)


def draw_player_card(category, player):
    if not isinstance(category, str) or category not in PLAYER_CATEGORIES:
        return None
    age = player_age(player)
    if category == "body_build":
        items = game["pack_data"].get("body_build", [])
        if items and not filter_cards_by_age(items, age):
            return None
        return generate_body_build(age, items)

    source_category = PLAYER_CATEGORIES[category][1]
    items = game["pack_data"].get(source_category, [])
    filename = PACK_FILES[source_category]
    if category == "baggage_hands":
        items = baggage_items(game["pack_data"], "hands")
        filename = "baggage.json (size: hands)"
    elif category == "baggage_large":
        items = baggage_items(game["pack_data"], "large")
        filename = "baggage.json (size: large)"
    if not filter_cards_by_age(items, age):
        return None
    return player_card_content(category, items, age, filename)


def is_player_category(category):
    return isinstance(category, str) and category in PLAYER_CATEGORIES


def stored_card_values(card):
    values = card.get("values")
    if isinstance(values, list):
        return [
            {"value": str(item.get("value", "")), "description": str(item.get("description", ""))}
            for item in values
            if isinstance(item, dict) and item.get("value")
        ]
    if card.get("value") and card["value"] != "Пусто":
        return [{
            "value": str(card["value"]),
            "description": str(card.get("description", "")),
        }]
    return []


def set_card_values(card, values, revealed=True):
    card["values"] = list(values)
    card["value"] = " | ".join(item["value"] for item in values) or "Пусто"
    card["description"] = " | ".join(
        item["description"] for item in values if item.get("description")
    )
    card["is_revealed"] = revealed


def add_card_value(card, value):
    values = stored_card_values(card)
    values.append(value)
    set_card_values(card, values, True)


def remove_card_value(card, index):
    values = stored_card_values(card)
    if index < 0 or index >= len(values):
        return None
    removed = values.pop(index)
    set_card_values(card, values, True)
    return removed


def ordered_live_player_ids():
    return [
        account_id
        for account_id in ordered_account_ids()
        if not players[account_id]["eliminated"]
    ]


def neighboring_player_ids(account_id):
    live_ids = ordered_live_player_ids()
    if account_id not in live_ids or len(live_ids) < 2:
        return []
    index = live_ids.index(account_id)
    return list(dict.fromkeys((
        live_ids[(index - 1) % len(live_ids)],
        live_ids[(index + 1) % len(live_ids)],
    )))


def empty_vote_modifiers():
    return {
        "double_vote": set(),
        "muted": set(),
        "extra_against": [],
        "immune": set(),
        "veto": set(),
    }


def log_game_event(message, description=""):
    game["event_log"].append({"value": message, "description": description})


def select_card(items, filename, category=None):
    if not items:
        return {"value": EMPTY_DATA_TEXT.format(filename=filename), "description": ""}
    return card_content(secrets.choice(items), category)


def select_group(items, filename):
    if not items:
        return [{"value": EMPTY_DATA_TEXT.format(filename=filename), "description": ""}]
    count = min(3, len(items))
    return [
        card_content(item)
        for item in secrets.SystemRandom().sample(items, count)
    ]


def baggage_items(pack, size):
    wanted = {"hands": {"hands", "hand", "in_hands", "руки", "в руках"}}
    wanted["large"] = {
        "large",
        "large_inventory",
        "крупный",
        "крупный инвентарь",
    }
    return [
        item
        for item in pack["baggage"]
        if isinstance(item, dict)
        and str(item.get("size", item.get("kind", ""))).strip().casefold()
        in wanted[size]
    ]


def make_character_card(key, label, content, effect=None):
    card = {
        "key": key,
        "label": label,
        "value": content["value"],
        "description": content["description"],
        "values": [{"value": content["value"], "description": content["description"]}],
        "is_revealed": False,
        "used": False,
        "effect": effect,
    }
    return card


def normalized_action_effect(raw_card):
    effect = raw_card.get("effect")
    if isinstance(effect, dict):
        normalized = dict(effect)
        normalized.setdefault("target", "single")
        return normalized
    if isinstance(effect, str):
        return {
            "type": effect,
            "target": raw_card.get("target", "single"),
            "category": raw_card.get("category"),
        }
    return None


def make_player_cards(pack):
    cards = {}
    age = generate_age()
    for key, (label, category) in PLAYER_CATEGORIES.items():
        if key == "body_build":
            cards[key] = make_character_card(
                key,
                label,
                generate_body_build(age, pack.get("body_build", [])),
            )
            continue
        items = pack[category]
        filename = PACK_FILES[category]
        if key == "baggage_hands":
            items = baggage_items(pack, "hands")
            filename = "baggage.json (size: hands)"
        elif key == "baggage_large":
            items = baggage_items(pack, "large")
            filename = "baggage.json (size: large)"
        value = player_card_content(key, items, age, filename)
        cards[key] = make_character_card(key, label, value)

    deck = pack["action_cards"]
    valid_cards = [
        card
        for card in deck
        if isinstance(card, dict) and normalized_action_effect(card) is not None
    ]
    if len(valid_cards) < len(ACTION_CARD_KEYS):
        valid_cards = [
            card
            for card in load_base_pack()["action_cards"]
            if isinstance(card, dict) and normalized_action_effect(card) is not None
        ]
    if len(valid_cards) < len(ACTION_CARD_KEYS):
        raise ValueError("В базовом паке должно быть минимум две карты действия.")
    selected_cards = secrets.SystemRandom().sample(
        valid_cards, len(ACTION_CARD_KEYS)
    )
    for index, (key, raw_card) in enumerate(
        zip(ACTION_CARD_KEYS, selected_cards), start=1
    ):
        content = card_content(raw_card)
        effect = normalized_action_effect(raw_card)
        cards[key] = {
            "key": key,
            "label": "Карта действия {}".format(index),
            "value": content["value"],
            "description": content["description"],
            "is_revealed": False,
            "used": False,
            "effect": effect,
        }
    return cards


def active_player_ids(connected_only=False):
    return [
        account_id
        for account_id, player in players.items()
        if not player["eliminated"]
        and (not connected_only or player["connected"])
    ]


def public_cards(player):
    return [
        {
            "key": "action_card" if card["key"] in ACTION_CARD_KEYS else card["key"],
            "label": (
                "Карта действия"
                if card["key"] in ACTION_CARD_KEYS and not card["used"]
                else card["label"]
            ),
            "value": card["value"] if card["is_revealed"] else "Скрыто",
            "description": card.get("description", "") if card["is_revealed"] else "",
            "is_revealed": card["is_revealed"],
            "used": card["used"],
            "items": (
                stored_card_values(card)
                if card["key"] in {"baggage_hands", "baggage_large"}
                and card["is_revealed"]
                else []
            ),
        }
        for card in player["cards"].values()
    ]


def remaining_seconds():
    if not game["timer"]:
        return 0
    return max(0, math.ceil(game["timer"]["deadline"] - time.time()))


def occupied_seats():
    return sum(occupant["seats"] for occupant in game["occupants"])


def ordered_account_ids():
    ordered = []
    seen = set()
    for account_id in game["player_order"]:
        if account_id in players and account_id not in seen:
            ordered.append(account_id)
            seen.add(account_id)
    for account_id in players:
        if account_id not in seen:
            ordered.append(account_id)
    return ordered


def broadcast_state():
    room_id = current_room_id()
    if not room_id:
        return
    room = rooms.get(room_id)
    if not room:
        return
    public_state = {
        "room_id": room_id,
        "room_code": room["code"],
        "started": game["started"],
        "world": game["world"],
        "voting": game["voting"],
        "votes_cast": sum(1 for voter in game["votes"] if voter in players),
        "eligible_count": len(game["eligible_voters"]),
        "vote_modifiers": {
            key: sorted(values)
            for key, values in game["vote_modifiers"].items()
        },
        "selected_pack_id": game["selected_pack_id"],
        "selected_pack_name": game["selected_pack_name"],
        "capacity": (
            game["configured_capacity"]
            if game["configured_capacity"] is not None
            else game["capacity"] or capacity_for(len(players))
        ),
        "configured_capacity": game["configured_capacity"],
        "occupied_seats": occupied_seats(),
        "occupants": [
            {key: occupant[key] for key in ("id", "name", "description", "seats")}
            for occupant in game["occupants"]
        ],
        "active_problems": [
            {key: problem[key] for key in ("id", "name", "description")}
            for problem in game["active_problems"]
        ],
        "event_log": list(game["event_log"]),
        "timer_remaining": remaining_seconds(),
        "last_die": game["last_die"],
        "players": [
            {
                "id": account_id,
                "nickname": player["nickname"],
                "is_guest": player["is_guest"],
                "is_host": player["is_host"],
                "eliminated": player["eliminated"],
                "connected": player["connected"],
                "cards": public_cards(player) if game["started"] else [],
            }
            for account_id in ordered_account_ids()
            for player in [players[account_id]]
        ],
    }
    socketio.emit("game_state", public_state, to=room_id)

    for player in players.values():
        for sid in player["sids"]:
            socketio.emit(
                "private_state",
                {
                    "cards": list(player["cards"].values()) if game["started"] else [],
                    "is_host": player["is_host"],
                    "eliminated": player["eliminated"],
                    "my_vote": game["votes"].get(player["account_id"]),
                    "can_vote": (
                        game["voting"]
                        and player["account_id"] in game["eligible_voters"]
                        and player["account_id"] not in game["votes"]
                        and player["account_id"] not in game["vote_modifiers"]["muted"]
                    ),
                },
                to=sid,
            )


def current_player():
    account_id = socket_users.get(request.sid)
    player = players.get(account_id) if account_id else None
    if player:
        return player
    identity = socket_identities.get(request.sid)
    if identity and not identity["is_guest"]:
        return {
            "account_id": account_id,
            "nickname": identity["nickname"],
            "is_guest": False,
            "is_host": False,
            "sid": request.sid,
            "sids": [request.sid],
        }
    return None


def send_error(message):
    emit("game_error", {"message": message})


def require_player():
    player = current_player()
    if not player or not socket_rooms.get(request.sid):
        send_error("Сначала войдите в комнату.")
        return None
    return player


def require_registered_player():
    player = current_player()
    if not player:
        send_error("Сначала войдите в аккаунт.")
        return None
    if player["is_guest"]:
        send_error("Для этой функции нужен зарегистрированный аккаунт.")
        return None
    return player


def require_host():
    player = require_player()
    if not player:
        return None
    if not player["is_host"]:
        send_error("Это действие доступно только ведущему.")
        return None
    return player


def get_account(account_id):
    with database() as connection:
        return connection.execute(
            "SELECT id, email, nickname, profile_description, games_played, games_expelled, "
            "cards_revealed, actions_used, votes_cast FROM accounts WHERE id = ?",
            (account_id,),
        ).fetchone()


def account_payload(account_id):
    account = get_account(account_id)
    if not account:
        return None
    with database() as connection:
        pack_rows = connection.execute(
            "SELECT id, name FROM packs WHERE owner_id = ? ORDER BY name COLLATE NOCASE",
            (account_id,),
        ).fetchall()
    return {
        "id": account["id"],
        "email": account["email"],
        "nickname": account["nickname"],
        "profile_description": account["profile_description"],
        "stats": {
            "games_played": account["games_played"],
            "games_expelled": account["games_expelled"],
            "cards_revealed": account["cards_revealed"],
            "actions_used": account["actions_used"],
            "votes_cast": account["votes_cast"],
        },
        "packs": [{"id": row["id"], "name": row["name"]} for row in pack_rows],
    }


def public_profile_payload(account_id):
    account = account_payload(account_id)
    if not account:
        return None
    return {
        "id": account["id"],
        "nickname": account["nickname"],
        "description": account["profile_description"],
        "stats": account["stats"],
    }


def send_account_data(account_id, sid=None):
    payload = account_payload(account_id)
    if not payload:
        return
    target_sids = [sid] if sid else [
        socket_id
        for socket_id, user_id in socket_users.items()
        if user_id == account_id
    ]
    for target_sid in target_sids:
        socketio.emit("account_data", payload, to=target_sid)


def increment_stat(account_id, column):
    allowed = {
        "games_played",
        "games_expelled",
        "cards_revealed",
        "actions_used",
        "votes_cast",
    }
    if column not in allowed:
        raise ValueError("Unknown statistic")
    player = players.get(account_id)
    if player and player["is_guest"]:
        return
    with database() as connection:
        connection.execute(
            "UPDATE accounts SET {} = {} + 1 WHERE id = ?".format(column, column),
            (account_id,),
        )
    send_account_data(account_id)


def get_base_or_owned_pack(account_id, pack_id):
    if pack_id == "base":
        return "base", "Базовый пак", load_base_pack()
    return get_owned_pack(account_id, pack_id)


def set_player_host(player):
    for existing in players.values():
        existing["is_host"] = False
    player["is_host"] = True


def capacity_for(player_count):
    if player_count <= 7:
        return 3
    if player_count <= 10:
        return 4
    if player_count <= 15:
        return 5
    raise ValueError("В одной партии может быть не более 15 игроков.")


def emit_authenticated(identity, token, sid, is_host=False, room_code=None):
    account = (
        {
            "id": identity["account_id"],
            "email": "",
            "nickname": identity["nickname"],
            "profile_description": "",
            "stats": None,
            "packs": [],
            "is_guest": True,
        }
        if identity["is_guest"]
        else account_payload(identity["account_id"])
    )
    socketio.emit(
        "authenticated",
        {
            "token": token,
            "account": account,
            "is_host": is_host,
            "room_code": room_code,
        },
        to=sid,
    )


def attach_authenticated_socket(identity, token):
    sid = request.sid
    account_id = identity["account_id"]
    socket_users[sid] = account_id
    socket_identities[sid] = identity
    room_id = account_rooms.get(account_id)
    if room_id not in rooms:
        account_rooms.pop(account_id, None)
        room_id = None
    player = None
    if room_id:
        with room_state_context(room_id):
            player = players.get(account_id)
            if player:
                player["sid"] = sid
                player["connected"] = True
                if sid not in player["sids"]:
                    player["sids"].append(sid)
                socket_rooms[sid] = room_id
                enter_socket_room(room_id)
                emit_authenticated(
                    identity, token, sid, player["is_host"], rooms[room_id]["code"]
                )
                socketio.emit(
                    "room_joined",
                    {"code": rooms[room_id]["code"]},
                    to=sid,
                )
                broadcast_state()
            else:
                account_rooms.pop(account_id, None)
                room_id = None
    if not room_id:
        emit_authenticated(identity, token, sid)
    send_hub_state(sid)
    return True


def attach_account(account, token):
    identity = {
        "account_id": account["id"],
        "nickname": account["nickname"],
        "is_guest": False,
    }
    with state_lock:
        return attach_authenticated_socket(identity, token)


def attach_guest(session, token):
    with state_lock:
        identity = {
            "account_id": session["id"],
            "nickname": session["nickname"],
            "is_guest": True,
        }
        return attach_authenticated_socket(identity, token)


def create_room_state(code):
    room_id = uuid.uuid4().hex
    room = {
        "id": room_id,
        "code": code,
        "created_at": time.time(),
        "players": {},
        "game": new_game_state(),
    }
    rooms[room_id] = room
    room_codes[code] = room_id
    return room


def add_identity_to_room(room, identity, sid):
    room_id = room["id"]
    account_id = identity["account_id"]
    with room_state_context(room_id):
        if game["started"]:
            emit("game_error", {"message": "Игра уже началась. Новые игроки не принимаются."})
            return False
        if len(players) >= MAX_PLAYERS:
            emit("game_error", {"message": "Комната заполнена: максимум 15 игроков."})
            return False
        if any(
            player["nickname"].casefold() == identity["nickname"].casefold()
            and player["account_id"] != account_id
            for player in players.values()
        ):
            emit("game_error", {"message": "Это имя уже используется в комнате."})
            return False
        player = {
            "account_id": account_id,
            "nickname": identity["nickname"],
            "is_guest": identity["is_guest"],
            "is_host": not players,
            "eliminated": False,
            "connected": True,
            "sid": sid,
            "sids": [sid],
            "cards": {},
            "extra_cards": {},
        }
        players[account_id] = player
        if player["is_host"]:
            game["selected_pack_id"] = "base"
            game["selected_pack_owner"] = account_id
            game["selected_pack_name"] = "Базовый пак"
        account_rooms[account_id] = room_id
        socket_rooms[sid] = room_id
        enter_socket_room(room_id)
        emit(
            "room_joined",
            {
                "code": room["code"],
                "is_host": player["is_host"],
                "players_count": len(players),
            },
        )
        broadcast_state()
    send_hub_state()
    return True


@socketio.on("create_room")
def create_room_event(_payload=None):
    sid = request.sid
    identity = socket_identities.get(sid)
    if not identity:
        emit("auth_error", {"message": "Сначала войдите в аккаунт или укажите имя."})
        return
    with state_lock:
        current = account_rooms.get(identity["account_id"])
        if current in rooms:
            emit("game_error", {"message": "Сначала выйдите из текущей комнаты."})
            return
        code = secrets.token_hex(3).upper()
        while code in room_codes:
            code = secrets.token_hex(3).upper()
        room = create_room_state(code)
        add_identity_to_room(room, identity, sid)


@socketio.on("join_game_room")
def join_game_room(payload):
    sid = request.sid
    identity = socket_identities.get(sid)
    if not identity:
        emit("auth_error", {"message": "Сначала войдите в аккаунт или укажите имя."})
        return
    if not isinstance(payload, dict):
        emit("game_error", {"message": "Введите код комнаты."})
        return
    code = str(payload.get("code", "")).strip().upper()
    with state_lock:
        current = account_rooms.get(identity["account_id"])
        if current in rooms:
            emit("game_error", {"message": "Сначала выйдите из текущей комнаты."})
            return
        room_id = room_codes.get(code)
        room = rooms.get(room_id)
        if not room:
            emit("game_error", {"message": "Комната с таким кодом не найдена."})
            return
        add_identity_to_room(room, identity, sid)


@socketio.on("leave_game_room")
def leave_game_room(_payload=None):
    sid = request.sid
    account_id = socket_users.get(sid)
    room_id = socket_rooms.get(sid)
    if not account_id or not room_id or room_id not in rooms:
        emit("game_error", {"message": "Вы сейчас не находитесь в комнате."})
        return
    with state_lock:
        room = rooms.get(room_id)
        if not room:
            socket_rooms.pop(sid, None)
            return
        with room_state_context(room_id):
            player = players.pop(account_id, None)
            if player:
                for player_sid in player["sids"]:
                    socket_rooms.pop(player_sid, None)
                    leave_room(room_id, sid=player_sid)
                    socketio.emit("room_left", {}, to=player_sid)
            account_rooms.pop(account_id, None)
            game["votes"].pop(account_id, None)
            game["eligible_voters"] = [
                voter for voter in game["eligible_voters"] if voter != account_id
            ]
            if player and player["is_host"] and players:
                next_host = next(iter(players.values()))
                set_player_host(next_host)
                game["selected_pack_id"] = "base"
                game["selected_pack_owner"] = next_host["account_id"]
                game["selected_pack_name"] = "Базовый пак"
            if not players:
                game["timer_version"] += 1
            else:
                broadcast_state()
        if not room["players"]:
            room_codes.pop(room["code"], None)
            rooms.pop(room_id, None)
        send_hub_state()


@socketio.on("list_rooms")
def list_rooms(_payload=None):
    send_hub_state(request.sid)


def issue_session_token(account_id):
    token = secrets.token_urlsafe(32)
    with database() as connection:
        connection.execute(
            "UPDATE accounts SET session_token_hash = ? WHERE id = ?",
            (hash_secret(token), account_id),
        )
    return token


def send_verification_email(email, code):
    host = os.environ.get("SMTP_HOST", "").strip()
    username = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("SMTP_FROM", username).strip()
    if not host or not sender:
        raise RuntimeError("SMTP_HOST и SMTP_FROM (или SMTP_USER) должны быть заданы.")

    port = int(os.environ.get("SMTP_PORT", "587"))
    use_ssl = os.environ.get("SMTP_USE_SSL", "").casefold() == "true"
    use_tls = os.environ.get("SMTP_USE_TLS", "true").casefold() == "true"
    message = EmailMessage()
    message["Subject"] = "Код подтверждения — Бункер"
    message["From"] = sender
    message["To"] = email
    message.set_content(
        "Ваш код подтверждения: {}\n\nКод действует 10 минут. Если вы не запрашивали его, "
        "просто проигнорируйте это письмо.".format(code)
    )

    context = ssl.create_default_context()
    if use_ssl:
        server = smtplib.SMTP_SSL(host, port, timeout=15, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=15)
    with server:
        if use_tls and not use_ssl:
            server.starttls(context=context)
        if username:
            server.login(username, password)
        server.send_message(message)


def make_verification_code(email, nickname, password_hash):
    code = "{:06d}".format(secrets.randbelow(1_000_000))
    now = time.time()
    with database() as connection:
        previous = connection.execute(
            "SELECT last_sent_at FROM email_verifications WHERE email = ?",
            (email,),
        ).fetchone()
        if previous and now - previous["last_sent_at"] < 60:
            raise ValueError("Подождите минуту перед повторной отправкой кода.")
        connection.execute(
            "INSERT INTO email_verifications "
            "(email, code_hash, expires_at, last_sent_at, attempts, nickname, password_hash) "
            "VALUES (?, ?, ?, ?, 0, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET code_hash = excluded.code_hash, "
            "expires_at = excluded.expires_at, last_sent_at = excluded.last_sent_at, "
            "attempts = 0, nickname = excluded.nickname, password_hash = excluded.password_hash",
            (
                email,
                hash_verification_code(code),
                now + 600,
                now,
                nickname,
                password_hash,
            ),
        )
    return code


def capacity_and_events(pack, player_count, problems=None):
    game["capacity"] = game["configured_capacity"] or capacity_for(player_count)
    game["occupants"] = []
    game["active_problems"] = []
    game["event_log"] = []
    occupant_candidates = []
    for event in pack["events"]:
        if not isinstance(event, dict):
            continue
        chance = event.get("chance", 0)
        if secrets.randbelow(100) >= chance:
            continue
        name = str(event.get("name", "Случайное событие"))
        description = str(event.get("description", ""))
        if event.get("type", "announcement") == "occupant":
            seats = event.get("seats", 1)
            if not isinstance(seats, int) or seats < 1:
                seats = 1
            occupant_candidates.append(
                {"name": name, "description": description, "seats": seats}
            )
        else:
            game["event_log"].append({"value": name, "description": description})
    if occupant_candidates:
        occupant = secrets.choice(occupant_candidates)
        game["occupants"].append(
            {
                "id": uuid.uuid4().hex,
                "name": occupant["name"],
                "description": occupant["description"],
                "seats": occupant["seats"],
            }
        )
        game["event_log"].append(
            {
                "value": occupant["name"],
                "description": occupant["description"],
            }
        )
    problems = problems or []
    if problems:
        for problem in problems:
            problem_id = uuid.uuid4().hex
            problem_name = problem["value"]
            problem_description = problem.get("description", "")
            game["active_problems"].append(
                {
                    "id": problem_id,
                    "name": problem_name,
                    "description": problem_description,
                }
            )
            game["event_log"].append(
                {
                    "value": problem_name,
                    "description": problem_description,
                }
            )
    else:
        game["event_log"].append(
            {
                "value": "Критичных проблем не обнаружено",
                "description": "В бункере всё исправно.",
            }
        )


def finish_voting():
    vote_totals = {}
    for voter_id, target in game["votes"].items():
        if target in players and not players[target]["eliminated"]:
            weight = 2 if voter_id in game["vote_modifiers"]["double_vote"] else 1
            vote_totals[target] = vote_totals.get(target, 0) + weight
    for target in game["vote_modifiers"]["extra_against"]:
        if target in players and not players[target]["eliminated"]:
            vote_totals[target] = vote_totals.get(target, 0) + 1

    result_message = "Голосование завершено: голосов нет."
    if vote_totals:
        highest = max(vote_totals.values())
        winners = [account_id for account_id, total in vote_totals.items() if total == highest]
        if len(winners) == 1:
            expelled_id = winners[0]
            if expelled_id in game["vote_modifiers"]["veto"]:
                result_message = "Изгнание отменено правом вето. Никто не выбыл."
            else:
                expelled = players[expelled_id]
                reveal_player_characteristics(expelled)
                expelled["eliminated"] = True
                increment_stat(expelled["account_id"], "games_expelled")
                result_message = "{} изгнан(а) большинством голосов.".format(
                    expelled["nickname"]
                )
        else:
            result_message = "Голосование завершено вничью. Никто не изгнан."

    game["voting"] = False
    game["eligible_voters"] = []
    game["votes"] = {}
    game["vote_modifiers"] = empty_vote_modifiers()
    broadcast_state()
    socketio.emit("game_message", {"message": result_message}, to=current_room_id())


def reveal_player_characteristics(player):
    cards = player["cards"]
    for category in PLAYER_CATEGORIES:
        card = cards.get(category)
        if card:
            card["is_revealed"] = True


@socketio.on("admin_expel_player")
@game_synchronized
def admin_expel_player(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    target_id = payload.get("player_id")
    target = players.get(target_id) if isinstance(target_id, str) else None
    if not game["started"] or not target or target["eliminated"]:
        send_error("Выберите игрока, который ещё находится в игре.")
        return
    reveal_player_characteristics(target)
    target["eliminated"] = True
    game["votes"].pop(target_id, None)
    game["eligible_voters"] = [
        voter_id for voter_id in game["eligible_voters"] if voter_id != target_id
    ]
    increment_stat(target["account_id"], "games_expelled")
    message = "Ведущий изгнал игрока {}. Все его характеристики раскрыты.".format(
        target["nickname"]
    )
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()
    socketio.emit("game_message", {"message": message}, to=current_room_id())


def timer_task(room_id, version):
    while True:
        with state_lock:
            if room_id not in rooms:
                return
            with room_state_context(room_id):
                if version != game["timer_version"] or not game["timer"]:
                    return
                remaining = remaining_seconds()
                if remaining <= 0:
                    game["timer"] = None
                    broadcast_state()
                    socketio.emit(
                        "game_message",
                        {"message": "Время вышло."},
                        to=room_id,
                    )
                    return
        socketio.emit("timer_tick", {"remaining": remaining}, to=room_id)
        socketio.sleep(1)


@app.get("/")
def index():
    return render_template("index.html")


@socketio.on("guest_login")
@game_synchronized
def guest_login(payload):
    if not isinstance(payload, dict):
        emit("auth_error", {"message": "Введите имя для входа без регистрации."})
        return
    token = str(payload.get("token", "")).strip()
    if token:
        with state_lock:
            session = guest_sessions.get(hash_secret(token))
        if not session:
            emit("auth_error", {"message": "Гостевая сессия истекла. Введите имя ещё раз."})
            return
        if not attach_guest(session, token):
            guest_sessions.pop(hash_secret(token), None)
        return

    nickname = str(payload.get("nickname", "")).strip()
    if not 2 <= len(nickname) <= 24:
        emit("auth_error", {"message": "Имя должно содержать от 2 до 24 символов."})
        return
    with database() as connection:
        registered = connection.execute(
            "SELECT 1 FROM accounts WHERE nickname = ? COLLATE NOCASE",
            (nickname,),
        ).fetchone()
    if registered:
        emit("auth_error", {"message": "Это имя уже зарегистрировано. Войдите в аккаунт."})
        return
    if any(
        player["nickname"].casefold() == nickname.casefold()
        for player in players.values()
    ):
        emit("auth_error", {"message": "Это имя уже используется в игре."})
        return

    token = secrets.token_urlsafe(32)
    session = {"id": "guest_" + uuid.uuid4().hex, "nickname": nickname}
    guest_sessions[hash_secret(token)] = session
    if not attach_guest(session, token):
        guest_sessions.pop(hash_secret(token), None)


@socketio.on("register_request")
def register_request(payload):
    if not isinstance(payload, dict):
        emit("auth_error", {"message": "Проверьте данные регистрации."})
        return
    email = str(payload.get("email", "")).strip().casefold()
    nickname = str(payload.get("nickname", "")).strip()
    password = str(payload.get("password", ""))
    if not EMAIL_PATTERN.fullmatch(email):
        emit("auth_error", {"message": "Введите корректный адрес электронной почты."})
        return
    if not 2 <= len(nickname) <= 24:
        emit("auth_error", {"message": "Никнейм должен содержать от 2 до 24 символов."})
        return
    with state_lock:
        if any(
            player["is_guest"]
            and player["nickname"].casefold() == nickname.casefold()
            for player in players.values()
        ):
            emit("auth_error", {"message": "Этот никнейм сейчас используется гостем."})
            return
    if not 8 <= len(password) <= 128:
        emit("auth_error", {"message": "Пароль должен содержать от 8 до 128 символов."})
        return

    with database() as connection:
        existing = connection.execute(
            "SELECT 1 FROM accounts WHERE email = ? OR nickname = ? COLLATE NOCASE",
            (email, nickname),
        ).fetchone()
    if existing:
        emit("auth_error", {"message": "Такая почта или никнейм уже зарегистрированы."})
        return

    try:
        code = make_verification_code(
            email, nickname, generate_password_hash(password)
        )
    except ValueError as error:
        emit("auth_error", {"message": str(error)})
        return
    try:
        send_verification_email(email, code)
    except (RuntimeError, OSError, smtplib.SMTPException, ValueError) as e:
        print(e)
        with database() as connection:
            connection.execute(
                "DELETE FROM email_verifications WHERE email = ?", (email,)
            )
        emit(
            "auth_error",
            {
                "message": "Не удалось отправить письмо. Проверьте SMTP-настройки сервера."
            },
        )
        return
    emit("verification_sent", {"email": email})


@socketio.on("register_verify")
def register_verify(payload):
    if not isinstance(payload, dict):
        emit("auth_error", {"message": "Введите код из письма."})
        return
    email = str(payload.get("email", "")).strip().casefold()
    code = str(payload.get("code", "")).strip()
    if not EMAIL_PATTERN.fullmatch(email) or not re.fullmatch(r"\d{6}", code):
        emit("auth_error", {"message": "Введите адрес почты и шестизначный код."})
        return

    try:
        with database() as connection:
            pending = connection.execute(
                "SELECT * FROM email_verifications WHERE email = ?", (email,)
            ).fetchone()
            if not pending or pending["expires_at"] < time.time():
                connection.execute(
                    "DELETE FROM email_verifications WHERE email = ?", (email,)
                )
                emit("auth_error", {"message": "Код истёк. Запросите новый."})
                return
            if pending["attempts"] >= 5:
                connection.execute(
                    "DELETE FROM email_verifications WHERE email = ?", (email,)
                )
                emit("auth_error", {"message": "Лимит попыток исчерпан. Запросите новый код."})
                return
            if not hmac.compare_digest(
                pending["code_hash"], hash_verification_code(code)
            ):
                connection.execute(
                    "UPDATE email_verifications SET attempts = attempts + 1 WHERE email = ?",
                    (email,),
                )
                emit("auth_error", {"message": "Неверный код."})
                return
            account_id = uuid.uuid4().hex
            connection.execute(
                "INSERT INTO accounts (id, email, nickname, password_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    account_id,
                    email,
                    pending["nickname"],
                    pending["password_hash"],
                    time.time(),
                ),
            )
            connection.execute(
                "DELETE FROM email_verifications WHERE email = ?", (email,)
            )
    except sqlite3.IntegrityError:
        emit("auth_error", {"message": "Почта или никнейм уже заняты."})
        return

    token = issue_session_token(account_id)
    account = get_account(account_id)
    attach_account(account, token)


@socketio.on("login_request")
def login_request(payload):
    if not isinstance(payload, dict):
        emit("auth_error", {"message": "Введите почту и пароль."})
        return
    email = str(payload.get("email", "")).strip().casefold()
    password = str(payload.get("password", ""))
    with database() as connection:
        account = connection.execute(
            "SELECT * FROM accounts WHERE email = ?", (email,)
        ).fetchone()
    if not account or not check_password_hash(account["password_hash"], password):
        emit("auth_error", {"message": "Неверная почта или пароль."})
        return
    token = issue_session_token(account["id"])
    attach_account(account, token)


@socketio.on("restore_session")
def restore_session(payload):
    token = str(payload.get("token", "")) if isinstance(payload, dict) else ""
    if not token:
        emit("auth_error", {"message": "Сессия не найдена. Войдите в аккаунт."})
        return
    with database() as connection:
        account = connection.execute(
            "SELECT * FROM accounts WHERE session_token_hash = ?",
            (hash_secret(token),),
        ).fetchone()
    if not account:
        emit("auth_error", {"message": "Сессия истекла. Войдите в аккаунт снова."})
        return
    attach_account(account, token)


@socketio.on("logout")
def logout():
    sid = request.sid
    account_id = socket_users.get(sid)
    if not account_id:
        emit("auth_error", {"message": "Сессия уже завершена."})
        return
    identity = socket_identities.get(sid, {})
    if identity.get("is_guest"):
        for token_hash, session in list(guest_sessions.items()):
            if session["id"] == account_id:
                guest_sessions.pop(token_hash, None)
    else:
        with database() as connection:
            connection.execute(
                "UPDATE accounts SET session_token_hash = NULL WHERE id = ?",
                (account_id,),
            )
    all_sids = [
        target_sid
        for target_sid, user_id in socket_users.items()
        if user_id == account_id
    ]
    room_id = socket_rooms.get(sid)
    if room_id:
        leave_game_room()
    for target_sid in all_sids:
        socketio.emit("logged_out", {}, to=target_sid)
        socketio.server.disconnect(target_sid, namespace="/")


@socketio.on("get_profile")
@game_synchronized
def get_profile(payload):
    if not require_registered_player():
        return
    profile_id = payload.get("player_id") if isinstance(payload, dict) else None
    if not isinstance(profile_id, str) or not profile_id:
        send_error("Не удалось определить профиль игрока.")
        return
    profile = public_profile_payload(profile_id)
    if not profile:
        send_error("Профиль не найден.")
        return
    emit("profile_data", profile)


@socketio.on("update_profile")
@game_synchronized
def update_profile(payload):
    player = require_registered_player()
    if not player or not isinstance(payload, dict):
        return
    description = payload.get("description")
    if not isinstance(description, str):
        send_error("Описание профиля должно быть текстом.")
        return
    description = description.strip()
    if len(description) > 500:
        send_error("Описание профиля не должно превышать 500 символов.")
        return
    with database() as connection:
        connection.execute(
            "UPDATE accounts SET profile_description = ? WHERE id = ?",
            (description, player["account_id"]),
        )
    send_account_data(player["account_id"])
    emit("profile_data", public_profile_payload(player["account_id"]))


@socketio.on("create_pack")
@game_synchronized
def create_pack(payload):
    player = require_registered_player()
    if not player or not isinstance(payload, dict):
        return
    name = str(payload.get("name", "")).strip()
    if not 1 <= len(name) <= 50:
        send_error("Название пака должно содержать от 1 до 50 символов.")
        return
    try:
        pack_data = validate_pack_data(payload.get("data"))
    except (ValueError, TypeError) as error:
        send_error(str(error))
        return
    pack_id = uuid.uuid4().hex
    now = time.time()
    try:
        with database() as connection:
            connection.execute(
                "INSERT INTO packs (id, owner_id, name, data_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    pack_id,
                    player["account_id"],
                    name,
                    json.dumps(pack_data, ensure_ascii=False),
                    now,
                    now,
                ),
            )
    except sqlite3.IntegrityError:
        send_error("Пак с таким названием уже существует.")
        return
    if player["is_host"] and not game["started"]:
        game["selected_pack_id"] = pack_id
        game["selected_pack_owner"] = player["account_id"]
        game["selected_pack_name"] = name
    send_account_data(player["account_id"])
    socketio.emit(
        "pack_editor_data",
        {"id": pack_id, "name": name, "data": pack_data},
        to=player["sid"],
    )
    broadcast_state()


@socketio.on("save_pack")
@game_synchronized
def save_pack(payload):
    player = require_registered_player()
    if not player or not isinstance(payload, dict):
        return
    pack_id = str(payload.get("id", ""))
    name = str(payload.get("name", "")).strip()
    if not 1 <= len(name) <= 50:
        send_error("Название пака должно содержать от 1 до 50 символов.")
        return
    try:
        pack_data = validate_pack_data(payload.get("data"))
    except (ValueError, TypeError) as error:
        send_error(str(error))
        return
    try:
        with database() as connection:
            result = connection.execute(
                "UPDATE packs SET name = ?, data_json = ?, updated_at = ? "
                "WHERE id = ? AND owner_id = ?",
                (
                    name,
                    json.dumps(pack_data, ensure_ascii=False),
                    time.time(),
                    pack_id,
                    player["account_id"],
                ),
            )
    except sqlite3.IntegrityError:
        send_error("Пак с таким названием уже существует.")
        return
    if result.rowcount == 0:
        send_error("Пак не найден или принадлежит другому аккаунту.")
        return
    if game["selected_pack_id"] == pack_id:
        game["selected_pack_name"] = name
    send_account_data(player["account_id"])
    socketio.emit(
        "pack_editor_data",
        {"id": pack_id, "name": name, "data": pack_data},
        to=player["sid"],
    )
    broadcast_state()


@socketio.on("delete_pack")
@game_synchronized
def delete_pack(payload):
    player = require_registered_player()
    if not player or not isinstance(payload, dict):
        return
    pack_id = str(payload.get("id", ""))
    with database() as connection:
        result = connection.execute(
            "DELETE FROM packs WHERE id = ? AND owner_id = ?",
            (pack_id, player["account_id"]),
        )
    if result.rowcount == 0:
        send_error("Пак не найден.")
        return
    if game["selected_pack_id"] == pack_id and not game["started"]:
        game["selected_pack_id"] = "base"
        game["selected_pack_owner"] = player["account_id"]
        game["selected_pack_name"] = "Базовый пак"
    send_account_data(player["account_id"])
    emit("pack_editor_data", {"id": "base", "name": "Базовый пак", "data": load_base_pack()})
    broadcast_state()


@socketio.on("select_pack")
@game_synchronized
def select_pack(payload):
    player = require_host()
    if not player or game["started"]:
        if player:
            send_error("Выбрать пак можно только до начала игры.")
        return
    pack_id = str(payload.get("id", "base")) if isinstance(payload, dict) else "base"
    try:
        pack_id, name, pack_data = get_base_or_owned_pack(
            player["account_id"], pack_id
        )
    except (ValueError, OSError, json.JSONDecodeError) as error:
        send_error(str(error))
        return
    game["selected_pack_id"] = pack_id
    game["selected_pack_owner"] = player["account_id"]
    game["selected_pack_name"] = name
    socketio.emit(
        "pack_editor_data",
        {"id": pack_id, "name": name, "data": pack_data},
        to=player["sid"],
    )
    broadcast_state()


@socketio.on("get_pack")
@game_synchronized
def get_pack(payload):
    player = require_player()
    if not player:
        return
    pack_id = str(payload.get("id", "base")) if isinstance(payload, dict) else "base"
    try:
        pack_id, name, pack_data = get_base_or_owned_pack(
            player["account_id"], pack_id
        )
    except (ValueError, OSError, json.JSONDecodeError) as error:
        send_error(str(error))
        return
    emit("pack_editor_data", {"id": pack_id, "name": name, "data": pack_data})


@socketio.on("start_game")
@game_synchronized
def start_game():
    player = require_host()
    if not player:
        return
    with state_lock:
        if game["started"]:
            send_error("Партия уже началась. Сначала сбросьте игру.")
            return
        if len(players) < 2:
            send_error("Для начала игры нужно не менее двух игроков.")
            return
        if len(players) > MAX_PLAYERS:
            send_error("В одной партии может быть не более 15 игроков.")
            return
        try:
            pack_id, pack_name, pack_data = get_pack_for_game()
            capacity_for(len(players))
            world = {
                "catastrophe": generate_world_card(
                    pack_data["catastrophes"],
                    "catastrophes.json",
                    "duration",
                ),
                "features": [
                    select_card(
                        pack_data["bunker_features"],
                        "bunker_features.json",
                    )
                ],
                "items": select_group(pack_data["bunker_items"], "bunker_items.json"),
                "food": generate_world_card(
                    pack_data["bunker_food"],
                    "bunker_food.json",
                    "food",
                ),
                "problems": [
                    card_content(problem)
                    for problem in (
                        secrets.SystemRandom().sample(
                            pack_data["bunker_problems"],
                            random.randint(0, min(3, len(pack_data["bunker_problems"]))),
                        )
                        if pack_data["bunker_problems"]
                        else []
                    )
                ],
            }
            new_cards = {
                account_id: make_player_cards(pack_data)
                for account_id in players
            }
        except (ValueError, OSError, json.JSONDecodeError) as error:
            app.logger.exception("Не удалось начать игру из выбранного пака")
            send_error("Не удалось загрузить пак: {}".format(error))
            return

        game["player_order"] = list(players)
        secrets.SystemRandom().shuffle(game["player_order"])
        game["selected_pack_id"] = pack_id
        game["selected_pack_name"] = pack_name
        game["pack_data"] = pack_data
        game["world"] = world
        game["started"] = True
        game["voting"] = False
        game["eligible_voters"] = []
        game["votes"] = {}
        game["vote_modifiers"] = empty_vote_modifiers()
        game["timer"] = None
        game["timer_version"] += 1
        game["last_die"] = None
        for account_id, player_state in players.items():
            player_state["cards"] = new_cards[account_id]
            player_state["extra_cards"] = {}
            player_state["eliminated"] = False
        capacity_and_events(pack_data, len(players), world["problems"])
        for account_id in players:
            increment_stat(account_id, "games_played")
        broadcast_state()
        socketio.emit(
            "game_message",
            {
                "message": "Игра началась! Мест в бункере: {}.".format(
                    game["capacity"]
                )
            },
            to=current_room_id(),
        )
        for event in game["event_log"]:
            message = (
                event.get("value", "Случайное событие")
                if isinstance(event, dict)
                else event
            )
            socketio.emit("game_message", {"message": message}, to=current_room_id())


@socketio.on("reveal_card")
@game_synchronized
def reveal_card(payload):
    player = require_player()
    if not player or not isinstance(payload, dict):
        return
    card_key = payload.get("key")
    card = player["cards"].get(card_key) if isinstance(card_key, str) else None
    if not game["started"] or not card:
        send_error("Эта карта недоступна.")
        return
    if player["eliminated"]:
        send_error("Изгнанный игрок не может открывать карты.")
        return
    if not card["is_revealed"]:
        card["is_revealed"] = True
        increment_stat(player["account_id"], "cards_revealed")
    broadcast_state()


@socketio.on("use_action_card")
@game_synchronized
def use_action_card(payload):
    player = require_player()
    if not player:
        return
    if not isinstance(payload, dict):
        send_error("Некорректный запрос карты действия.")
        return
    if not game["started"] or player["eliminated"]:
        send_error("Карта действия сейчас недоступна.")
        return
    card_key = payload.get("card_key")
    if not isinstance(card_key, str):
        send_error("Укажите карту действия.")
        return
    card = player["cards"].get(card_key)
    if card_key not in ACTION_CARD_KEYS or not card or not card["effect"]:
        send_error("У этой карты нет доступного эффекта.")
        return
    if card["used"]:
        send_error("Эта карта действия уже использована.")
        return
    effect = card["effect"]
    effect_type = effect.get("type")
    target_mode = effect.get("target", "single")
    raw_category = effect.get("category")
    category = payload.get("category") if raw_category == "choice" else raw_category
    target_id = (
        player["account_id"]
        if target_mode == "self"
        else payload.get("target_id")
    )
    target = players.get(target_id) if isinstance(target_id, str) else None
    result = ""
    finish_after_action = False

    def require_target(neighbors_only=False):
        if not isinstance(target_id, str) or not target or target["eliminated"]:
            send_error("Выберите игрока, который еще в игре.")
            return False
        if neighbors_only and target_id not in neighboring_player_ids(player["account_id"]):
            send_error("Можно выбрать только живого соседа сверху или снизу.")
            return False
        return True

    def require_open_card(target_player, category_key):
        target_character = target_player["cards"].get(category_key)
        if not target_character or not target_character["is_revealed"]:
            if target_player["account_id"] == player["account_id"]:
                send_error("Нельзя применить: ваша характеристика ещё не открыта.")
            else:
                send_error(
                    "Нельзя применить: у выбранного игрока эта характеристика ещё не открыта."
                )
            return None
        return target_character

    def draw_for(target_player, category_key):
        content = draw_player_card(category_key, target_player)
        if content is None:
            send_error("Нет подходящих карточек для этой характеристики и возраста.")
        return content

    def apply_reroll(target_player, category_key):
        target_character = require_open_card(target_player, category_key)
        if not target_character:
            return None
        content = draw_for(target_player, category_key)
        if content is None:
            return None
        set_card_values(
            target_character,
            [{"value": content["value"], "description": content["description"]}],
            True,
        )
        return content["value"]

    def apply_force_reveal(target_player, category_key):
        target_character = target_player["cards"].get(category_key)
        if not target_character:
            return False
        if target_character["is_revealed"]:
            return False
        target_character["is_revealed"] = True
        increment_stat(target_player["account_id"], "cards_revealed")
        return True

    def complete_action(message):
        card["used"] = True
        card["is_revealed"] = True
        increment_stat(player["account_id"], "actions_used")
        log_game_event(
            "{} использовал «{}»: {}".format(player["nickname"], card["value"], message)
        )
        broadcast_state()
        socketio.emit("game_message", {"message": message}, to=current_room_id())

    def reject_no_targets():
        send_error("Карта не применена: подходящих целей не найдено.")

    if effect_type in {"reroll_open", "redraw"}:
        if not is_player_category(category):
            send_error("Выберите категорию для переброса.")
            return
        if target_mode in {"even", "odd"}:
            matching_ids = [
                account_id
                for position, account_id in enumerate(ordered_live_player_ids(), start=1)
                if (position % 2 == 0) == (target_mode == "even")
                and players[account_id]["cards"][category]["is_revealed"]
            ]
            replacements = []
            for account_id in matching_ids:
                content = draw_player_card(category, players[account_id])
                if content:
                    replacements.append((account_id, content))
            for account_id, content in replacements:
                set_card_values(
                    players[account_id]["cards"][category],
                    [{"value": content["value"], "description": content["description"]}],
                    True,
                )
            if not replacements:
                reject_no_targets()
                return
            result = "Новые значения: {}.".format(
                "; ".join(
                    "{} — {}".format(players[account_id]["nickname"], content["value"])
                    for account_id, content in replacements
                )
            )
        else:
            if not require_target():
                return
            replaced_value = apply_reroll(target, category)
            if replaced_value is None:
                return
            result = "У игрока {} характеристика «{}» заменена на «{}».".format(
                target["nickname"],
                PLAYER_CATEGORIES[category][0],
                replaced_value,
            )
    elif effect_type in {"swap_open", "swap"}:
        if not is_player_category(category):
            send_error("Выберите характеристику для обмена.")
            return
        if not require_target():
            return
        if target_id == player["account_id"]:
            send_error("Для обмена выберите другого игрока.")
            return
        own_card = require_open_card(player, category)
        target_card = require_open_card(target, category)
        if not own_card or not target_card:
            return
        for key in ("value", "description", "values"):
            own_card[key], target_card[key] = target_card.get(key), own_card.get(key)
        own_card["is_revealed"] = True
        target_card["is_revealed"] = True
        result = "{} обменялся характеристикой «{}» с {}: теперь у него «{}», у цели «{}».".format(
            player["nickname"],
            PLAYER_CATEGORIES[category][0],
            target["nickname"],
            own_card["value"],
            target_card["value"],
        )
    elif effect_type in {"steal_neighbor", "steal"}:
        if effect_type == "steal_neighbor":
            if not require_target(neighbors_only=True):
                return
            category = payload.get("category")
            item_index = payload.get("item_index")
            if not isinstance(category, str) or category not in {
                "baggage_hands",
                "baggage_large",
            }:
                send_error("Выберите вскрытый предмет соседа.")
                return
            target_card = require_open_card(target, category)
            if not target_card:
                return
            if isinstance(item_index, bool) or not isinstance(item_index, int):
                send_error("Выберите предмет для кражи.")
                return
            stolen_value = remove_card_value(target_card, item_index)
            if not stolen_value:
                send_error("Выбранный предмет больше недоступен.")
                return
            add_card_value(player["cards"][category], stolen_value)
            result = "{} украл «{}» у соседа {}.".format(
                player["nickname"], stolen_value["value"], target["nickname"]
            )
        else:
            if not is_player_category(category):
                send_error("Не удалось определить характеристику для кражи.")
                return
            if not require_target():
                return
            if target_id == player["account_id"]:
                send_error("Для кражи выберите другого игрока.")
                return
            target_card = require_open_card(target, category)
            if not target_card:
                return
            stolen_values = stored_card_values(target_card)
            if not stolen_values:
                send_error("У выбранного игрока нечего красть.")
                return
            for stolen_value in stolen_values:
                add_card_value(player["cards"][category], stolen_value)
            set_card_values(target_card, [], True)
            result = "{} украл вскрытую характеристику «{}» у {}.".format(
                player["nickname"], PLAYER_CATEGORIES[category][0], target["nickname"]
            )
    elif effect_type == "infect_neighbor":
        if not require_target(neighbors_only=True):
            return
        health_card = target["cards"]["health"]
        illness = draw_for(target, "health")
        if illness is None:
            return
        revealed = health_card["is_revealed"]
        values = stored_card_values(health_card)
        values.append({"value": illness["value"], "description": illness["description"]})
        set_card_values(health_card, values, revealed)
        result = "{} получил дополнительную болезнь от соседа {}{}.".format(
            target["nickname"],
            player["nickname"],
            ": {}".format(illness["value"]) if revealed else "",
        )
    elif effect_type == "force_reveal":
        if target_mode in {"even", "odd"}:
            if not is_player_category(category):
                send_error("Не удалось определить характеристику для раскрытия.")
                return
            revealed_ids = []
            for position, account_id in enumerate(ordered_live_player_ids(), start=1):
                if (position % 2 == 0) == (target_mode == "even"):
                    if apply_force_reveal(players[account_id], category):
                        revealed_ids.append(account_id)
            if not revealed_ids:
                reject_no_targets()
                return
            result = "Вскрыты карты «{}»: {}.".format(
                PLAYER_CATEGORIES[category][0],
                "; ".join(
                    "{} — {}".format(
                        players[account_id]["nickname"],
                        players[account_id]["cards"][category]["value"],
                    )
                    for account_id in revealed_ids
                ),
            )
        else:
            if not require_target():
                return
            if raw_category == "random_closed":
                closed_categories = [
                    key
                    for key in PLAYER_CATEGORIES
                    if not target["cards"][key]["is_revealed"]
                ]
                if not closed_categories:
                    send_error("У выбранного игрока нет закрытых характеристик.")
                    return
                category = secrets.choice(closed_categories)
            if not is_player_category(category):
                send_error("Не удалось определить характеристику для раскрытия.")
                return
            if not apply_force_reveal(target, category):
                send_error("Эта характеристика уже открыта.")
                return
            result = "{} принудительно вскрыл характеристику «{}» игрока {}: {}.".format(
                player["nickname"],
                PLAYER_CATEGORIES[category][0],
                target["nickname"],
                target["cards"][category]["value"],
            )
    elif effect_type == "immunity":
        if not game["voting"]:
            send_error("Эта карта действует только во время текущего голосования.")
            return
        if not require_target(neighbors_only=True):
            return
        game["vote_modifiers"]["immune"].add(target_id)
        game["votes"] = {
            voter_id: voted_target
            for voter_id, voted_target in game["votes"].items()
            if voted_target != target_id
        }
        result = "Против {} нельзя голосовать до конца раунда.".format(target["nickname"])
    elif effect_type in {"double_vote", "mute_vote", "extra_against", "veto"}:
        if not game["voting"]:
            send_error("Эта карта действует только во время текущего голосования.")
            return
        if effect_type == "double_vote":
            game["vote_modifiers"]["double_vote"].add(player["account_id"])
            result = "Голос игрока {} будет считаться за два.".format(player["nickname"])
        else:
            if not require_target():
                return
            if effect_type == "mute_vote":
                if target_id not in game["eligible_voters"]:
                    send_error("Этот игрок не может голосовать в текущем раунде.")
                    return
                game["vote_modifiers"]["muted"].add(target_id)
                game["eligible_voters"].remove(target_id)
                game["votes"].pop(target_id, None)
                result = "{} лишён права голоса в этом раунде.".format(target["nickname"])
                finish_after_action = all(
                    voter_id in game["votes"] for voter_id in game["eligible_voters"]
                )
            elif effect_type == "extra_against":
                game["vote_modifiers"]["extra_against"].append(target_id)
                result = "{} получает дополнительный голос против себя.".format(
                    target["nickname"]
                )
            else:
                game["vote_modifiers"]["veto"].add(target_id)
                result = "Изгнание игрока {} будет отменено.".format(target["nickname"])
    elif effect_type == "dice_steal":
        if not require_target():
            return
        if target_id == player["account_id"]:
            send_error("Выберите другого игрока.")
            return
        category = payload.get("category")
        item_index = payload.get("item_index")
        bet = payload.get("bet")
        if (
            not isinstance(category, str)
            or category not in {"baggage_hands", "baggage_large"}
            or not isinstance(bet, str)
            or bet not in {"even", "odd"}
        ):
            send_error("Выберите предмет и ставку: чёт или нечёт.")
            return
        target_card = require_open_card(target, category)
        if not target_card:
            return
        if isinstance(item_index, bool) or not isinstance(item_index, int):
            send_error("Выберите предмет цели.")
            return
        target_values = stored_card_values(target_card)
        if item_index < 0 or item_index >= len(target_values):
            send_error("Выбранный предмет больше недоступен.")
            return
        roll = random.randint(1, 6)
        rolled_parity = "even" if roll % 2 == 0 else "odd"
        if rolled_parity == bet:
            stolen_value = remove_card_value(target_card, item_index)
            add_card_value(player["cards"][category], stolen_value)
            result = "На кубике {}: ставка сыграла, {} забрал «{}» у {}.".format(
                roll, player["nickname"], stolen_value["value"], target["nickname"]
            )
        else:
            own_items = []
            for own_category in ("baggage_hands", "baggage_large"):
                own_card = player["cards"][own_category]
                if own_card["is_revealed"]:
                    own_items.extend(
                        (own_category, index, value)
                        for index, value in enumerate(stored_card_values(own_card))
                    )
            if own_items:
                give_category, give_index, _ = secrets.choice(own_items)
                given_item = remove_card_value(player["cards"][give_category], give_index)
                add_card_value(target["cards"][give_category], given_item)
                result = "На кубике {}: ставка не сыграла, {} отдал «{}» игроку {}.".format(
                    roll, player["nickname"], given_item["value"], target["nickname"]
                )
            else:
                reject_no_targets()
                return
    elif effect_type == "dice_health":
        health_card = player["cards"]["health"]
        illness = draw_for(player, "health")
        if illness is None:
            return
        roll = random.randint(1, 6)
        if roll >= 4:
            content = {"value": "Абсолютно здоров", "description": ""}
            set_card_values(
                health_card,
                [{"value": content["value"], "description": content["description"]}],
                health_card["is_revealed"],
            )
            result = "На кубике {}: {} полностью излечился.".format(roll, player["nickname"])
        else:
            values = stored_card_values(health_card)
            values.append({"value": illness["value"], "description": illness["description"]})
            set_card_values(health_card, values, health_card["is_revealed"])
            result = "На кубике {}: {} получил дополнительную болезнь{}.".format(
                roll,
                player["nickname"],
                ": {}".format(illness["value"]) if health_card["is_revealed"] else "",
            )
    elif effect_type == "circle_shift":
        if not is_player_category(category):
            send_error("Выберите категорию для сдвига.")
            return
        participants = [
            account_id
            for account_id in ordered_live_player_ids()
            if players[account_id]["cards"][category]["is_revealed"]
        ]
        if len(participants) < 2:
            send_error("Для сдвига нужны хотя бы две вскрытые карты этой категории.")
            return
        snapshots = {
            account_id: {
                key: players[account_id]["cards"][category].get(key)
                for key in ("value", "description", "values")
            }
            for account_id in participants
        }
        for index, account_id in enumerate(participants):
            recipient_id = participants[(index + 1) % len(participants)]
            recipient_card = players[recipient_id]["cards"][category]
            for key, value in snapshots[account_id].items():
                recipient_card[key] = value
            recipient_card["is_revealed"] = True
        result = "Вскрытые карты «{}» сдвинуты по кругу между игроками: {}.".format(
            PLAYER_CATEGORIES[category][0],
            ", ".join(players[account_id]["nickname"] for account_id in participants),
        )
    elif effect_type == "bunker_reroll_item":
        items = game["world"]["items"] if game["world"] else []
        source_items = game["pack_data"]["bunker_items"]
        if not items or not source_items:
            send_error("В бункере нет предметов для замены.")
            return
        item_index = random.randrange(len(items))
        old_item = items[item_index]["value"]
        new_item = card_content(secrets.choice(source_items))
        items[item_index] = new_item
        result = "Предмет «{}» заменён на «{}».".format(
            old_item, new_item["value"]
        )
    elif effect_type == "bunker_add_problem":
        problems = game["pack_data"]["bunker_problems"]
        if not problems:
            send_error("В выбранном паке нет проблем бункера.")
            return
        content = card_content(secrets.choice(problems))
        game["active_problems"].append(
            {
                "id": uuid.uuid4().hex,
                "name": content["value"],
                "description": content["description"],
            }
        )
        result = "В бункере появилась новая проблема: «{}».".format(content["value"])
    else:
        send_error("Неизвестный эффект карты.")
        return

    complete_action(result)
    if finish_after_action and game["voting"]:
        finish_voting()


@socketio.on("start_voting")
@game_synchronized
def start_voting():
    if not require_host():
        return
    if not game["started"] or game["voting"]:
        send_error("Нельзя начать голосование в текущем состоянии игры.")
        return
    game["eligible_voters"] = active_player_ids(connected_only=True)
    if len(game["eligible_voters"]) < 2:
        send_error("Для голосования нужно не менее двух игроков онлайн.")
        game["eligible_voters"] = []
        return
    game["votes"] = {}
    game["vote_modifiers"] = empty_vote_modifiers()
    game["voting"] = True
    broadcast_state()


@socketio.on("vote")
@game_synchronized
def vote(payload):
    player = require_player()
    if not player or not isinstance(payload, dict):
        return
    voter_id = player["account_id"]
    target_id = payload.get("target_id")
    if not game["voting"] or voter_id not in game["eligible_voters"]:
        send_error("Сейчас вы не можете голосовать.")
        return
    if voter_id in game["votes"]:
        send_error("Вы уже проголосовали.")
        return
    if (
        not isinstance(target_id, str)
        or target_id == voter_id
        or target_id not in players
        or players[target_id]["eliminated"]
    ):
        send_error("Выберите другого игрока, который еще в игре.")
        return
    if target_id in game["vote_modifiers"]["immune"]:
        send_error("Против этого игрока нельзя голосовать в текущем раунде.")
        return
    game["votes"][voter_id] = target_id
    increment_stat(voter_id, "votes_cast")
    if all(account_id in game["votes"] for account_id in game["eligible_voters"]):
        finish_voting()
    else:
        broadcast_state()


@socketio.on("finish_voting")
@game_synchronized
def finish_voting_event():
    if not require_host():
        return
    if not game["voting"]:
        send_error("Голосование сейчас не идет.")
        return
    finish_voting()


@socketio.on("reset_game")
@game_synchronized
def reset_game():
    if not require_host():
        return
    with state_lock:
        game.update(
            {
                "started": False,
                "world": None,
                "player_order": [],
                "voting": False,
                "eligible_voters": [],
                "votes": {},
                "vote_modifiers": empty_vote_modifiers(),
                "selected_pack_id": "base",
                "selected_pack_owner": None,
                "selected_pack_name": "Базовый пак",
                "pack_data": None,
                "capacity": 0,
                "configured_capacity": None,
                "occupants": [],
                "event_log": [],
                "timer": None,
                "last_die": None,
            }
        )
        game["timer_version"] += 1
        for account_id, player in list(players.items()):
            if not player["connected"]:
                players.pop(account_id, None)
                continue
            player["cards"] = {}
            player["extra_cards"] = {}
            player["eliminated"] = False
        if not any(player["is_host"] for player in players.values()):
            next_player = next(iter(players.values()), None)
            if next_player:
                set_player_host(next_player)
        current_host = next(
            (player for player in players.values() if player["is_host"]), None
        )
        if current_host:
            game["selected_pack_owner"] = current_host["account_id"]
        broadcast_state()
        socketio.emit("game_message", {"message": "Партия сброшена."}, to=current_room_id())


@socketio.on("admin_start_timer")
@game_synchronized
def admin_start_timer(payload):
    if not require_host():
        return
    try:
        seconds = int(payload.get("seconds")) if isinstance(payload, dict) else 0
    except (TypeError, ValueError):
        seconds = 0
    if not 1 <= seconds <= 86400:
        send_error("Таймер должен быть от 1 до 86400 секунд.")
        return
    with state_lock:
        game["timer_version"] += 1
        version = game["timer_version"]
        game["timer"] = {"deadline": time.time() + seconds}
        broadcast_state()
        socketio.start_background_task(timer_task, current_room_id(), version)


@socketio.on("admin_stop_timer")
@game_synchronized
def admin_stop_timer():
    if not require_host():
        return
    with state_lock:
        game["timer_version"] += 1
        game["timer"] = None
        broadcast_state()


@socketio.on("admin_roll_dice")
@game_synchronized
def admin_roll_dice(payload):
    if not require_host():
        return
    sides = payload.get("sides") if isinstance(payload, dict) else None
    if sides not in (6, 20):
        send_error("Доступны кубики D6 и D20.")
        return
    game["last_die"] = {
        "sides": sides,
        "result": secrets.randbelow(sides) + 1,
        "nickname": current_player()["nickname"],
    }
    game["event_log"].append(
        {
            "value": "{} бросил D{}: {}.".format(
                game["last_die"]["nickname"], sides, game["last_die"]["result"]
            ),
            "description": "",
        }
    )
    broadcast_state()


@socketio.on("admin_change_card")
@game_synchronized
def admin_change_card(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    target_id = payload.get("player_id")
    category = payload.get("category")
    mode = payload.get("mode", "random")
    manual_value = str(payload.get("manual_value", "")).strip()
    target = players.get(target_id) if isinstance(target_id, str) else None
    if (
        not game["started"]
        or not target
        or not isinstance(category, str)
        or category not in PLAYER_CATEGORIES
    ):
        send_error("Выберите игрока и существующую характеристику.")
        return
    card = target["cards"].get(category)
    if not card:
        send_error("Эта характеристика недоступна.")
        return
    if mode == "manual":
        if not manual_value:
            send_error("Введите текст вручную.")
            return
        content = {"value": manual_value, "description": ""}
    else:
        age = player_age(target)
        if category == "body_build":
            source_items = game["pack_data"].get("body_build", [])
            items = filter_cards_by_age(source_items, age)
            if source_items and not items:
                send_error("Нет подходящих карточек для возраста этого игрока.")
                return
            content = generate_body_build(age, items)
        else:
            source = PLAYER_CATEGORIES[category][1]
            items = game["pack_data"][source]
            if category == "baggage_hands":
                items = baggage_items(game["pack_data"], "hands")
            elif category == "baggage_large":
                items = baggage_items(game["pack_data"], "large")
            if not filter_cards_by_age(items, age):
                send_error("Нет подходящих карточек для возраста этого игрока.")
                return
            content = player_card_content(category, items, age, PACK_FILES[source])

    values = card.get("values")
    if not isinstance(values, list):
        values = [{"value": card["value"], "description": card.get("description", "")}]
    values.append({"value": content["value"], "description": content["description"]})
    card["values"] = values
    card["value"] = " | ".join(str(item["value"]) for item in values)
    card["description"] = " | ".join(
        str(item["description"]) for item in values if item.get("description")
    )
    card["is_revealed"] = True
    broadcast_state()
    socketio.emit(
        "game_message",
        {
            "message": "Ведущий добавил элемент к характеристике «{}» игрока {}.".format(
                card["label"], target["nickname"]
            )
        },
        to=current_room_id(),
    )


@socketio.on("admin_replace_card")
@game_synchronized
def admin_replace_card(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    target = players.get(payload.get("player_id"))
    category = payload.get("category")
    mode = payload.get("mode", "random")
    if not game["started"] or not target or not is_player_category(category):
        send_error("Выберите игрока и существующую характеристику.")
        return
    card = target["cards"].get(category)
    if not card:
        send_error("Эта характеристика недоступна.")
        return
    if mode == "manual":
        value = str(payload.get("value", "")).strip()
        if not value:
            send_error("Введите значение характеристики.")
            return
        content = (
            card_content({"name": value}, category)
            if category == "health"
            else {"value": value, "description": ""}
        )
    else:
        content = draw_player_card(category, target)
        if not content:
            send_error("Для этой категории нет подходящих карточек в паке.")
            return
    set_card_values(
        card,
        [{"value": content["value"], "description": content["description"]}],
        True,
    )
    message = "Ведущий заменил характеристику «{}» игрока {}.".format(
        card["label"], target["nickname"]
    )
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()


@socketio.on("admin_set_skill_rank")
@game_synchronized
def admin_set_skill_rank(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    target_id = payload.get("player_id")
    target = players.get(target_id) if isinstance(target_id, str) else None
    category = payload.get("category")
    levels = PROFESSION_LEVELS if category == "profession" else HOBBY_LEVELS
    try:
        rank_index = int(payload.get("rank"))
    except (TypeError, ValueError):
        rank_index = -1
    if (
        not game["started"]
        or not target
        or not isinstance(category, str)
        or category not in {"profession", "hobby"}
        or not 0 <= rank_index < len(levels)
    ):
        send_error("Выберите игрока и допустимый ранг профессии или хобби.")
        return
    card = target["cards"].get(category)
    if not card:
        send_error("Эта характеристика недоступна.")
        return
    values = stored_card_values(card)
    if not values:
        send_error("Нельзя изменить ранг у пустой характеристики.")
        return
    for item in values:
        name = re.sub(r"\s*\([^()]*\)\s*$", "", item["value"]).strip()
        item["value"] = "{} ({})".format(name, levels[rank_index])
    set_card_values(card, values, True)
    message = "Ведущий изменил ранг «{}» игрока {} на «{}».".format(
        card["label"], target["nickname"], levels[rank_index]
    )
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()


@socketio.on("admin_edit_health")
@game_synchronized
def admin_edit_health(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    target_id = payload.get("player_id")
    target = players.get(target_id) if isinstance(target_id, str) else None
    operation = payload.get("operation")
    if not game["started"] or not target:
        send_error("Выберите игрока в начатой партии.")
        return
    card = target["cards"].get("health")
    if not card:
        send_error("У игрока недоступна характеристика здоровья.")
        return
    if operation == "cure":
        healthy = next(
            (
                item
                for item in game["pack_data"].get("health", [])
                if isinstance(item, dict)
                and is_healthy_card_name(item.get("name") or item.get("title"))
            ),
            {"name": "Идеально здоров"},
        )
        content = card_content(healthy, "health")
    elif operation == "random":
        content = draw_player_card("health", target)
        if not content:
            send_error("В выбранном паке нет карточек здоровья.")
            return
    elif operation == "severity":
        severity = str(payload.get("severity", ""))
        if severity not in HEALTH_SEVERITIES:
            send_error("Выберите допустимую степень болезни.")
            return
        illness = re.sub(
            r"\s*[—-]\s*Степень болезни:.*$",
            "",
            card["value"],
        ).strip()
        if not illness or is_healthy_card_name(illness):
            send_error("У здорового игрока нет болезни, степень которой можно изменить.")
            return
        content = {
            "value": "{} — Степень болезни: {}".format(illness, severity),
            "description": card.get("description", ""),
        }
    elif operation == "manual":
        illness = str(payload.get("value", "")).strip()
        if not illness:
            send_error("Введите название болезни.")
            return
        severity = str(payload.get("severity", ""))
        if severity not in HEALTH_SEVERITIES:
            send_error("Выберите допустимую степень болезни.")
            return
        content = {
            "value": "{} — Степень болезни: {}".format(illness, severity),
            "description": "",
        }
    else:
        send_error("Неизвестное действие с характеристикой здоровья.")
        return
    set_card_values(
        card,
        [{"value": content["value"], "description": content["description"]}],
        True,
    )
    message = (
        "Ведущий обновил здоровье игрока {}: {}.".format(
            target["nickname"], content["value"]
        )
    )
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()


@socketio.on("admin_toggle_gender")
@game_synchronized
def admin_toggle_gender(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    target_id = payload.get("player_id")
    target = players.get(target_id) if isinstance(target_id, str) else None
    card = target["cards"].get("biology") if target else None
    if not game["started"] or not card:
        send_error("Выберите игрока в начатой партии.")
        return
    value = card["value"]
    match = re.search(r"Пол:\s*(Мужчина|Женщина)", value)
    if not match:
        send_error("В биологической карте не удалось определить пол.")
        return
    gender = "Женщина" if match.group(1) == "Мужчина" else "Мужчина"
    updated = value[:match.start(1)] + gender + value[match.end(1):]
    set_card_values(
        card,
        [{"value": updated, "description": card.get("description", "")}],
        True,
    )
    message = "Ведущий изменил пол игрока {} на {}.".format(target["nickname"], gender)
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()


@socketio.on("admin_swap_cards")
@game_synchronized
def admin_swap_cards(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    source_id, target_id = payload.get("source_id"), payload.get("target_id")
    first = players.get(source_id) if isinstance(source_id, str) else None
    second = players.get(target_id) if isinstance(target_id, str) else None
    category = payload.get("category")
    if (
        not game["started"]
        or not first
        or not second
        or first is second
        or not is_player_category(category)
    ):
        send_error("Выберите двух разных игроков и категорию.")
        return
    first_card, second_card = first["cards"].get(category), second["cards"].get(category)
    if not first_card or not second_card:
        send_error("У одного из игроков характеристика недоступна.")
        return
    first_values, second_values = stored_card_values(first_card), stored_card_values(second_card)
    set_card_values(first_card, second_values, True)
    set_card_values(second_card, first_values, True)
    message = "Ведущий обменял характеристику «{}» между {} и {}.".format(
        PLAYER_CATEGORIES[category][0], first["nickname"], second["nickname"]
    )
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()


@socketio.on("admin_add_card_item")
@game_synchronized
def admin_add_card_item(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    target_id = payload.get("player_id")
    target = players.get(target_id) if isinstance(target_id, str) else None
    category = payload.get("category")
    value = str(payload.get("value", "")).strip()
    if not game["started"] or not target or not is_player_category(category) or not value:
        send_error("Выберите игрока, категорию и введите значение.")
        return
    card = target["cards"].get(category)
    if not card:
        send_error("Эта характеристика недоступна.")
        return
    if category == "health":
        content = card_content({"name": value}, category)
        value = content["value"]
        description = content["description"]
    else:
        description = ""
    add_card_value(card, {"value": value, "description": description})
    message = "Ведущий добавил «{}» к характеристике «{}» игрока {}.".format(
        value, card["label"], target["nickname"]
    )
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()


@socketio.on("admin_remove_card_item")
@game_synchronized
def admin_remove_card_item(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    target_id = payload.get("player_id")
    target = players.get(target_id) if isinstance(target_id, str) else None
    category = payload.get("category")
    if not game["started"] or not target or not is_player_category(category):
        send_error("Выберите игрока и категорию.")
        return
    card = target["cards"].get(category)
    if not card:
        send_error("Эта характеристика недоступна.")
        return
    try:
        index = int(payload.get("index", 0))
    except (TypeError, ValueError):
        index = -1
    removed = remove_card_value(card, index)
    if not removed:
        send_error("По этому индексу нет элемента для удаления.")
        return
    message = "Ведущий удалил «{}» из характеристики «{}» игрока {}.".format(
        removed["value"], card["label"], target["nickname"]
    )
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()


@socketio.on("admin_vote_modifier")
@game_synchronized
def admin_vote_modifier(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    if not game["voting"]:
        send_error("Изменять голоса можно только во время текущего голосования.")
        return
    target_id = payload.get("player_id")
    target = players.get(target_id) if isinstance(target_id, str) else None
    operation = payload.get("operation")
    if not target or target["eliminated"]:
        send_error("Выберите игрока, который ещё находится в игре.")
        return
    modifiers = game["vote_modifiers"]
    if operation == "mute_vote":
        if target_id not in game["eligible_voters"]:
            send_error("У этого игрока нет активного права голоса.")
            return
        game["eligible_voters"].remove(target_id)
        game["votes"].pop(target_id, None)
        modifiers["muted"].add(target_id)
        modifiers["muted"].add(target_id)
    elif operation == "immunity":
        modifiers["immune"].add(target_id)
        game["votes"] = {
            voter_id: voted_for
            for voter_id, voted_for in game["votes"].items()
            if voted_for != target_id
        }
    elif operation == "double_vote":
        modifiers["double_vote"].add(target_id)
    elif operation == "extra_against":
        modifiers["extra_against"].append(target_id)
    elif operation == "annul_vote":
        if target_id not in game["votes"]:
            send_error("У выбранного игрока ещё нет голоса для аннулирования.")
            return
        game["votes"].pop(target_id)
    else:
        send_error("Неизвестный модификатор голосования.")
        return
    message = "Ведущий применил действие голосования к игроку {}.".format(target["nickname"])
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()


@socketio.on("admin_edit_bunker")
@game_synchronized
def admin_edit_bunker(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    if not game["started"] or not game["world"]:
        send_error("Изменить бункер можно после начала игры.")
        return
    kind = payload.get("kind")
    operation = payload.get("operation")
    value = str(payload.get("value", "")).strip()
    description = str(payload.get("description", "")).strip()
    if kind == "food":
        if operation == "remove":
            game["world"]["food"] = {"value": "Провизия не задана", "description": ""}
        elif value:
            game["world"]["food"] = {"value": value, "description": description}
        else:
            send_error("Введите значение провизии.")
            return
    else:
        collection = game["world"]["items"] if kind == "item" else game["active_problems"] if kind == "problem" else None
        if collection is None:
            send_error("Выберите предмет, проблему или провизию.")
            return
        try:
            index = int(payload.get("index", 0))
        except (TypeError, ValueError):
            index = -1
        if operation == "add":
            if not value:
                send_error("Введите название для добавления.")
                return
            content = {"value": value, "description": description}
            if kind == "problem":
                content = {"id": uuid.uuid4().hex, "name": value, "description": description}
            collection.append(content)
        elif operation == "remove":
            if not 0 <= index < len(collection):
                send_error("По этому индексу нет элемента для удаления.")
                return
            collection.pop(index)
        elif operation == "replace":
            if not 0 <= index < len(collection) or not value:
                send_error("Укажите существующий индекс и новое значение.")
                return
            if kind == "problem":
                collection[index].update({"name": value, "description": description})
            else:
                collection[index] = {"value": value, "description": description}
        else:
            send_error("Неизвестная операция с бункером.")
            return
    message = "Ведущий изменил содержимое бункера."
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()


@socketio.on("admin_adjust_capacity")
@game_synchronized
def admin_adjust_capacity(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    try:
        delta = int(payload.get("delta"))
    except (TypeError, ValueError):
        delta = 0
    if delta not in {-1, 1}:
        send_error("Число мест можно менять только на одно за раз.")
        return
    baseline = game["configured_capacity"]
    if baseline is None:
        baseline = game["capacity"] or capacity_for(len(players))
    new_capacity = baseline + delta
    minimum = (
        sum(1 for player in players.values() if not player["eliminated"])
        + occupied_seats()
        if game["started"]
        else 1
    )
    if not minimum <= new_capacity <= MAX_PLAYERS:
        send_error("Число мест должно быть от {} до {}.".format(minimum, MAX_PLAYERS))
        return
    game["configured_capacity"] = new_capacity
    if game["started"]:
        game["capacity"] = new_capacity
    broadcast_state()


@socketio.on("admin_set_host")
@game_synchronized
def admin_set_host(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    target_id = payload.get("player_id")
    target = players.get(target_id) if isinstance(target_id, str) else None
    if not target:
        send_error("Выберите игрока в этой комнате.")
        return
    set_player_host(target)
    game["selected_pack_owner"] = target["account_id"]
    message = "{} стал(а) ведущим.".format(target["nickname"])
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()


@socketio.on("admin_transfer_card")
@game_synchronized
def admin_transfer_card(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    source = players.get(payload.get("source_id"))
    target = players.get(payload.get("target_id"))
    category = payload.get("category")
    if not game["started"] or not source or not target or source is target:
        send_error("Выберите двух разных игроков.")
        return
    if not isinstance(category, str) or category not in PLAYER_CATEGORIES:
        send_error("Выберите существующую категорию.")
        return
    source_card = source["cards"].get(category)
    target_card = target["cards"].get(category)
    if not source_card or not target_card:
        send_error("У одного из игроков эта характеристика недоступна.")
        return
    source_values = source_card.get("values")
    if not isinstance(source_values, list) or not source_values:
        source_values = [{
            "value": source_card["value"],
            "description": source_card.get("description", ""),
        }]
    try:
        index = int(payload.get("element_index", 0))
    except (TypeError, ValueError):
        send_error("Номер элемента должен быть числом.")
        return
    if index < 0 or index >= len(source_values):
        send_error("В источнике нет элемента с этим номером.")
        return
    transferred = source_values.pop(index)
    target_values = target_card.get("values")
    if not isinstance(target_values, list) or not target_values:
        target_values = [{
            "value": target_card["value"],
            "description": target_card.get("description", ""),
        }]
    target_values.append(transferred)
    for card, values in ((source_card, source_values), (target_card, target_values)):
        card["values"] = values
        card["value"] = " | ".join(str(item["value"]) for item in values) if values else "Пусто"
        card["description"] = " | ".join(
            str(item["description"]) for item in values if item.get("description")
        )
        card["is_revealed"] = True
    broadcast_state()
    socketio.emit(
        "game_message",
        {
            "message": "Ведущий передал элемент «{}» от {} к {}.".format(
                transferred["value"], source["nickname"], target["nickname"]
            )
        },
        to=current_room_id(),
    )


@socketio.on("admin_add_card")
@game_synchronized
def admin_add_card(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    target_id = payload.get("player_id")
    target = players.get(target_id) if isinstance(target_id, str) else None
    label = str(payload.get("label", "")).strip()
    value = str(payload.get("value", "")).strip()
    if not game["started"] or not target or not label or not value:
        send_error("Укажите игрока, название и значение характеристики.")
        return
    if len(label) > 60 or len(value) > 500:
        send_error("Название максимум 60, значение максимум 500 символов.")
        return
    key = "extra_" + uuid.uuid4().hex
    target["extra_cards"][key] = {
        "key": key,
        "label": label,
        "value": value,
        "description": "",
        "is_revealed": True,
        "used": False,
        "effect": None,
    }
    target["cards"][key] = target["extra_cards"][key]
    broadcast_state()
    socketio.emit(
        "game_message",
        {
            "message": "Ведущий добавил игроку {} характеристику «{}».".format(
                target["nickname"], label
            )
        },
        to=current_room_id(),
    )


@socketio.on("admin_resolve_problem")
@game_synchronized
def admin_resolve_problem(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    problem_id = payload.get("id")
    problem = next(
        (item for item in game["active_problems"] if item["id"] == problem_id),
        None,
    )
    if not problem:
        send_error("Такой активной проблемы нет.")
        return
    game["active_problems"].remove(problem)
    message = "Ведущий устранил проблему: {}.".format(problem["name"])
    game["event_log"].append({"value": message, "description": ""})
    broadcast_state()
    socketio.emit("game_message", {"message": message}, to=current_room_id())


@socketio.on("admin_remove_occupant")
@game_synchronized
def admin_remove_occupant(payload):
    if not require_host() or not isinstance(payload, dict):
        return
    occupant_id = payload.get("id")
    occupant = next(
        (item for item in game["occupants"] if item["id"] == occupant_id), None
    )
    if not occupant:
        send_error("Такой незваный гость не найден.")
        return
    game["occupants"].remove(occupant)
    game["event_log"].append(
        "Ведущий выселил: {}. Освобождено мест: {}.".format(
            occupant["name"], occupant["seats"]
        )
    )
    broadcast_state()
    socketio.emit(
        "game_message",
        {"message": "Незваный гость «{}» выселен.".format(occupant["name"])},
        to=current_room_id(),
    )


@socketio.on("disconnect")
def disconnect():
    sid = request.sid
    account_id = socket_users.pop(sid, None)
    socket_identities.pop(sid, None)
    room_id = socket_rooms.pop(sid, None)
    if not account_id:
        return
    with state_lock:
        if not room_id or room_id not in rooms:
            send_hub_state()
            return
        with room_state_context(room_id):
            player = players.get(account_id)
            if not player or sid not in player["sids"]:
                send_hub_state()
                return
            player["sids"].remove(sid)
            player["connected"] = bool(player["sids"])
            player["sid"] = player["sids"][0] if player["sids"] else None
            if not player["connected"]:
                game["votes"].pop(account_id, None)
                game["eligible_voters"] = [
                    voter for voter in game["eligible_voters"] if voter != account_id
                ]
                if player["is_host"]:
                    next_host = next(
                        (
                            candidate
                            for candidate in players.values()
                            if candidate["connected"]
                        ),
                        None,
                    )
                    if next_host:
                        set_player_host(next_host)
                        if not game["started"]:
                            game["selected_pack_id"] = "base"
                            game["selected_pack_owner"] = next_host["account_id"]
                            game["selected_pack_name"] = "Базовый пак"
                if game["voting"]:
                    eligible = [
                        voter
                        for voter in game["eligible_voters"]
                        if voter in players and players[voter]["connected"]
                    ]
                    if eligible and all(voter in game["votes"] for voter in eligible):
                        finish_voting()
                    elif len(eligible) < 2:
                        game["voting"] = False
                        game["eligible_voters"] = []
                        game["votes"] = {}
            broadcast_state()
        send_hub_state()


if __name__ == "__main__":
    socketio.run(
        app,
        host="0.0.0.0",
        port=5000,
        debug=False,
        allow_unsafe_werkzeug=True,
    )