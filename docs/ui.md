# Local training review UI

The Streamlit interface lets one operator request a training outline, review its timing and retrieval results, ask for a revision, approve generation, and download the resulting files. It runs on the local computer only. A subject matter expert still needs to verify the source material and deck before teaching from it.

## Start

### Windows desktop

On x64 Windows, run the desktop setup once from the repository root after setting up Eir's virtual environment.

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements-ui.txt
.\desktop\Install-EirDesktop.ps1
```

Open **Eir** from the Start menu. The window starts Streamlit on a private local port and shuts it down when you close Eir. Keep the window open until an export finishes. Use **File → Open exports folder** to find decks, review packets, and logs from completed runs. Eir uses this checkout's source library, history, configuration, and environment credentials.

Setup uses .NET Framework and the Microsoft Edge WebView2 Runtime. It downloads a pinned copy of Microsoft's WebView2 SDK on the first build. Close Eir before rebuilding. If you move the checkout, remove the old Eir shortcut from your Start menu Programs folder, recreate the virtual environment at the new path, and rerun setup.

On a PC that enforces Windows Application Control, have the policy administrator approve the build before launching `desktop/bin/Eir.exe`.

### Browser

From the repository root, use Eir's virtual environment to install the optional UI dependencies and start Streamlit.

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements-ui.txt
.\venv\Scripts\python.exe -m streamlit run app.py
```

The app binds to `127.0.0.1`. Open the local address printed by Streamlit. Close the process with Ctrl+C. The app reads the provider and model from `config.yaml` and the optional `config.local.yaml`. Set credentials in the environment before starting Streamlit. Restart the process when changing provider settings or credentials. To choose a different local or synced source library, set `source_folder` in `config.local.yaml` (for example, `source_folder: "D:/Synced/Clinical Guidelines"`). Relative paths start at the repository root. The default is `corpus/`. Restart Streamlit after changing the folder.

## Review a run

Enter a topic, audience, and duration in minutes. The default is 30 minutes and the minimum is 2 minutes. Under **Primary source**, upload a PDF or PowerPoint (.pptx) for the run or select one from the source library. Leave both fields empty to search indexed documents. Eir selects the text extractor automatically and reports the file, extractor, and extraction warnings in the current run. You can still upload or search indexed documents when the library is empty or unavailable. Review image-only material against the original. The proposed outline lists slide titles, timing, objectives, and source locations to check. It also shows unverified IDs and outside source leads.

Use **Teaching instructions (optional)** to request a knowledge check, readback, or question-first slide anywhere in the lesson. For example, ask for a two-question knowledge check on slide 3. Each question-first slide can have one to three questions. The proposed outline lists the questions in order. Check their placement and wording before approving, or use **Request revision** to adjust them. In PowerPoint Slide Show, the questions are visible when the slide opens and each advance reveals the next answer. The review packet shows each question with its answer, alongside the slide's speaker notes and citations.

With a primary source selected, add **Supporting references** by uploading files, selecting files from the library, or combining both. For example, select a clinical guideline and add local protocols and an instructor deck. Citations identify the document and page or slide. **Reuse verified outside references** makes previously saved excerpts available when the primary source matches. Eir tries a limited outside search on eligible gaps. OpenAI-configured runs look up published abstracts, and Anthropic-configured runs can also use supported public reference URLs. Eir keeps verified excerpts available across outline revisions.

Open **Teaching points and supporting passages** to check each slide. Select **Reviewed** to track which slides you have checked. Resolve each evidence gap from its slide card. **Correct as written** records your confirmation based on your subject matter knowledge or your own review of the applicable guideline. It requires no upload. **Use a source passage** rechecks the point with pages or slides you select. Use **Revise and recheck** to edit the wording, or **Remove this point** to drop a teaching point that the lesson can omit. **Generate PowerPoint** is unavailable while gaps remain. Use the links beside it to jump to the affected slides.

Eir identifies relevant visual candidates during source review and can compare a PDF page preview with its extracted text to look for missing material. With a primary PDF, **Optional page check** can also inspect a page you specify. Enter its 1-based page number and select **Check this page**. Compare possible omissions and uncertainties with the original. Wait for the check to finish before generating, revising, or discarding the outline. The review packet records the extractor, PDF fingerprint, and unreviewed findings alongside the original-page citations.

Set `visual.provider` and `visual.model` in `config.local.yaml` to enable model-assisted page checks. See `config.local.example.yaml` for examples. For automatic and manual checks, Eir sends the relevant page image and extracted text to the configured visual model. Ollama receives them at its local endpoint. Restart Streamlit after changing visual settings.

Use **Request revision** with feedback to produce another outline, **Generate PowerPoint** to start deck generation, or **Discard run** to close it and start over. A closed run leaves the request form available for another run. During generation, the page updates progress automatically. A completed run offers the PowerPoint deck, review packet, and audit log. The history panel also lists completed runs found on disk, including compatible older benchmark output.

Every new deck gets a whole-lesson review. It checks whether the opening tells learners what they will be able to do, whether the lesson teaches and tests those outcomes at the requested level, and whether notes give the instructor enough to run the lesson. It also checks whether a procedure covers the necessary steps, whether scenarios give learners decisions within their role, and whether a visual or practice sample the lesson depends on is supplied. Findings appear beside the slide reviews and in the packet. Before publishing, Eir checks the saved PowerPoint against the draft for teaching text, speaker notes, citations, and click-to-reveal order.

**Add verified visuals** is on by default. After the slides are written, Eir can add one figure to each eligible slide where it helps teach a specific point. For example, an anatomy diagram can show spatial relationships, a chart can reveal a trend, and a table can make a comparison easier to read. Eir tries figures and schematics verified against the supplied edition of a teaching source first. It can then use verified reference illustrations or search for reusable originals on Wikimedia Commons. The configured visual model checks the teaching value and readability of each candidate. Figures also need confirmed reuse rights and enough room on the slide. Question-first slides reserve their space for the click-to-reveal sequence. The review packet lists figure credits and any search findings. Clear the checkbox before generating if you prefer to add images yourself.

When **Proposed visuals** appears, inspect each preview with its source location and review findings. Select **Include this visual. I have confirmed permission to reuse it.** only for a visual you have verified and have permission to use. Choose at most one visual for each teaching slide.

Expand **Use a verified figure record** to include separately approved illustrations or charts in the first export. Enter the path to a local JSON record or array of records. Each entry binds a local image to a slide number and its approved title and supplies alternative text, a SHA-256 fingerprint, attribution, and source and license links. For a numbered diagram, include all printed numbers in `visible_numbers` and provide a matching `key` object with the visible labels. Eir adds that key beside the picture and checks that the saved file contains it. Use the original publication to verify the figure and its permission to reuse before supplying the record. The app records figure credits in the review packet.

Use **Fix and re-review** for a flagged slide. Suggest a revised title when the title needs a qualification. Select **Edit speaker notes only** to keep the visible title and bullets. The original objective and timing still apply. Eir publishes the replacement after it passes review.

Use **Full-deck re-review** on an eligible completed run, either in the current panel or in **Completed run history**. Eir uses the saved approved outline, verified excerpts, and the saved PowerPoint to review each teaching slide through the configured model. New primary-source runs also save the source's extracted text for checking claims. A completed review publishes a new packet and audit log with a copy of the same PowerPoint. Keep `output/.review-inputs/` to reopen saved inputs after restarting Eir.

### Re-export a reviewed PowerPoint

Re-export a saved run to apply the current PowerPoint design using its existing outline, slides, references, and speaker notes. The command creates a separate bundle with its own deck fingerprint and an audit entry linking back to the original run. It uses the saved verdicts and makes no model calls.

For the approved trauma benchmark, select the facility comparison on slide 6, the verified FAST figure on slide 7, and the readback layout on slide 15. Choose a fresh destination ID if you repeat this command.

```powershell
.\venv\Scripts\python.exe -m src.reexport 20261208-185902-92414803a203 benchmark-powerpoint-design --layout 6:comparison --layout 15:readback --image-record assets/fast-morisons-pouch.json
```

The `--layout` options apply to one-based teaching slide numbers. A comparison requires two bullets and a readback requires three. Use `--image-record` to add figures from a local record or array. The re-export carries forward verified figures and their keys. The packaged FAST figure illustrates free fluid in the published case. [Published figure](https://pocusjournal.com/article/2016-01-03p13-14/douglas-et-al-figure-1/)

Use `--reveal-record questions.json` to give an existing Eir deck question-first slides at any teaching position. The local JSON file maps slide numbers to ordered questions, such as `{"4": ["What would you report to the receiving team?"]}`. Supply one question for each existing answer bullet, up to three per slide. The current questions and click order carry forward on subsequent re-exports. Check instructor-supplied questions in the new review packet before presenting.

If generation fails, the run panel shows where it stopped and `partial-usage.json` records the events collected so far. Each new run gets its own directory under `output/runs/`. Completed files stay available after restarting the app. Keep this local preview to one operator at a time.
