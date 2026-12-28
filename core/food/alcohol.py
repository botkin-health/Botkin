"""Один признак «алкоголь» для дашборда и /week.

Короткие слова — только целиком: «вино» не должно находиться в «винограде»,
«ром» — в «романо» и «сыром».
"""

import re

_ALCOHOL = re.compile(
    r"алкогол|водк|виски|коньяк|шампанск|просекко|текил|портвейн|рислинг|аперол|мартини|ликёр|ликер|мерло"
    r"|каберне|саперави|мохито|глинтвейн|бренди|негрон[иь]|\bсаке\b|совиньон|игрист"
    r"|\bвин(?:о|а|ом|е|у)\b|\bпив(?:о|а|ом|е|у)\b|\bром(?:а|ом|у)?\b|\bджин(?:а|ом|-тоник)?\b|\bсидр(?:а|ом)?\b"
    r"|\b(?:wine|beer|vodka|whisky|whiskey|guinness|champagne|prosecco|gin|rum|cider|sake|brandy|chardonnay)\b"
)
_NOT_ALCOHOL = re.compile(r"безалкогол|б/а\b|non-?alcoholic|alcohol-?free|\bуксус|\bvinegar|\b0[.,]0(?!\d)")


def is_alcohol(name: str) -> bool:
    text = (name or "").lower()
    return bool(_ALCOHOL.search(text)) and not _NOT_ALCOHOL.search(text)
