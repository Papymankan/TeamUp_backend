from dataclasses import dataclass
from heapq import heappush, heapreplace


@dataclass(frozen=True)
class RankedRecommendation:
    user_id: int
    opportunity_id: int
    similarity_score: float
    user_rank: int | None = None
    opportunity_rank: int | None = None


def _offer(groups, group_id, counterpart_id, score, limit):
    heap = groups.setdefault(group_id, [])
    entry = (score, -counterpart_id)
    if len(heap) < limit:
        heappush(heap, entry)
    elif entry > heap[0]:
        heapreplace(heap, entry)


def rank_recommendations(scored_pairs, limit=30):
    if limit < 1:
        raise ValueError("limit must be positive")
    users, opportunities = {}, {}
    for user_id, opportunity_id, score in scored_pairs:
        _offer(users, user_id, opportunity_id, score, limit)
        _offer(opportunities, opportunity_id, user_id, score, limit)

    selected = {}
    for user_id, heap in users.items():
        for rank, (score, neg_opportunity_id) in enumerate(sorted(heap, reverse=True), 1):
            opportunity_id = -neg_opportunity_id
            selected[(user_id, opportunity_id)] = [score, rank, None]
    for opportunity_id, heap in opportunities.items():
        for rank, (score, neg_user_id) in enumerate(sorted(heap, reverse=True), 1):
            user_id = -neg_user_id
            entry = selected.setdefault((user_id, opportunity_id), [score, None, None])
            entry[2] = rank
    return [RankedRecommendation(user_id, opportunity_id, *values) for (user_id, opportunity_id), values in sorted(selected.items())]
