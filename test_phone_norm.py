"""Tests unitaires des numéros WhatsApp (stdlib seule) : python3 -m unittest test_phone_norm"""

from __future__ import annotations

import unittest

from phone_norm import (
    _legacy_normalize,
    normalize_whatsapp,
    phone_search_digits,
    whatsapp_lookup_candidates,
)

CANON = "+22241234567"


class NormalizeWhatsappTest(unittest.TestCase):
    def test_formes_mauritaniennes(self):
        for raw in [
            "41234567",
            "41 23 45 67",
            "41-23-45-67",
            "41.23.45.67",
            "+22241234567",
            "+222 41 23 45 67",
            "+222-41-23-45-67",
            "+ 222 41234567",
            "(+222) 41234567",
            "+222 0 41234567",
            "22241234567",
            "222 41 23 45 67",
            "0022241234567",
            "00 222 41 23 45 67",
            "041234567",
            "٤١٢٣٤٥٦٧",
            "+٢٢٢ ٤١ ٢٣ ٤٥ ٦٧",
            "۰۰۲۲۲۴۱۲۳۴۵۶۷",
            "＋222 41234567",
            "\u202a+222 41 23 45 67\u202c",  # copier-coller d'un contact iPhone
            "  41234567  ",
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_whatsapp(raw), CANON)

    def test_numero_local_commencant_par_222(self):
        # Un numéro à 8 chiffres qui commence par 222 était refusé avant.
        self.assertEqual(normalize_whatsapp("22234567"), "+22222234567")
        self.assertEqual(normalize_whatsapp("+222 22234567"), "+22222234567")
        self.assertEqual(normalize_whatsapp("22222234567"), "+22222234567")
        self.assertEqual(normalize_whatsapp("0022222234567"), "+22222234567")

    def test_numeros_etrangers_inchanges(self):
        self.assertEqual(normalize_whatsapp("+33 6 56 69 69 74"), "+33656696974")
        self.assertEqual(normalize_whatsapp("0033656696974"), "+33656696974")
        self.assertEqual(normalize_whatsapp("+221 77 123 45 67"), "+221771234567")

    def test_invalides(self):
        for raw in ["", "   ", "abc", "+222", "123", "+222 4123", "+1234567890123456"]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                normalize_whatsapp(raw)

    def test_meme_resultat_que_avant_pour_les_saisies_deja_acceptees(self):
        # Les comptes existants ont été enregistrés avec l'ancienne règle : pour toutes les
        # saisies « normales », la nouvelle forme est identique.
        for raw in ["41234567", "+22241234567", "+222 41 23 45 67", "22241234567", "041234567",
                    "32 12 34 56", "+33656696974"]:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_whatsapp(raw), _legacy_normalize(raw))


class LookupCandidatesTest(unittest.TestCase):
    def test_canonique_en_premier(self):
        self.assertEqual(whatsapp_lookup_candidates("+222 41 23 45 67"), [CANON])

    def test_ancienne_forme_retrouvee(self):
        # Avant, « 0022241234567 » était enregistré « +0022241234567 » : le compte reste trouvable.
        self.assertEqual(whatsapp_lookup_candidates("0022241234567"), [CANON, "+0022241234567"])
        self.assertEqual(whatsapp_lookup_candidates("+222 0 41234567"), [CANON, "+222041234567"])

    def test_invalide(self):
        with self.assertRaises(ValueError):
            whatsapp_lookup_candidates("12")


class SearchDigitsTest(unittest.TestCase):
    def test_recherche(self):
        self.assertEqual(phone_search_digits("+222 41 23 45 67"), "22241234567")
        self.assertEqual(phone_search_digits("00222 4123"), "2224123")
        self.assertEqual(phone_search_digits("٤١٢٣"), "4123")
        self.assertEqual(phone_search_digits("ahmed@gmail.com"), "")
        self.assertEqual(phone_search_digits("ahmed"), "")


if __name__ == "__main__":
    unittest.main()
