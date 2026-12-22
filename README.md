# Reference Checker

A local web app that checks the references in a paper PDF. It flags:

- citations that no database knows (possible hallucinations)
- cited authors who are not on the real paper
- DOI / arXiv ids that point to a different paper
- retracted papers

Results are leads to verify, not proof. Built on
[hallucinator](https://github.com/gianlucasb/hallucinator).

## Run

```bash
pip install -r requirements.txt
cp .env.example .env    # optional: add API keys
streamlit run app.py    # opens http://localhost:8501
```

## Databases (recommended)

Offline copies of DBLP and the ACL Anthology make checks faster and avoid
rate limits. Without them the app uses the online APIs.

Download the prebuilt files (built December 2026) and unpack them into
`databases/`:

- [dblp.db.gz](https://drive.google.com/file/d/1SYRncLgIuzGizQG5ppmeF5ZfUWhvAZFu/view?usp=sharing) (1.4 GB, 3.0 GB unpacked)
- [acl.db.gz](https://drive.google.com/file/d/1lVJcVk7dLELUOFUeNHv44Qtvq5twcMog/view?usp=sharing) (29 MB, 73 MB unpacked)

```bash
mkdir -p databases
gunzip -c ~/Downloads/dblp.db.gz > databases/dblp.db
gunzip -c ~/Downloads/acl.db.gz  > databases/acl.db
```

Or build fresh ones (needs `hallucinator-cli` 0.2.6 or newer):

```bash
curl -sSf https://hallucinator.science/install-cli.sh | sh
hallucinator-cli update-dblp databases/dblp.db   # ~5 min
hallucinator-cli update-acl  databases/acl.db    # ~15 s
```

## API keys

All optional. Put them in `.env`, which git ignores.

| Variable          | Effect                                                                 |
| ----------------- | ---------------------------------------------------------------------- |
| `S2_API_KEY`      | Retries not-found refs on Semantic Scholar and uses it to cross-check authors. [Get a key](https://www.semanticscholar.org/product/api) |
| `OPENALEX_KEY`    | Higher OpenAlex rate limits. [Get a key](https://openalex.org/settings/api) |
| `CROSSREF_MAILTO` | Your email, for CrossRef's faster "polite" pool.                        |
