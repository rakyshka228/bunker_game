import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch


_test_directory = tempfile.TemporaryDirectory()
os.environ["BUNKER_DATABASE_PATH"] = os.path.join(
    _test_directory.name, "test.sqlite3"
)

import app
from storage import database


class BunkerAppTests(unittest.TestCase):
    def setUp(self):
        self.clients = []
        self.codes = []
        self.original_mailer = app.send_verification_email
        app.send_verification_email = lambda email, code: self.codes.append(
            (email, code)
        )
        with app.state_lock:
            app.players = {}
            app.socket_users.clear()
            app.socket_identities.clear()
            app.socket_rooms.clear()
            app.guest_sessions.clear()
            app.rooms.clear()
            app.room_codes.clear()
            app.account_rooms.clear()
            app.game = app.new_game_state()
        with database() as connection:
            connection.execute("DELETE FROM packs")
            connection.execute("DELETE FROM email_verifications")
            connection.execute("DELETE FROM accounts")

    def tearDown(self):
        for client in self.clients:
            if client.is_connected():
                client.disconnect()
        app.send_verification_email = self.original_mailer

    def new_client(self):
        client = app.socketio.test_client(app.app)
        self.clients.append(client)
        return client

    def register(self, nickname, email):
        client = self.new_client()
        client.emit(
            "register_request",
            {
                "nickname": nickname,
                "email": email,
                "password": "test-password-123",
            },
        )
        self.assertTrue(
            any(event["name"] == "verification_sent" for event in client.get_received())
        )
        code = next(value for address, value in self.codes if address == email)
        client.emit("register_verify", {"email": email, "code": code})
        events = client.get_received()
        authenticated = next(
            event["args"][0] for event in events if event["name"] == "authenticated"
        )
        return client, authenticated

    def enter_room(self, client, code=None):
        if code is None:
            client.emit("create_room")
        else:
            client.emit("join_game_room", {"code": code})
        events = client.get_received()
        joined = next(
            event["args"][0]
            for event in events
            if event["name"] == "room_joined"
        )
        room_id = app.room_codes[joined["code"]]
        app.players = app.rooms[room_id]["players"]
        app.game = app.rooms[room_id]["game"]
        return joined["code"]

    def start_base_game(self, nicknames):
        sessions = [
            self.register(name, "{}@example.test".format(name.lower()))
            for name in nicknames
        ]
        code = self.enter_room(sessions[0][0])
        for client, _ in sessions[1:]:
            self.enter_room(client, code)
        sessions[0][0].emit("start_game")
        for client, _ in sessions:
            client.get_received()
        return sessions

    def set_action_effect(self, account_id, effect, target="single", category=None, slot=1):
        card = app.players[account_id]["cards"]["action_card_{}".format(slot)]
        card["effect"] = {
            "type": effect,
            "target": target,
            "category": category,
        }
        card["used"] = False

    def test_guest_can_play_without_account_but_cannot_save_stats_or_packs(self):
        guest = self.new_client()
        guest.emit("guest_login", {"nickname": "GuestPlayer"})
        guest_events = guest.get_received()
        guest_auth = next(
            event["args"][0]
            for event in guest_events
            if event["name"] == "authenticated"
        )
        self.assertTrue(guest_auth["account"]["is_guest"])
        self.assertEqual(guest_auth["account"]["packs"], [])
        room_code = self.enter_room(guest)

        reconnect = self.new_client()
        reconnect.emit("guest_login", {"token": guest_auth["token"]})
        reconnect_auth = next(
            event["args"][0]
            for event in reconnect.get_received()
            if event["name"] == "authenticated"
        )
        self.assertEqual(reconnect_auth["account"]["id"], guest_auth["account"]["id"])

        guest.emit("create_pack", {})
        self.assertTrue(
            any(event["name"] == "game_error" for event in guest.get_received())
        )

        _, account_auth = self.register("AccountPlayer", "account@example.test")
        self.enter_room(_, room_code)
        guest.emit("start_game")
        self.assertTrue(app.game["started"])
        self.assertIn(guest_auth["account"]["id"], app.players)
        self.assertIsNone(app.get_account(guest_auth["account"]["id"]))
        account = app.get_account(account_auth["account"]["id"])
        self.assertEqual(account["games_played"], 1)

    def test_rooms_are_isolated_and_account_can_only_join_one(self):
        host_one, auth_one = self.register("RoomHostOne", "room-one@example.test")
        player_one, _ = self.register("RoomPlayerOne", "room-player@example.test")
        host_two, auth_two = self.register("RoomHostTwo", "room-two@example.test")
        room_one = self.enter_room(host_one)
        self.enter_room(player_one, room_one)
        room_two = self.enter_room(host_two)
        room_one_id = app.room_codes[room_one]
        room_two_id = app.room_codes[room_two]
        self.assertNotEqual(room_one_id, room_two_id)
        self.assertNotEqual(
            set(app.rooms[room_one_id]["players"]),
            set(app.rooms[room_two_id]["players"]),
        )

        for client in (host_one, player_one, host_two):
            client.get_received()
        host_one.emit("start_game")
        host_one.get_received()
        player_one.get_received()
        self.assertTrue(app.rooms[room_one_id]["game"]["started"])
        self.assertFalse(app.rooms[room_two_id]["game"]["started"])
        self.assertFalse(
            any(event["name"] == "game_state" for event in host_two.get_received())
        )

        host_one.emit("join_game_room", {"code": room_two})
        errors = host_one.get_received()
        self.assertTrue(any(event["name"] == "game_error" for event in errors))
        self.assertEqual(
            app.account_rooms[auth_one["account"]["id"]],
            room_one_id,
        )
        self.assertEqual(
            app.account_rooms[auth_two["account"]["id"]],
            room_two_id,
        )

    def test_email_verification_and_unique_nicknames(self):
        self.register("UniqueName", "first@example.test")
        duplicate = self.new_client()
        duplicate.emit(
            "register_request",
            {
                "nickname": "uniquename",
                "email": "second@example.test",
                "password": "test-password-123",
            },
        )
        events = duplicate.get_received()
        self.assertTrue(any(event["name"] == "auth_error" for event in events))
        self.assertFalse(any(event["name"] == "verification_sent" for event in events))

    def test_base_action_card_deck_contains_all_61_records(self):
        pack = app.load_base_pack()
        cards = pack["action_cards"]
        self.assertEqual(len(cards), 61)
        self.assertEqual(len({card["name"] for card in cards}), 61)
        self.assertTrue(
            all(
                set(card) == {"name", "description", "effect", "target", "category"}
                for card in cards
            )
        )

        player_cards = app.make_player_cards(pack)
        action_cards = [
            player_cards[key] for key in app.ACTION_CARD_KEYS
        ]
        self.assertEqual(
            [card["label"] for card in action_cards],
            ["Карта действия 1", "Карта действия 2"],
        )
        self.assertEqual(len({card["value"] for card in action_cards}), 2)

        pack["action_cards"] = pack["action_cards"][:1]
        player_cards = app.make_player_cards(pack)
        self.assertEqual(
            [player_cards[key]["label"] for key in app.ACTION_CARD_KEYS],
            ["Карта действия 1", "Карта действия 2"],
        )
        self.assertEqual(
            len({player_cards[key]["value"] for key in app.ACTION_CARD_KEYS}),
            2,
        )
        self.assertTrue(
            all(
                player_cards[key]["effect"] is not None
                for key in app.ACTION_CARD_KEYS
            )
        )

        pack["action_cards"] = []
        player_cards = app.make_player_cards(pack)
        self.assertTrue(
            all(
                player_cards[key]["effect"] is not None
                for key in app.ACTION_CARD_KEYS
            )
        )

    def test_static_asset_urls_change_when_files_change(self):
        response = app.app.test_client().get("/")
        html = response.get_data(as_text=True)
        for filename in ("style.css", "app.js"):
            expected_url = "/static/{}?v={}".format(
                filename, app.static_asset_version(filename)
            )
            self.assertIn(expected_url, html)

    def test_app_script_starts_with_javascript_directive(self):
        script_path = app.BASE_DIR / "static" / "app.js"
        self.assertTrue(script_path.read_bytes().startswith(b'"use strict";'))

    def test_game_start_sends_two_action_cards_to_each_player(self):
        sessions = self.start_base_game(["TwoCardsHost", "TwoCardsGuest"])
        room_id = app.socket_rooms[next(
            sid for sid, account_id in app.socket_users.items()
            if account_id == sessions[0][1]["account"]["id"]
        )]
        with app.room_state_context(room_id):
            app.broadcast_state()

        for client, authenticated in sessions:
            private_state = next(
                event["args"][0]
                for event in client.get_received()
                if event["name"] == "private_state"
            )
            action_cards = [
                card
                for card in private_state["cards"]
                if card["key"] in app.ACTION_CARD_KEYS
            ]
            self.assertEqual(len(action_cards), 2)
            self.assertEqual(
                [card["label"] for card in action_cards],
                ["Карта действия 1", "Карта действия 2"],
            )

    def test_mass_reveal_and_reroll_only_affect_open_cards_at_matching_positions(self):
        sessions = self.start_base_game(["MassHost", "MassEven", "MassOdd"])
        clients = [session[0] for session in sessions]
        ids = [session[1]["account"]["id"] for session in sessions]
        app.game["player_order"] = ids
        for account_id in ids:
            app.players[account_id]["cards"]["health"]["is_revealed"] = False
        self.set_action_effect(ids[0], "force_reveal", "even", "health")

        clients[0].emit("use_action_card", {"card_key": "action_card_1"})

        self.assertFalse(app.players[ids[0]]["cards"]["health"]["is_revealed"])
        self.assertTrue(app.players[ids[1]]["cards"]["health"]["is_revealed"])
        self.assertFalse(app.players[ids[2]]["cards"]["health"]["is_revealed"])

        old_odd_value = app.players[ids[2]]["cards"]["health"]["value"]
        self.set_action_effect(ids[0], "reroll_open", "even", "health", slot=2)
        with patch.object(
            app,
            "draw_player_card",
            return_value={"value": "Новое здоровье", "description": ""},
        ):
            clients[0].emit("use_action_card", {"card_key": "action_card_2"})

        self.assertEqual(app.players[ids[1]]["cards"]["health"]["value"], "Новое здоровье")
        self.assertTrue(app.players[ids[1]]["cards"]["health"]["is_revealed"])
        self.assertEqual(app.players[ids[2]]["cards"]["health"]["value"], old_odd_value)
        self.assertFalse(app.players[ids[2]]["cards"]["health"]["is_revealed"])
        self.assertTrue(
            any("Новое здоровье" in event["value"] for event in app.game["event_log"])
        )

    def test_mass_actions_without_effect_keep_cards_available(self):
        sessions = self.start_base_game(["NoOpHost", "NoOpTarget"])
        client = sessions[0][0]
        host_id = sessions[0][1]["account"]["id"]
        target_id = sessions[1][1]["account"]["id"]
        app.game["player_order"] = [host_id, target_id]

        app.players[target_id]["cards"]["profession"]["is_revealed"] = True
        self.set_action_effect(host_id, "force_reveal", "even", "profession")
        event_count = len(app.game["event_log"])
        client.emit("use_action_card", {"card_key": "action_card_1"})

        self.assertFalse(app.players[host_id]["cards"]["action_card_1"]["used"])
        self.assertEqual(len(app.game["event_log"]), event_count)
        errors = [
            event["args"][0]["message"]
            for event in client.get_received()
            if event["name"] == "game_error"
        ]
        self.assertTrue(any("Карта не применена" in message for message in errors))

        app.players[target_id]["cards"]["health"]["is_revealed"] = True
        self.set_action_effect(host_id, "reroll_open", "even", "health", slot=2)
        event_count = len(app.game["event_log"])
        with patch.object(app, "draw_player_card", return_value=None):
            client.emit("use_action_card", {"card_key": "action_card_2"})

        self.assertFalse(app.players[host_id]["cards"]["action_card_2"]["used"])
        self.assertEqual(len(app.game["event_log"]), event_count)
        errors = [
            event["args"][0]["message"]
            for event in client.get_received()
            if event["name"] == "game_error"
        ]
        self.assertTrue(any("Карта не применена" in message for message in errors))

        app.players[host_id]["cards"]["body_build"]["is_revealed"] = True
        self.set_action_effect(host_id, "circle_shift", "global", "choice")
        event_count = len(app.game["event_log"])
        client.emit(
            "use_action_card",
            {"card_key": "action_card_1", "category": "body_build"},
        )
        self.assertFalse(app.players[host_id]["cards"]["action_card_1"]["used"])
        self.assertEqual(len(app.game["event_log"]), event_count)
        self.assertTrue(
            any(event["name"] == "game_error" for event in client.get_received())
        )

        app.game["world"]["items"] = []
        app.game["pack_data"]["bunker_items"] = []
        self.set_action_effect(
            host_id, "bunker_reroll_item", "global", "bunker_items", slot=2
        )
        event_count = len(app.game["event_log"])
        client.emit("use_action_card", {"card_key": "action_card_2"})
        self.assertFalse(app.players[host_id]["cards"]["action_card_2"]["used"])
        self.assertEqual(len(app.game["event_log"]), event_count)
        self.assertTrue(
            any(event["name"] == "game_error" for event in client.get_received())
        )

    def test_dice_steal_without_losing_item_does_not_consume_card(self):
        sessions = self.start_base_game(["DiceNoOpHost", "DiceNoOpTarget"])
        client = sessions[0][0]
        host_id = sessions[0][1]["account"]["id"]
        target_id = sessions[1][1]["account"]["id"]
        app.set_card_values(
            app.players[host_id]["cards"]["baggage_hands"], [], True
        )
        app.set_card_values(
            app.players[target_id]["cards"]["baggage_hands"],
            [{"value": "Фонарь", "description": ""}],
            True,
        )
        self.set_action_effect(host_id, "dice_steal", "single", "baggage")
        event_count = len(app.game["event_log"])

        with patch.object(app.random, "randint", return_value=3):
            client.emit(
                "use_action_card",
                {
                    "card_key": "action_card_1",
                    "target_id": target_id,
                    "category": "baggage_hands",
                    "item_index": 0,
                    "bet": "even",
                },
            )

        self.assertFalse(app.players[host_id]["cards"]["action_card_1"]["used"])
        self.assertEqual(len(app.game["event_log"]), event_count)
        self.assertEqual(
            app.players[target_id]["cards"]["baggage_hands"]["value"], "Фонарь"
        )
        self.assertTrue(
            any(event["name"] == "game_error" for event in client.get_received())
        )

    def test_self_target_action_does_not_need_target_id(self):
        sessions = self.start_base_game(["SelfActionHost", "SelfActionTarget"])
        client = sessions[0][0]
        host_id = sessions[0][1]["account"]["id"]
        card = app.players[host_id]["cards"]["body_build"]
        card["is_revealed"] = True
        self.set_action_effect(host_id, "reroll_open", "self", "body_build")

        with patch.object(
            app,
            "draw_player_card",
            return_value={"value": "Новая трансформация", "description": ""},
        ):
            client.emit("use_action_card", {"card_key": "action_card_1"})

        self.assertEqual(card["value"], "Новая трансформация")
        self.assertTrue(app.players[host_id]["cards"]["action_card_1"]["used"])
        events = client.get_received()
        self.assertTrue(any(event["name"] == "game_message" for event in events))
        private_state = next(
            event["args"][0]
            for event in events
            if event["name"] == "private_state"
        )
        self.assertTrue(
            next(
                card
                for card in private_state["cards"]
                if card["key"] == "action_card_1"
            )["used"]
        )

    def test_single_reroll_and_swap_require_open_cards_and_keep_them_open(self):
        sessions = self.start_base_game(["OpenHost", "OpenTarget"])
        clients = [session[0] for session in sessions]
        ids = [session[1]["account"]["id"] for session in sessions]
        host_card = app.players[ids[0]]["cards"]["profession"]
        target_card = app.players[ids[1]]["cards"]["profession"]
        app.set_card_values(host_card, [{"value": "Повар", "description": ""}], False)
        app.set_card_values(target_card, [{"value": "Инженер", "description": ""}], False)

        self.set_action_effect(ids[0], "reroll_open", category="profession")
        clients[0].emit(
            "use_action_card",
            {"card_key": "action_card_1", "target_id": ids[1]},
        )
        self.assertFalse(app.players[ids[0]]["cards"]["action_card_1"]["used"])
        self.assertFalse(target_card["is_revealed"])
        self.assertTrue(
            any(
                event["name"] == "game_error"
                for event in clients[0].get_received()
            )
        )

        target_card["is_revealed"] = True
        with patch.object(
            app,
            "draw_player_card",
            return_value={"value": "Капитан", "description": ""},
        ):
            clients[0].emit(
                "use_action_card",
                {"card_key": "action_card_1", "target_id": ids[1]},
            )
        self.assertEqual(target_card["value"], "Капитан")
        self.assertTrue(target_card["is_revealed"])
        clients[0].get_received()

        self.set_action_effect(ids[0], "swap_open", category="profession", slot=2)
        target_card["is_revealed"] = False
        host_card["is_revealed"] = True
        clients[0].emit(
            "use_action_card",
            {"card_key": "action_card_2", "target_id": ids[1]},
        )
        self.assertFalse(app.players[ids[0]]["cards"]["action_card_2"]["used"])
        errors = [
            event["args"][0]["message"]
            for event in clients[0].get_received()
            if event["name"] == "game_error"
        ]
        self.assertTrue(
            any(
                message
                == "Нельзя применить: у выбранного игрока эта характеристика ещё не открыта."
                for message in errors
            )
        )

        target_card["is_revealed"] = True
        clients[0].emit(
            "use_action_card",
            {"card_key": "action_card_2", "target_id": ids[1]},
        )
        self.assertEqual(host_card["value"], "Капитан")
        self.assertEqual(target_card["value"], "Повар")
        self.assertTrue(host_card["is_revealed"])
        self.assertTrue(target_card["is_revealed"])
        success_events = clients[0].get_received()
        self.assertTrue(
            any(
                event["name"] == "game_state"
                for event in success_events
            )
        )
        self.assertTrue(any(event["name"] == "game_message" for event in success_events))

    def test_neighbor_infection_random_reveal_and_circle_shift(self):
        sessions = self.start_base_game(["CircleOne", "CircleTwo", "CircleThree"])
        clients = [session[0] for session in sessions]
        ids = [session[1]["account"]["id"] for session in sessions]
        app.game["player_order"] = ids
        health_card = app.players[ids[1]]["cards"]["health"]
        app.set_card_values(health_card, [{"value": "Здоров", "description": ""}], False)
        self.set_action_effect(ids[0], "infect_neighbor", "neighbor", "health")
        with patch.object(
            app,
            "draw_player_card",
            return_value={"value": "Грипп", "description": ""},
        ):
            clients[0].emit(
                "use_action_card",
                {"card_key": "action_card_1", "target_id": ids[1]},
            )
        self.assertEqual(health_card["value"], "Здоров | Грипп")
        self.assertFalse(health_card["is_revealed"])
        self.assertNotIn("Грипп", app.game["event_log"][-1]["value"])

        self.set_action_effect(ids[0], "force_reveal", category="random_closed", slot=2)
        with patch.object(app.secrets, "choice", return_value="profession"):
            clients[0].emit(
                "use_action_card",
                {"card_key": "action_card_2", "target_id": ids[1]},
            )
        self.assertTrue(app.players[ids[1]]["cards"]["profession"]["is_revealed"])

        values = ("Стажёр", "Любитель", "Эксперт")
        for account_id, value in zip(ids, values):
            app.set_card_values(
                app.players[account_id]["cards"]["profession"],
                [{"value": value, "description": ""}],
                True,
            )
        self.set_action_effect(ids[1], "circle_shift", "global", "choice")
        clients[1].emit(
            "use_action_card",
            {"card_key": "action_card_1", "category": "profession"},
        )
        self.assertEqual(
            [
                app.players[account_id]["cards"]["profession"]["value"]
                for account_id in ids
            ],
            ["Эксперт", "Стажёр", "Любитель"],
        )

    def test_neighbor_steal_rejects_non_neighbors_and_moves_only_open_items(self):
        sessions = self.start_base_game(["Thief", "NeighborOne", "NotNeighbor", "NeighborTwo"])
        clients = [session[0] for session in sessions]
        ids = [session[1]["account"]["id"] for session in sessions]
        app.game["player_order"] = ids
        app.set_card_values(
            app.players[ids[0]]["cards"]["baggage_hands"],
            [],
            True,
        )
        app.set_card_values(
            app.players[ids[3]]["cards"]["baggage_hands"],
            [{"value": "Верёвка", "description": "Длинная верёвка"}],
            True,
        )
        app.set_card_values(
            app.players[ids[2]]["cards"]["baggage_hands"],
            [{"value": "Фонарь", "description": ""}],
            True,
        )
        self.set_action_effect(ids[0], "steal_neighbor", "neighbor", "baggage")

        clients[0].emit(
            "use_action_card",
            {
                "card_key": "action_card_1",
                "target_id": ids[2],
                "category": "baggage_hands",
                "item_index": 0,
            },
        )
        errors = clients[0].get_received()
        self.assertTrue(any(event["name"] == "game_error" for event in errors))
        self.assertFalse(app.players[ids[0]]["cards"]["action_card_1"]["used"])

        clients[0].emit(
            "use_action_card",
            {
                "card_key": "action_card_1",
                "target_id": ids[3],
                "category": "baggage_hands",
                "item_index": 0,
            },
        )
        self.assertEqual(
            app.players[ids[0]]["cards"]["baggage_hands"]["value"],
            "Верёвка",
        )
        self.assertEqual(
            app.players[ids[3]]["cards"]["baggage_hands"]["value"],
            "Пусто",
        )
        self.assertTrue(app.players[ids[3]]["cards"]["baggage_hands"]["is_revealed"])
        self.assertIn("Верёвка", app.game["event_log"][-1]["value"])

    def test_vote_modifiers_double_extra_veto_immunity_and_mute(self):
        sessions = self.start_base_game(["VoteHost", "VoteMarked", "VoteVeto"])
        clients = [session[0] for session in sessions]
        ids = [session[1]["account"]["id"] for session in sessions]
        app.game["player_order"] = ids
        self.set_action_effect(ids[0], "double_vote", "self")
        self.set_action_effect(ids[1], "extra_against", category=None)
        self.set_action_effect(ids[2], "veto", category=None)

        clients[0].emit("start_voting")
        clients[0].emit(
            "use_action_card",
            {"card_key": "action_card_1"},
        )
        clients[1].emit(
            "use_action_card",
            {"card_key": "action_card_1", "target_id": ids[1]},
        )
        clients[2].emit(
            "use_action_card",
            {"card_key": "action_card_1", "target_id": ids[1]},
        )
        clients[0].emit("vote", {"target_id": ids[1]})
        clients[1].emit("vote", {"target_id": ids[2]})
        clients[2].emit("vote", {"target_id": ids[1]})

        self.assertFalse(any(app.players[account_id]["eliminated"] for account_id in ids))
        first_round_messages = [
            event["args"][0]["message"]
            for event in clients[0].get_received()
            if event["name"] == "game_message"
        ]
        self.assertTrue(any("правом вето" in message.lower() for message in first_round_messages))

        self.set_action_effect(ids[0], "immunity", "neighbor", category=None, slot=2)
        self.set_action_effect(ids[2], "mute_vote", category=None, slot=2)
        clients[0].emit("start_voting")
        clients[0].emit(
            "use_action_card",
            {"card_key": "action_card_2", "target_id": ids[1]},
        )
        clients[2].emit(
            "use_action_card",
            {"card_key": "action_card_2", "target_id": ids[1]},
        )
        self.assertNotIn(ids[1], app.game["eligible_voters"])
        self.assertIn(ids[1], app.game["vote_modifiers"]["immune"])
        clients[0].emit("vote", {"target_id": ids[1]})
        self.assertTrue(
            any(event["name"] == "game_error" for event in clients[0].get_received())
        )
        clients[0].emit("vote", {"target_id": ids[2]})
        clients[2].emit("vote", {"target_id": ids[0]})
        self.assertFalse(app.game["voting"])
        self.assertFalse(any(app.players[account_id]["eliminated"] for account_id in ids))

    def test_vote_expel_reveals_all_characteristics(self):
        sessions = self.start_base_game(["RevealHost", "RevealTarget"])
        host, target = sessions[0][0], sessions[1][0]
        host_id = sessions[0][1]["account"]["id"]
        target_id = sessions[1][1]["account"]["id"]
        app.game["voting"] = True
        app.game["votes"] = {host_id: target_id}
        app.game["eligible_voters"] = [host_id]
        for category in app.PLAYER_CATEGORIES:
            app.players[target_id]["cards"][category]["is_revealed"] = False

        host.emit("finish_voting")
        expelled_state = [
            event["args"][0]
            for event in target.get_received()
            if event["name"] == "game_state"
        ][-1]
        expelled = next(player for player in expelled_state["players"] if player["id"] == target_id)
        self.assertTrue(expelled["eliminated"])
        self.assertTrue(
            all(card["is_revealed"] for card in expelled["cards"] if card["key"] in app.PLAYER_CATEGORIES)
        )

    def test_manual_admin_expel_reveals_all_characteristics(self):
        sessions = self.start_base_game(["ManualRevealHost", "ManualRevealTarget"])
        host, target = sessions[0][0], sessions[1][0]
        target_id = sessions[1][1]["account"]["id"]
        for category in app.PLAYER_CATEGORIES:
            app.players[target_id]["cards"][category]["is_revealed"] = False

        host.emit("admin_expel_player", {"player_id": target_id})
        expelled_state = [
            event["args"][0]
            for event in target.get_received()
            if event["name"] == "game_state"
        ][-1]
        expelled = next(player for player in expelled_state["players"] if player["id"] == target_id)
        self.assertTrue(expelled["eliminated"])
        self.assertTrue(
            all(card["is_revealed"] for card in expelled["cards"] if card["key"] in app.PLAYER_CATEGORIES)
        )

    def test_admin_can_set_skill_rank_toggle_gender_and_adjust_capacity(self):
        sessions = self.start_base_game(["AdminToolsHost", "AdminToolsTarget"])
        host = sessions[0][0]
        target_id = sessions[1][1]["account"]["id"]

        host.emit(
            "admin_set_skill_rank",
            {"player_id": target_id, "category": "profession", "rank": 3},
        )
        self.assertIn("(Эксперт)", app.players[target_id]["cards"]["profession"]["value"])

        old_gender = re.search(
            r"Пол:\s*(Мужчина|Женщина)",
            app.players[target_id]["cards"]["biology"]["value"],
        ).group(1)
        host.emit("admin_toggle_gender", {"player_id": target_id})
        new_gender = re.search(
            r"Пол:\s*(Мужчина|Женщина)",
            app.players[target_id]["cards"]["biology"]["value"],
        ).group(1)
        self.assertNotEqual(old_gender, new_gender)

        host.emit("admin_adjust_capacity", {"delta": 1})
        self.assertEqual(app.game["capacity"], 4)
        self.assertEqual(app.game["configured_capacity"], 4)

    def test_dice_actions_and_bunker_events_are_recorded(self):
        sessions = self.start_base_game(["EffectHost", "EffectTarget"])
        clients = [session[0] for session in sessions]
        ids = [session[1]["account"]["id"] for session in sessions]
        app.game["player_order"] = ids
        app.set_card_values(
            app.players[ids[0]]["cards"]["baggage_hands"],
            [{"value": "Фонарик", "description": ""}],
            True,
        )
        app.set_card_values(
            app.players[ids[1]]["cards"]["baggage_hands"],
            [{"value": "Верёвка", "description": ""}],
            True,
        )
        self.set_action_effect(ids[0], "dice_steal", "single", "baggage")
        with patch.object(app.random, "randint", return_value=4):
            clients[0].emit(
                "use_action_card",
                {
                    "card_key": "action_card_1",
                    "target_id": ids[1],
                    "category": "baggage_hands",
                    "item_index": 0,
                    "bet": "even",
                },
            )
        self.assertEqual(
            app.players[ids[0]]["cards"]["baggage_hands"]["value"],
            "Фонарик | Верёвка",
        )
        self.assertIn("4", app.game["event_log"][-1]["value"])
        self.assertIn("Верёвка", app.game["event_log"][-1]["value"])

        self.set_action_effect(ids[0], "dice_health", "self", "health", slot=2)
        with patch.object(app.random, "randint", return_value=5):
            clients[0].emit(
                "use_action_card",
                {"card_key": "action_card_2"},
            )
        self.assertEqual(
            app.players[ids[0]]["cards"]["health"]["value"],
            "Абсолютно здоров",
        )
        self.assertIn("5", app.game["event_log"][-1]["value"])

    def test_dice_loss_and_bunker_cards_record_each_result(self):
        sessions = self.start_base_game(["BunkerHost", "BunkerTarget"])
        clients = [session[0] for session in sessions]
        ids = [session[1]["account"]["id"] for session in sessions]
        app.set_card_values(
            app.players[ids[0]]["cards"]["baggage_hands"],
            [{"value": "Фонарик", "description": ""}],
            True,
        )
        app.set_card_values(
            app.players[ids[1]]["cards"]["baggage_hands"],
            [{"value": "Ключ", "description": ""}],
            True,
        )
        self.set_action_effect(ids[0], "dice_steal", "single", "baggage")
        with patch.object(app.random, "randint", return_value=3):
            clients[0].emit(
                "use_action_card",
                {
                    "card_key": "action_card_1",
                    "target_id": ids[1],
                    "category": "baggage_hands",
                    "item_index": 0,
                    "bet": "even",
                },
            )
        self.assertEqual(app.players[ids[0]]["cards"]["baggage_hands"]["value"], "Пусто")
        self.assertEqual(
            app.players[ids[1]]["cards"]["baggage_hands"]["value"],
            "Ключ | Фонарик",
        )
        self.assertIn("3", app.game["event_log"][-1]["value"])

        health_card = app.players[ids[1]]["cards"]["health"]
        health_was_revealed = health_card["is_revealed"]
        self.set_action_effect(ids[1], "dice_health", "self", "health", slot=2)
        with patch.object(
            app,
            "draw_player_card",
            return_value={"value": "Грипп", "description": ""},
        ), patch.object(app.random, "randint", return_value=1):
            clients[1].emit(
                "use_action_card",
                {"card_key": "action_card_2"},
            )
        self.assertIn("Грипп", health_card["value"])
        self.assertEqual(health_card["is_revealed"], health_was_revealed)
        self.assertIn("1", app.game["event_log"][-1]["value"])

        app.game["pack_data"]["bunker_items"] = [{"name": "Новая дверь"}]
        app.game["world"]["items"] = [{"value": "Старая дверь", "description": ""}]
        app.game["pack_data"]["bunker_problems"] = [{"name": "Протечка"}]
        self.set_action_effect(ids[0], "bunker_reroll_item", "global", "bunker_items", slot=2)
        with patch.object(app.random, "randrange", return_value=0), patch.object(
            app.secrets,
            "choice",
            return_value=app.game["pack_data"]["bunker_items"][0],
        ):
            clients[0].emit(
                "use_action_card",
                {"card_key": "action_card_2"},
            )
        self.assertEqual(app.game["world"]["items"][0]["value"], "Новая дверь")
        self.assertIn("Новая дверь", app.game["event_log"][-1]["value"])

        self.set_action_effect(ids[1], "bunker_add_problem", "global", "bunker_problems")
        before = len(app.game["active_problems"])
        with patch.object(
            app.secrets,
            "choice",
            return_value=app.game["pack_data"]["bunker_problems"][0],
        ):
            clients[1].emit(
                "use_action_card",
                {"card_key": "action_card_1"},
            )
        self.assertEqual(len(app.game["active_problems"]), before + 1)
        self.assertEqual(app.game["active_problems"][-1]["name"], "Протечка")
        self.assertIn("Протечка", app.game["event_log"][-1]["value"])

    def test_smtp_exception_text_is_printed(self):
        client = self.new_client()

        def fail_sending(_email, _code):
            raise RuntimeError("smtp rejected recipient")

        app.send_verification_email = fail_sending
        output = io.StringIO()
        with redirect_stdout(output):
            client.emit(
                "register_request",
                {
                    "nickname": "MailFailure",
                    "email": "failure@example.test",
                    "password": "test-password-123",
                },
            )

        self.assertIn("smtp rejected recipient", output.getvalue())
        self.assertTrue(
            any(event["name"] == "auth_error" for event in client.get_received())
        )

    def test_pack_game_admin_and_reconnect_flow(self):
        host, host_auth = self.register("HostPlayer", "host@example.test")
        player, player_auth = self.register("SecondPlayer", "player@example.test")
        room_code = self.enter_room(host)
        self.enter_room(player, room_code)

        pack = {key: [] for key in app.PACK_FILES}
        pack["catastrophes"] = [{"name": "Storm"}]
        pack["professions"] = [{"name": "Pilot"}]
        pack["human_traits"] = [{"name": "Empathetic"}]
        pack["baggage"] = [
            {"name": "Rope", "size": "hands"},
            {"name": "Crate", "size": "large"},
        ]
        pack["action_cards"] = [
            {
                "name": "Redraw trait",
                "description": "Replace the target human trait.",
                "effect": {"type": "redraw", "category": "human_trait"},
            },
            {
                "name": "Swap profession",
                "description": "Exchange professions.",
                "effect": {"type": "swap", "category": "profession"},
            },
        ]
        pack["events"] = [
            {
                "name": "Guest",
                "description": "Occupies one place.",
                "chance": 100,
                "type": "occupant",
                "seats": 1,
            }
        ]

        host.emit("create_pack", {"name": "Test pack", "data": pack})
        pack_events = host.get_received()
        pack_id = next(
            event["args"][0]["id"]
            for event in pack_events
            if event["name"] == "pack_editor_data"
        )
        host.emit("select_pack", {"id": pack_id})
        host.get_received()
        player.get_received()

        host.emit("start_game")
        start_events = host.get_received()
        self.assertTrue(
            any(
                event["name"] == "game_message"
                and event["args"][0]["message"] == "Guest"
                for event in start_events
            )
        )
        player_events = player.get_received()
        public_state = next(
            event["args"][0]
            for event in player_events
            if event["name"] == "game_state" and event["args"][0]["started"]
        )
        private_state = next(
            event["args"][0]
            for event in player_events
            if event["name"] == "private_state"
            and len(event["args"][0]["cards"]) == 12
        )
        self.assertEqual(public_state["capacity"], 3)
        self.assertEqual(public_state["occupied_seats"], 1)
        self.assertEqual(
            public_state["event_log"][0],
            {"value": "Guest", "description": "Occupies one place."},
        )
        self.assertEqual(
            sum(card["key"].startswith("action_card_") for card in private_state["cards"]),
            2,
        )
        host_player = next(
            person for person in public_state["players"]
            if person["nickname"] == "HostPlayer"
        )
        self.assertTrue(all(card["value"] == "Скрыто" for card in host_player["cards"]))
        self.assertTrue(all(not card["description"] for card in host_player["cards"]))
        self.assertEqual(
            [
                card["label"]
                for card in host_player["cards"]
                if card["label"] == "Карта действия"
            ],
            ["Карта действия", "Карта действия"],
        )
        self.assertTrue(
            all(
                card["key"] == "action_card"
                for card in host_player["cards"]
                if card["label"] == "Карта действия"
            )
        )

        player_id = player_auth["account"]["id"]
        player.emit("reveal_card", {"key": "human_trait"})
        player.get_received()
        host_private_state = next(
            event["args"][0]
            for event in start_events
            if event["name"] == "private_state"
        )
        redraw_card = next(
            card
            for card in host_private_state["cards"]
            if card["key"].startswith("action_card_")
            and card.get("effect", {}).get("category") == "human_trait"
        )
        host.emit(
            "use_action_card",
            {"card_key": redraw_card["key"], "target_id": player_id},
        )
        player_events = player.get_received()
        changed_state = next(
            event["args"][0]
            for event in player_events
            if event["name"] == "game_state" and event["args"][0]["started"]
        )
        target = next(
            person for person in changed_state["players"] if person["id"] == player_id
        )
        self.assertTrue(
            next(card for card in target["cards"] if card["key"] == "human_trait")[
                "is_revealed"
            ]
        )

        host.emit(
            "admin_change_card",
            {"player_id": player_id, "category": "body_build"},
        )
        body_state = [
            event["args"][0]
            for event in player.get_received()
            if event["name"] == "game_state" and event["args"][0]["started"]
        ][-1]
        body_card = next(
            card
            for person in body_state["players"]
            if person["id"] == player_id
            for card in person["cards"]
            if card["key"] == "body_build"
        )
        self.assertTrue(body_card["is_revealed"])
        self.assertRegex(
            body_card["value"],
            r"Рост:\s*\d+\s*см",
            body_card["value"],
        )

        host.get_received()
        host.emit("admin_roll_dice", {"sides": 20})
        die_state = [
            event["args"][0]
            for event in host.get_received()
            if event["name"] == "game_state" and event["args"][0]["started"]
        ][-1]
        self.assertIn(die_state["last_die"]["result"], range(1, 21))
        host.emit("admin_start_timer", {"seconds": 30})
        self.assertIsNotNone(app.game["timer"])
        host.emit("admin_stop_timer")
        self.assertIsNone(app.game["timer"])

        guest_id = app.game["occupants"][0]["id"]
        host.emit("admin_remove_occupant", {"id": guest_id})
        self.assertEqual(app.game["occupants"], [])

        host.emit("start_voting")
        host.get_received()
        player.get_received()
        host.emit("vote", {"target_id": player_id})
        host.get_received()
        host.emit("finish_voting")
        expelled_state = [
            event["args"][0]
            for event in player.get_received()
            if event["name"] == "game_state" and event["args"][0]["started"]
        ][-1]
        self.assertTrue(
            next(person for person in expelled_state["players"] if person["id"] == player_id)[
                "eliminated"
            ]
        )

        player.disconnect()
        reconnected = self.new_client()
        reconnected.emit("restore_session", {"token": player_auth["token"]})
        restored_events = reconnected.get_received()
        self.assertTrue(
            any(event["name"] == "authenticated" for event in restored_events)
        )
        restored_state = [
            event["args"][0]
            for event in restored_events
            if event["name"] == "game_state" and event["args"][0]["started"]
        ][-1]
        self.assertTrue(
            next(
                person
                for person in restored_state["players"]
                if person["id"] == player_id
            )["eliminated"]
        )
        self.assertTrue(app.players[host_auth["account"]["id"]]["is_host"])

    def test_capacity_boundaries(self):
        for player_count, expected in ((1, 3), (7, 3), (8, 4), (10, 4), (11, 5), (15, 5)):
            with self.subTest(player_count=player_count):
                self.assertEqual(app.capacity_for(player_count), expected)
        with self.assertRaises(ValueError):
            app.capacity_for(16)

    def test_at_most_one_occupant_event_can_trigger(self):
        events = [
            {"name": "Незнакомец", "chance": 100, "type": "occupant", "seats": 1},
            {"name": "Бездомный", "chance": 100, "type": "occupant", "seats": 1},
            {"name": "Торговец", "chance": 100, "type": "occupant", "seats": 2},
        ]
        with patch.object(app.secrets, "randbelow", return_value=0):
            app.capacity_and_events({"events": events}, 3)
        self.assertEqual(len(app.game["occupants"]), 1)

        no_occupant_events = [
            {"name": "Никого нет", "chance": 0, "type": "occupant", "seats": 1},
            {"name": "Местное событие", "chance": 0, "type": "occupant", "seats": 1},
        ]
        with patch.object(app.secrets, "randbelow", return_value=99):
            app.capacity_and_events({"events": no_occupant_events}, 3)
        self.assertEqual(app.game["occupants"], [])

    def test_base_json_examples_match_game_schema(self):
        pack = app.load_base_pack()
        self.assertTrue(pack["catastrophes"])
        self.assertTrue(pack["bunker_features"])
        self.assertTrue(pack["bunker_items"])
        self.assertTrue(pack["bunker_food"])
        self.assertTrue(pack["human_traits"])
        hands = app.baggage_items(pack, "hands")
        large = app.baggage_items(pack, "large")
        self.assertGreaterEqual(len(hands), 1)
        self.assertGreaterEqual(len(large), 1)
        cards = app.make_player_cards(pack)
        self.assertIn(cards["baggage_hands"]["value"], {item["name"] for item in hands})
        self.assertIn(
            cards["baggage_hands"]["description"],
            {item["description"] for item in hands},
        )
        self.assertIn(cards["baggage_large"]["value"], {item["name"] for item in large})
        self.assertIn(
            cards["baggage_large"]["description"],
            {item["description"] for item in large},
        )
        self.assertTrue(
            all(
                cards[key]["effect"] is None
                or isinstance(cards[key]["effect"].get("type"), str)
                for key in app.ACTION_CARD_KEYS
            )
        )
        self.assertTrue(all(cards[key]["description"] for key in app.ACTION_CARD_KEYS))

        hidden = app.public_cards({"cards": cards})
        self.assertTrue(all(not card["description"] for card in hidden))
        cards["profession"]["is_revealed"] = True
        revealed = app.public_cards({"cards": cards})
        profession = next(card for card in revealed if card["key"] == "profession")
        self.assertIn(
            profession["description"],
            {item["description"] for item in pack["professions"]},
        )

    def test_biology_card_formats_fields_and_randomizes_age_per_player(self):
        biology = {"gender": "Мужчина", "features": "Хорошее зрение"}
        with patch.object(app.secrets, "randbelow", side_effect=[0, 1]):
            first = app.card_content(biology, "biology")["value"]
            second = app.card_content(biology, "biology")["value"]

        self.assertEqual(
            first,
            "Пол: Мужчина — Возраст: 6 — Особенности: Хорошее зрение",
        )
        self.assertEqual(
            second,
            "Пол: Мужчина — Возраст: 7 — Особенности: Хорошее зрение",
        )

    def test_profession_and_hobby_use_distinct_weighted_levels(self):
        with patch.object(app.random, "choices", return_value=["Стажёр"]) as choices:
            self.assertEqual(app.generate_skill_level(13, "profession"), "Стажёр")
        choices.assert_called_once_with(
            ("Стажёр", "Любитель"),
            weights=(60, 40),
            k=1,
        )

        with patch.object(app.random, "choices", return_value=["Гуру"]) as choices:
            self.assertEqual(app.generate_skill_level(9, "hobby"), "Гуру")
        choices.assert_called_once_with(
            ("Новичок", "Любитель", "Опытный", "Эксперт", "Гуру"),
            weights=(25, 35, 25, 10, 5),
            k=1,
        )

    def test_min_age_filters_biology_and_generic_category_cards(self):
        biology = [
            {"text": "Детская характеристика", "min_age": 0},
            {"name": "Взрослая характеристика", "min_age": 18},
        ]
        with patch.object(app.secrets, "choice", side_effect=lambda values: values[0]):
            biology_card = app.player_card_content(
                "biology",
                biology,
                9,
                "biology.json",
            )
            fact_card = app.player_card_content(
                "fact",
                [
                    {"name": "Доступно детям", "min_age": 0},
                    {"name": "Только взрослым", "min_age": 18},
                ],
                9,
                "facts.json",
            )

        self.assertIn("Детская характеристика", biology_card["value"])
        self.assertIn("Возраст: 9", biology_card["value"])
        self.assertNotIn("min_age", biology_card["value"])
        self.assertEqual(fact_card["value"], "Доступно детям")

    def test_health_cards_add_severity_only_to_diseases(self):
        illness = {"name": "Астма", "description": "Требуется ингалятор."}
        healthy = {"name": "Идеальное здоровье"}
        with patch.object(app.secrets, "choice", return_value="Критическая"):
            illness_card = app.card_content(illness, "health")
            healthy_card = app.card_content(healthy, "health")

        self.assertIn("Степень болезни: Критическая", illness_card["value"])
        self.assertNotIn("Степень болезни", healthy_card["value"])
        self.assertNotIn("severity", illness)
        self.assertNotIn("severity", healthy)

    def test_health_generation_has_healthy_chance_and_illness_draw_excludes_healthy(self):
        health_cards = app.load_base_pack()["health"]
        with patch("app.random.random", return_value=0.1):
            healthy = app.player_card_content("health", health_cards, 30, "health.json")
        self.assertIn("Идеальное здоровье", healthy["value"])

        with patch("app.random.random", return_value=0.9), patch(
            "app.secrets.choice", side_effect=lambda values: values[0]
        ):
            illness = app.player_card_content("health", health_cards, 30, "health.json")
        self.assertNotIn("Идеальное здоровье", illness["value"])
        self.assertIn("Степень болезни:", illness["value"])

    def test_body_build_randomizes_height_by_age(self):
        with patch.object(app.secrets, "randbelow", side_effect=[0, 72]):
            child_height = app.generate_height(6)
        with patch.object(app.secrets, "randbelow", side_effect=[72]):
            adult_height = app.generate_height(17)
        self.assertEqual(child_height, 110)
        self.assertEqual(adult_height, 212)

    def test_world_survival_and_food_periods_are_randomized(self):
        pack = app.load_base_pack()
        with patch.object(
            app.secrets,
            "randbelow",
            side_effect=[5, 11, 363, 0, 0, 0],
        ):
            longest_catastrophe = app.generate_world_card(
                pack["catastrophes"], "catastrophes.json", "duration"
            )
            shortest_food = app.generate_world_card(
                pack["bunker_food"], "bunker_food.json", "food"
            )

        self.assertIn("Прожить в бункере: 5 лет 11 месяцев 364 дня", longest_catastrophe["value"])
        self.assertIn("Запас еды: 1 день", shortest_food["value"])

    def test_all_data_files_are_valid_json(self):
        for filename in app.PACK_FILES.values():
            with self.subTest(filename=filename):
                self.assertIsInstance(app.load_json_list(filename), list)

    def test_json_description_newlines_are_preserved(self):
        card = json.loads(
            r'{"name":"Пример","description":"Первая строка\nВторая строка"}'
        )
        self.assertEqual(
            app.card_content(card)["description"],
            "Первая строка\nВторая строка",
        )

    def test_base_pack_starts_a_game(self):
        host, _ = self.register("BaseHost", "base-host@example.test")
        player, _ = self.register("BasePlayer", "base-player@example.test")
        room_code = self.enter_room(host)
        self.enter_room(player, room_code)
        host.emit("start_game")
        events = host.get_received()
        state = next(
            event["args"][0]
            for event in events
            if event["name"] == "game_state" and event["args"][0]["started"]
        )
        self.assertRegex(
            state["world"]["catastrophe"]["value"],
            r"Прожить в бункере:",
        )
        self.assertRegex(
            state["world"]["food"]["value"],
            r"Запас еды:",
        )
        self.assertFalse(any(event["name"] == "game_error" for event in events))

    def test_profiles_are_editable_and_public_without_private_fields(self):
        owner, owner_auth = self.register("ProfileOwner", "profile-owner@example.test")
        viewer, _ = self.register("ProfileViewer", "profile-viewer@example.test")
        owner_id = owner_auth["account"]["id"]

        owner.emit("update_profile", {"description": "Люблю исследовать убежища."})
        owner_events = owner.get_received()
        saved = next(
            event["args"][0]
            for event in owner_events
            if event["name"] == "profile_data"
        )
        self.assertEqual(saved["description"], "Люблю исследовать убежища.")

        viewer.emit("get_profile", {"player_id": owner_id})
        public = next(
            event["args"][0]
            for event in viewer.get_received()
            if event["name"] == "profile_data"
        )
        self.assertEqual(public["description"], "Люблю исследовать убежища.")
        self.assertIn("games_played", public["stats"])
        self.assertNotIn("email", public)
        self.assertNotIn("packs", public)


if __name__ == "__main__":
    unittest.main()
