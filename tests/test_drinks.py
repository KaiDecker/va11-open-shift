from __future__ import annotations

import unittest

from open_shift.drinks import (
    AlcoholRequirement,
    DRINK_RECIPES,
    DrinkSubmission,
    ServiceCategory,
    VisitPreference,
    daily_order_for_customer,
    classify_drink,
    evaluate_service,
    order_for_customer,
    service_income,
)


def submission(
    ingredients: tuple[int, int, int, int, int],
    *,
    ice: bool = False,
    aged: bool = False,
    preparation: str = "mixed",
) -> DrinkSubmission:
    return DrinkSubmission(*ingredients, ice=ice, aged=aged, preparation=preparation)


class DrinkRuleTests(unittest.TestCase):
    def test_return_preferences_retry_once_and_respect_the_available_tastes(self) -> None:
        wrong = ("btini", "wrong")
        for history, taken, expected in (
            ((), set(), "btouch"),
            ((wrong,), set(), "btini"),
            ((wrong, wrong), set(), "btouch"),
            ((wrong,), {"sweet"}, "btouch"),
            ((("btouch", "exact"),), set(), "cvelvet"),
            ((("btouch", "acceptable"),), set(), "cvelvet"),
            ((("btouch", "special"),), set(), "cvelvet"),
            ((("btouch", "exact"),), {"sweet", "bubbly"}, "btouch"),
        ):
            with self.subTest(history=history, taken=taken):
                preference = VisitPreference.from_services(history)
                order = daily_order_for_customer("alma", 1, 2, taken, preference)
                self.assertEqual(order.requested_drink_id, expected)
                self.assertEqual(bool(preference.reminder(order)), wrong in history)

    def test_original_recipe_is_classified_from_raw_mixer_state(self) -> None:
        drink = classify_drink(
            submission((6, 0, 3, 0, 1), aged=True, preparation="mixed")
        )
        self.assertIsNotNone(drink)
        assert drink is not None
        self.assertEqual(drink.drink_id, "btini")
        self.assertEqual(drink.display_name, "Brandtini")
        self.assertTrue(drink.alcoholic)
        self.assertFalse(drink.doubled)
        self.assertEqual(drink.price, 250)

    def test_exact_special_acceptable_and_wrong_are_rule_owned(self) -> None:
        order = order_for_customer("alma", 17)
        exact = evaluate_service(
            order, submission((6, 0, 3, 0, 1), aged=True)
        )
        self.assertEqual(exact.category, ServiceCategory.EXACT)

        special = evaluate_service(
            order, submission((12, 0, 6, 0, 2), aged=True)
        )
        self.assertEqual(special.category, ServiceCategory.SPECIAL)

        acceptable = evaluate_service(
            order, submission((2, 0, 1, 0, 1), preparation="mixed")
        )
        self.assertEqual(acceptable.beverage_id, "srush")
        self.assertEqual(acceptable.category, ServiceCategory.ACCEPTABLE)

        wrong = evaluate_service(
            order, submission((1, 0, 0, 0, 0), preparation="blended")
        )
        self.assertEqual(wrong.beverage_id, "failed")
        self.assertEqual(wrong.category, ServiceCategory.WRONG)

    def test_all_order_profiles_have_a_payable_exact_recipe(self) -> None:
        recipes = {recipe.drink_id: recipe for recipe in DRINK_RECIPES}
        for customer in ("alma", "sei", "dorothy", "stella", "dana"):
            for event_id in range(20, 26):
                order = order_for_customer(customer, event_id)
                recipe = recipes[order.requested_drink_id]
                ingredients = list(recipe.ingredients)
                if recipe.optional_karmotrine:
                    ingredients[4] = 1
                drink = submission(
                    tuple(ingredients), ice=recipe.ice, aged=recipe.aged,
                    preparation=recipe.preparation,
                )
                result = evaluate_service(order, drink)
                self.assertEqual(result.category, ServiceCategory.EXACT, order.display_text)
                self.assertGreater(service_income(result, drink), 0)

    def test_alcohol_alone_does_not_satisfy_a_taste_request(self) -> None:
        beer_order = order_for_customer("dana", 1)
        sweet = submission((2, 0, 1, 0, 1))
        self.assertEqual(evaluate_service(beer_order, sweet).category, ServiceCategory.WRONG)

    def test_original_recipe_prices_and_big_glass_surcharge(self) -> None:
        expected_prices = {
            "fmoai": 150, "srush": 150, "sstar": 150, "bfairy": 170,
            "fdream": 170, "scloud": 150, "moblast": 180, "gpunch": 80,
            "pdriver": 160, "splex": 160, "mablast": 170, "cspike": 140,
            "beer": 200, "bjane": 200, "fwater": 150, "btouch": 250,
            "btini": 250, "cvelvet": 280, "fweaver": 260, "meblast": 250,
            "gtemple": 220, "blight": 230, "zstar": 210, "pman": 320,
            "pwman": 320,
        }
        self.assertEqual(
            {recipe.drink_id: recipe.price for recipe in DRINK_RECIPES},
            expected_prices,
        )
        order = order_for_customer("alma", 18)
        exact_submission = submission((6, 0, 3, 0, 1), aged=True)
        special_submission = submission((12, 0, 6, 0, 2), aged=True)
        exact = evaluate_service(order, exact_submission)
        special = evaluate_service(order, special_submission)
        wrong = evaluate_service(order, submission((1, 0, 0, 0, 0), preparation="blended"))
        self.assertEqual(service_income(exact, exact_submission), 250)
        self.assertEqual(service_income(special, special_submission), 350)
        self.assertEqual(service_income(wrong, submission((1, 0, 0, 0, 0), preparation="blended")), 0)

    def test_alcohol_requirement_is_checked_even_for_the_requested_drink(self) -> None:
        order = order_for_customer("dorothy", 8)
        # Piano Woman has fixed Karmotrine. A different sweet drink without it
        # is only acceptable when the order's alcohol requirement is met.
        non_alcoholic_sugar_rush = submission((2, 0, 1, 0, 0))
        result = evaluate_service(order, non_alcoholic_sugar_rush)
        self.assertEqual(result.category, ServiceCategory.WRONG)

    def test_customer_orders_have_deterministic_natural_request_variants(self) -> None:
        first = order_for_customer("sei", 10)
        repeat = order_for_customer("sei", 10)
        other = order_for_customer("sei", 11)
        self.assertEqual(first.display_text, repeat.display_text)
        self.assertNotEqual(first.display_text, other.display_text)
        self.assertTrue(
            any(word in first.display_text for word in ("甜", "女性化", "漂亮", "轻松"))
        )
        self.assertIn("酒精", first.display_text)
        self.assertIn("sweet", first.preference_tags)
        self.assertIn("girly", first.preference_tags)

    def test_later_orders_cover_original_flavor_and_style_categories(self) -> None:
        orders = [
            order_for_customer(customer, event_id)
            for customer in ("alma", "sei", "dorothy", "stella", "dana")
            for event_id in range(20, 26)
        ]
        flavors = {tag for order in orders for tag in order.preference_tags}
        self.assertTrue({"sweet", "bitter", "sour", "spicy", "bubbly"}.issubset(flavors))
        self.assertTrue({"girly", "manly", "classic", "classy", "promo"}.issubset(flavors))
        self.assertTrue(
            all(order.alcohol_requirement is AlcoholRequirement.REQUIRED for order in orders)
        )
        self.assertTrue(all("酒精" in order.display_text for order in orders))

    def test_descriptive_ice_and_strength_preferences_are_rule_visible(self) -> None:
        order = order_for_customer("stella", 10)
        self.assertIn("冰", order.display_text)
        self.assertIn("ice", order.preference_tags)
        self.assertIn("strong", order.preference_tags)
        result = evaluate_service(
            order, submission((4, 0, 1, 2, 3), ice=True, aged=True)
        )
        self.assertEqual(result.category, ServiceCategory.EXACT)

        # A different iced alcoholic recipe still satisfies the public
        # descriptive preferences and is therefore ACCEPTABLE.
        alternate = evaluate_service(
            order, submission((2, 0, 0, 3, 5), ice=True)
        )
        self.assertEqual(alternate.category, ServiceCategory.ACCEPTABLE)

    def test_submission_schema_rejects_client_claims_and_invalid_amounts(self) -> None:
        with self.assertRaisesRegex(ValueError, "fields"):
            DrinkSubmission.from_dict(
                {
                    "adelhyde": 2,
                    "bronson_extract": 0,
                    "powdered_delta": 1,
                    "flanergide": 0,
                    "karmotrine": 1,
                    "ice": 0,
                    "aged": 0,
                    "preparation": "mixed",
                    "claimed_result": "exact",
                }
            )
        with self.assertRaisesRegex(ValueError, "adelhyde"):
            DrinkSubmission(-1, 0, 0, 0, 0, False, False, "mixed")

    def test_gamemaker_integral_reals_are_normalized_to_integers(self) -> None:
        drink = DrinkSubmission.from_dict(
            {
                "adelhyde": 2.0,
                "bronson_extract": 0.0,
                "powdered_delta": 1.0,
                "flanergide": 0.0,
                "karmotrine": 1.0,
                "ice": 1.0,
                "aged": 0.0,
                "preparation": "mixed",
            }
        )
        self.assertEqual(drink.ingredients, (2, 0, 1, 0, 1))
        self.assertEqual(drink.to_dict()["ice"], 1)
        self.assertTrue(
            all(type(drink.to_dict()[name]) is int for name in drink.to_dict() if name != "preparation")
        )
        with self.assertRaisesRegex(ValueError, "adelhyde"):
            DrinkSubmission.from_dict(
                {
                    **drink.to_dict(),
                    "adelhyde": 1.5,
                }
            )
        with self.assertRaisesRegex(ValueError, "adelhyde"):
            DrinkSubmission.from_dict(
                {
                    **drink.to_dict(),
                    "adelhyde": True,
                }
            )


if __name__ == "__main__":
    unittest.main()
