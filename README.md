# Open WebUI Tools

Workspace Tools and a Deep Research Pipe for [Open WebUI](https://github.com/open-webui/open-webui).

The maintained in-process plugins in this repository target **Open WebUI 0.11.0 or later**:

- `agentic_web_search/` — SearXNG search and resilient page fetching
- `ask_clarifying_questions/` — open-ended and multiple-choice clarification, inline on 0.11.1+ with a floating-dialog fallback
- `calculator/` — safe arithmetic with an optional Rich UI result card
- `deep_research_pipe/` — multi-cycle, citation-grounded research reports
- `stock_data/` — stock quotes, profiles, financials, earnings, news, and recommendations
- `unit_converter/` — length, weight, temperature, and currency conversion
- `wolfram-alpha/` — Wolfram Alpha LLM API queries
- `youtube_transcript/` — YouTube caption/transcript extraction

All of them have been checked against Open WebUI 0.14.0. On 0.14 and later:

- Every tool method and the pipe hook is already `async def`, which 0.14 requires.
- Keep **Admin Settings → General → Tool Sandbox** off (the default). Sandboxed tools cannot install `requirements` or import packages such as `pydantic`, so none of these tools load with it on.
- Open WebUI cuts any tool result longer than `TOOL_OUTPUT_MAX_CHARS` (100,000 characters by default) before the model sees it.

See each directory’s README for installation, dependencies, valves, and usage. Workspace Tools run arbitrary Python inside the Open WebUI server; review them before installation and restrict Workspace permissions to trusted administrators.
