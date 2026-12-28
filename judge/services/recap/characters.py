"""The private priority order and topic taxonomy for Wrapped 2026."""

from collections import Counter

FAMILIES = {
    "dp": "dp-alien-trick dp-bitmask dp-cc dp-convexhull dp-count dp-dag dp-digit dp-dnc dp-general dp-knuth dp-matrix dp-permutation dp-slope dp-sos dp-swap-label dp-tree".split(),
    "graph": "graph dfsbfspfs articulation-point bridge bcc block-cut-tree scc tarjan topo-sort 2-sat cycle euler-path function-graph hamilton-cycle kruskal mst max-clique planar-graph kirchoff tree binary-lifting centroid euler-tour hld lca tree-isomorphism small-to-large bellman-ford bfs-01 dijkstra floyd-warshall spfa flow-demands flow-general flow-mincost gomory-hu-tree matching-bipartie matching-general matching-hall matching-hungarian matching-konig".split(),
    "ds": "segtree-2d segtree-beats segtree-dynamic segtree-general segtree-persistent segtree-walk deque dsu dsu-roll-back fenwick-tree fenwick-tree-2d lichao-tree linked-list monotonic-queue queue rmq rmq-2d sparse-table stack treap/splay offline mo-general mo-tree mo-update sqrt-decomposition".split(),
    "math": "chinese-remainder extgcd mobius modular modular-inverse primality-test sieve sieve-segment math bignum fft/ntt gauss-elimination lagrange-inter matrixmul mathVenn combinatorics counting inclusion-exclusion probability".split(),
    "geometry": "geometry convex-hull inversive-geometry kd-tree picks-theorem polygon-triangulatio voronoi".split(),
    "string": "string aho-corasick hashing kmp manacher suffix-array trie z-function".split(),
    "greedy": "greedy".split(),
    "game": "game-ad-hoc game-minimax game-nim game-sprague-grundy".split(),
}
FAMILY_BY_TAG = {tag: k for k, tags in FAMILIES.items() for tag in tags}


def family_count(problems):
    """Match each family to a different solved problem, including multi-tag tasks."""
    matched = {}

    def assign(tags, seen):
        for family in tags - seen:
            seen.add(family)
            if family not in matched or assign(matched[family], seen):
                matched[family] = tags
                return True
        return False

    for tags in problems:
        assign(tags, set())
        if len(matched) == len(FAMILIES):
            break
    return len(matched)


def rating_signals(rating, metrics):
    if len(rating.get("results", [])) < 3:
        return
    path = [r["value"] for r in rating["results"]]
    if "baseline" in rating:
        path.insert(0, rating["baseline"]["value"])
    elif not rating.get("debut"):
        return
    peak = path[0]
    low = peak
    for value in path[1:]:
        low = min(low, value)
        if value >= peak:
            metrics["recovery"] = max(metrics["recovery"], peak - low)
            peak = low = value
    if path[-1] > max(path[:-1]):
        metrics["increases"] = sum(a < b for a, b in zip(path, path[1:]))


# Each entry names the statistic explaining the award and its qualifying threshold.
RULES = (
    ("final_boss", "top_tenth", 3),
    ("dragon_slayer", "elite_solves", 3),
    ("phoenix_reborn", "recovery", 75),
    ("deadline_hunter", "late_contests", 2),
    ("code_mentor", "mentoring", 2),
    ("problem_architect", "authored_problems", 2),
    ("contest_director", "played_hosts", 2),
    ("rising_star", "increases", 2),
    ("algorithm_wizard", "hard_families", 4),
    ("language_master", "solve_languages", 3),
    ("ac_sniper", "precision", 65),
    ("ac_machine", "new_full", 150),
    ("the_unbreakable", "persistent_solves", 10),
    ("knowledge_seeker", "learning_units", 3),
    ("full_score_hunter", "conversion", 70),
    ("contest_warrior", "live", 10),
    ("early_bird", "mornings", 3),
    ("night_owl", "nights", 3),
    ("the_marathoner", "regular_days", 12),
    ("the_explorer", "areas", 3),
    ("the_speedrunner", "best_day", 5),
)
CHARACTERS = {key for key, _, _ in RULES} | {"new_adventurer", "hidden_gem"}


def choose(metrics, newcomer):
    scores = Counter(metrics)
    for key, metric, minimum in RULES:
        if key == "contest_warrior" and scores["main_live"] >= 5:
            return key, "main_live", scores["main_live"]
        if key == "code_mentor" and scores["courses_created"]:
            return key, "courses_created", scores["courses_created"]
        if scores[metric] >= minimum:
            return key, metric, scores[metric]
    return ("new_adventurer" if newcomer else "hidden_gem"), None, None
