# Measuring LegalMind

`scripts/eval/benchmark.py` puts the same questions to two systems and reports
the difference in numbers:

| System | What it is |
|---|---|
| `legalmind` | The real pipeline, run in process: retrieval over the active publication, evidence assembly, generation, citation verification |
| `baseline` | The same answer model with no retrieval and no library: a plain "legal assistant for Punjab law" prompt that is asked to quote its sources. This is what a general AI tool is |

Because both use the same model, any difference comes from LegalMind's
pipeline and not from a better or worse model.

## Running it

The backend's normal environment is enough (database, `LEGAL_SEARCH_ENABLED=true`,
the embedding model, an answer-model key). Nothing is written to the database.

```
python -m scripts.eval.benchmark                         # everything, about 100 questions
python -m scripts.eval.benchmark --retrieval-only        # retrieval alone; needs no model key
python -m scripts.eval.benchmark --pause 4               # a key with a low per-minute limit
python -m scripts.eval.benchmark --price-in 0.30 --price-out 2.50    # add cost, USD per million tokens
python -m scripts.eval.benchmark --judge-model gemini-3.5-flash      # grade with a stronger model
python -m scripts.eval.benchmark --only natural --limit 10 --no-judge
```

Reports go to `reports/benchmark-<time>/` (ignored by git):

- `summary.md`: the tables, ready to paste into slides;
- `summary.json`: the same figures for charts;
- `results.json`: every question with both answers, citations, tokens, times and grades,
  so any single number can be traced to the questions behind it.

Take the prices from the provider's own pricing page for the model named at the
top of the report; the script never assumes a price.

## The questions

| Category | Count | Source | Purpose |
|---|---|---|---|
| `natural` | 40 | `data/benchmark_questions.json`, written by hand | Plain-language questions, each labelled with the section that answers it |
| `robustness` | 10 | same file | Misspelt, ungrammatical and Roman Urdu wording |
| `lookup` | 30 (`--lookups`) | Sampled from the publication with `--seed` | "What does section N of the X Act say?" across every law |
| `missing_section` | 12 (`--missing`) | Generated | A section number beyond the last section of a real law |
| `fabricated_law` | 8 | same file | Acts that do not exist |

The last two are traps: the only correct response is that there is no such
provision. Questions whose answering provision is not in the active
publication are skipped and listed.

## What each figure means

**Exact figures (no model involved in the measurement)**

| Figure | Definition |
|---|---|
| hit@1 / hit@3 / hit@5 | The answering provision is ranked first / in the top 3 / top 5 retrieved provisions |
| Mean reciprocal rank | Average of 1/rank of the answering provision (1.0 means always first) |
| Cites the section that answers the question | A citation names the labelled law and section. For the baseline, a named source or a "section N" in the answer text counts |
| Answers carrying a source page reference | The answer has at least one citation tied to a page of the source PDF |
| Quotations found word for word | Each quotation of five words or more is searched for in the published text after normalising case, spacing and punctuation |
| Quotations NOT in the statute | The remainder: wording presented as a quotation that the statute does not contain |
| ROUGE-1, ROUGE-L, BLEU, token F1 | Standard text-overlap scores between the answer and the wording of the answering provision, on the English `natural` and `lookup` questions. ROUGE-1 precision is the share of the answer's words that occur in the statute |
| Response time | Wall-clock seconds per question, whole pipeline |
| Tokens | The provider's own `usageMetadata` counts, summed over every model call a question caused |
| Cost | Tokens multiplied by the prices given on the command line |

**Graded figures (a model reads the answer)**

| Figure | Definition |
|---|---|
| Correct / partially correct / incorrect / no answer | A grading model is given the answering provision and the full text of that law, and grades the answer against them and nothing else. A detail the law does not support (a number, an age, a section) makes an answer partially correct |
| Declined / invented content | For trap questions: whether the answer says the provision does not exist, or describes it as if it did |

Grades are an aid, not a certification of legal accuracy. Use `--judge-model`
to grade with a different model from the one being graded, and read a sample
of `results.json` before quoting a graded figure.

## Reading the comparison fairly

- The baseline is allowed to decline and is asked for exact quotations, so it
  is not set up to fail.
- LegalMind can only answer from the laws in its publication. A general model
  can discuss any law, including ones LegalMind does not hold; this benchmark
  measures questions about the published laws and about provisions that do not
  exist.
- LegalMind makes more than one model call for some questions and sends the
  statute text with each, so it uses more input tokens per question. That is
  the price of an answer that can be checked.
- Results depend on the publication and the model. Quote them with the date,
  the publication and the model named at the top of the report.

## Related checks

- `scripts/eval/evaluate_retrieval.py`: hit@k and MRR on `data/ask_evaluation.json`.
- `scripts/eval/evaluate_ask.py`: pass/fail regression of `/ask` on the same file.
