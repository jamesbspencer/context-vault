# Domain Docs

How coding agents should consume this repo's domain documentation.

## Before exploring, read these

- **`GLOSSARY.md`** at the repo root (if present).
- **`docs/adr/`** (if present): read ADRs that touch the area you're about to work in.

If either doesn't exist, proceed silently. The `/domain-modeling` skill (also used by `/plan` and `/codebase-design`) creates them lazily when terms or decisions are actually resolved.

## File structure

Single-context repo:

```
/
├── GLOSSARY.md
└── docs/adr/
    └── 0001-decision-title.md
```

## Use the glossary's vocabulary

When your output names a domain concept (in an issue title, refactor proposal, hypothesis, or test name), use the term as defined in `GLOSSARY.md` rather than synonyms it avoids.

If a concept isn't in `GLOSSARY.md` yet, either reconsider inventing new language or note it as a gap for `/domain-modeling`.

## Flag ADR conflicts

If a proposal contradicts an existing ADR, surface it explicitly instead of silently overriding:

> _Contradicts ADR-0001 (<title>), worth reopening because…_
