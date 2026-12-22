"""Benchmark 4: semantic cache quality.

Offline mode (default) uses the same embedding model and normalization as the
gateway, with no servers needed:

  * positives: per intent group, the first phrasing is "cached"; the other three are
    queries. A query is a correct hit if its nearest cached entry is from its own group
    and the similarity >= threshold. A nearest entry from a DIFFERENT group above the
    threshold is a wrong answer (counted as a false positive).
  * near-misses: "a" is cached, "b" is asked. Any similarity >= threshold is a false
    positive (similar wording, different intent: the cache would give a wrong answer).

Pick the threshold with the best hit rate where the false-positive rate is <= 1 %.

  uv run python benchmarks/cache_eval/run_eval.py
  uv run python benchmarks/cache_eval/run_eval.py --thresholds 0.85 0.88 0.90 0.93 0.95

Gateway mode measures hit vs miss latency and tokens saved through a running stack
(semantic cache on). Use a new tenant, so the cache starts empty. Only the misses call
the provider (one per group), because free plans allow few requests per day.
On Windows use 127.0.0.1: Docker's "localhost" relay adds ~40 ms to every POST.

  uv run python benchmarks/cache_eval/run_eval.py --gateway http://127.0.0.1:8080 \
      --key ak_live_...
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))

from aegis_gateway.cache.eligibility import normalize  # noqa: E402
from aegis_gateway.cache.recheck import ALL_RULES, HitVerifier  # noqa: E402
from aegis_gateway.pii import mask_text  # noqa: E402


def load(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    groups, near = [], []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        (groups if row["type"] == "group" else near).append(row)
    return groups, near


def prep(text: str) -> str:
    """Exactly what the gateway embeds: PII-masked, then normalized."""
    return normalize(mask_text(text))


def embed_all(texts: list[str], model: str) -> np.ndarray:
    from fastembed import TextEmbedding

    m = TextEmbedding(model_name=model)
    vecs = np.array(list(m.embed([prep(t) for t in texts])), dtype=np.float32)
    return vecs / np.linalg.norm(vecs, axis=1, keepdims=True)


def offline(args: argparse.Namespace) -> str:
    groups, near = load(Path(args.dataset))
    anchors = [g["texts"][0] for g in groups]
    queries = [(gi, t) for gi, g in enumerate(groups) for t in g["texts"][1:]]
    t0 = time.perf_counter()
    A = embed_all(anchors, args.model)
    Q = embed_all([t for _, t in queries], args.model)
    NA = embed_all([n["a"] for n in near], args.model)
    NB = embed_all([n["b"] for n in near], args.model)
    embed_s = time.perf_counter() - t0

    sims = Q @ A.T  # query x anchor
    pair_sim = (NA * NB).sum(axis=1)

    # signatures, exactly as the gateway computes and stores them
    variants: dict[str, HitVerifier | None] = {
        "cosine only": None,
        "re-check (all rules)": HitVerifier("eval-key"),
        "re-check without substitution": HitVerifier("eval-key", ALL_RULES - {"substitution"}),
        # the antonym list was written after seeing this near-miss set, so this
        # variant shows how much of the result rests on hand-picked pairs
        "re-check without antonym list": HitVerifier("eval-key", ALL_RULES - {"antonym"}),
    }
    sig_v = HitVerifier("eval-key")
    sig_anchor = [sig_v.signature(prep(t)) for t in anchors]
    sig_query = [sig_v.signature(prep(t)) for _, t in queries]
    sig_na = [sig_v.signature(prep(n["a"])) for n in near]
    sig_nb = [sig_v.signature(prep(n["b"])) for n in near]

    def serve(i: int, thr: float, v: HitVerifier | None) -> int | None:
        """Anchor served for query i: like the gateway, the nearest K above the
        threshold, first one that passes the re-check."""
        order = np.argsort(-sims[i])[: args.candidates]
        for j in order:
            if sims[i, j] < thr:
                break
            if v is None or v.reject_reason(sig_anchor[j], sig_query[i]) is None:
                return int(j)
        return None

    lines = [
        "# Cache quality: semantic threshold sweep\n",
        f"Model `{args.model}`, {len(groups)} intent groups x {len(groups[0]['texts'])} "
        f"phrasings ({len(queries)} positive queries), {len(near)} near-miss pairs, "
        f"{args.candidates} candidates re-checked per lookup. "
        f"Run {datetime.now(UTC):%Y-%m-%d %H:%M} UTC; embedding took {embed_s:.1f} s.\n",
        "Near-miss FP rate counts wrong-group answers too (just as wrong). Target: <= 1 %.\n",
        "| variant | threshold | hit rate | wrong-group hits | near-miss FPs | FP rate |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    chosen: dict[str, tuple[float, int]] = {}
    for name, v in variants.items():
        for thr in args.thresholds:
            correct = wrong = 0
            for i, (gi, _) in enumerate(queries):
                j = serve(i, thr, v)
                if j is not None:
                    correct += j == gi
                    wrong += j != gi
            nm_fp = sum(
                1
                for k in range(len(near))
                if pair_sim[k] >= thr
                and (v is None or v.reject_reason(sig_na[k], sig_nb[k]) is None)
            )
            fp_rate = (nm_fp + wrong) / len(near)
            lines.append(
                f"| {name} | {thr:.2f} | {correct / len(queries):.1%} | {wrong} "
                f"| {nm_fp} / {len(near)} | {fp_rate:.2%} |"
            )
            if fp_rate <= 0.01 and (name not in chosen or correct > chosen[name][1]):
                chosen[name] = (thr, correct)

    lines += ["", "## Best threshold per variant (highest hit rate with FP <= 1 %)", ""]
    for name in variants:
        if name in chosen:
            thr, correct = chosen[name]
            lines.append(f"- **{name}**: {thr:.2f} -> {correct / len(queries):.1%} hit rate")
        else:
            lines.append(f"- **{name}**: no threshold met FP <= 1 %")

    # the pairs a reviewer should look at: what cosine alone would serve wrongly
    v_all = variants["re-check (all rules)"]
    assert v_all is not None
    worst = sorted(range(len(near)), key=lambda k: -pair_sim[k])[:12]
    lines += [
        "",
        "## Closest near-miss pairs",
        "",
        "| similarity | cached | asked | re-check |",
        "| --- | --- | --- | --- |",
    ]
    for k in worst:
        why = v_all.reject_reason(sig_na[k], sig_nb[k]) or "PASSES"
        lines.append(f"| {pair_sim[k]:.3f} | {near[k]['a']} | {near[k]['b']} | {why} |")

    thr = chosen.get("re-check (all rules)", (args.thresholds[0], 0))[0]
    lost = [
        (float(sims[i].max()), t, anchors[gi], v_all.reject_reason(sig_anchor[gi], sig_query[i]))
        for i, (gi, t) in enumerate(queries)
        if sims[i, gi] >= thr and serve(i, thr, v_all) is None
    ]
    lines += [
        "",
        f"## Paraphrases the re-check rejected at {thr:.2f} ({len(lost)}; safe misses)",
        "",
        "| similarity | asked | cached phrasing | rule |",
        "| --- | --- | --- | --- |",
    ]
    for s, t, a, why in sorted(lost, key=lambda x: -x[0])[:20]:
        lines.append(f"| {s:.3f} | {t} | {a} | {why} |")
    return "\n".join(lines) + "\n"


def predicted_hits(groups: list[dict[str, Any]], model: str, threshold: float) -> list[list[str]]:
    """Per group, the rephrasings the offline sweep serves from the cache.

    Gateway mode asks only these: the hit RATE is measured offline, and every other
    rephrasing would spend a provider call without adding a hit to time.
    """
    A = embed_all([g["texts"][0] for g in groups], model)
    v = HitVerifier("eval-key")
    out = []
    for gi, g in enumerate(groups):
        anchor = v.signature(prep(g["texts"][0]))
        sims = embed_all(g["texts"][1:], model) @ A[gi]
        out.append(
            [
                t
                for t, sim in zip(g["texts"][1:], sims, strict=True)
                if sim >= threshold and v.reject_reason(anchor, v.signature(prep(t))) is None
            ]
        )
    return out


def gateway(args: argparse.Namespace) -> str:
    import httpx

    all_groups, _ = load(Path(args.dataset))
    step = max(1, len(all_groups) // args.groups)
    groups = all_groups[::step][: args.groups]  # spread over the whole set
    rephrased = predicted_hits(groups, args.model, args.hit_threshold)
    hdr = {"Authorization": f"Bearer {args.key}"}
    lat: dict[str, list[float]] = {"MISS": [], "HIT-EXACT": [], "HIT-SEMANTIC": []}
    spent = saved = unexpected = failed = 0

    with httpx.Client(base_url=args.gateway, headers=hdr, timeout=60) as c:

        def ask(text: str) -> tuple[str, float, int]:
            body = {
                "model": args.alias,
                "temperature": 0,
                "messages": [{"role": "user", "content": text}],
            }
            t0 = time.perf_counter()
            r = c.post("/v1/chat/completions", json=body)
            ms = (time.perf_counter() - t0) * 1000
            if r.status_code >= 500:  # no provider answered: nothing to time
                return "FAILED", ms, 0
            r.raise_for_status()
            tokens = int((r.json().get("usage") or {}).get("total_tokens", 0))
            return r.headers.get("x-aegis-cache", "?"), ms, tokens

        c.get("/v1/models")  # open the connection first, so no sample includes it
        for g, others in zip(groups, rephrased, strict=True):
            t0 = time.perf_counter()
            plan = [(g["texts"][0], "MISS")]
            plan += [(g["texts"][0], "HIT-EXACT")] * args.repeats
            plan += [(t, "HIT-SEMANTIC") for t in others]
            used = 0
            for text, expected in plan:
                result, ms, tokens = ask(text)
                for _ in range(3):
                    if result != "FAILED":
                        break
                    failed += 1
                    time.sleep(35)  # let the network and the circuit breaker recover
                    result, ms, tokens = ask(text)
                if result == "FAILED":
                    raise SystemExit("the providers cannot be reached; try again later")
                lat.setdefault(result, []).append(ms)
                unexpected += result != expected
                if result.startswith("HIT"):
                    saved += tokens
                else:
                    used += tokens
                    time.sleep(0.3)  # cache writes are async; let the answer land
            spent += used
            # stay under the provider's tokens-per-minute limit
            time.sleep(max(0.0, used / args.tpm * 60 - (time.perf_counter() - t0)))
    lines = [
        "# Cache latency through the gateway\n",
        f"`{args.alias}` at {args.gateway}, run {datetime.now(UTC):%Y-%m-%d %H:%M} UTC. "
        f"{len(groups)} questions: asked once (miss), {args.repeats} exact repeats each, "
        "then the rephrasings the offline sweep predicts as hits. Whole answers, not "
        "streamed, one request at a time.\n",
        "| result | n | p50 ms | p95 ms |",
        "| --- | --- | --- | --- |",
    ]
    for k, v in lat.items():
        if v:
            p95 = statistics.quantiles(v, n=20)[18] if len(v) >= 20 else max(v)
            lines.append(f"| {k} | {len(v)} | {statistics.median(v):.1f} | {p95:.1f} |")
    lines.append(f"\nTokens: {spent} spent on misses, {saved} saved by hits.")
    lines.append(
        f"Failed tries (no provider reached; waited, then asked again): {failed}. "
        f"Answers with another cache result than expected: {unexpected}.\n"
    )
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=str(HERE / "dataset.jsonl"))
    ap.add_argument("--model", default="BAAI/bge-small-en-v1.5")
    ap.add_argument(
        "--thresholds", type=float, nargs="+", default=[0.80, 0.83, 0.85, 0.88, 0.90, 0.93, 0.95]
    )
    ap.add_argument("--candidates", type=int, default=3, help="like AEGIS_CACHE_CANDIDATES")
    ap.add_argument("--gateway", help="base URL of a running gateway (latency mode)")
    ap.add_argument("--key")
    ap.add_argument("--alias", default="aegis-fast")
    ap.add_argument("--groups", type=int, default=20, help="gateway mode: provider calls made")
    ap.add_argument("--repeats", type=int, default=3, help="gateway mode: exact repeats each")
    ap.add_argument("--hit-threshold", type=float, default=0.90, help="the gateway's threshold")
    ap.add_argument(
        "--tpm", type=int, default=7000, help="provider tokens per minute to stay under"
    )
    ap.add_argument("--out", default=str(HERE / "results.md"))
    args = ap.parse_args()
    report = gateway(args) if args.gateway else offline(args)
    print(report)
    out = Path(args.out if not args.gateway else str(HERE / "results_gateway.md"))
    out.write_text(report, encoding="utf-8")
    print(f"written to {out}")


if __name__ == "__main__":
    main()
