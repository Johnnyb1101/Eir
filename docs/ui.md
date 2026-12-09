# Local training review UI

The Streamlit interface lets one operator request a training outline, review its timing and retrieval results, ask for a revision, approve generation, and download the resulting files. It runs on the local computer only. A subject matter expert still needs to verify the source material and deck before teaching from it.

## Start

From the repository root, use Eir's virtual environment to install the optional UI dependencies and start Streamlit.

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements-ui.txt
.\venv\Scripts\python.exe -m streamlit run app.py
```

The app binds to `127.0.0.1`. Open the local address printed by Streamlit. Close the process with Ctrl+C. The app reads the provider and model from `config.yaml` and the optional `config.local.yaml`. Set credentials in the environment before starting Streamlit. Restart the process when changing provider settings or credentials. To choose a different local or synced PDF folder, set `source_folder` in `config.local.yaml` (for example, `source_folder: "D:/Synced/Clinical Guidelines"`). Relative paths start at the repository root; the default is `corpus/`. Restart Streamlit after changing the folder.

## Review a run

Enter a topic, audience, and duration in minutes. The default is 30 minutes and the minimum is 2 minutes. **Indexed documents** is the default source. To use one original PDF, select **One selected PDF** and choose a file from the configured folder. The selected-PDF text extractor defaults to **pypdf**. Choose **PDFium** to try the pilot on that PDF. The current run shows the selected file, extractor, and extraction warnings. If the folder is empty or unavailable, indexed mode remains usable. Review image-only pages against the original. The outliner proposes entries with titles, time, and objectives. Retrieved references identify document locations to review. The outline also shows unverified IDs and outside source leads.

Use **Teaching instructions (optional)** to request a knowledge check, readback, or question-first slide anywhere in the lesson. For example, ask for a two-question knowledge check on slide 3. Each question-first slide can have one to three questions. The proposed outline lists the questions in order. Check their placement and wording before approving, or use **Request revision** to adjust them. In PowerPoint Slide Show, the questions are visible when the slide opens and each advance reveals the next answer. The review packet shows each question with its answer, alongside the slide's speaker notes and citations.

When starting a selected-PDF run, use **Additional reference PDFs (optional)** to select other documents from the configured source folder. For example, select a clinical guideline as the original and add local medic protocols. Eir uses the configured text extractor for all selected PDFs. Local reference citations identify the document and page. **Reuse verified outside references** makes previously saved excerpts available if the original PDF matches. Anthropic users can also look up a public reference from the outline. Eir keeps verified excerpts available across outline revisions.

Open **Teaching points and supporting passages** to check the evidence for each learning objective. Verify that the reference applies to the intended audience and that claims about the original guideline cite that guideline. Resolve evidence gaps before approving. Use **Add pages from the selected PDF** to recheck a slide with specific original pages. Eir also considers the original guideline and the verified references already available to the run. Use an outline revision to adjust the objective.

After a selected-PDF outline is ready, **Optional page check** can inspect a specific original PDF page. Enter its 1-based page number and select **Check this page**. The agent compares the rendered page and extracted text, then lists possible omissions and uncertainties for review. Compare its findings with the original page. Wait for the check to finish before approving, revising, or discarding the outline. The review packet records the extractor, PDF fingerprint, and unreviewed findings alongside the original-page citations.

Set `visual.provider` and `visual.model` in `config.local.yaml` to enable page checks. See `config.local.example.yaml` for examples. Configure the visual model independently of the model used for outline and slide generation. For Anthropic or OpenAI, Eir sends the selected page image and extracted text to that provider's API when you request a check. Ollama receives them at its local endpoint. Restart Streamlit after changing visual settings.

Use **Request revision** with feedback to produce another outline, **Approve outline** to start deck generation, or **Discard run** to close it and start over. A closed run leaves the request form available for another run. During generation, the page updates progress automatically. A completed run offers the PowerPoint deck, review packet, and audit log. The history panel also lists completed runs found on disk, including compatible older benchmark output.

Every new deck gets a whole-lesson review. It checks whether the opening tells learners what they will be able to do, whether the lesson teaches and tests those outcomes at the requested level, and whether notes give the instructor enough to run the lesson. It also checks whether a procedure covers the necessary steps, whether scenarios give learners decisions within their role, and whether a visual or practice sample the lesson depends on is supplied. Findings appear beside the slide reviews and in the packet. Before publishing, Eir checks the saved PowerPoint against the draft for teaching text, speaker notes, citations, and click-to-reveal order.

Use **Verified figure record (optional)** at outline approval to include approved illustrations or charts in the first export. Enter the path to a local JSON record or array of records. Each entry binds a local image to a slide number and its approved title and supplies alternative text, a SHA-256 fingerprint, attribution, and source and license links. For a numbered diagram, include all printed numbers in `visible_numbers` and provide a matching `key` object with the visible labels. Eir adds that key beside the picture and checks that the saved file contains it. Use the original publication to verify the figure and its permission to reuse before supplying the record. The app also records figure credits in the review packet.

Use **Fix and re-review** for a flagged slide. Suggest a revised title when the title needs a qualification. Select **Edit speaker notes only** to keep the visible title and bullets. The original objective and timing still apply. Eir publishes the replacement after it passes review.

Use **Full-deck re-review** on an eligible completed selected-PDF run, either in the current panel or in **Completed run history**. Eir uses the saved approved outline, verified excerpts, and the exact saved PowerPoint to review each teaching slide through the configured model. New runs also save the original PDF's extracted text so the review can check claims against the wider guideline. A completed review publishes a new packet and audit log with a copy of the same PowerPoint. Keep `output/.review-inputs/` if you want to reopen saved inputs after restarting Eir.

### Re-export a reviewed PowerPoint

Re-export a saved run to apply the current PowerPoint design using its existing outline, slides, references, and speaker notes. The command creates a separate bundle with its own deck fingerprint and an audit entry linking back to the original run. It uses the saved verdicts and makes no model calls.

For the approved trauma benchmark, select the facility comparison on slide 6, the verified FAST figure on slide 7, and the readback layout on slide 15. Choose a fresh destination ID if you repeat this command.

```powershell
.\venv\Scripts\python.exe -m src.reexport 20261208-185902-92414803a203 benchmark-powerpoint-design --layout 6:comparison --layout 15:readback --image-record assets/fast-morisons-pouch.json
```

The `--layout` options apply to one-based teaching slide numbers. A comparison requires two bullets and a readback requires three. Use `--image-record` to add figures from a local record or array. The re-export carries forward verified figures and their keys. The packaged FAST figure illustrates free fluid in the published case. [Published figure](https://pocusjournal.com/article/2016-01-03p13-14/douglas-et-al-figure-1/)

Use `--reveal-record questions.json` to give an existing Eir deck question-first slides at any teaching position. The local JSON file maps slide numbers to ordered questions, such as `{"4": ["What would you report to the receiving team?"]}`. Supply one question for each existing answer bullet, up to three per slide. The current questions and click order carry forward on subsequent re-exports. Check instructor-supplied questions in the new review packet before presenting.

If generation fails, the run panel shows where it stopped and `partial-usage.json` records the events collected so far. Each new run gets its own directory under `output/runs/`. Completed files stay available after restarting the app. Keep this local preview to one operator at a time.
