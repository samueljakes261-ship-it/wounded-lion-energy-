import re
import unicodedata

from resources.aliases.common import COMMON
from resources.club_suffixes import CLUB_SUFFIXES


class TeamNameNormalizer:
    """
    Converts bookmaker team names into a canonical format.

    Normalization pipeline:

    Raw
        ↓
    Remove accents
        ↓
    Lowercase
        ↓
    Replace separators
        ↓
    Remove punctuation
        ↓
    Collapse whitespace
        ↓
    Remove club prefixes/suffixes
        ↓
    Normalize common words
        ↓
    Apply aliases
        ↓
    Canonical name
    """

    def normalize(self, name: str, debug: bool = False) -> str:

        if not name:
            return ""

        value = name

        if debug:
            print("\nRAW")
            print(value)

        value = self._remove_accents(value)
        self._debug("ACCENTS", value, debug)

        value = self._to_lower(value)
        self._debug("LOWERCASE", value, debug)

        value = self._replace_separators(value)
        self._debug("SEPARATORS", value, debug)

        value = self._remove_punctuation(value)
        self._debug("PUNCTUATION", value, debug)

        value = self._collapse_spaces(value)
        self._debug("SPACES", value, debug)

        value = self._remove_suffixes(value)
        self._debug("CLUB PREFIXES/SUFFIXES", value, debug)

        value = self._remove_leading_article(value)
        self._debug("LEADING ARTICLE", value, debug)

        value = self._normalize_words(value)
        self._debug("WORDS", value, debug)

        value = self._apply_aliases(value)
        self._debug("ALIASES", value, debug)

        return value.strip()

    # ---------------------------------------------------
    # Individual stages
    # ---------------------------------------------------

    def _remove_accents(self, text: str) -> str:

        return "".join(
            c
            for c in unicodedata.normalize("NFKD", text)
            if not unicodedata.combining(c)
        )

    def _to_lower(self, text: str) -> str:

        return text.lower()

    def _replace_separators(self, text: str) -> str:

        separators = [
            "-",
            "_",
            "/",
            "\\",
            "|",
        ]

        for separator in separators:
            text = text.replace(separator, " ")

        return text

    def _remove_punctuation(self, text: str) -> str:

        return re.sub(r"[^\w\s]", "", text)

    def _collapse_spaces(self, text: str) -> str:

        return re.sub(r"\s+", " ", text).strip()

    # Club abbreviations are optional identity markers. They are removed
    # only as a whole leading or trailing word, never from inside a name.
    # Meaningful club words (real, united, sporting, borussia) are absent.
    _CLUB_MARKERS = CLUB_SUFFIXES | {
        "as", "ud", "ca", "vfl", "spvgg", "sk", "ogc", "ssc", "ss",
        "ms", "mc", "hapoel", "bnei", "maccabi",
    }

    # Leading linguistic articles and naming variants. One pass only, and
    # only when a real club name remains. Internal occurrences stay.
    _ARTICLES = {
        "al", "el", "ar", "ad", "as", "es", "en", "an",
        "de", "la", "le", "los", "las",
        "san", "santa", "sao", "saint", "st", "ste",
    }

    def _remove_suffixes(self, text: str) -> str:

        words = text.split()

        while len(words) > 1 and words[0] in self._CLUB_MARKERS:
            words.pop(0)

        while len(words) > 1 and words[-1] in self._CLUB_MARKERS:
            words.pop()

        return " ".join(words)

    def _remove_leading_article(self, text: str) -> str:
        """Drop one leading article. Do not keep stripping the remainder."""
        words = text.split()
        if len(words) < 2 or words[0] not in self._ARTICLES:
            return text
        remainder = words[1:]
        if not any(len(word) >= 2 for word in remainder):
            return text
        return " ".join(remainder)

    def _normalize_words(self, text: str) -> str:

        replacements = {

            "utd": "united",
            "st": "saint",

        }

        words = []

        for word in text.split():

            words.append(
                replacements.get(word, word)
            )

        return " ".join(words)

    def _apply_aliases(self, text: str) -> str:

        return COMMON.get(text, text)

    # ---------------------------------------------------
    # Debug helper
    # ---------------------------------------------------

    def _debug(
        self,
        stage: str,
        value: str,
        enabled: bool,
    ):

        if enabled:

            print(f"\n{stage}")
            print(value)