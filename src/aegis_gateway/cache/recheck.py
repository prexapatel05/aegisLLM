"""Re-check for semantic cache hits.

Why: cosine similarity on sentence embeddings is nearly blind to word order and to
one-word swaps. The cache eval found "convert Celsius to Fahrenheit" vs "convert
Fahrenheit to Celsius" at 0.997 similarity, and "hard-boiled" vs "soft-boiled" egg
at 0.947. Those are different questions with different answers, and no threshold
removes them without also killing the hit rate.

So a semantic hit must also pass cheap lexical rules on the two prompts' content
words. Each rule only ever turns a hit into a miss, never the reverse, so the worst
case is a lost hit (one extra upstream call), never a wrong answer:

* reversal      same content words, different order ("X to Y" vs "Y to X").
                Skipped for comparisons ("TCP vs UDP" == "UDP vs TCP").
* antonym       one prompt has a word, the other its opposite (on/off, import/export).
* number        both mention numbers, and the numbers differ (404 vs 403).
* substitution  everything matches except exactly one word on each side
                ("undo the last git commit" vs "undo the last git push").

Privacy: the cache stores no prompt text. For the re-check it stores a *signature*:
the ordered content words, each replaced by a keyed HMAC (AEGIS_CACHE_SIG_KEY). The
rules only need equality between words, so they run on the hashes directly; without
the key the signature cannot be turned back into words by a dictionary attack.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Sequence


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# Function words and question framing: they carry no intent of their own.
# Deliberately NOT here: on/off, in/out, up/down and other words that flip meaning.
STOPWORDS = _words(
    """
    a an the and or but if then of to for with by at from as into onto about over
    i me my mine myself we us our you your yours it its itself he she they them their
    this that these those there here is are was were be been being am do does did doing
    done have has had having can could would should will shall may might must
    what which who whom whose when where why how please tell explain describe define
    give show help want need know way ways best easiest simple simply plain word words
    term terms mean means meaning any some s t get got let like just also so very much
    many really thing things one ones possible process steps step kind
    """
)

# Words that make order irrelevant: "TCP vs UDP" asks the same as "UDP vs TCP".
COMPARISON_MARKERS = _words(
    "vs versus difference differences different differ differs compare compared comparison between"
)

ANTONYMS: tuple[tuple[str, str], ...] = (
    ("on", "off"),
    ("in", "out"),
    ("up", "down"),
    ("enable", "disable"),
    ("enabled", "disabled"),
    ("increase", "decrease"),
    ("start", "end"),
    ("start", "stop"),
    ("begin", "end"),
    ("add", "remove"),
    ("import", "export"),
    ("upgrade", "downgrade"),
    ("read", "write"),
    ("login", "logout"),
    ("open", "close"),
    ("before", "after"),
    ("min", "max"),
    ("minimum", "maximum"),
    ("encrypt", "decrypt"),
    ("upload", "download"),
    ("buy", "sell"),
    ("true", "false"),
    ("first", "last"),
    ("left", "right"),
    ("inner", "outer"),
    ("hot", "cold"),
    ("high", "low"),
    ("more", "less"),
    ("larger", "smaller"),
    ("longest", "shortest"),
    ("tallest", "shortest"),
    ("boil", "freeze"),
    ("deposit", "withdraw"),
    ("inflation", "deflation"),
    ("overfitting", "underfitting"),
    ("allow", "deny"),
    ("accept", "reject"),
    ("lock", "unlock"),
    ("subscribe", "unsubscribe"),
    ("install", "uninstall"),
    ("connect", "disconnect"),
    ("push", "pull"),
    ("send", "receive"),
    ("input", "output"),
    ("ascending", "descending"),
    ("soft", "hard"),
    ("compress", "decompress"),
    ("encode", "decode"),
    ("serialize", "deserialize"),
    ("success", "failure"),
    ("rest", "transit"),
    ("public", "private"),
    ("sync", "async"),
    ("synchronous", "asynchronous"),
    ("client", "server"),
)

_TOKEN = re.compile(r"[a-z0-9]+")
CMP_MARK = "#cmp"
NUM_PREFIX = "n:"


def _stem(word: str) -> str:
    """Tiny plural stemmer: enough so 'containers' matches 'container'."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def content_words(normalized_prompt: str) -> tuple[list[str], bool]:
    """(content words in order, is_comparison)."""
    words = _TOKEN.findall(normalized_prompt.lower())
    is_cmp = any(w in COMPARISON_MARKERS for w in words)
    out = [_stem(w) for w in words if w not in STOPWORDS and w not in COMPARISON_MARKERS]
    return out, is_cmp


ALL_RULES = frozenset({"reversal", "antonym", "number", "substitution"})


class HitVerifier:
    def __init__(self, key: str, rules: frozenset[str] = ALL_RULES) -> None:
        self._key = key.encode()
        self._rules = rules
        self._antonyms: set[tuple[str, str]] = set()
        for a, b in ANTONYMS:
            ha, hb = self._h(_stem(a)), self._h(_stem(b))
            self._antonyms.add((ha, hb))
            self._antonyms.add((hb, ha))

    def _h(self, word: str) -> str:
        digest = hmac.new(self._key, word.encode(), hashlib.sha256).hexdigest()[:12]
        return NUM_PREFIX + digest if word.isdigit() else digest

    def signature(self, normalized_prompt: str) -> list[str]:
        """What is stored with a cache entry instead of the prompt text."""
        words, is_cmp = content_words(normalized_prompt)
        sig = [self._h(w) for w in words]
        return [CMP_MARK, *sig] if is_cmp else sig

    def reject_reason(self, cached: Sequence[str], query: Sequence[str]) -> str | None:
        """None = the hit may be served; otherwise the rule that rejected it."""
        if not cached:
            return "no_signature"  # entry written before signatures existed
        cmp_ = CMP_MARK in cached or CMP_MARK in query
        a = [t for t in cached if t != CMP_MARK]
        b = [t for t in query if t != CMP_MARK]
        sa, sb = set(a), set(b)

        rules = self._rules
        if "reversal" in rules and not cmp_ and len(a) > 1 and sa == sb and a != b:
            return "reversal"
        if "antonym" in rules:
            for x in sa - sb:
                for y in sb - sa:
                    if (x, y) in self._antonyms:
                        return "antonym"
        na = {t for t in sa if t.startswith(NUM_PREFIX)}
        nb = {t for t in sb if t.startswith(NUM_PREFIX)}
        if "number" in rules and na and nb and na != nb:
            return "number"
        if "substitution" in rules and len(sa - sb) == 1 and len(sb - sa) == 1 and sa & sb:
            return "substitution"
        return None
