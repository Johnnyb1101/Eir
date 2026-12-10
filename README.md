# Eir

Eir helps instructors turn reference material into reviewable PowerPoint lessons. Give it a topic, audience, and duration, then supply your sources or use a local library. Eir drafts an outline with learning objectives and citations so you can check the teaching points before generating slides.

Each browser or desktop export includes a PowerPoint deck with speaker notes, a review packet, and an audit log. You can request question-first slides with click-to-reveal answers and review the figures Eir proposes. A subject matter expert should check the source material and final deck before teaching.

## Quick start on Windows

From the repository root, use a Python installation to create an environment and install the app. Eir was checked with Python 3.14.

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements-ui.txt
```

Copy `config.local.example.yaml` to `config.local.yaml` if you are setting up Eir for the first time. Choose a provider and a model you can access. For Anthropic or OpenAI, set `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` in your environment. For Ollama, start its server and use a model you have already installed. [AI provider setup](docs/ai-configuration.md)

Start the browser app and open the local address printed in PowerShell.

```powershell
.\venv\Scripts\python.exe -m streamlit run app.py
```

For a Start menu shortcut on x64 Windows, follow the [desktop setup instructions](docs/ui.md#windows-desktop).

## From sources to slides

1. Enter the topic, audience, and duration. Upload or select a primary PDF or PowerPoint file and add supporting references as needed.
2. Check the outline, teaching points, and cited pages or slides. Resolve any evidence gaps and request revisions as needed.
3. Select **Generate PowerPoint**. Download the deck, review packet, and audit log from the completed run. Use the review findings to guide your final check.

The [training review guide](docs/ui.md) covers the source library, page checks, verified visuals, and re-reviewing a saved deck. For command-line checks of a single source page, see [selected-page visual extraction](docs/visual-extraction.md).

## Where source material goes

The browser app runs on your computer. Anthropic and OpenAI requests send prompts and relevant source text to the configured service. If you configure a cloud model for visual checks, it can also receive page or figure images. Ollama can run model requests locally. Features that search for outside references or reusable figures can make separate internet requests. [AI provider setup](docs/ai-configuration.md)

## License

Eir’s original software and documentation use the [MIT License](LICENSE). See [image credits and reuse terms](THIRD_PARTY_NOTICES.md) for the figures and photographs bundled with the project.
