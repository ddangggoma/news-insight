"""The day's spotlight candidates per section, frozen at 04:40 KST (plan 18 §4; news: plan 20).

The window is the briefing day's previous 04:40 KST up to its own 04:40 KST, counted by when an
item was first collected. Each section keeps its strongest 30 (products 40) by a section score;
the order of that list is the draft ranking (`stat_rank`) that the writer may adjust."""

import logging
import math
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.orm import Session, load_only

from news_insight.benchmarks.names import normalize
from news_insight.buzz.models import BuzzCluster, BuzzClusterItem
from news_insight.cards.models import CardStatus, ItemCard
from news_insight.content.models import Item, ItemDedup, ItemMetricSnapshot
from news_insight.public.benchmarks import benchmark_changes
from news_insight.sources.enums import Track
from news_insight.sources.models import Source
from news_insight.spotlight.scoring import engagement, platform_stats, velocity, zscore
from news_insight.stories.models import ItemRef, Story, StoryItem

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")
SECTIONS: tuple[str, ...] = (
    "news",
    "product",
    "ai",
    "oss",
    "interview",
    "community",
    "research",
    "patent",
)
DEFAULT_LIMIT = 30
LIMITS = {"product": 40}
CID_PREFIX = {
    "news": "n",
    "product": "p",
    "ai": "a",
    "oss": "o",
    "interview": "i",
    "community": "c",
    "research": "r",
    "patent": "t",
}
MIN_NEWS_SOURCES = 2
# news_score: 30 outlets today ≈ 150, breaking today 40, relevance 80 ≈ 50, 30 posts ≈ 60
NEWS_WEIGHTS = {"coverage": 30.0, "surge": 40.0, "relevance": 0.6, "mentions": 12.0, "z": 5.0}
MIN_COMMUNITY_Z = 1.0
MIN_PRODUCT_SOURCES = 2
MIN_PRODUCT_Z = 1.0
MIN_OSS_Z = 1.0
MIN_OSS_MENTIONS = 2
OSS_MENTION_WEIGHT = 0.5
OSS_REF_KINDS = ("github", "hf")
MIN_OSS = 10  # the open-source list is topped up from the trending lists to at least this
TREND_DAILY_TOP = 10
GITHUB_DAILY = "github-trending-repositories-daily"
GITHUB_WEEKLY = "github-trending-repositories-weekly"
HF_TRENDING = "hf-models-trending"
RESEARCH_MENTION_WEIGHT = 10
RESEARCH_REF_KINDS = ("doi", "arxiv")
MIN_HF_UPVOTES = 10
HF_PAPERS = "Hugging Face Daily Papers"
YOUTUBE = "Google LLC (YouTube Data API)"
INTERVIEW_CATEGORIES = ("podcast_newsletter", "video_channel")
# CEO and CTO are matched as capitalised words only: "sector", "director" or "factory" are not
# interviews, and "says" appears in ordinary headlines.
INTERVIEW_PATTERN = re.compile(
    r"\b(?:interview|keynote|podcast|fireside|Q&A)\b|인터뷰|대담|기조연설|(?-i:\bCEO\b|\bCTO\b)",
    re.I,
)
PATENT_OFFICE = "patent_office"
AI_FIELD = "ai"  # the technology field (ItemCard.field) of AI models and agents
AI_SIGNALS = ("launch", "market", "ecosystem")
AI_TRACKS = (Track.NEWS, Track.COMMUNITY)  # news (official vendors among them) and community
MIN_AI_SOURCES = 2
MIN_AI_Z = 1.0
MIN_AI_HF_Z = 1.0
MIN_BENCHMARK_MOVE = 3


@dataclass
class Candidate:
    cid: str  # short id the writer answers with: n1, p3, ... (sustained: ns1, ps3, ...)
    section: str
    key: str  # story:{id} for an event, item:{id} for a single item
    item_ids: list[int]
    title_ko: str
    summary_ko: str
    url: str
    metrics: dict[str, Any]
    score: float
    stat_rank: int
    group: str = "now"  # "now" (the 24 h window) or "sustained" (several of the last 7 days)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Row:
    """One collected item with what the sections need to know about it."""

    item: Item
    operator: str
    story_id: int | None
    url_key: str | None
    link_key: str | None
    category: str
    source_key: str


@dataclass(frozen=True)
class Fold:
    """Rows that report one event; a row without a story folds only with itself."""

    story_id: int | None
    rows: list[Row]


def window(day: date) -> tuple[datetime, datetime]:
    """Briefing date D covers D-1 04:40 … D 04:40 KST."""
    end = datetime.combine(day, time(4, 40), tzinfo=KST)
    return (end - timedelta(days=1)).astimezone(UTC), end.astimezone(UTC)


# Repeats of an earlier item stay out, except a post sharing a known article: that is stored as a
# repeat of the article (matched by its link) but is the community's own post (ruling R6).
ELIGIBLE = or_(ItemDedup.duplicate_of.is_(None), ItemDedup.matched_by == "link")
# The text-heavy columns (body, summary, …) are never needed here and there are ~20k rows a day.
_ITEM_COLUMNS = load_only(
    Item.id,
    Item.source_id,
    Item.track,
    Item.title,
    Item.url,
    Item.published_at,
    Item.first_seen_at,
)


def _select_rows(session: Session, *where: ColumnElement[bool]) -> list[Row]:
    stmt = (
        select(
            Item,
            Source.operator,
            StoryItem.story_id,
            ItemDedup.url_key,
            ItemDedup.link_key,
            Source.category,
            Source.key,
        )
        .options(_ITEM_COLUMNS)
        .join(Source, Source.id == Item.source_id)
        .outerjoin(StoryItem, StoryItem.item_id == Item.id)
        .outerjoin(ItemDedup, ItemDedup.item_id == Item.id)
        .where(Item.canary.is_(False), *where)
        .order_by(Item.id)
    )
    return [Row(*row) for row in session.execute(stmt).tuples()]


def _rows(
    session: Session, start: datetime, end: datetime, *where: ColumnElement[bool]
) -> list[Row]:
    return _select_rows(session, Item.first_seen_at >= start, Item.first_seen_at < end, *where)


def _eligible_items(session: Session, start: datetime, end: datetime) -> list[Row]:
    """Items first collected in the window that are neither canaries nor repeats of an earlier
    item (a post sharing a known article is kept)."""
    return _rows(session, start, end, ELIGIBLE)


def _fold_stories(rows: Sequence[Row]) -> list[Fold]:
    """One fold per story (in order of first appearance); storyless rows stand alone."""
    folds: dict[int, Fold] = {}
    out: list[Fold] = []
    for row in rows:
        if row.story_id is None:
            out.append(Fold(None, [row]))
        elif row.story_id in folds:
            folds[row.story_id].rows.append(row)
        else:
            folds[row.story_id] = fold = Fold(row.story_id, [row])
            out.append(fold)
    return out


class Scorer:
    """Platform-normalised z of items, from each one's newest metrics snapshot by `at`."""

    def __init__(self, session: Session, *, at: datetime) -> None:
        self._session = session
        self._at = at
        self._per_platform, self._pooled = platform_stats(session, at=at)
        self.metrics: dict[int, dict[str, Any]] = {}
        self.z: dict[int, float] = {}

    def add(self, rows: Sequence[Row]) -> None:
        """Score rows not scored yet; items without a usable engagement get no z."""
        fresh = [row for row in rows if row.item.id not in self.metrics]
        if not fresh:
            return
        snapshots = self._session.scalars(
            select(ItemMetricSnapshot)
            .where(
                ItemMetricSnapshot.item_id.in_([row.item.id for row in fresh]),
                ItemMetricSnapshot.captured_at <= self._at,
            )
            .order_by(ItemMetricSnapshot.item_id, ItemMetricSnapshot.captured_at.desc())
            .distinct(ItemMetricSnapshot.item_id)
        )
        latest = {snap.item_id: dict(snap.metrics) for snap in snapshots}
        for row in fresh:
            item = row.item
            self.metrics[item.id] = latest.get(item.id, {})
            value = engagement(row.operator, self.metrics[item.id])
            if value is None:
                continue
            v = velocity(value, item.published_at, item.first_seen_at, self._at)
            self.z[item.id] = zscore(v, self._per_platform.get(row.operator), self._pooled)


def _cards(session: Session, item_ids: Sequence[int]) -> dict[int, ItemCard]:
    if not item_ids:
        return {}
    return {
        card.item_id: card
        for card in session.scalars(
            select(ItemCard).where(
                ItemCard.item_id.in_(item_ids), ItemCard.status == CardStatus.READY
            )
        )
    }


def _summary(card: ItemCard | None) -> str:
    return " ".join(card.summary_ko) if card is not None and card.summary_ko else ""


def _buzz_texts(session: Session, item_ids: Sequence[int]) -> dict[int, tuple[str, str]]:
    """The Korean title and summary of each post's buzz cluster, where it has one: community
    posts get no card of their own since 2026-11-19, their cluster is summarised instead."""
    if not item_ids:
        return {}
    rows = session.execute(
        select(BuzzClusterItem.item_id, BuzzCluster.title_ko, BuzzCluster.summary_ko)
        .join(BuzzCluster, BuzzCluster.id == BuzzClusterItem.cluster_id)
        .where(
            BuzzClusterItem.item_id.in_(item_ids),
            BuzzCluster.title_ko.is_not(None),
            BuzzCluster.relevant.is_not(False),
        )
    ).tuples()
    return {item_id: (title, " ".join(summary or [])) for item_id, title, summary in rows if title}


def _number(section: str, ranked: list[Candidate]) -> list[Candidate]:
    """Cut an ordered list to the section limit and number it."""
    ranked = ranked[: LIMITS.get(section, DEFAULT_LIMIT)]
    for rank, candidate in enumerate(ranked, start=1):
        candidate.stat_rank = rank
        candidate.cid = f"{CID_PREFIX[section]}{rank}"
    return ranked


def _finish(section: str, drafts: list[Candidate]) -> list[Candidate]:
    """Order drafts by score (ties keep their arrival order), cut to the section limit and
    number them."""
    return _number(section, sorted(drafts, key=lambda c: -c.score))


def _stories(session: Session, folds: Sequence[Fold]) -> dict[int, Story]:
    ids = [fold.story_id for fold in folds if fold.story_id is not None]
    if not ids:
        return {}
    return {s.id: s for s in session.scalars(select(Story).where(Story.id.in_(ids)))}


def _lead(fold: Fold, story: Story | None) -> Row:
    """The row that speaks for a fold: the story's representative when it is a member."""
    if story is not None:
        for row in fold.rows:
            if row.item.id == story.representative_item_id:
                return row
    return fold.rows[0]


def _draft(
    section: str,
    fold: Fold,
    story: Story | None,
    lead: Row,
    card: ItemCard | None,
    *,
    metrics: dict[str, Any],
    score: float,
) -> Candidate:
    """An entry for an event (`story:{id}`) or a single item (`item:{id}`)."""
    return Candidate(
        cid="",
        section=section,
        key=f"story:{fold.story_id}" if fold.story_id is not None else f"item:{lead.item.id}",
        item_ids=[lead.item.id, *(r.item.id for r in fold.rows if r.item.id != lead.item.id)],
        title_ko=(card.title_ko if card is not None else None)
        or (story.title_ko if story is not None else None)
        or lead.item.title,
        summary_ko=_summary(card),
        url=lead.item.url,
        metrics=metrics,
        score=score,
        stat_rank=0,
    )


class Mentions:
    """Community talk about an event: posts that belong to its story, or that share one of its
    articles (found by the link a post carries). Posts are scored as they are first needed."""

    def __init__(
        self, session: Session, start: datetime, end: datetime, eligible: list[Row], scorer: Scorer
    ) -> None:
        self._session, self._start, self._end, self._scorer = session, start, end, scorer
        community = [row for row in eligible if row.item.track is Track.COMMUNITY]
        scorer.add(community)  # the community section ranks every one of them
        self._posts_in: dict[int, set[int]] = defaultdict(set)
        for row in community:
            if row.story_id is not None:
                self._posts_in[row.story_id].add(row.item.id)
        self._shared: dict[str, set[int]] = {}

    def of(self, folds: Sequence[Fold]) -> list[set[int]]:
        """Distinct mentioning posts per fold (never the fold's own items), in fold order."""
        story_ids = [fold.story_id for fold in folds if fold.story_id is not None]
        # an article's url_key, wherever any member of the event was collected
        story_keys: dict[int, set[str]] = defaultdict(set)
        if story_ids:
            for story_id, url_key in self._session.execute(
                select(StoryItem.story_id, ItemDedup.url_key)
                .join(ItemDedup, ItemDedup.item_id == StoryItem.item_id)
                .where(StoryItem.story_id.in_(story_ids))
            ):
                story_keys[story_id].add(url_key)
        keys: list[set[str]] = []
        for fold in folds:
            own = {row.url_key for row in fold.rows if row.url_key is not None}
            keys.append(own | story_keys[fold.story_id] if fold.story_id is not None else own)
        self._load_sharing(set().union(*keys) if keys else set())
        out: list[set[int]] = []
        for fold, fold_keys in zip(folds, keys, strict=True):
            ids = set(self._posts_in[fold.story_id]) if fold.story_id is not None else set()
            for key in fold_keys:
                ids |= self._shared[key]
            out.append(ids - {row.item.id for row in fold.rows})
        return out

    def _load_sharing(self, keys: set[str]) -> None:
        """A post sharing an article is stored as a repeat of it, so link repeats are read apart
        from the eligible rows."""
        fresh = keys - self._shared.keys()
        if not fresh:
            return
        for key in fresh:
            self._shared[key] = set()
        rows = _rows(
            self._session,
            self._start,
            self._end,
            Item.track == Track.COMMUNITY,
            ItemDedup.link_key.in_(fresh),
        )
        self._scorer.add(rows)
        for row in rows:
            if row.link_key is not None:
                self._shared[row.link_key].add(row.item.id)

    def z_sum(self, ids: set[int]) -> float:
        """Total standing of the posts above their platform's norm."""
        return sum(max(self._scorer.z.get(i, 0.0), 0.0) for i in ids)

    def best_z(self, ids: set[int]) -> float:
        return max((self._scorer.z[i] for i in ids if i in self._scorer.z), default=0.0)


def _signal_items(session: Session, start: datetime, end: datetime, signal: str) -> set[int]:
    """Items first collected in the window whose ready card is of this signal type."""
    return set(
        session.scalars(
            select(ItemCard.item_id)
            .join(Item, Item.id == ItemCard.item_id)
            .where(
                Item.first_seen_at >= start,
                Item.first_seen_at < end,
                ItemCard.status == CardStatus.READY,
                ItemCard.signal_type == signal,
            )
        )
    )


@dataclass
class RefGroup:
    """Rows that carry a reference in common (chained), and the news and community items that
    carry any of the group's references."""

    rows: list[Row]
    mentions: set[int]
    own_mentions: dict[int, int]  # per row, the mentions of its references alone


def _ref_groups(
    session: Session,
    start: datetime,
    end: datetime,
    rows: Sequence[Row],
    kinds: tuple[str, ...],
) -> list[RefGroup]:
    """Fold rows that share a reference of one of `kinds` (the same work listed twice, e.g. on
    arXiv and Hugging Face) and count what points at each group: other news and community items
    of the window carrying one of its references. Repeats of an earlier item do not count, except
    a post sharing a known article."""
    own: dict[int, set[tuple[str, str]]] = defaultdict(set)
    if rows:
        for item_id, kind, value in session.execute(
            select(ItemRef.item_id, ItemRef.kind, ItemRef.value).where(
                ItemRef.item_id.in_([row.item.id for row in rows]), ItemRef.kind.in_(kinds)
            )
        ):
            own[item_id].add((kind, value))
    carriers: dict[tuple[str, str], set[int]] = defaultdict(set)
    values = {value for refs in own.values() for _, value in refs}
    if values:
        for item_id, kind, value in session.execute(
            select(ItemRef.item_id, ItemRef.kind, ItemRef.value)
            .join(Item, Item.id == ItemRef.item_id)
            .outerjoin(ItemDedup, ItemDedup.item_id == Item.id)
            .where(
                Item.first_seen_at >= start,
                Item.first_seen_at < end,
                Item.canary.is_(False),
                Item.track.in_((Track.NEWS, Track.COMMUNITY)),
                ELIGIBLE,
                ItemRef.kind.in_(kinds),
                ItemRef.value.in_(values),
            )
        ):
            carriers[(kind, value)].add(item_id)

    parent = list(range(len(rows)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first_with: dict[tuple[str, str], int] = {}
    for n, row in enumerate(rows):
        for pair in own.get(row.item.id, ()):
            parent[find(n)] = find(first_with.setdefault(pair, n))
    members: dict[int, list[int]] = defaultdict(list)
    for n in range(len(rows)):
        members[find(n)].append(n)
    groups: list[RefGroup] = []
    for indexes in sorted(members.values(), key=lambda m: m[0]):
        group_rows = [rows[n] for n in indexes]
        pairs = [own.get(row.item.id, set()) for row in group_rows]
        groups.append(
            RefGroup(
                rows=group_rows,
                mentions=set().union(*(carriers[pair] for refs in pairs for pair in refs)),
                own_mentions={
                    row.item.id: len(set().union(*(carriers[pair] for pair in refs)))
                    for row, refs in zip(group_rows, pairs, strict=True)
                },
            )
        )
    return groups


def news_score(
    *, new_sources: int, total_sources: int, relevance: int, mentions: int, best_z: float
) -> float:
    """How much an event matters today, from four readings (the weights are NEWS_WEIGHTS):
    today's coverage (damped: the 60th outlet adds little), its surge (the share of all its
    coverage that arrived today: 1.0 broke today, 0.2 is the tail of an older story), the
    card's relevance to the DX businesses (0-100) and the community's interest (posts about
    it, and how far the strongest stands above its platform's norm)."""
    surge = new_sources / max(total_sources, new_sources, 1)
    return (
        NEWS_WEIGHTS["coverage"] * math.log2(1 + new_sources)
        + NEWS_WEIGHTS["surge"] * surge
        + NEWS_WEIGHTS["relevance"] * max(min(relevance, 100), 0)
        + NEWS_WEIGHTS["mentions"] * math.log2(1 + mentions)
        + NEWS_WEIGHTS["z"] * max(best_z, 0.0)
    )


def _news(
    session: Session, eligible: list[Row], scorer: Scorer, mentions: Mentions
) -> list[Candidate]:
    """Events reported by at least two sources (the entry bar only), ranked by `news_score`:
    today's coverage and surge, relevance and community interest. The metrics carry what the
    writer needs to judge importance and to leave out rumours, certifications and reviews: the
    lead card's signal type, impact and scope beside the numbers."""
    folds = [
        fold
        for fold in _fold_stories([r for r in eligible if r.item.track is Track.NEWS])
        if fold.story_id is not None
    ]
    stories = _stories(session, folds)
    folds = [
        fold
        for fold in folds
        if fold.story_id in stories and stories[fold.story_id].source_count >= MIN_NEWS_SOURCES
    ]
    leads = [_lead(fold, stories[fold.story_id]) for fold in folds if fold.story_id is not None]
    cards = _cards(session, [lead.item.id for lead in leads])
    drafts: list[Candidate] = []
    for fold, lead, ids in zip(folds, leads, mentions.of(folds), strict=True):
        assert fold.story_id is not None
        story = stories[fold.story_id]
        card = cards.get(lead.item.id)
        new_sources = len({row.item.source_id for row in fold.rows})
        relevance = max(story.max_relevance or 0, (card.relevance or 0) if card else 0)
        metrics: dict[str, Any] = {
            "source_count": story.source_count,
            "new_sources": new_sources,
            "surge": round(100 * new_sources / max(story.source_count, new_sources, 1)),
            "relevance": relevance,
            "community_mentions": len(ids),
        }
        if card is not None:
            for name in ("signal_type", "impact", "scope"):
                if value := getattr(card, name):
                    metrics[name] = value
        drafts.append(
            _draft(
                "news",
                fold,
                story,
                lead,
                card,
                metrics=metrics,
                score=news_score(
                    new_sources=new_sources,
                    total_sources=story.source_count,
                    relevance=relevance,
                    mentions=len(ids),
                    best_z=mentions.best_z(ids),
                ),
            )
        )
    return _finish("news", drafts)


def _product(
    session: Session,
    start: datetime,
    end: datetime,
    eligible: list[Row],
    scorer: Scorer,
    mentions: Mentions,
) -> list[Candidate]:
    """Launch events and items: how many sources report them, then how hot the community found
    them. A single source needs a clearly above-norm post to be worth listing."""
    launch = _signal_items(session, start, end, "launch")
    folds = _fold_stories([r for r in eligible if r.item.id in launch])
    stories = _stories(session, folds)
    leads = [_lead(fold, stories.get(fold.story_id or 0)) for fold in folds]
    cards = _cards(session, [lead.item.id for lead in leads])
    drafts: list[Candidate] = []
    for fold, lead, ids in zip(folds, leads, mentions.of(folds), strict=True):
        story = stories.get(fold.story_id or 0)
        sources = story.source_count if story is not None else 1
        z_sum = mentions.z_sum(ids)
        if sources < MIN_PRODUCT_SOURCES and z_sum < MIN_PRODUCT_Z:
            continue
        drafts.append(
            _draft(
                "product",
                fold,
                story,
                lead,
                cards.get(lead.item.id),
                metrics={
                    "source_count": sources,
                    "community_mentions": len(ids),
                    "community_z": z_sum,
                },
                score=sources * 100 + z_sum,
            )
        )
    return _finish("product", drafts)


def _oss_rows(session: Session, start: datetime, end: datetime) -> list[Row]:
    """Open-source items collected in the window, and those collected earlier that a trending
    list showed again in it (a metrics snapshot taken in the window): GitHub's trending repos
    come back every day but are new items only on the first."""
    shown = select(ItemMetricSnapshot.item_id).where(
        ItemMetricSnapshot.captured_at >= start, ItemMetricSnapshot.captured_at < end
    )
    return _select_rows(
        session,
        Item.track == Track.OSS,
        Item.first_seen_at < end,
        or_(Item.first_seen_at >= start, Item.id.in_(shown)),
        ELIGIBLE,
    )


@dataclass(frozen=True)
class _Trend:
    basis: str  # metrics.basis of a backfilled candidate
    trend_rank: int
    lead: Row


def _trend_ranks(groups: Sequence[RefGroup], metrics: dict[int, dict[str, Any]]) -> list[_Trend]:
    """Groups by trending lists, in backfill order: GitHub daily ranks 1-10, GitHub weekly by
    rank, then Hugging Face by trending score. A group appears once, at its first list."""

    def best(group: RefGroup, source_key: str, field: str, *, low: bool) -> tuple[int, Row] | None:
        found = [
            (value, row)
            for row in group.rows
            if row.source_key == source_key
            and isinstance(value := metrics.get(row.item.id, {}).get(field), int)
        ]
        if not found:
            return None
        return (min if low else max)(found, key=lambda pair: pair[0])

    out: list[_Trend] = []
    taken: set[int] = set()
    daily = [
        (found, n)
        for n, g in enumerate(groups)
        if (found := best(g, GITHUB_DAILY, "rank", low=True))
    ]
    for (rank, row), n in sorted(daily, key=lambda pair: pair[0][0]):
        if rank <= TREND_DAILY_TOP:
            out.append(_Trend("github_daily", rank, row))
            taken.add(n)
    weekly = [
        (found, n)
        for n, g in enumerate(groups)
        if (found := best(g, GITHUB_WEEKLY, "rank", low=True))
    ]
    for (rank, row), n in sorted(weekly, key=lambda pair: pair[0][0]):
        if n not in taken:
            out.append(_Trend("github_weekly", rank, row))
            taken.add(n)
    hf = [
        (found, n)
        for n, g in enumerate(groups)
        if (found := best(g, HF_TRENDING, "trending", low=False))
    ]
    for place, ((_, row), n) in enumerate(sorted(hf, key=lambda pair: -pair[0][0]), start=1):
        if n not in taken:
            out.append(_Trend("hf_trending", place, row))
            taken.add(n)
    return out


def _oss(
    session: Session,
    start: datetime,
    end: datetime,
    rows: list[Row],
    scorer: Scorer,
) -> list[Candidate]:
    """Repositories (and Hugging Face models) by their star velocity, lifted by how many news
    and community items of the window point at the same one. Listings of one repository fold.
    Fewer than ten above the floor are topped up from the trending lists (B1): GitHub daily
    ranks 1-10, then GitHub weekly, then Hugging Face, after the scored ones."""
    scorer.add(rows)
    groups = _ref_groups(session, start, end, rows, OSS_REF_KINDS)
    cards = _cards(session, [row.item.id for row in rows])

    def build(group: RefGroup, lead: Row, metrics: dict[str, Any], score: float) -> Candidate:
        card = cards.get(lead.item.id)
        return Candidate(
            cid="",
            section="oss",
            key=f"item:{lead.item.id}",
            item_ids=[lead.item.id, *(r.item.id for r in group.rows if r is not lead)],
            title_ko=(card.title_ko if card is not None else None) or lead.item.title,
            summary_ko=_summary(card),
            url=lead.item.url,
            metrics=metrics,
            score=score,
            stat_rank=0,
        )

    drafts: list[Candidate] = []
    below: list[RefGroup] = []
    for group in groups:
        lead = max(
            group.rows,
            key=lambda r: (
                scorer.z.get(r.item.id, 0.0) + group.own_mentions[r.item.id] * OSS_MENTION_WEIGHT
            ),
        )
        count = len(group.mentions)
        z = max((scorer.z[r.item.id] for r in group.rows if r.item.id in scorer.z), default=None)
        if (z is None or z < MIN_OSS_Z) and count < MIN_OSS_MENTIONS:
            below.append(group)
            continue
        drafts.append(
            build(
                group,
                lead,
                {**scorer.metrics[lead.item.id], "mentions": count},
                (z or 0.0) + count * OSS_MENTION_WEIGHT,
            )
        )
    ranked = sorted(drafts, key=lambda c: -c.score)
    if len(ranked) < MIN_OSS:
        owner = {id(row): group for group in below for row in group.rows}
        for trend in _trend_ranks(below, scorer.metrics)[: MIN_OSS - len(ranked)]:
            group = owner[id(trend.lead)]
            metrics = {
                **scorer.metrics[trend.lead.item.id],
                "mentions": len(group.mentions),
                "basis": trend.basis,
                "trend_rank": trend.trend_rank,
            }
            ranked.append(build(group, trend.lead, metrics, 0.0))
    return _number("oss", ranked)


def _interview(
    session: Session, eligible: list[Row], scorer: Scorer, mentions: Mentions
) -> list[Candidate]:
    """Podcasts, newsletters and videos, and news whose headline is an interview or a talk;
    ranked by how many report on them and, for a video, how often it was watched."""
    rows = [
        row
        for row in eligible
        if row.category in INTERVIEW_CATEGORIES
        or (row.item.track is Track.NEWS and INTERVIEW_PATTERN.search(row.item.title))
    ]
    scorer.add([row for row in rows if row.operator == YOUTUBE])
    folds = _fold_stories(rows)
    stories = _stories(session, folds)
    leads = [_lead(fold, stories.get(fold.story_id or 0)) for fold in folds]
    cards = _cards(session, [lead.item.id for lead in leads])
    drafts: list[Candidate] = []
    for fold, lead, ids in zip(folds, leads, mentions.of(folds), strict=True):
        story = stories.get(fold.story_id or 0)
        reports = story.source_count if story is not None else 0
        views_z = max((scorer.z[r.item.id] for r in fold.rows if r.item.id in scorer.z), default=0)
        drafts.append(
            _draft(
                "interview",
                fold,
                story,
                lead,
                cards.get(lead.item.id),
                metrics={
                    **scorer.metrics.get(lead.item.id, {}),
                    "source_count": reports,
                    "mentions": len(ids),
                },
                score=views_z + reports + len(ids),
            )
        )
    return _finish("interview", drafts)


def _research(
    session: Session,
    start: datetime,
    end: datetime,
    eligible: list[Row],
    scorer: Scorer,
) -> list[Candidate]:
    """Papers that news or the community pointed at (by DOI or arXiv id), or that Hugging Face's
    daily papers readers voted up. Listings of one work (arXiv and Hugging Face) fold."""
    rows = [row for row in eligible if row.item.track is Track.RESEARCH_IP]
    scorer.add([row for row in rows if row.operator == HF_PAPERS])
    groups = _ref_groups(session, start, end, rows, RESEARCH_REF_KINDS)
    cards = _cards(session, [row.item.id for row in rows])
    drafts: list[Candidate] = []
    for group in groups:
        lead = max(
            group.rows,
            key=lambda r: (
                scorer.z.get(r.item.id, 0.0)
                + group.own_mentions[r.item.id] * RESEARCH_MENTION_WEIGHT
            ),
        )
        count = len(group.mentions)
        upvotes = max(
            (
                v
                for r in group.rows
                if isinstance(v := scorer.metrics.get(r.item.id, {}).get("upvotes"), int)
            ),
            default=0,
        )
        if count < 1 and upvotes < MIN_HF_UPVOTES:
            continue
        z = max((scorer.z[r.item.id] for r in group.rows if r.item.id in scorer.z), default=0.0)
        card = cards.get(lead.item.id)
        drafts.append(
            Candidate(
                cid="",
                section="research",
                key=f"item:{lead.item.id}",
                item_ids=[lead.item.id, *(r.item.id for r in group.rows if r is not lead)],
                title_ko=(card.title_ko if card is not None else None) or lead.item.title,
                summary_ko=_summary(card),
                url=lead.item.url,
                metrics={
                    **scorer.metrics.get(lead.item.id, {}),
                    "mentions": count,
                    "upvotes": upvotes,
                },
                score=count * RESEARCH_MENTION_WEIGHT + z,
                stat_rank=0,
            )
        )
    return _finish("research", drafts)


def _patent(
    session: Session,
    start: datetime,
    end: datetime,
    eligible: list[Row],
    scorer: Scorer,
    mentions: Mentions,
) -> list[Candidate]:
    """Events the cards mark as intellectual property, and patent-office publications that
    someone talked about; ranked by reports plus mentions."""
    ip = _signal_items(session, start, end, "ip")
    folds = _fold_stories([r for r in eligible if r.item.id in ip or r.category == PATENT_OFFICE])
    stories = _stories(session, folds)
    leads = [_lead(fold, stories.get(fold.story_id or 0)) for fold in folds]
    cards = _cards(session, [lead.item.id for lead in leads])
    drafts: list[Candidate] = []
    for fold, lead, ids in zip(folds, leads, mentions.of(folds), strict=True):
        story = stories.get(fold.story_id or 0)
        reports = story.source_count if story is not None else 1
        marked = any(row.item.id in ip for row in fold.rows)
        if reports < 1 or (not marked and not ids):
            continue
        drafts.append(
            _draft(
                "patent",
                fold,
                story,
                lead,
                cards.get(lead.item.id),
                metrics={"source_count": reports, "mentions": len(ids)},
                score=float(reports + len(ids)),
            )
        )
    return _finish("patent", drafts)


def _community(session: Session, eligible: list[Row], scorer: Scorer) -> list[Candidate]:
    """Community posts clearly above their own platform's norm; posts of one event give way to
    its strongest."""
    scored = [
        row for row in eligible if row.item.track is Track.COMMUNITY and row.item.id in scorer.z
    ]
    best: list[Row] = []
    for fold in _fold_stories(scored):
        top = max(fold.rows, key=lambda r: scorer.z[r.item.id])
        if scorer.z[top.item.id] >= MIN_COMMUNITY_Z:
            best.append(top)
    cards = _cards(session, [row.item.id for row in best])
    buzz = _buzz_texts(session, [row.item.id for row in best if row.item.id not in cards])
    drafts = []
    for row in best:
        card = cards.get(row.item.id)
        buzz_title, buzz_summary = buzz.get(row.item.id, (None, ""))
        drafts.append(
            Candidate(
                cid="",
                section="community",
                key=f"item:{row.item.id}",
                item_ids=[row.item.id],
                title_ko=(card.title_ko if card is not None else None)
                or buzz_title
                or row.item.title,
                summary_ko=_summary(card) or buzz_summary,
                url=row.item.url,
                metrics={**scorer.metrics[row.item.id], "platform": row.operator},
                score=scorer.z[row.item.id],
                stat_rank=0,
            )
        )
    return _finish("community", drafts)


def _ai_items(session: Session, start: datetime, end: datetime) -> set[int]:
    """Items first collected in the window whose ready card puts them in the AI field as a
    launch, a market move or an ecosystem event."""
    return set(
        session.scalars(
            select(ItemCard.item_id)
            .join(Item, Item.id == ItemCard.item_id)
            .where(
                Item.first_seen_at >= start,
                Item.first_seen_at < end,
                ItemCard.status == CardStatus.READY,
                ItemCard.field == AI_FIELD,
                ItemCard.signal_type.in_(AI_SIGNALS),
            )
        )
    )


def model_key(name: str) -> str:
    return f"model:{normalize(name)}"[:200]


def benchmark_candidates(changes: dict[str, Any]) -> list[Candidate]:
    """One draft per model from the day's leaderboard changes: a model that entered a board's
    top 20, or moved at least three places in it; a model on several boards keeps its best
    rank. Scored 100 - rank so the top of a board leads."""
    moves: list[tuple[dict[str, Any], int, int | None, bool]] = [
        (new, new["rank"], new.get("previous_rank"), True) for new in changes.get("new_models", [])
    ] + [
        (move, move["to"], move["from"], False)
        for move in changes.get("changes", [])
        if abs(move["from"] - move["to"]) >= MIN_BENCHMARK_MOVE
    ]
    best: dict[str, Candidate] = {}
    for move, rank, was, arrived in moves:
        key = model_key(move["model"])
        if key in best and best[key].metrics["rank"] <= rank:
            continue
        where = f"{move['site']} {move['board']}"
        best[key] = Candidate(
            cid="",
            section="ai",
            key=key,
            item_ids=[],
            title_ko=f"{move['model']} — {where} {rank}위",
            summary_ko=(
                f"{where} 순위표 상위권에 새로 들어와 {rank}위에 올랐다."
                if arrived
                else f"{where} 순위표에서 {was}위에서 {rank}위로 움직였다."
            ),
            url="",
            metrics={
                "basis": "benchmark",
                "site": move["site"],
                "board": move["board"],
                "rank": rank,
            }
            | ({} if was is None else {"from": was}),
            score=float(100 - rank),
            stat_rank=0,
        )
    return list(best.values())


def _ai(
    session: Session,
    start: datetime,
    end: datetime,
    eligible: list[Row],
    oss_rows: list[Row],
    oss: list[Candidate],
    scorer: Scorer,
    mentions: Mentions,
    benchmarks: dict[str, Any],
) -> list[Candidate]:
    """AI models and services: AI-field launch, market and ecosystem events (scored like
    products), the models that arrived in or moved through the leaderboards' top 20, and
    Hugging Face's trending models well above the norm that the oss section did not take."""
    marked = _ai_items(session, start, end)
    folds = _fold_stories(
        [r for r in eligible if r.item.id in marked and r.item.track in AI_TRACKS]
    )
    stories = _stories(session, folds)
    leads = [_lead(fold, stories.get(fold.story_id or 0)) for fold in folds]
    cards = _cards(session, [lead.item.id for lead in leads])
    drafts: list[Candidate] = []
    for fold, lead, ids in zip(folds, leads, mentions.of(folds), strict=True):
        story = stories.get(fold.story_id or 0)
        sources = story.source_count if story is not None else 1
        z_sum = mentions.z_sum(ids)
        if sources < MIN_AI_SOURCES and z_sum < MIN_AI_Z:
            continue
        drafts.append(
            _draft(
                "ai",
                fold,
                story,
                lead,
                cards.get(lead.item.id),
                metrics={
                    "source_count": sources,
                    "community_mentions": len(ids),
                    "community_z": z_sum,
                },
                score=sources * 100 + z_sum,
            )
        )
    drafts += benchmark_candidates(benchmarks)
    taken = {i for candidate in oss for i in candidate.item_ids}
    hf = [
        row
        for row in oss_rows
        if row.source_key == HF_TRENDING
        and row.item.id not in taken
        and scorer.z.get(row.item.id, 0.0) >= MIN_AI_HF_Z
    ]
    hf_cards = _cards(session, [row.item.id for row in hf])
    for row in hf:
        card = hf_cards.get(row.item.id)
        drafts.append(
            Candidate(
                cid="",
                section="ai",
                key=f"item:{row.item.id}",
                item_ids=[row.item.id],
                title_ko=(card.title_ko if card is not None else None) or row.item.title,
                summary_ko=_summary(card),
                url=row.item.url,
                metrics={**scorer.metrics[row.item.id], "basis": "hf_trending"},
                score=scorer.z[row.item.id],
                stat_rank=0,
            )
        )
    return _finish("ai", drafts)


def _benchmark_changes(session: Session, now: datetime) -> dict[str, Any]:
    """The leaderboards' latest moves; a failure leaves the AI section without them."""
    try:
        with session.begin_nested():
            return benchmark_changes(session, now=now)
    except Exception:  # noqa: BLE001 - the other sections do not depend on the leaderboards
        logger.exception("spotlight: benchmark changes unavailable for the ai section")
        return {"changes": [], "new_models": []}


def collect_candidates(session: Session, *, day: date, now: datetime) -> dict[str, list[Candidate]]:
    """Every section's candidates for the briefing `day`. Metrics are read as of the window end
    (the freeze time), which is also when velocity is measured; `now` is when the freeze runs.
    Engagement is scored only for the rows a section ranks by it."""
    start, end = window(day)
    eligible = _eligible_items(session, start, end)
    scorer = Scorer(session, at=end)
    mentions = Mentions(session, start, end, eligible, scorer)
    oss_rows = _oss_rows(session, start, end)
    oss = _oss(session, start, end, oss_rows, scorer)
    return {
        "news": _news(session, eligible, scorer, mentions),
        "product": _product(session, start, end, eligible, scorer, mentions),
        "ai": _ai(
            session,
            start,
            end,
            eligible,
            oss_rows,
            oss,
            scorer,
            mentions,
            _benchmark_changes(session, now),
        ),
        "oss": oss,
        "interview": _interview(session, eligible, scorer, mentions),
        "community": _community(session, eligible, scorer),
        "research": _research(session, start, end, eligible, scorer),
        "patent": _patent(session, start, end, eligible, scorer, mentions),
    }
