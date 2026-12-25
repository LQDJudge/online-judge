# Optional contest AI detection

This experimental screen runs locally in an existing Celery worker. A contest
manager starts it from the **AI detection** tab. There is no submission hook,
external inference service, automatic alert, score change or account action.
Stylistic similarity cannot establish authorship. Validate with local historical
controls before granting wider access, especially for frequent submitters.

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

4. Restart the site and Celery workers. Start with superusers. Other users
   require both contest activity management access and the separate
   `judge.run_contest_ai_detection` permission. The MOSS API key is independent.
5. On a test contest, run the screen, check task progress, follow submission
   links and exercise rerun and delete. Failed reruns retain the last completed
   report. A newer request or delete supersedes any pending results.

Each Celery process loads one file lazily. Replace the file atomically and
restart workers after updates. Rerun a contest to refresh its report. To
disable access, unset the path and restart both services. Disabling preserves
stored reports. Use the delete button before disabling to remove them.

## Scope and data

The screen considers live and spectator entries, taking the best completed
submission per participant, problem and common language. Highest points win,
then newest ID. Eligible programs must have at least 192 authored code tokens
and three control constructs. Exact supported starter prefixes are removed.
Unmatched templates, missing source, input over 32,000 bytes, unsupported
syntax, IOI signature, communication and output-only tasks yield insufficient
evidence. Quiz entries and other languages are excluded.

The worker reads existing submission sources in bounded batches. The queue
receives the contest ID and request UUID. Reports store category, percentile and submission
reference, completion time, request UUID and model digest. They do not store
source copies. AI-like and historical-like describe styles. Uncertain means
neither cutoff was met. None of these categories is a probability.

Each eligible result shows the percentage of same-language reference scores
strictly below its margin, rounded to two decimal places. Equal scores remain
in the denominator. A secondary classifier veto caps the margin at the AI-like
cutoff. This rank compares code style, not the proportion of code copied or
the probability of misconduct. Even a rank of 100% only means that the score
exceeded the available historical sample. Insufficient evidence has no rank.

The initial reference uses one earliest eligible CodeNet program per historical
account in each language (10,448 C++, 2,000 Python, 4,534 Java). This is an
external sample and can differ from local students. Changing the reference
distribution changes the ranks without moving the decision thresholds.

The schema-1 JSON artifact has a `languages` object keyed by `C++`, `Python`
and `Java`. Each entry includes three sparse linear scoring heads, normalization
and mixing parameters, a cutoff and a sorted numeric `reference` array. C++ and Java also use a classroom
classifier. Java adds a tree ensemble. The synthetic fixture in
`judge/tests/test_contest_ai_detection.py` demonstrates the schema.
