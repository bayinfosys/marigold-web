---
layout: post
title: "Grasmere on Marigold: a Welsh model from a registry, with its own evals"
description: "Installing the Grasmere Welsh models from a published registry onto a two-GPU host, running a scored eval application against them, and what the run showed about the platform."
date: 2026-12-13
author: Marigold
category: Engineering
reading_time: 6
canonical: "https://marigold.run/blog/grasmere-on-marigold.html"
---

# Grasmere on Marigold: a Welsh model from a registry, with its own evals

[Grasmere](https://huggingface.co/jonpojonpo/Grasmere-E4B) is a pair of
Welsh fine-tunes of Gemma 4 E4B published by jonpojonpo:
`grasmere-e4b`, and `grasmere-e4b-ftpo`, the same model with a targeted
fix for repetition. The
[grasmere-chat](https://github.com/bayinfosys/grasmere-chat) repository
packages them as two Marigold applications: `chat`, which serves the
models through Open WebUI, and `evals`, which sends a fixed set of
Welsh prompts to each model and scores the answers.

This run tested the infrastructure: install from a registry, model
loading on a small multi-GPU host, an application run from a working
folder, and the records it leaves behind. The models' answers appear
below as data; judging them belongs to the model's authors.

## Setup

- Host: [TODO: CPU, memory, two GPUs and their memory]
- Marigold 0.8.3.dev14 from `master`, images built locally with the `dev` tag
- Registry: `https://grasmere.marigold.run/`
- Run date: 2026-12-12 and 2026-12-13

The host config:

```toml
[platform]
tag = "dev"
compose_files = ["core", "cpu", "gpu"]

[storage]
location = "/home/ed/projects/work/bayis/marigold-grasmere-test/state"

[models]
load_in_4bit = true
```

## Installing from the registry

```sh
marigold registry add https://grasmere.marigold.run/
marigold application install chat
marigold cache populate chat
marigold application start chat
```

`cache populate` downloaded 32.1 GB: two models of 15.9 GB each, at
about nine minutes per model.

Two host settings were needed beyond the defaults. The `gpu` compose
file puts the worker on the GPUs; without it the platform runs the
CPU worker. In bf16 the model did not load: a single layer has to fit
on one card, so the combined memory of two cards does not decide
whether a model fits. With `load_in_4bit = true` the model loaded in
9.23 GB, split 3.28 GB and 5.95 GB across the two cards.

## The eval application

`evals` is an ordinary Marigold application: a `main.py`, a
`prompts.jsonl` and a `models.yaml`. Each prompt declares the checks
its answer must pass:

```json
{"id": "cy-know-capital", "group": "knowledge",
 "prompt": "Beth yw prifddinas Cymru, a phryd y daeth hi'n brifddinas?",
 "expect": [{"contains": ["Caerdydd"]}, {"welsh": 0.15}]}
```

`contains` passes when the answer names one of the words. `welsh`
passes when the share of words from a list of common Welsh words,
excluding those shared with English, reaches the threshold. The
application writes `results.jsonl`, `summary.md` and `answers.md` to
its outputs folder.

During development the application ran from its working folder:

```sh
marigold application start ~/projects/work/bayis/grasmere-chat/evals
marigold application logs evals
```

Sixteen prompts in seven groups, temperature 0.3, top_p 0.9, 512
tokens unless a prompt sets its own limit. The stock
`google/gemma-4-e4b-it` baseline was not in the catalogue and was
skipped.

| Model | Answered | Checks | Mean seconds | Mean output tokens | Mean repetition | Loops |
|---|---|---|---|---|---|---|
| `jonpojonpo/grasmere-e4b-ftpo` | 16 | 18/21 | 32.03 | 294.31 | 0.24 | 7 |
| `jonpojonpo/grasmere-e4b` | 16 | 17/21 | 38.05 | 265.38 | 0.36 | 8 |

Repetition is the share of 4-word sequences that repeat an earlier
one. A loop is an 8-word sequence appearing three or more times.

## What the run showed about the platform

- **Starting one application stopped another.** `chat` adds the Open
  WebUI service to the platform. Starting `evals` brought the platform
  up again with its own compose files and removed that service.
- **The first request carries the model load.** The first prompt to
  `grasmere-e4b` took 169.5 s, of which most was loading 15.9 GB from
  the cache. The response does not separate load from generation.
- **A failed load outlives a restart.** After the bf16 failure, the
  model stayed failed through a platform restart until
  `cache populate chat` registered it again.
- **The CPU worker is the default.** A host with GPUs runs on the CPU
  until `gpu` is added to `compose_files`, with no warning.
- **A 4-bit load reports bf16.** `models inspect` shows the dtype the
  model was requested in.
- **`cache populate` reads the installed copy.** A working folder runs
  as it is, but a change to its `models.yaml` needs a reinstall.

Each of these is now an item in the Marigold backlog.

## Next: evaluation records

The eval application measures one model on one host. The same
measurements across many models and many hosts answer questions that
no single host can: which card a model needs, what 4-bit costs in time
and in answers, where a model loops.

Three pieces make that possible:

1. **A status resource.** `GET /status/system` and `GET /status/workers`
   report the host's GPUs, driver and CUDA version, and each loaded
   model's settings, dtype and device map. An application records the
   conditions of its run from these.
2. **Request timings.** Each request records timestamped events:
   submitted, claimed, load started and finished, generation started,
   first output, finished. Queue time, load time and time to first
   output are derived from the events.
3. **A record schema and a collector.** One published, versioned
   schema for an evaluation run: the evaluator's name and version, the
   platform, the host, the model, the sampling and the per-item
   results. The collector is a Marigold application that validates and
   stores records. marigold.run will run one; a company can run its
   own on a private endpoint.

The Grasmere evals will be the first evaluator to write records in the
schema, beside a standard-library application that runs a fixed set of
requests against every model on a newly installed host.

## Limitations

- One run per model, at one temperature. Answers vary between runs.
- Sixteen prompts. The checks are coarse: `contains` matches a word,
  and `welsh` counts words from a list, so a looping answer in Welsh
  passes.
- Timings are measured by the client and include queueing and, for
  the first prompt per model, the model load.
- No baseline: the stock model was not populated for this run.
