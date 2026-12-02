# Daily Trend Brief

One sourced explainer per day on trending topics, published to GitHub Pages.

- `scripts/pipeline.py`: fetch trends (Google Trends RSS, Hacker News) → draft with Gemini → quality gate → build static site in `docs/`.
- `.github/workflows/publish.yml`: runs daily at 05:15 UTC on GitHub Actions, tests first, commits and pushes, opens an issue on failure.
- Needs one repo secret: `GEMINI_API_KEY`.

Local check (no writes): `GEMINI_API_KEY=... python scripts/pipeline.py --dry-run`
Tests: `python -m unittest discover -s tests -q`
