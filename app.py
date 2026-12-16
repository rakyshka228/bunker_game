import hmac
import json
import os
import secrets
import threading
from pathlib import Path

from flask import Flask, render_template, request
from flask_socketio import SocketIO, emit, join_room


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
ROOM = "bunker-game"
CARD_CATEGORIES = {
    "profession": ("Профессия", "professions.json"),
    "health": ("Здоровье", "health.json"),
    "biology": ("Биология", "biology.json"),
    "hobby": ("Хобби", "hobbies.json"),
    "phobia": ("Фобия", "phobias.json"),
    "baggage": ("Багаж", "baggage.json"),
    "fact": ("Факт", "facts.json"),
    "action_card": ("Карта действия", "action_cards.json"),
}
EMPTY_DATA_TEXT = "Данные не заполнены (проверьте {filename})"

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
socketio = SocketIO(app, cors_allowed_origins=[])
state_lock = threading.RLock()
players = {}
game = {
    "started": False,
    "world": None,
    "voting": False,
    "eligible_voters": [],
    "votes": {},
}

HOST_KEY = os.environ.get("BUNKER_HOST_KEY") or secrets.token_urlsafe(8)
print("Ключ ведущего (BUNKER_HOST_KEY): {}".format(HOST_KEY))


def load_data(filename):
    path = DATA_DIR / filename
    with path.open("r", encoding="utf-8") as data_file:
        data = json.load(data_file)
    if not isinstance(data, list):
        raise ValueError("{} должен содержать JSON-массив".format(path))
    return data


def display_card(value):
    if isinstance(value, dict):
        title = value.get("name") or value.get("title")
        description = value.get("description")
        parts = []
        if title:
            parts.append(str(title))
        if description:
            parts.append(str(description))
        excluded = {"name", "title", "description"}
        parts.extend(
            "{}: {}".format(key, json.dumps(item, ensure_ascii=False))
            for key, item in value.items()
            if key not in excluded
        )
        return " — ".join(parts) if parts else json.dumps(value, ensure_ascii=False)
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def select_card(filename):
    cards = load_data(filename)
    if not cards:
        return EMPTY_DATA_TEXT.format(filename=filename)
    return display_card(secrets.choice(cards))


def select_group(filename):
    items = load_data(filename)
    if not items:
        return [EMPTY_DATA_TEXT.format(filename=filename)]
    count = secrets.randbelow(min(4, len(items)) - min(3, len(items)) + 1) + min(
        3, len(items)
    )
    return [display_card(item) for item in secrets.SystemRandom().sample(items, count)]


def make_player_cards():
    cards = {}
    for key, (label, filename) in CARD_CATEGORIES.items():
        cards[key] = {
            "key": key,
            "label": label,
            "value": select_card(filename),
            "is_revealed": False,
            "used": False,
        }
    return cards


def active_player_ids():
    return [sid for sid, player in players.items() if not player["eliminated"]]


def public_cards(player):
    result = []
    for card in player["cards"].values():
        result.append(
            {
                "key": card["key"],
                "label": card["label"],
                "value": card["value"] if card["is_revealed"] else "Скрыто",
                "is_revealed": card["is_revealed"],
                "used": card["used"],
            }
        )
    return result


def broadcast_state():
    vote_count = sum(1 for voter in game["votes"] if voter in players)
    public_state = {
        "started": game["started"],
        "world": game["world"],
        "voting": game["voting"],
        "votes_cast": vote_count,
        "eligible_count": len(game["eligible_voters"]),
        "players": [
            {
                "id": sid,
                "nickname": player["nickname"],
                "is_host": player["is_host"],
                "eliminated": player["eliminated"],
                "cards": public_cards(player) if game["started"] else [],
            }
            for sid, player in players.items()
        ],
    }
    socketio.emit("game_state", public_state, to=ROOM)

    for sid, player in players.items():
        socketio.emit(
            "private_state",
            {
                "cards": list(player["cards"].values()) if game["started"] else [],
                "is_host": player["is_host"],
                "eliminated": player["eliminated"],
                "my_vote": game["votes"].get(sid),
                "can_vote": (
                    game["voting"]
                    and sid in game["eligible_voters"]
                    and sid not in game["votes"]
                ),
            },
            to=sid,
        )


def send_error(message):
    emit("game_error", {"message": message})


def require_host():
    player = players.get(request_sid())
    if not player or not player["is_host"]:
        send_error("Это действие доступно только ведущему.")
        return False
    return True


def request_sid():
    return request.sid


def finish_voting():
    vote_totals = {}
    for target in game["votes"].values():
        if target in players and not players[target]["eliminated"]:
            vote_totals[target] = vote_totals.get(target, 0) + 1

    result_message = "Голосование завершено: голосов нет."
    if vote_totals:
        highest = max(vote_totals.values())
        winners = [sid for sid, total in vote_totals.items() if total == highest]
        if len(winners) == 1:
            eliminated = players[winners[0]]
            eliminated["eliminated"] = True
            result_message = "{} изгнан(а) большинством голосов.".format(
                eliminated["nickname"]
            )
        else:
            result_message = "Голосование завершено вничью. Никто не изгнан."

    game["voting"] = False
    game["eligible_voters"] = []
    game["votes"] = {}
    broadcast_state()
    socketio.emit("game_message", {"message": result_message}, to=ROOM)


@app.get("/")
def index():
    return render_template("index.html")


@socketio.on("join_game")
def join_game(payload):
    if not isinstance(payload, dict):
        send_error("Укажите никнейм.")
        return
    nickname = str(payload.get("nickname", "")).strip()
    if not nickname or len(nickname) > 24:
        send_error("Никнейм должен содержать от 1 до 24 символов.")
        return

    with state_lock:
        if game["started"]:
            send_error("Партия уже началась. Новые игроки смогут войти после сброса.")
            return
        if any(
            player["nickname"].casefold() == nickname.casefold()
            for player in players.values()
        ):
            send_error("Этот никнейм уже занят.")
            return

        sid = request.sid
        host_key = str(payload.get("host_key", ""))
        has_host = any(player["is_host"] for player in players.values())
        is_host = not has_host or hmac.compare_digest(host_key, HOST_KEY)
        if is_host:
            for existing_player in players.values():
                existing_player["is_host"] = False
        players[sid] = {
            "nickname": nickname,
            "is_host": is_host,
            "eliminated": False,
            "cards": {},
        }
        join_room(ROOM)
        emit("joined", {"id": sid, "nickname": nickname, "is_host": is_host})
        broadcast_state()


@socketio.on("start_game")
def start_game():
    with state_lock:
        if not require_host():
            return
        if game["started"]:
            send_error("Партия уже началась. Сначала сбросьте игру.")
            return
        if len(players) < 2:
            send_error("Для начала игры нужно не менее двух игроков.")
            return

        game["world"] = {
            "catastrophe": select_card("catastrophes.json"),
            "features": select_group("bunker_features.json"),
            "items": select_group("bunker_items.json"),
        }
        for player in players.values():
            player["cards"] = make_player_cards()
            player["eliminated"] = False
        game["started"] = True
        game["voting"] = False
        game["eligible_voters"] = []
        game["votes"] = {}
        broadcast_state()
        socketio.emit("game_message", {"message": "Игра началась!"}, to=ROOM)


@socketio.on("reveal_card")
def reveal_card(payload):
    if not isinstance(payload, dict):
        send_error("Не удалось определить карту.")
        return
    with state_lock:
        player = players.get(request_sid())
        card = player and player["cards"].get(payload.get("key"))
        if not game["started"] or not card:
            send_error("Эта карта недоступна.")
            return
        if player["eliminated"]:
            send_error("Изгнанный игрок не может открывать карты.")
            return
        card["is_revealed"] = True
        broadcast_state()


@socketio.on("use_action_card")
def use_action_card():
    with state_lock:
        player = players.get(request_sid())
        card = player and player["cards"].get("action_card")
        if not game["started"] or not card:
            send_error("Карта действия недоступна.")
            return
        if player["eliminated"]:
            send_error("Изгнанный игрок не может использовать карту.")
            return
        if card["used"]:
            send_error("Карта действия уже использована.")
            return
        card["is_revealed"] = True
        card["used"] = True
        broadcast_state()
        socketio.emit(
            "game_message",
            {"message": "{} использовал(а) карту действия.".format(player["nickname"])},
            to=ROOM,
        )


@socketio.on("start_voting")
def start_voting():
    with state_lock:
        if not require_host():
            return
        if not game["started"]:
            send_error("Сначала начните игру.")
            return
        if game["voting"]:
            send_error("Голосование уже идет.")
            return
        game["eligible_voters"] = active_player_ids()
        if len(game["eligible_voters"]) < 2:
            send_error("Для голосования нужно не менее двух игроков в игре.")
            game["eligible_voters"] = []
            return
        game["votes"] = {}
        game["voting"] = True
        broadcast_state()


@socketio.on("vote")
def vote(payload):
    if not isinstance(payload, dict):
        send_error("Не удалось определить цель голосования.")
        return
    with state_lock:
        voter_sid = request_sid()
        target_sid = payload.get("target_id")
        if not game["voting"] or voter_sid not in game["eligible_voters"]:
            send_error("Сейчас вы не можете голосовать.")
            return
        if voter_sid in game["votes"]:
            send_error("Вы уже проголосовали.")
            return
        if (
            target_sid == voter_sid
            or target_sid not in game["eligible_voters"]
            or target_sid not in players
            or players[target_sid]["eliminated"]
        ):
            send_error("Выберите другого игрока, который еще в игре.")
            return
        game["votes"][voter_sid] = target_sid
        if all(sid in game["votes"] for sid in game["eligible_voters"] if sid in players):
            finish_voting()
        else:
            broadcast_state()


@socketio.on("finish_voting")
def finish_voting_event():
    with state_lock:
        if not require_host():
            return
        if not game["voting"]:
            send_error("Голосование сейчас не идет.")
            return
        finish_voting()


@socketio.on("reset_game")
def reset_game():
    with state_lock:
        if not require_host():
            return
        game.update(
            {
                "started": False,
                "world": None,
                "voting": False,
                "eligible_voters": [],
                "votes": {},
            }
        )
        for player in players.values():
            player["cards"] = {}
            player["eliminated"] = False
        broadcast_state()
        socketio.emit("game_message", {"message": "Партия сброшена."}, to=ROOM)


@socketio.on("disconnect")
def disconnect():
    with state_lock:
        sid = request.sid
        removed = players.pop(sid, None)
        if not removed:
            return
        game["votes"].pop(sid, None)
        game["eligible_voters"] = [
            voter for voter in game["eligible_voters"] if voter != sid
        ]
        if removed["is_host"] and players:
            next_host = next(iter(players.values()))
            next_host["is_host"] = True
        if game["voting"]:
            eligible = [voter for voter in game["eligible_voters"] if voter in players]
            if eligible and all(voter in game["votes"] for voter in eligible):
                finish_voting()
                return
            if len(eligible) < 2:
                game["voting"] = False
                game["eligible_voters"] = []
                game["votes"] = {}
        broadcast_state()


if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=5000, debug=False, allow_unsafe_werkzeug=True)
