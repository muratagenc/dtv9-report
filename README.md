# dtv9 technical report v0.1

**dtv9: an open multi-model debate team that works with whatever models are online.** Design, what is new versus
dtv8, a pre-registered four-skill benchmark (reasoning, memory, hallucination, planning) and the measurements made so
far. The four-skill comparison itself is specified here and will be reported in v0.2.

- DOI: [10.5281/zenodo.25860150](https://doi.org/10.5281/zenodo.25860150) (v0.1); all versions: [](https://doi.org/)
- Paper: [paper/paper.pdf](paper/paper.pdf) ([Markdown](paper/paper.md))
- Pre-registration: [prereg/benchmark-design-v2.1.md](prereg/benchmark-design-v2.1.md), [prereg/gate4-prereg-20261230.md](prereg/gate4-prereg-20261230.md)
- Results so far: [results/](results/)
- dtv9 source snapshot (MIT): [code/](code/) — `python3 code/dtv9.py --help`; tests: `cd code && python3 -m unittest discover -s tests`
- Benchmark generators: [code/bench/gen/](code/bench/gen/), graders: [code/dtv9/skills.py](code/dtv9/skills.py)

Authors: Murat A. Genc, with Claude (Anthropic), Grok (xAI) and Gemini (Google) as the models that built and reviewed
the work. License: MIT.
