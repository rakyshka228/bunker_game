import io
import json
import os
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
            app.players.clear()
            app.socket_users.clear()
            app.game.update(
                {
                    "started": False,
                    "world": None,
                    "voting": False,
                    "eligible_voters": [],
                    "votes": {},
                    "selected_pack_id": "base",
                    "selected_pack_owner": None,
                    "selected_pack_name": "Базовый пак",
                    "pack_data": None,
                    "capacity": 0,
                    "occupants": [],
                    "event_log": [],
                    "timer": None,
                    "last_die": None,
                }
            )
            app.game["timer_version"] += 1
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
        self.assertTrue(host_auth["is_host"])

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
        self.register("BasePlayer", "base-player@example.test")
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
