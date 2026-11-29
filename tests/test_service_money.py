import json
import unittest
from decimal import Decimal
from unittest.mock import Mock

from mydairy.service import DairyService


class ServiceMoneyTests(unittest.TestCase):
    def test_balance_converts_postgres_decimal_to_json_number(self):
        session = Mock()
        session.scalar.return_value = Decimal("3080")
        service = DairyService.__new__(DairyService)

        balance = service.balance(session, "customer-id")

        self.assertEqual(balance, 30.8)
        self.assertEqual(json.dumps({"balance": balance}), '{"balance": 30.8}')

    def test_balances_converts_postgres_decimals_to_json_numbers(self):
        session = Mock()
        session.execute.return_value.all.return_value = [
            ("customer-1", Decimal("3080")),
            ("customer-2", Decimal("-125")),
        ]
        service = DairyService.__new__(DairyService)

        balances = service.balances(session, 1, ["customer-1", "customer-2"])

        self.assertEqual(balances, {"customer-1": 30.8, "customer-2": -1.25})
        self.assertEqual(json.dumps(balances), '{"customer-1": 30.8, "customer-2": -1.25}')


if __name__ == "__main__":
    unittest.main()
