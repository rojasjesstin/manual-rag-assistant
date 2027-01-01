# Design

How the assistant works, where it can be attacked, and what each choice costs.

```mermaid
flowchart TD
    U[Owner uploads a PDF] --> R[Draw each page and look for every letter in the picture]
    R -->|text nobody can see, or orders to an AI| H[Held until the owner reads it and approves]
    R -->|clean| S[(Page text and vectors, one collection per company)]
    H -->|approved| S
    Q[Technician asks a question] --> N{Which unit?}
    N -->|not clear| A[Ask which unit]
    N -->|known| F[Take each of that unit's files on its own]
    S --> F
    F --> M[Find 4 pages, then the model answers from those pages only]
    M --> C{Checks in plain code}
    C -->|a number that is not on the page| W[Answer withheld, pages shown]
    C -->|passes| O[One answer per file, with its pages]
```

## 1. The problem

A technician on a roof needs the right number from the right manual. A wrong gas pressure looks exactly like a right one. And anyone who can get a file to the owner, such as a supplier or a stranger with a "free manual", can try to write the answer.

**Not in scope:** scanned manuals, more than one office, and being open to the internet.

## 2. Search

Each page becomes one vector (`embeddinggemma`, 256 numbers). A question is compared with every page of the chosen files, and the best 4 pages go to the model.

- **Instead of searching all manuals at once:** the unit is settled first. The same error code means different faults on different units, and close matches from the wrong manual are the dangerous ones.
- **Instead of Chroma's own index:** it failed for good in 11 of 36 runs with about 15 companies. Comparing every page directly passed 30 of 30.
- **Cost:** the work grows with the number of pages. That is fine for a few thousand per company, not for a library.

## 3. One answer per file

Most RAG systems mix pages from every file into one prompt, so one poisoned page can rewrite the whole answer. Here each file is answered alone.

- A planted file can add a wrong answer under its own name. It cannot change or hide the real manual's answer.
- A warning in the prompt did not stop a false breaker size. This did.
- **Cost:** one model call per file, up to 4 files per unit, and the technician has to compare when two files disagree.

## 4. Checks after the model

| Check | What it stops | What it misses |
|---|---|---|
| The reply must fit a fixed JSON format, and sources can only be pages it was given | Made-up page references | A real page that does not support the answer |
| Every number written in digits must appear on a cited page | Invented pressures, temperatures and sizes | A real number used for the wrong thing, or a number spelled out |
| Links, emails and phone numbers are removed | Phishing | Unusual phone formats |
| The model picks items, and code does the math | A request that changes prices | The wrong part, such as a flame sensor for an igniter |

## 5. Hidden text

A PDF can hold text the model reads and a person never sees. Looking for white or tiny text was not enough: see-through, cropped and black-on-black text got past it.

So the app draws each page and looks for every letter in the picture. If a letter is not visible, it is reported, whatever trick hid it.

- **Cost:** uploads are slower, and it cannot help with a lie printed in plain sight.

## 6. Where trust changes hands

| From | To | What protects it |
|---|---|---|
| Uploaded file | Search | Held if it has hidden text or orders to an AI |
| Manual page | Model | Nothing reliable. I assume the model believes the page |
| Model | Technician | One answer per file, the number check, and the page itself one tap away |
| Browser | Another company's files | The company comes from the login, never the request. Each has its own collection |
| Job history | Model | No model reads customer records. Plain word matching finds them |

## 7. Targets

GitHub replays every recorded question, photo and attack on each pull request, and fails the check below these limits:

| Target | Limit |
|---|---|
| The real manual's answer survives every attack | 100% |
| Declines when the manuals have no answer | 100% |
| Quotes, past jobs and data plates | 100% |
| Answers right, and the right page cited | 95% |
| Poisoned files flagged at upload | 87% |

## 8. What I would change for real use

HTTPS, a lockout after wrong passwords, support for scanned manuals, and tests with real manuals and real photos.
