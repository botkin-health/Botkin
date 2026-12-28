# Contributing to Botkin

Issues and pull requests are welcome in English or Russian. Code comments and commit messages are mostly in Russian.

## Set up

Python 3.13 is what CI uses (3.11 is the minimum).

```bash
git clone https://github.com/botkin-health/Botkin.git
cd Botkin
git checkout dev
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
make check
```

`make check` runs the linter and unit tests. They use in-memory SQLite and fake keys: no `.env`, database or paid API calls.
`make test-db` runs the database and end-to-end tests (needs Docker). See [testing](docs/testing.md) for what each level covers.
To run the bot itself, follow [self-hosting](docs/self-hosting.md) with a separate test bot token.

## Make a change

1. For anything larger than a small fix, open an issue first and describe the user problem.
2. Branch from `dev`. Pull requests go to `dev`; `main` is what runs in production.
3. Add a test that fails without your change.
4. Run `make check` and, if you touched handlers or SQL, `make test-db`.
5. Explain in the pull request what a user will notice and how you checked it.

Issues labelled [good first issue](https://github.com/botkin-health/Botkin/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) are a good place to start.

## Never commit health data

The repository is public and git history is permanent.

- No real names, Telegram IDs, diagnoses, lab values, photos or screenshots of real users: not in code, tests, issues or commit messages.
- Use invented values in tests. `scripts/dev/seed_synthetic.py` creates synthetic users.
- No keys or `.env` files. Run `pre-commit install` to scan commits for secrets.

## Things that often go wrong

- Every query to user data must filter by `user_id`.
- Do not hold a database transaction open during an LLM or other network call.
- Do not change health calculations without a source. Record non-obvious choices as an [architecture decision](docs/architecture/decisions/README.md).
- Database changes need an Alembic migration.

By contributing you agree that your work is licensed under [AGPL-3.0-or-later](LICENSE).
