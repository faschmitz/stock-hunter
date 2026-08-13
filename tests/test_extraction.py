"""Theme classification and Reddit ticker extraction - the two false-positive hotspots."""

from __future__ import annotations

from stock_hunter.collectors.reddit import extract_tickers
from stock_hunter.config import load_config
from stock_hunter.universe import classify

THEMES = load_config().themes
KNOWN = frozenset({"IONQ", "RGTI", "QBTS", "SOUN", "BBAI", "IT", "ON", "ALL", "AI", "GO", "NVDA"})


# -- theme classification ------------------------------------------------------


def test_flagship_quantum_names_are_classified():
    assert "quantum" in classify(
        "IonQ develops general-purpose quantum computing systems sold via the cloud.", THEMES
    )
    assert "quantum" in classify(
        "Rigetti builds quantum computers and superconducting quantum processors.", THEMES
    )


def test_plural_keywords_still_match():
    """The bug this guards: 'quantum computers' failed to match 'quantum computer'."""
    singular = classify("We build a quantum computer.", THEMES)
    plural = classify("We build quantum computers.", THEMES)
    assert singular.get("quantum") == plural.get("quantum")


def test_company_named_quantum_is_not_a_quantum_company():
    """Quantum Corporation makes tape storage; one weak hit must not qualify it."""
    assert classify(
        "Quantum Corporation provides data storage, tape libraries and archive systems.", THEMES
    ) == {}


def test_unrelated_businesses_are_rejected():
    assert classify("A community bank providing mortgage lending and deposits.", THEMES) == {}
    assert classify("A blockchain supply chain logistics operator.", THEMES) == {}


def test_ai_substring_does_not_fire_inside_other_words():
    assert "ai" not in classify("Our maintenance chain repairs retail air conditioners.", THEMES)


def test_multiple_themes_can_apply():
    themes = classify(
        "Applied Digital operates data centers delivering high performance computing "
        "and GPU cloud capacity for artificial intelligence workloads.",
        THEMES,
    )
    assert "ml_infra" in themes and "ai" in themes


# -- Reddit ticker extraction --------------------------------------------------


def test_cashtags_outrank_bare_tokens():
    hits = extract_tickers("$IONQ is running while RGTI lags", KNOWN)
    assert hits["IONQ"] == 1.0
    assert hits["RGTI"] == 0.5


def test_common_words_that_are_also_tickers_are_ignored():
    """Without the stopword list, these three words dominate every mention count."""
    text = "IT is ON sale and ALL of them GO up, in my opinion"
    assert extract_tickers(text, KNOWN) == {}


def test_a_stopword_still_counts_when_written_as_a_cashtag():
    """An explicit $ is an unambiguous reference, even for a word-like ticker."""
    assert extract_tickers("watching $AI closely", KNOWN)["AI"] == 1.0


def test_tickers_outside_the_universe_are_ignored():
    assert "TSLA" not in extract_tickers("TSLA and $TSLA to the moon", KNOWN)


def test_lowercase_cashtags_are_normalised():
    assert extract_tickers("buying $ionq today", KNOWN) == {"IONQ": 1.0}


def test_repeated_mentions_do_not_double_count_within_one_text():
    """One comment is one opinion; volume comes from many comments, not repetition."""
    hits = extract_tickers("$IONQ $IONQ IONQ IONQ", KNOWN)
    assert hits["IONQ"] == 1.0


def test_empty_and_junk_input_is_safe():
    assert extract_tickers("", KNOWN) == {}
    assert extract_tickers("!!! ??? 12345", KNOWN) == {}


# -- shell-company exclusion ---------------------------------------------------

CFG = load_config()


def _excluded(description: str = "", industry: str = ""):
    from stock_hunter.universe import is_excluded

    return is_excluded({"description": description, "industry": industry}, {}, CFG)


def test_shell_companies_are_excluded_by_industry():
    assert _excluded(industry="Shell Companies") == "industry:Shell Companies"


def test_blank_check_shells_are_excluded_by_description():
    """SPACs describe the sectors they intend to buy, which reads as a real business."""
    assert _excluded(
        "Quantum Leap Acquisition Corp focuses on effecting a merger, share exchange, "
        "asset acquisition in the quantum computing sector."
    ) == "blank-check shell"
    assert _excluded(
        "RF Acquisition Corp II does not have significant operations."
    ) == "blank-check shell"


def test_operating_companies_are_not_excluded():
    assert _excluded(
        "IonQ develops general-purpose quantum computing systems.", "Computer Hardware"
    ) is None


# -- themes come from the business, not the name -------------------------------


def test_a_company_merely_named_quantum_is_not_classified():
    """QTREX Quantum Ltd. sells life-support equipment; the name must not qualify it."""
    from stock_hunter.universe import _profile_text

    text = _profile_text(
        {"companyName": "QTREX Quantum Ltd.", "industry": "Computer Hardware"},
        {
            "companyName": "QTREX Quantum Ltd.",
            "industry": "Computer Hardware",
            "description": "Engages in the research, development and marketing of "
                           "proprietary life support technologies.",
        },
    )
    assert "qtrex" not in text.lower()
    assert classify(text, THEMES) == {}


def test_a_real_quantum_company_still_classifies_from_its_description():
    from stock_hunter.universe import _profile_text

    text = _profile_text(
        {"companyName": "IonQ, Inc.", "industry": "Computer Hardware"},
        {
            "companyName": "IonQ, Inc.",
            "industry": "Computer Hardware",
            "description": "IonQ develops general-purpose quantum computing systems and "
                           "sells access to quantum computers with trapped ion qubits.",
        },
    )
    assert "quantum" in classify(text, THEMES)


# -- core play vs peripheral exposure ------------------------------------------

PURE_PLAYS = {
    "IONQ": "IonQ develops general-purpose quantum computing systems and sells access to "
            "quantum computers of various qubit capacities.",
    "RGTI": "Rigetti builds and operates quantum computers and superconducting quantum "
            "processors, offering cloud access to its quantum processing units.",
    "QBTS": "D-Wave develops quantum computing systems and offers annealing quantum computers.",
}

SUPPLIERS = {
    "SKYT": "Provides semiconductor manufacturing services and advanced packaging. The "
            "company serves quantum computing, aerospace and defense, and automotive sectors.",
    "ALMU": "Develops optoelectronic devices for defense, communication, AR/VR, "
            "high-performance computing, and quantum computing applications.",
    "QTEX": "Engages in life support technologies for acute respiratory failure and "
            "connectivity solutions for the quantum computing industry, with cryogenic "
            "interconnect systems.",
}


def test_pure_plays_are_classified_as_core():
    from stock_hunter.universe import TIER_CORE, tier

    for ticker, description in PURE_PLAYS.items():
        themes = classify(description, THEMES)
        assert "quantum" in themes, ticker
        assert tier(themes["quantum"]) == TIER_CORE, f"{ticker} should be a core play"


def test_suppliers_are_classified_as_exposure_not_core():
    """A foundry that 'serves quantum computing' is exposure, not a quantum company."""
    from stock_hunter.universe import TIER_EXPOSURE, tier

    for ticker, description in SUPPLIERS.items():
        themes = classify(description, THEMES)
        assert "quantum" in themes, f"{ticker} has real exposure and should still appear"
        assert tier(themes["quantum"]) == TIER_EXPOSURE, f"{ticker} is not a core play"


def test_weak_phrases_alone_never_qualify_a_theme():
    """Corroboration is not evidence: the company must describe doing the thing."""
    assert classify("A cryogenic storage and annealing services provider.", THEMES) == {}
    assert classify("An autonomous, algorithmic, ai-powered platform.", THEMES) == {}


def test_one_strong_phrase_qualifies_but_stays_below_core():
    from stock_hunter.universe import CORE_SCORE

    themes = classify("The company serves the quantum computing sector.", THEMES)
    assert themes.get("quantum") is not None
    assert themes["quantum"] < CORE_SCORE


def test_weak_hits_can_never_push_a_single_strong_hit_to_core():
    """The cap on weak contribution is what keeps suppliers out of the core tier."""
    from stock_hunter.universe import CORE_SCORE

    loaded = classify(
        "Serves the quantum computing industry with cryogenic annealing systems and "
        "quantum interconnects.",
        THEMES,
    )
    assert loaded["quantum"] < CORE_SCORE
