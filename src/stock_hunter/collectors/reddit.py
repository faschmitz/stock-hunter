"""Reddit mention counting and sentiment - the workhorse of the hype pillar.

One sweep of the configured subreddits covers the entire universe, which is why this
runs before the per-symbol sources in the collection funnel.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field

from stock_hunter.config import AppConfig, get_config

log = logging.getLogger(__name__)

CASHTAG = re.compile(r"\$([A-Za-z]{1,5})\b")
BARE_TOKEN = re.compile(r"\b([A-Z]{2,5})\b")

# A bare cashtag is an explicit reference; a bare capitalised word is a guess.
CASHTAG_WEIGHT = 1.0
BARE_WEIGHT = 0.5

# Words that are also real tickers. Without this, "IT", "ON" and "ALL" dominate every
# mention count on Reddit and the hype pillar becomes noise.
STOPWORD_TICKERS = frozenset(
    """
    A AN AM AS AT BE BY DO GO HE IF IN IS IT ME MY NO OF OK ON OR SO TO UP US WE
    ALL AND ANY ARE BAD BIG BUT BUY CAN CEO CFO DAY DID DIP DUE EOD EPS ETF FED FOR
    GDP GET GOT HAS HAD HOW IPO IRS ITM LOL LOW MAX MAY MIN NEW NEWS NOT NOW ODD OLD
    ONE OTC OUR OUT OWN PER PUT RED RSI SEC SEE SET SHE SO TAX THE TOO TOP TRY TWO
    USA USD USE VS WAS WAY WHO WHY WIN YES YET YOU YOLO
    ATH BEAR BULL CALL CASH DATA DAYS DEAL DEBT DOWN DUMP EACH EARN EDIT ELSE EVEN
    FOMO FROM FUND GAIN GOOD GROW HAVE HEAR HERE HIGH HOLD HOPE HUGE IDEA IMHO INTO
    JUST KEEP KNOW LAST LESS LIFE LIKE LINE LONG LOOK LOSS LOVE MADE MAKE MANY MORE
    MOST MOON MUCH MUST NEED NEXT NICE ONLY OPEN OVER PLAN PLAY PUMP REAL RISK SAID
    SAME SAVE SEEM SELL SHIT SIZE SOME SOON STAY STOP SUCH SURE TAKE TELL THAN THAT
    THEM THEN THEY THIS TIME TRUE TURN VERY WANT WEEK WELL WENT WERE WHAT WHEN WILL
    WITH YEAR YOUR ZERO
    DD IMO PSA FYI TLDR WSB RH PM AH TA FD OTM NFA GME AMC
    """.split()
)

DEFAULT_SUBREDDITS = (
    "wallstreetbets",
    "pennystocks",
    "stocks",
    "smallstreetstocks",
    "investing",
    "SPACs",
)


@dataclass
class MentionStats:
    mentions: float = 0.0
    sentiment_weight: float = 0.0
    sentiment_total: float = 0.0
    contexts: int = 0
    examples: list[str] = field(default_factory=list)

    @property
    def sentiment(self) -> float | None:
        if self.sentiment_weight <= 0:
            return None
        return self.sentiment_total / self.sentiment_weight


def extract_tickers(text: str, known: frozenset[str]) -> dict[str, float]:
    """Weighted ticker references found in a block of text.

    Cashtags count fully. A bare uppercase token counts half, and only if it is in the
    universe and not a common English word - the false-positive rate is otherwise brutal.
    """
    if not text:
        return {}
    found: dict[str, float] = defaultdict(float)

    for match in CASHTAG.finditer(text):
        symbol = match.group(1).upper()
        if symbol in known:
            found[symbol] = max(found[symbol], CASHTAG_WEIGHT)

    for match in BARE_TOKEN.finditer(text):
        symbol = match.group(1)
        if symbol in STOPWORD_TICKERS or symbol not in known:
            continue
        found[symbol] = max(found[symbol], BARE_WEIGHT)

    return dict(found)


class RedditCollector:
    """Wraps praw. Import stays lazy so a missing credential never breaks a scan."""

    source = "reddit"

    def __init__(self, cfg: AppConfig | None = None):
        self.cfg = cfg or get_config()
        self._client = None
        self._analyzer = None

    @property
    def configured(self) -> bool:
        secrets = self.cfg.secrets
        return bool(secrets.reddit_client_id and secrets.reddit_client_secret)

    def client(self):
        if self._client is None:
            import praw

            self._client = praw.Reddit(
                client_id=self.cfg.secrets.reddit_client_id,
                client_secret=self.cfg.secrets.reddit_client_secret,
                user_agent=self.cfg.secrets.reddit_user_agent,
                check_for_async=False,
            )
            self._client.read_only = True
        return self._client

    def analyzer(self):
        if self._analyzer is None:
            from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

            self._analyzer = SentimentIntensityAnalyzer()
        return self._analyzer

    def sweep(
        self,
        known: frozenset[str],
        subreddits: tuple[str, ...] = DEFAULT_SUBREDDITS,
        posts_per_sub: int = 120,
        comments_per_post: int = 60,
    ) -> dict[str, MentionStats]:
        """Count weighted mentions and upvote-weighted sentiment across subreddits."""
        if not self.configured:
            raise RuntimeError("Reddit credentials are not set")

        reddit = self.client()
        analyzer = self.analyzer()
        stats: dict[str, MentionStats] = defaultdict(MentionStats)

        def absorb(text: str, score: int) -> None:
            hits = extract_tickers(text, known)
            if not hits:
                return
            compound = analyzer.polarity_scores(text[:2000])["compound"]
            # Upvotes are the crowd's own weighting of a comment; use them, but softly.
            weight = 1.0 + max(0, score) ** 0.5
            for symbol, mention_weight in hits.items():
                entry = stats[symbol]
                entry.mentions += mention_weight
                entry.sentiment_total += compound * weight
                entry.sentiment_weight += weight
                entry.contexts += 1
                if len(entry.examples) < 3:
                    entry.examples.append(text[:160])

        for name in subreddits:
            try:
                subreddit = reddit.subreddit(name)
                for submission in subreddit.new(limit=posts_per_sub):
                    absorb(f"{submission.title} {submission.selftext or ''}", submission.score)
                    try:
                        submission.comments.replace_more(limit=0)
                        for comment in submission.comments.list()[:comments_per_post]:
                            absorb(getattr(comment, "body", ""), getattr(comment, "score", 0))
                    except Exception as exc:  # noqa: BLE001 - one bad thread is not fatal
                        log.debug("comment fetch failed in r/%s: %s", name, exc)
            except Exception as exc:  # noqa: BLE001 - a private/banned sub is not fatal
                log.warning("subreddit r/%s failed: %s", name, exc)

        log.info("reddit sweep found %d tickers across %d subreddits", len(stats), len(subreddits))
        return dict(stats)
