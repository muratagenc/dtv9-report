"""Key rules: surrounding whitespace is ignored and keys compare CASELESSLY using str.casefold()
(so "Straße" and "STRASSE" are the same key)."""


def norm(key):
    return key.strip().casefold()
