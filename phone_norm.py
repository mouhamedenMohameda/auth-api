"""Numéros WhatsApp : une seule forme enregistrée, quelle que soit la saisie.

Forme canonique (celle déjà stockée en base) : ``+222`` suivi des 8 chiffres
mauritaniens, ex. ``+22241234567``. Les numéros étrangers restent ``+`` et
leurs chiffres (10 à 15).

Saisies acceptées pour un numéro mauritanien : ``41234567``, ``+222 41 23 45 67``,
``0022241234567``, ``222-41-23-45-67``, ``(+222) 41234567``, ``+222 0 41234567``,
chiffres arabes (``٤١٢٣٤٥٦٧``), espaces, tirets, points et marques invisibles.
"""

import unicodedata

MR_CODE = "222"
MR_LOCAL_LEN = 8


def _digits(s: str) -> str:
    """Chiffres de la saisie, en ASCII (les chiffres arabes ٠-٩ / ۰-۹ sont convertis)."""
    out = []
    for c in s:
        if c.isdigit():
            try:
                out.append(str(unicodedata.decimal(c)))
            except (TypeError, ValueError):
                continue  # exposants, etc. : ignorés
    return "".join(out)


def _has_plus(s: str) -> bool:
    """Vrai si un « + » (ou ＋) précède le premier chiffre."""
    for c in s:
        if c in "+＋":
            return True
        if c.isdigit():
            return False
    return False


def _legacy_normalize(raw: str) -> str:
    """Ancienne normalisation, gardée telle quelle pour retrouver les comptes
    enregistrés avant ce changement (aucun numéro en base n'est modifié)."""
    s = (raw or "").strip()
    if not s:
        raise ValueError("Numéro WhatsApp requis.")
    digits = "".join(c for c in s if c.isdigit())
    if not digits:
        raise ValueError("Numéro WhatsApp invalide.")
    if not s.lstrip().startswith("+") and 8 <= len(digits) <= 12 and not digits.startswith("222"):
        digits = "222" + digits.lstrip("0")
    if len(digits) < 10 or len(digits) > 15:
        raise ValueError("Numéro WhatsApp invalide.")
    return f"+{digits}"


def normalize_whatsapp(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        raise ValueError("Numéro WhatsApp requis.")
    digits = _digits(s)
    if not digits:
        raise ValueError("Numéro WhatsApp invalide.")

    international = _has_plus(s)
    if not international and digits.startswith("00"):
        digits = digits[2:]
        international = True

    if international:
        if digits.startswith(MR_CODE):
            local = digits[len(MR_CODE):]
            # « +222 0 41234567 » : le 0 national en trop.
            if len(local) == MR_LOCAL_LEN + 1 and local.startswith("0"):
                local = local[1:]
            if len(local) == MR_LOCAL_LEN:
                return f"+{MR_CODE}{local}"
    else:
        # 8 chiffres sans indicatif : toujours un numéro mauritanien,
        # même s'il commence par 222 (ex. 22234567).
        if len(digits) == MR_LOCAL_LEN and not digits.startswith("0"):
            return f"+{MR_CODE}{digits}"
        # 0 + 8 chiffres (habitude « 0 national »).
        if len(digits) == MR_LOCAL_LEN + 1 and digits.startswith("0"):
            return f"+{MR_CODE}{digits[1:]}"
        # « 222 41234567 » sans le +.
        if len(digits) == len(MR_CODE) + MR_LOCAL_LEN and digits.startswith(MR_CODE):
            return f"+{digits}"
        if 8 <= len(digits) <= 12 and not digits.startswith(MR_CODE):
            digits = MR_CODE + digits.lstrip("0")

    if len(digits) < 10 or len(digits) > 15:
        raise ValueError("Numéro WhatsApp invalide.")
    return f"+{digits}"


def whatsapp_lookup_candidates(raw: str) -> list[str]:
    """Formes sous lesquelles un compte existant peut être enregistré pour cette saisie :
    la forme canonique d'abord, puis celle de l'ancienne normalisation si elle diffère.
    Lève ValueError si aucune forme n'est valide."""
    out: list[str] = []
    for fn in (normalize_whatsapp, _legacy_normalize):
        try:
            v = fn(raw)
        except ValueError:
            continue
        if v not in out:
            out.append(v)
    if not out:
        raise ValueError("Numéro WhatsApp invalide.")
    return out


def phone_search_digits(q: str) -> str:
    """Pour la recherche admin : « +222 41 23 45 67 » → « 22241234567 » (sous-chaîne
    du numéro enregistré). Renvoie "" si la saisie ne ressemble pas à un numéro."""
    s = (q or "").strip()
    if not s or any(c.isalpha() or c == "@" for c in s):
        return ""
    d = _digits(s)
    if d.startswith("00"):
        d = d[2:]
    return d if len(d) >= 2 else ""


def normalize_nni(raw: str) -> str:
    s = "".join((raw or "").split())
    if not s.isdigit():
        raise ValueError("Le NNI doit contenir uniquement des chiffres.")
    if not (10 <= len(s) <= 20):
        raise ValueError("Le NNI doit comporter entre 10 et 20 chiffres.")
    return s
