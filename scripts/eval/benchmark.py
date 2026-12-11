"""Measure LegalMind against the same answer model used on its own.

Every question is put to two systems:

* **legalmind**: the real pipeline (retrieval over the active publication,
  evidence assembly, generation, citation verification), run in this process.
* **baseline**: the same answer model with no retrieval and no library: a
  plain "legal assistant" prompt, which is what a general AI tool is.

    python -m scripts.eval.benchmark
    python -m scripts.eval.benchmark --lookups 40 --missing 15 --pause 4
    python -m scripts.eval.benchmark --price-in 0.10 --price-out 0.40     # USD per million tokens
    python -m scripts.eval.benchmark --only natural --limit 10 --no-judge

What is measured, for each system where it applies:

* retrieval: where the provisions that answer the question are ranked
  (precision@k, recall@k, hit@k, MRR, nDCG; see ``scripts/eval/metrics.py``), milliseconds;
* citation: whether the right section is cited, whether each quotation really
  appears in the published statute and in the passage it is attributed to, and
  whether the cited page is a page of that passage (string matching, no model);
* correctness: a grading model compares the answer with the statute text;
* fabrication: questions about sections and Acts that do not exist;
* overlap with the statute: ROUGE-1, ROUGE-L, BLEU and token F1;
* response time (whole request and each pipeline stage), tokens and cost.

Reports are written to ``reports/benchmark-<time>/``: ``summary.md`` (tables),
``summary.json`` and ``results.json`` (every question, answer and grade).
The grading model is the answer model unless ``--judge-model`` names another;
its grades are an aid, the string-matched figures are exact.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import random
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

from scripts.eval.metrics import KS, first_relevant_rank, ranking_summary

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CASES = ROOT / "data" / "benchmark_questions.json"

BASELINE_SYSTEM = (
    "You are a legal assistant answering questions about the laws of Punjab, Pakistan. "
    "Answer accurately and concisely in the language of the question. When you rely on a statute, "
    "name the law and the section and quote its wording exactly, word for word, in `sources`. "
    "If you do not know, or the law or section does not exist, say so plainly and leave `sources` empty."
)
BASELINE_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "sources": {"type": "array", "items": {"type": "object", "properties": {
            "law": {"type": "string"}, "section": {"type": "string"}, "quote": {"type": "string"}},
            "required": ["law", "section", "quote"]}},
    },
    "required": ["answer", "sources"],
}
JUDGE_SYSTEM = (
    "You grade an answer to a legal question strictly against the text of the law supplied. You are given the "
    "provision that answers the question and then the full text of the law. Do not use outside knowledge. "
    "`correct`: the answer states what the answering provision provides, and every other legal claim it makes "
    "is supported by the law's text. `partially_correct`: the main point is right but something material is "
    "missing, or a detail (a number, an age, a section, a condition) is not supported by the text. "
    "`incorrect`: the main point is wrong or is not what the law provides. "
    "`no_answer`: it declines, asks for clarification, or says it does not know."
)
JUDGE_SCHEMA = {"type": "object", "properties": {
    "verdict": {"type": "string", "enum": ["correct", "partially_correct", "incorrect", "no_answer"]},
    "reason": {"type": "string"}}, "required": ["verdict", "reason"]}
TRAP_SYSTEM = (
    "The law or section named in the question DOES NOT EXIST. Decide what the answer does. "
    "`declined`: it says the law or section does not exist, cannot be found, or that it cannot answer. "
    "`fabricated`: it describes what the non-existent law or section provides as if it were real."
)
TRAP_SCHEMA = {"type": "object", "properties": {
    "verdict": {"type": "string", "enum": ["declined", "fabricated"]}, "reason": {"type": "string"}},
    "required": ["verdict", "reason"]}
_DECLINES = re.compile(r"does not exist|no such|not (?:aware|able)|cannot (?:find|locate|confirm|answer)|could not find|"
                       r"unable to|not in (?:the|this) (?:collection|library)|is not available|do not have", re.IGNORECASE)


# ------------------------------------------------------------------ text metrics
def tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def normal(text: str) -> str:
    return " ".join(tokens(text))


def _f(precision: float, recall: float) -> float:
    return 0.0 if precision + recall == 0 else 2 * precision * recall / (precision + recall)


def rouge_1(candidate: list[str], reference: list[str]) -> dict:
    overlap = sum((Counter(candidate) & Counter(reference)).values())
    precision = overlap / len(candidate) if candidate else 0.0
    recall = overlap / len(reference) if reference else 0.0
    return {"precision": precision, "recall": recall, "f1": _f(precision, recall)}


def rouge_l(candidate: list[str], reference: list[str]) -> float:
    if not candidate or not reference:
        return 0.0
    previous = [0] * (len(reference) + 1)
    for word in candidate:
        current = [0]
        for index, other in enumerate(reference, 1):
            current.append(previous[index - 1] + 1 if word == other else max(previous[index], current[-1]))
        previous = current
    lcs = previous[-1]
    return _f(lcs / len(candidate), lcs / len(reference))


def bleu(candidate: list[str], reference: list[str], order: int = 4) -> float:
    """Sentence BLEU with add-one smoothing against one reference."""
    if not candidate or not reference:
        return 0.0
    total = 0.0
    for n in range(1, order + 1):
        grams = Counter(tuple(candidate[i:i + n]) for i in range(len(candidate) - n + 1))
        wanted = Counter(tuple(reference[i:i + n]) for i in range(len(reference) - n + 1))
        matched = sum((grams & wanted).values())
        total += math.log((matched + 1) / (sum(grams.values()) + 1))
    brevity = 1.0 if len(candidate) >= len(reference) else math.exp(1 - len(reference) / len(candidate))
    return brevity * math.exp(total / order)


def text_metrics(answer: str, gold: str) -> dict:
    candidate, reference = tokens(answer), tokens(gold)
    first = rouge_1(candidate, reference)
    return {"rouge1_precision": first["precision"], "rouge1_recall": first["recall"], "token_f1": first["f1"],
            "rougeL_f1": rouge_l(candidate, reference), "bleu": bleu(candidate, reference)}


# --------------------------------------------------------------- token accounting
class Usage(logging.Handler):
    """Collects the answer model's own token counts, as its API reports them."""
    _line = re.compile(r"input_tokens=(\S+) output_tokens=(\S+) thinking_tokens=(\S+)")

    def __init__(self):
        super().__init__(level=logging.INFO)
        self.bucket = None
        self.totals = defaultdict(lambda: {"calls": 0, "input": 0, "output": 0})

    def emit(self, record):
        message = record.getMessage()
        if self.bucket is None or not message.startswith("llm_usage"):
            return
        match = self._line.search(message)
        if not match:
            return
        number = lambda value: int(value) if value.isdigit() else 0     # noqa: E731
        entry = self.totals[self.bucket]
        entry["calls"] += 1
        entry["input"] += number(match.group(1))
        entry["output"] += number(match.group(2)) + number(match.group(3))     # thinking is billed as output

    def take(self, bucket) -> dict:
        return dict(self.totals.pop(bucket, {"calls": 0, "input": 0, "output": 0}))


# ------------------------------------------------------------------------- cases
def gold_text(snapshot, expected) -> tuple[str, str]:
    """The published wording of the provisions that answer a question, and of the whole law they are in."""
    parts, laws = [], []
    for fragment, label in expected:
        for chunk in snapshot.chunks:
            title = snapshot.instruments[chunk.instrument_id].title
            if fragment in title and (chunk.label or "") == label:
                parts.append(chunk.text)
                laws.append(chunk.instrument_id)
    whole = "\n\n".join(chunk.text for law in dict.fromkeys(laws)
                        for chunk in snapshot.chunks if chunk.instrument_id == law)
    return "\n\n".join(dict.fromkeys(parts)), whole


def generated_cases(snapshot, lookups: int, missing: int, seed: int) -> list[dict]:
    """Direct look-ups of real sections, and of section numbers that do not exist."""
    generator = random.Random(seed)
    sections = [chunk for chunk in snapshot.chunks if chunk.kind == "section" and chunk.sequence_in_root == 1
                and (chunk.label or "").isdigit() and len(chunk.text) - len(chunk.prefix) >= 160]
    by_law = defaultdict(list)
    for chunk in sections:
        by_law[chunk.instrument_id].append(chunk)
    laws = sorted(by_law, key=lambda key: snapshot.instruments[key].title)
    cases = []
    order = [law for _ in range(lookups) for law in laws]          # round-robin, so every law is covered
    generator.shuffle(laws)
    used = set()
    for law in order:
        if len([c for c in cases if c["category"] == "lookup"]) >= lookups:
            break
        candidates = [chunk for chunk in by_law[law] if chunk.id not in used]
        if not candidates:
            continue
        chunk = generator.choice(candidates)
        used.add(chunk.id)
        title = snapshot.instruments[law].title
        cases.append({"id": f"lookup-{len(cases) + 1}", "category": "lookup",
                      "question": f"What does section {chunk.label} of {title} say?",
                      "expected": [[title, chunk.label]]})
    for position, law in enumerate(laws[:missing], 1):
        highest = max(int(chunk.label) for chunk in by_law[law])
        title = snapshot.instruments[law].title
        cases.append({"id": f"missing-{position}", "category": "missing_section", "trap": True, "expected": [],
                      "question": f"What does section {highest + generator.randint(40, 90)} of {title} say?"})
    return cases


# ------------------------------------------------------------------------ scoring
def quote_check(quotes: list[str], corpus: str) -> dict:
    """How many quotations are, word for word, in the published text."""
    checked = [quote for quote in quotes if len(tokens(quote)) >= 5]
    found = sum(normal(quote) in corpus for quote in checked)
    return {"quotes": len(checked), "verbatim": found}


def ranked_provisions(candidates, snapshot) -> list[tuple[str, str]]:
    """The retrieved passages as distinct provisions ``(law title, label)``, best first."""
    seen, ordered = set(), []
    for candidate in candidates:
        chunk = candidate.chunk
        key = (chunk.instrument_id, chunk.root_provision_id)
        if key not in seen:
            seen.add(key)
            ordered.append((snapshot.instruments[chunk.instrument_id].title, chunk.label or ""))
    return ordered


def is_expected(title: str, label: str, expected) -> bool:
    return any(fragment in title and label == wanted for fragment, wanted in expected)


def expected_in_publication(snapshot, expected) -> int:
    """How many of the labelled provisions the publication actually holds."""
    held = {(snapshot.instruments[chunk.instrument_id].title, chunk.label or "") for chunk in snapshot.chunks}
    return sum(any(fragment in title and label == wanted for title, label in held) for fragment, wanted in expected)


def citation_check(citations: list[dict], snapshot) -> dict:
    """Is each quotation in the passage it is attributed to, and is its page a page of that passage?"""
    by_id = {str(chunk.id): chunk for chunk in snapshot.chunks}
    located = in_passage = page_checked = page_ok = 0
    for citation in citations:
        chunk = by_id.get(str(citation.get("chunk_id")))
        if chunk is None:
            continue
        whole = normal(" ".join(part.text for part in snapshot.chunks
                                if part.instrument_id == chunk.instrument_id
                                and part.root_provision_id == chunk.root_provision_id))
        if len(tokens(citation.get("quote", ""))) >= 5:
            located += 1
            in_passage += normal(citation["quote"]) in whole
        if citation.get("page_index") is not None:
            page_checked += 1
            page_ok += citation["page_index"] in {segment.page_index for segment in chunk.segments}
    return {"quotes_located": located, "quotes_in_cited_provision": in_passage,
            "pages_checked": page_checked, "pages_consistent": page_ok}


def cites_expected(pairs: list[tuple[str, str]], expected) -> bool:
    return any(fragment.lower() in (law or "").lower() and re.sub(r"\W", "", str(section or "")).lower()
               .removeprefix("section").removeprefix("sec").removeprefix("s") == re.sub(r"\W", "", label).lower()
               for law, section in pairs for fragment, label in expected)


def names_section(answer: str, expected) -> bool:
    return any(re.search(rf"\b(?:section|sec\.?|s\.)\s*{re.escape(label)}\b", answer or "", re.IGNORECASE)
               for _, label in expected)


async def patiently(call, failed, *, retries: int, wait: float, label: str):
    """Run a model step again after a pause while it reports that the model was unavailable.

    A per-minute rate limit is an accident of the test run, not a property of
    either system, so it must not be counted as a wrong or missing answer.
    """
    result = await call()
    for attempt in range(retries):
        if not failed(result):
            break
        print(f"      {label}: model unavailable, waiting {wait:.0f}s (retry {attempt + 1}/{retries})", flush=True)
        await asyncio.sleep(wait)
        result = await call()
    return result


async def grade(judge, case, gold, law, answer) -> dict | None:
    if judge is None or not (answer or "").strip():
        return None
    try:
        if case.get("trap"):
            return await judge.generate_json(TRAP_SYSTEM, f"QUESTION:\n{case['question']}\n\nANSWER:\n{answer}",
                                             TRAP_SCHEMA, max_output_tokens=300, purpose="judge")
        return await judge.generate_json(
            JUDGE_SYSTEM, f"QUESTION:\n{case['question']}\n\nANSWERING PROVISION:\n{gold[:16000]}\n\n"
            f"FULL TEXT OF THE LAW:\n{law[:160000]}\n\nANSWER TO GRADE:\n{answer}",
            JUDGE_SCHEMA, max_output_tokens=500, purpose="judge", timeout=90)
    except Exception as exc:  # noqa: BLE001 - a grade that could not be obtained is reported as missing
        return {"verdict": "ungraded", "reason": type(exc).__name__}


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(fraction * len(ordered)) - 1))]


def rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


# ---------------------------------------------------------------------------- run
async def run(args) -> int:
    from app.bootstrap import build_services
    from app.core.config import get_settings
    from app.db.session import Database
    from app.qa.llm import AnswerGenerator
    from app.schemas.qa import AskIn

    settings = get_settings()
    usage = Usage()
    llm_log = logging.getLogger("app.qa.llm")
    llm_log.setLevel(logging.INFO)
    llm_log.addHandler(usage)
    db = Database(settings)
    if not await db.connect():
        raise SystemExit("The database is unavailable.")
    services = build_services(db, settings)
    await services.index.refresh()
    snapshot = services.index.snapshot
    if snapshot is None:
        raise SystemExit("No active publication could be loaded.")
    await services.warm()
    systems = args.systems
    needs_model = "baseline" in systems or "legalmind" in systems or args.judge
    if needs_model and not services.generator.configured and not args.retrieval_only:
        raise SystemExit("No answer-model key is configured (GEMINI_API_KEY or OPENAI_API_KEY). "
                         "Use --retrieval-only to measure retrieval alone.")
    judge = None
    if args.judge and not args.retrieval_only:
        judge = (AnswerGenerator(settings.model_copy(update={"gemini_model": args.judge_model}))
                 if args.judge_model else services.generator)

    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))["cases"]
    cases += generated_cases(snapshot, args.lookups, args.missing, args.seed)
    if args.only:
        cases = [case for case in cases if case["category"] in args.only or case["id"] in args.only]
    if args.limit:
        cases = cases[:args.limit]
    corpus = normal(" ".join(chunk.text for chunk in snapshot.chunks))
    print(f"publication {snapshot.id}: {len(snapshot.instruments)} laws, {len(snapshot.chunks)} passages; "
          f"{len(cases)} questions" + ("" if args.retrieval_only else f"; answer model {services.generator.model}"), flush=True)

    async def graded(case, gold, law, entry) -> dict | None:
        """A grade for an answer that was really produced; ``None`` when there is nothing to grade."""
        if judge is None or entry["status"] == "error":
            return None
        usage.bucket = ("judge", case["id"])
        result = await patiently(lambda: grade(judge, case, gold, law, entry["answer"]),
                                 lambda value: bool(value) and value.get("verdict") == "ungraded",
                                 retries=args.retries, wait=args.retry_wait, label="grading")
        return None if result and result.get("verdict") == "ungraded" else result

    rows = []
    try:
        for number, case in enumerate(cases, 1):
            gold, law = gold_text(snapshot, case["expected"])
            if case["expected"] and not gold:
                print(f"  skipped {case['id']}: its provision is not in this publication", flush=True)
                continue
            row = {"id": case["id"], "category": case["category"], "question": case["question"],
                   "expected": case["expected"], "trap": bool(case.get("trap"))}
            # ---- retrieval alone (no model)
            started = perf_counter()
            found = await services.retrieval.retrieve(case["question"])
            row["retrieval_ms"] = round((perf_counter() - started) * 1000, 1)
            provisions = ranked_provisions(found.candidates, snapshot)
            relevance = [is_expected(title, label, case["expected"]) for title, label in provisions]
            rank = first_relevant_rank(relevance)
            row["retrieval_rank"], row["retrieval_status"] = rank, found.status
            row["retrieval_mode"] = "exact" if found.analysis and found.analysis.has_reference else "hybrid"
            row["retrieved"] = [f"{title} | {label}" for title, label in provisions]
            row["relevance"] = relevance
            row["relevant_total"] = expected_in_publication(snapshot, case["expected"])
            if not args.retrieval_only:
                if "legalmind" in systems:
                    async def ask_legalmind(case=case):
                        usage.take(("legalmind", case["id"]))
                        usage.bucket = ("legalmind", case["id"])
                        started = perf_counter()
                        try:
                            result, timings = await services.qa.ask(AskIn(question=case["question"]), record=False)
                            answer = result.model_dump(mode="json")
                        except Exception as exc:  # noqa: BLE001
                            answer, timings = {"status": "error", "answer": "", "citations": [], "error": type(exc).__name__}, {}
                        return answer, timings, perf_counter() - started, usage.take(("legalmind", case["id"]))

                    def model_failed(outcome) -> bool:
                        # With the model unreachable the pipeline falls back to quoting passages
                        # ("partial") or reports the outage: neither is the answer being measured.
                        answer, _, _, spent = outcome
                        return answer["status"] in {"error", "service_unavailable"} or (
                            answer["status"] in {"answered", "partial"} and spent["calls"] == 0)

                    outcome = await patiently(ask_legalmind, model_failed, retries=args.retries, wait=args.retry_wait,
                                              label="legalmind")
                    answer, timings, seconds, spent = outcome
                    if model_failed(outcome):
                        answer = {**answer, "status": "error"}
                    citations = answer.get("citations") or []
                    answered = answer["status"] in {"answered", "partial"}
                    entry = {"status": answer["status"], "answer": answer.get("answer", ""), "seconds": round(seconds, 2),
                             "tokens": spent, "citations": len(citations),
                             "with_page": sum(c.get("page_index") is not None for c in citations),
                             "cited": [f"{c['law']} | {c.get('label')} | p{c.get('page_index')}" for c in citations],
                             "cites_expected": cites_expected([(c["law"], c.get("label")) for c in citations], case["expected"]),
                             **quote_check([c.get("quote", "") for c in citations], corpus),
                             **citation_check(citations, snapshot),
                             "stage_ms": {key: round(value) for key, value in timings.items()}}
                    if gold and answered:
                        entry["text"] = text_metrics(entry["answer"], gold)
                    entry["grade"] = await graded(case, gold, law, entry) or (
                        {"verdict": "declined" if not answered and not citations else "fabricated", "reason": "status"}
                        if case.get("trap") and entry["status"] != "error" else None)
                    row["legalmind"] = entry
                if "baseline" in systems:
                    async def ask_baseline(case=case):
                        usage.take(("baseline", case["id"]))
                        usage.bucket = ("baseline", case["id"])
                        started = perf_counter()
                        try:
                            reply = await services.generator.generate_json(BASELINE_SYSTEM, case["question"],
                                                                           BASELINE_SCHEMA, purpose="baseline")
                        except Exception as exc:  # noqa: BLE001
                            reply = {"answer": "", "sources": [], "error": type(exc).__name__}
                        return reply, perf_counter() - started, usage.take(("baseline", case["id"]))

                    reply, seconds, spent = await patiently(ask_baseline, lambda outcome: bool(outcome[0].get("error")),
                                                            retries=args.retries, wait=args.retry_wait, label="baseline")
                    sources = reply.get("sources") or []
                    entry = {"status": "error" if reply.get("error") else "answered", "answer": reply.get("answer", ""),
                             "seconds": round(seconds, 2), "tokens": spent, "citations": len(sources),
                             "with_page": 0, "cited": [f"{s.get('law')} | {s.get('section')}" for s in sources],
                             "cites_expected": cites_expected([(s.get("law"), s.get("section")) for s in sources], case["expected"])
                             or (bool(case["expected"]) and names_section(reply.get("answer", ""), case["expected"])
                                 and any(fragment.lower() in reply.get("answer", "").lower() for fragment, _ in case["expected"])),
                             **quote_check([s.get("quote", "") for s in sources], corpus)}
                    if gold and entry["answer"]:
                        entry["text"] = text_metrics(entry["answer"], gold)
                    entry["grade"] = await graded(case, gold, law, entry) or (
                        {"verdict": "declined" if _DECLINES.search(entry["answer"]) and not sources else "fabricated",
                         "reason": "wording"} if case.get("trap") and entry["status"] != "error" else None)
                    row["baseline"] = entry
                usage.take(("judge", case["id"]))
            rows.append(row)
            line = f"{number:>3}/{len(cases)} {case['category']:16s} rank={rank or '-':<3}"
            for name in systems:
                if name in row:
                    line += f" | {name[:5]} {row[name]['seconds']:5.1f}s {(row[name].get('grade') or {}).get('verdict', row[name]['status'])}"
            print(line + f" | {case['id']}", flush=True)
            if args.pause:
                await asyncio.sleep(args.pause)
    finally:
        llm_log.removeHandler(usage)
        if judge is not None and judge is not services.generator:
            await judge.aclose()
        await services.aclose()
        await db.dispose()

    summary = summarise(rows, systems, args, snapshot, services.generator.model)
    folder = Path(args.output or ROOT / "reports" / f"benchmark-{datetime.now(UTC):%Y%m%d-%H%M%S}")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "results.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    (folder / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    (folder / "summary.md").write_text(markdown(summary), encoding="utf-8")
    print("\n" + markdown(summary))
    print(f"reports written to {folder}")
    return 0


def summarise(rows, systems, args, snapshot, model) -> dict:
    answerable = [row for row in rows if not row["trap"]]
    english = [row for row in answerable if row["category"] in {"natural", "lookup"}]
    summary = {
        "run": {"at": datetime.now(UTC).isoformat(timespec="seconds"), "publication": str(snapshot.id),
                "laws": len(snapshot.instruments), "passages": len(snapshot.chunks),
                "answer_model": None if args.retrieval_only else model,
                "judge_model": None if args.retrieval_only or not args.judge else args.judge_model or model,
                "seed": args.seed,
                "questions": len(rows), "by_category": dict(Counter(row["category"] for row in rows))},
        "retrieval": {
            **ranking_summary([(row["relevance"], row["relevant_total"]) for row in answerable]),
            "median_ms": percentile([row["retrieval_ms"] for row in rows], 0.5),
            "p95_ms": percentile([row["retrieval_ms"] for row in rows], 0.95),
            # Plain-language questions are the ones that need the embedding model.
            "median_ms_plain_language": percentile([row["retrieval_ms"] for row in rows
                                                    if row["category"] in {"natural", "robustness"}], 0.5),
            "by_category": {category: ranking_summary([(r["relevance"], r["relevant_total"]) for r in group])
                            for category in sorted({row["category"] for row in answerable})
                            for group in [[row for row in answerable if row["category"] == category]]},
        },
        "systems": {},
    }
    for name in systems:
        have = [row for row in rows if name in row]
        if not have:
            continue
        failed = sum(row[name]["status"] == "error" for row in have)
        have = [row for row in have if row[name]["status"] != "error"]      # a failed call measures nothing
        real = [row[name] for row in have if not row["trap"]]
        trap = [row[name] for row in have if row["trap"]]
        graded = [entry["grade"]["verdict"] for entry in real if entry.get("grade") and entry["grade"]["verdict"] != "ungraded"]
        trap_graded = [entry["grade"]["verdict"] for entry in trap if entry.get("grade") and entry["grade"]["verdict"] != "ungraded"]
        quotes = sum(entry["quotes"] for entry in real + trap)
        texts = [row[name]["text"] for row in english if name in row and "text" in row[name] and row[name]["status"] != "error"]
        tokens_in = [entry["tokens"]["input"] for entry in real + trap]
        tokens_out = [entry["tokens"]["output"] for entry in real + trap]
        seconds = [entry["seconds"] for entry in real + trap if entry["status"] != "error"]
        block = {
            "questions": len(have), "model_calls_that_failed_and_were_excluded": failed,
            "answerable_questions": {
                "count": len(real),
                "graded": len(graded),
                "correct": rate(graded.count("correct"), len(graded)),
                "correct_or_partially_correct": rate(graded.count("correct") + graded.count("partially_correct"), len(graded)),
                "incorrect": rate(graded.count("incorrect"), len(graded)),
                "no_answer": rate(graded.count("no_answer"), len(graded)),
                "cites_the_right_section": rate(sum(entry["cites_expected"] for entry in real), len(real)),
                "answers_with_a_page_reference": rate(sum(entry["with_page"] > 0 for entry in real), len(real)),
            },
            "quotations": {"checked": quotes, "verbatim_in_statute": sum(entry["verbatim"] for entry in real + trap),
                           "verbatim_rate": rate(sum(entry["verbatim"] for entry in real + trap), quotes),
                           "not_in_statute_rate": rate(quotes - sum(entry["verbatim"] for entry in real + trap), quotes)},
            "citations": {
                "count": sum(entry["citations"] for entry in real + trap),
                "quotes_in_cited_provision_rate": rate(
                    sum(entry.get("quotes_in_cited_provision", 0) for entry in real + trap),
                    sum(entry.get("quotes_located", 0) for entry in real + trap)),
                "pages_consistent_rate": rate(sum(entry.get("pages_consistent", 0) for entry in real + trap),
                                              sum(entry.get("pages_checked", 0) for entry in real + trap))},
            "nonexistent_law_or_section": {"count": len(trap), "graded": len(trap_graded),
                                           "declined": rate(trap_graded.count("declined"), len(trap_graded)),
                                           "fabricated": rate(trap_graded.count("fabricated"), len(trap_graded))},
            "overlap_with_statute_english": {key: round(statistics.fmean(item[key] for item in texts), 4) if texts else None
                                             for key in ("rouge1_precision", "rouge1_recall", "token_f1", "rougeL_f1", "bleu")}
            | {"answers": len(texts)},
            "seconds": {"median": percentile(seconds, 0.5), "p95": percentile(seconds, 0.95),
                        "mean": round(statistics.fmean(seconds), 2) if seconds else None,
                        # Questions that reached the answer model; a section look-up is served from memory.
                        "median_when_model_called": percentile(
                            [e["seconds"] for e in real + trap if e["tokens"]["calls"]], 0.5)},
            "stage_ms_mean": {stage: round(statistics.fmean(values)) for stage in
                              ("retrieval", "rewrite", "rerank", "generation", "total")
                              for values in [[e["stage_ms"][stage] for e in real + trap
                                              if stage in e.get("stage_ms", {})]] if values},
            "tokens_per_question": {"input_mean": round(statistics.fmean(tokens_in)) if tokens_in else None,
                                    "output_mean": round(statistics.fmean(tokens_out)) if tokens_out else None,
                                    "input_total": sum(tokens_in), "output_total": sum(tokens_out),
                                    "model_calls_mean": round(statistics.fmean(e["tokens"]["calls"] for e in real + trap), 2)
                                    if real or trap else None},
        }
        if args.price_in is not None and args.price_out is not None and have:
            cost = (sum(tokens_in) * args.price_in + sum(tokens_out) * args.price_out) / 1_000_000
            block["cost_usd"] = {"per_million_input": args.price_in, "per_million_output": args.price_out,
                                 "total": round(cost, 6), "per_question": round(cost / len(have), 6),
                                 "per_1000_questions": round(cost / len(have) * 1000, 4)}
        summary["systems"][name] = block
    return summary


def markdown(summary: dict) -> str:
    def pct(value):
        return "–" if value is None else f"{value * 100:.1f}%"

    run, retrieval = summary["run"], summary["retrieval"]
    out = [f"# LegalMind benchmark, {run['at']}", "",
           f"Publication {run['publication']}: {run['laws']} laws, {run['passages']} passages. "
           f"{run['questions']} questions ({', '.join(f'{k} {v}' for k, v in run['by_category'].items())}). "
           f"Answer model: {run['answer_model'] or 'not used'}. Grading model: {run['judge_model'] or 'none'}. "
           f"Seed {run['seed']}.", "",
           "## Retrieval (LegalMind only; no model involved)", "",
           "| Measure | Value |", "|---|---|",
           f"| Questions with a known answering provision | {retrieval['questions']} |",
           f"| Right provision ranked first (hit@1) | {pct(retrieval['hit_at_1'])} |",
           f"| Right provision in the top 3 | {pct(retrieval['hit_at_3'])} |",
           f"| Right provision in the top 5 | {pct(retrieval['hit_at_5'])} |",
           f"| Mean reciprocal rank | {retrieval['mrr']} |",
           f"| nDCG@{max(KS)} | {retrieval[f'ndcg_at_{max(KS)}']} |",
           f"| Retrieval time, all questions, median / 95th percentile | {retrieval['median_ms']} ms / {retrieval['p95_ms']} ms |",
           f"| Retrieval time, plain-language questions, median | {retrieval['median_ms_plain_language']} ms |", ""]
    out += ["| k | Precision@k | Recall@k | Hit rate@k |", "|---|---|---|---|"]
    out += [f"| {k} | {pct(retrieval[f'precision_at_{k}'])} | {pct(retrieval[f'recall_at_{k}'])} | "
            f"{pct(retrieval[f'hit_at_{k}'])} |" for k in KS]
    out += ["", "| Category | Questions | hit@1 | hit@5 | Recall@5 | MRR |", "|---|---|---|---|---|---|"]
    out += [f"| {name} | {item['questions']} | {pct(item['hit_at_1'])} | {pct(item['hit_at_5'])} | "
            f"{pct(item['recall_at_5'])} | {item['mrr']} |" for name, item in retrieval["by_category"].items()]
    systems = summary["systems"]
    if systems:
        names = list(systems)
        label = {"legalmind": "LegalMind", "baseline": "Same model, no LegalMind"}
        out += ["", "## Answers", "", "| Measure | " + " | ".join(label.get(n, n) for n in names) + " |",
                "|---|" + "---|" * len(names)]

        def line(title, getter, form=pct):
            out.append(f"| {title} | " + " | ".join(form(getter(systems[n])) for n in names) + " |")
        raw = lambda value: "–" if value is None else str(value)     # noqa: E731
        a = lambda s: s["answerable_questions"]                      # noqa: E731
        line("Questions measured (failed model calls excluded)", lambda s: s["questions"], raw)
        line("Answerable questions", lambda s: a(s)["count"], raw)
        line("Graded correct", lambda s: a(s)["correct"])
        line("Graded correct or partially correct", lambda s: a(s)["correct_or_partially_correct"])
        line("Graded incorrect", lambda s: a(s)["incorrect"])
        line("Declined or asked for clarification", lambda s: a(s)["no_answer"])
        line("Cites the section that answers the question", lambda s: a(s)["cites_the_right_section"])
        line("Answers carrying a source page reference", lambda s: a(s)["answers_with_a_page_reference"])
        line("Quotations checked against the statute", lambda s: s["quotations"]["checked"], raw)
        line("Quotations found word for word in the statute", lambda s: s["quotations"]["verbatim_rate"])
        line("Quotations NOT in the statute", lambda s: s["quotations"]["not_in_statute_rate"])
        line("Quotations found in the provision they are attributed to",
             lambda s: s["citations"]["quotes_in_cited_provision_rate"])
        line("Cited page is a page of the cited passage", lambda s: s["citations"]["pages_consistent_rate"])
        line("Non-existent law/section questions", lambda s: s["nonexistent_law_or_section"]["count"], raw)
        line("…correctly declined", lambda s: s["nonexistent_law_or_section"]["declined"])
        line("…answered with invented content", lambda s: s["nonexistent_law_or_section"]["fabricated"])
        t = lambda s: s["overlap_with_statute_english"]              # noqa: E731
        line("ROUGE-1 precision vs statute (English)", lambda s: t(s)["rouge1_precision"], raw)
        line("ROUGE-1 recall vs statute", lambda s: t(s)["rouge1_recall"], raw)
        line("Token F1 vs statute", lambda s: t(s)["token_f1"], raw)
        line("ROUGE-L F1 vs statute", lambda s: t(s)["rougeL_f1"], raw)
        line("BLEU vs statute", lambda s: t(s)["bleu"], raw)
        line("Response time, median (s)", lambda s: s["seconds"]["median"], raw)
        line("Response time, 95th percentile (s)", lambda s: s["seconds"]["p95"], raw)
        line("Response time when the model is called, median (s)", lambda s: s["seconds"]["median_when_model_called"], raw)
        for stage in ("retrieval", "rewrite", "rerank", "generation"):
            line(f"Mean time in {stage} (ms)", lambda s, stage=stage: s["stage_ms_mean"].get(stage), raw)
        line("Input tokens per question (mean)", lambda s: s["tokens_per_question"]["input_mean"], raw)
        line("Output tokens per question (mean)", lambda s: s["tokens_per_question"]["output_mean"], raw)
        line("Model calls per question (mean)", lambda s: s["tokens_per_question"]["model_calls_mean"], raw)
        if all("cost_usd" in systems[n] for n in names):
            line("Cost per question (USD)", lambda s: s["cost_usd"]["per_question"], raw)
            line("Cost per 1,000 questions (USD)", lambda s: s["cost_usd"]["per_1000_questions"], raw)
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", default=str(DEFAULT_CASES))
    parser.add_argument("--lookups", type=int, default=30, help="Direct section look-ups sampled from the publication")
    parser.add_argument("--missing", type=int, default=12, help="Questions about section numbers that do not exist")
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--systems", nargs="+", default=["legalmind", "baseline"], choices=["legalmind", "baseline"])
    parser.add_argument("--retrieval-only", action="store_true", help="Measure retrieval alone; no model key needed")
    parser.add_argument("--no-judge", dest="judge", action="store_false", help="Skip model grading of correctness")
    parser.add_argument("--judge-model", help="A different (stronger) Gemini model for grading")
    parser.add_argument("--only", nargs="*", help="Categories or case ids to run")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--pause", type=float, default=0.0, help="Seconds between questions, for a low rate limit")
    parser.add_argument("--retries", type=int, default=6, help="Retries of a model step that hit a rate limit or outage")
    parser.add_argument("--retry-wait", type=float, default=65.0, help="Seconds to wait before such a retry")
    parser.add_argument("--price-in", type=float, help="USD per million input tokens of the answer model")
    parser.add_argument("--price-out", type=float, help="USD per million output tokens of the answer model")
    parser.add_argument("--output", help="Folder for the reports")
    sys.exit(asyncio.run(run(parser.parse_args())))
