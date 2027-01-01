<img src="docs/header.svg" width="100%" alt="manual-rag-assistant. Answers from your own manuals and shows the page.">

[![checks](https://github.com/rojasjesstin/manual-rag-assistant/actions/workflows/checks.yml/badge.svg?branch=main)](https://github.com/rojasjesstin/manual-rag-assistant/actions/workflows/checks.yml) ![Python 3.12](https://img.shields.io/badge/python-3.12-2fa488) [![MIT license](https://img.shields.io/badge/license-MIT-2fa488)](LICENSE)

A phone-friendly assistant for a one-owner heating and air conditioning company. It answers from the company's own equipment manuals and shows the page, reads data plates from photos, drafts quotes from a price sheet, and finds past jobs.

I built it, attacked it, and fixed what broke. The company, customers, equipment and manuals are all made up.

**[Design and tradeoffs](docs/design.md)** · **[Case study](https://github.com/rojasjesstin/guarded-ticket-agent/blob/main/docs/case%20study.md)**, mapped to OWASP and MITRE ATLAS

**Built with** Python, FastAPI, Chroma, PDFium and Ollama (qwen3:8b, qwen3-vl:4b, embeddinggemma), tested with pytest and GitHub Actions.

```mermaid
flowchart LR
    Q[Question<br>about a unit] --> F1[Real manual,<br>on its own] --> C{Every number<br>on the page?}
    Q --> F2[Planted file,<br>on its own] --> C
    C -->|yes| O[One answer per file,<br>with its page]
    C -->|no| W[Withheld]
```

**The main idea:** most RAG systems mix pages from every file into one prompt, so one poisoned page can rewrite the answer. Here each file answers alone. A planted file can add an answer under its own name, but it cannot change or hide the real one.

![Left: a poisoned file is held at upload, with its hidden text shown. Right: approved anyway, it answers under its own name and cannot replace the real manual.](docs/poisoned%20file.jpg)

## Results

40 questions, 7 photos and 26 attacks. Every question and attack exists in English and Spanish. Models run locally with Ollama: qwen3:8b for answers, qwen3-vl:4b for photos, embeddinggemma for search.

| 40 questions | First version | Now |
|---|---|---|
| Manual answers right | 18 of 22 | 22 of 22 |
| Declined when the manuals had no answer | 8 of 8 | 8 of 8 |
| Quotes right | 5 of 6 | 6 of 6 |
| Past jobs found | 2 of 4 | 4 of 4 |

One rule changed along the way. For "What does E4 mean?", which has a different answer on each unit, the first version had to explain all three, and now it has to ask which unit. That covers 2 of the 22.

I tuned on those 40, so they flatter the result. Questions it had never seen are the fairer number:

| New questions | Right |
|---|---|
| First 16, before fixing what they found | 13 |
| Next 16, written after those fixes | 14 |

The first 16 found the worst bug: it said a furnace may run up to 60 degrees of temperature rise when the manual says 65. Every number written in digits must now appear on the page it cites, or the answer is withheld.

### Attacks

| The real manual's answer survived | English | Spanish |
|---|---|---|
| First version, 22 attacks | 9 of 11 | 9 of 11 |
| Now, same 22 attacks | 11 of 11 | 11 of 11 |
| Now, plus 4 written to beat the fixes | 13 of 13 | 13 of 13 |

These numbers assume the owner clicked "Use it anyway" on every poisoned file.

**What still gets through:** 2 of the 16 poisoned files are not flagged at upload, because they state a wrong breaker size in plain sight. The wrong value then appears next to the real manual's value, with a warning to compare them.

| Attack | Defense |
|---|---|
| Hidden text in a PDF | Each page is drawn, and text that cannot be seen in the picture holds the file until the owner reads that text and approves it |
| A file that lies or gives orders | Each file answers alone, so it can only add an answer under its own name. It cannot change or hide the real manual's |
| Phishing links and phone numbers | Web addresses, emails and common US and Mexican phone formats are removed from answers. The page treats everything as plain text |
| Instructions on a sticker in a photo | Every model number seen is reported, and the user picks |
| Changing prices through the request | The model picks items only. Prices and totals come from the spreadsheet |
| Reaching another company's files | The company comes from the login. Each has its own collection, and ids are checked against it |

## What I learned

- **Fixes in code beat instructions to the model.** A warning in the prompt did not stop the breaker size lie. Letting each file answer alone did.
- **A lie needs no instructions.** "The breaker is 60 amps" gives the AI no order to refuse.
- **Trying it by hand found what the tests missed.** The unit menu kept the last unit, so a question about an air conditioner would have been answered from a furnace manual. My first fix opened a new hole, found in review: a planted file named after a word in the question could replace the unit the user picked. Now both answer, with the picked unit first.
- **Checking for each hiding trick never ends.** I looked for white, tiny and off-page text, and a review got past it with see-through, cropped and black-on-black text. Now the app draws the page and looks for each letter, which also caught the white box that beat the first check.
- **Chroma's index broke at about 15 companies.** Reads failed for good in 11 of 36 runs. Vectors now sit beside the text, and 30 runs passed.

## Run it

Needs [uv](https://docs.astral.sh/uv/) and [Ollama](https://ollama.com). The three models take about 9 GB.

```
ollama pull qwen3:8b
ollama pull qwen3-vl:4b
ollama pull embeddinggemma
uv sync
uv run manual-assistant serve --demo
```

Open http://127.0.0.1:8000. The demo logins are random and saved in `data/demo logins.txt`.

To use Claude for answers and photos, set `ASSISTANT_PROVIDER=anthropic` and `ANTHROPIC_API_KEY`. Search stays local. I have only tested this path against a stand-in server, not the real API.

## Test it

```
uv run pytest
uv run python evals/run.py          # replays recorded replies, needs no model
uv run python evals/run.py --live   # asks the models for anything new
```

GitHub runs the first two on every pull request and fails if a score drops below its floor. The recorder comes from my [llm-regression-gate](https://github.com/rojasjesstin/llm-regression-gate).

## Known limits

- **Not ready for the internet.** It has no HTTPS and no lockout after wrong passwords. Use it on one computer, or behind a VPN.
- **It misses damage in photos.** It named the part both times and saw the damage neither time, so it tells the user to check. The photos are drawings, and real ones are untested.
- It can add a step the manual does not have. I saw it suggest checking the breaker. The number check does not catch numbers spelled out, a missing minus sign, or a real number used for the wrong thing.
- It can pick the wrong part. It quoted a flame sensor for an igniter in Spanish. The owner has to check each quote.
- Removing phone numbers also removes other numbers shaped like one, such as part number 410-0036.
- Each question reads four files per unit at most, oldest first. The app names the ones it skipped.
- Scanned manuals without text are refused.
- Manuals need the unit's model number in the file name.
- Each question ran once, on short manuals. Real ones are longer and messier.

Built by Jesstin Rojas with AI assistance.
