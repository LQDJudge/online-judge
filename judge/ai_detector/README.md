# Optional contest AI detection

This experimental screen runs locally in an existing Celery worker. A contest
manager starts it from the **AI detection** tab. There is no submission hook,
external inference service, automatic alert, score change or account action.
Stylistic similarity cannot establish authorship. Validate with local historical
controls before enabling the feature, especially for frequent submitters.

## Installation

1. Install the updated requirements in the site and worker environments. Use
   Python 3.12 for parity with the evaluated tokenizer. Run
   `python manage.py migrate` and `python manage.py compilemessages -l vi`.
2. Obtain the private JSON file separately from the model maintainer. Install
   it outside the checkout, static/media roots and judge mounts. Limit read
   access to the worker and deployment administrator. No scores are available
   without this file. Tests use synthetic coefficients.
3. In `dmoj/local_settings.py` on the site and workers set
   `AI_DETECTOR_MODEL_PATH = "/srv/lqdoj-private/ai-model.json"`.
   As the worker user, verify the file from the project directory and compare
   the printed SHA-256 digest with the release digest provided privately.

   ```sh
   python manage.py shell -c 'from django.conf import settings; from judge.ai_detector import load_model; print(load_model(settings.AI_DETECTOR_MODEL_PATH)[0])'
   ```

4. Restart the site and Celery workers. Contest authors, curators and users
   with site-wide contest management access can run, view and delete reports
   for contests they manage. No extra permission or MOSS API key is required.
5. On a test contest, run the screen, check task progress and follow submission
   links. Each cell opens the attempt with the highest benchmark score
   for that participant and problem, across all languages. Ties favor the
   newest submission ID. Switch attempts in the dialog to compare scores
   and source. A flag means at least one attempt was AI-like, which may
   differ from the highest-scoring attempt. The flag column counts distinct
   problems. The filter selects participants with at least one flag.

Each contest allows one request every 30 minutes, shared across all managers.
During that time the page shows the next available run time. Reload the page
after that time to refresh the report. The server checks the same limit on
every POST. Failed refreshes keep the last completed report. Deleting a
report clears its results and invalidates pending work but keeps the request
timestamp, so it cannot bypass the limit.

Each Celery process loads one file lazily. Replace the file atomically and
restart workers after updates. Rerun a contest to refresh its report. To
disable access, unset the path and restart both services. Disabling preserves
stored reports. Use the delete button before disabling to remove them.

## Scope and data

The screen considers every completed C++, Python and Java submission from
live participants and spectators, including low-scoring attempts. Refresh
reports created before migration 0288 to include the additional attempts.
Eligible programs must have at least 192 authored code tokens and three
control constructs. Exact supported starter prefixes are removed.
Unmatched templates, missing source, input over 32,000 bytes, unsupported
syntax, IOI signature, communication and output-only tasks yield insufficient
evidence. Quiz entries and other languages are excluded.

The worker reads source in batches and keeps a result for each attempt.
Identical normalized inputs within a problem share one prediction. Refreshes
reuse prior predictions only for the same model digest and versioned input
digest (language, normalized code and starter template). Bump the input
version when preprocessing or inference rules change. Missing sources and
unsupported tasks never reuse a score. Reports store those digests, category,
benchmark probability, submission reference, timestamps and pending job UUID.
The queue receives only the contest ID and request UUID. No source is copied.

AI-like and historical-like describe styles. Uncertain means neither cutoff
was met. None of these categories is a probability.

### How to read the percentage

For each eligible submission the worker maps its margin through a
language-specific logistic calibration. The displayed AI score estimates
the probability of the generated class **on a benchmark with equal shares
of AI and historical code**. It cannot estimate the probability that a
student cheated or the fraction of code generated. Classroom prevalence,
task difficulty, edits and generator changes can shift the score.
Taking a maximum over many attempts can raise false positives. The displayed
percentage describes that individual submission. Check user–problem false
positive rates by attempt count before relying on flags in a new setting.
Insufficient evidence yields no score. The UI uses <1% and >99% at the
extremes to avoid implying certainty.

Calibration used 446 earlier task-matched Gemini and historical solution
pairs. Five-fold validation grouped by assignment selected the calibration
method by log loss for each language. A 50% cutoff would flag too many
historical programs. The original category thresholds stay independent and
can return uncertain even when a benchmark score is high. Do not treat any
score as an automatic decision.

### Artifact format

The schema-2 JSON artifact has `calibration_prior` set to 0.5 and a
`languages` object keyed by `C++`, `Python` and `Java`. Each entry includes
three linear scoring heads for sparse features, normalization and mixing
parameters, a cutoff, and a `calibration` object with positive `slope` and
finite `intercept`. C++ and Java also use a classroom classifier. Java adds
a tree ensemble. The synthetic fixture in
`judge/tests/test_contest_ai_detection.py` demonstrates the schema.
