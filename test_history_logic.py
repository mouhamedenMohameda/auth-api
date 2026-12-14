"""Tests unitaires des règles de l'historique (stdlib seule) : python3 -m unittest test_history_logic"""

from __future__ import annotations

import unittest

from history_logic import (
    MAX_SESSION_BYTES,
    InvalidSession,
    ids_beyond_limit,
    normalize_session,
    should_store,
    valid_session_id,
)


def _s(**kw):
    base = {"id": "lx3k-ab12cd", "exercise": "Soit f…", "groups": [], "createdAt": 10, "updatedAt": 20}
    base.update(kw)
    return base


class NormalizeTest(unittest.TestCase):
    def test_garde_la_session_et_les_champs_inconnus(self):
        out = normalize_session(_s(mode="explain", futur={"a": 1}), now_ms=99)
        self.assertEqual(out["updatedAt"], 20)
        self.assertEqual(out["createdAt"], 10)
        self.assertEqual(out["futur"], {"a": 1})

    def test_horodatages_manquants_ou_absurdes(self):
        out = normalize_session(_s(createdAt=None, updatedAt="x"), now_ms=99)
        self.assertEqual(out["updatedAt"], 99)
        self.assertEqual(out["createdAt"], 99)
        out = normalize_session(_s(updatedAt=True, createdAt=-5), now_ms=7)
        self.assertEqual((out["updatedAt"], out["createdAt"]), (7, 7))

    def test_refuse_les_sessions_inutilisables(self):
        for bad in (None, [], _s(id=""), _s(id="a/b"), _s(id="x" * 65), _s(exercise=None), _s(groups="nope")):
            with self.assertRaises(InvalidSession):
                normalize_session(bad, now_ms=1)

    def test_taille_maximale(self):
        with self.assertRaises(InvalidSession):
            normalize_session(_s(exercise="é" * MAX_SESSION_BYTES), now_ms=1)

    def test_identifiants(self):
        self.assertTrue(valid_session_id("mbq1x2-9fz0ab"))
        self.assertFalse(valid_session_id("../etc"))
        self.assertFalse(valid_session_id(12))


class ShouldStoreTest(unittest.TestCase):
    def test_regles(self):
        self.assertTrue(should_store(None, False, 5))
        self.assertTrue(should_store(5, False, 5))
        self.assertTrue(should_store(5, False, 6))
        self.assertFalse(should_store(6, False, 5))
        self.assertFalse(should_store(1, True, 999), "une session supprimée ne revient pas")


class LimitTest(unittest.TestCase):
    def test_garde_les_plus_recentes(self):
        rows = [(f"s{i}", i) for i in range(5)]
        self.assertEqual(sorted(ids_beyond_limit(rows, limit=3)), ["s0", "s1"])
        self.assertEqual(ids_beyond_limit(rows, limit=10), [])


if __name__ == "__main__":
    unittest.main()
