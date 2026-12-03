# FindIt AI
Campus lost-and-found matching agent | BTAM531 CIA-3

**[Open the live FindIt AI chatbot](https://findit-ai-campus-demo.onrender.com/)**

The demo may take a minute to wake up. Use fictional details and sample photos. Anyone can view submissions, and reports may reset when the service restarts.

## Run
Install Python 3.10 or newer. No third-party packages are required.
Open a terminal in this folder and run `python app.py` (or `python3 app.py`). Open http://127.0.0.1:8000 in your browser. Stop with Ctrl+C.
Five fictional demo reports are seeded into SQLite on first launch. To reset, stop the server and delete reports.db (this deletes all saved reports).

## Demo
Click Find matches under Blue backpack. Navy backpack ranks first (95.9/100), black backpack second (45.5/100). Register a new report and run matching again. Scores are heuristic, not probabilities or proof of ownership.

To register an item, choose **Report lost item** or **Report found item**, or type a message such as “I lost my black wallet near the library yesterday.” Answer the remaining questions, review or edit your answers, then save. The yellow confirmation tag shows a report ID and a link to matching results. Use **Check status** to look up a saved ID, **Reports** to browse recent reports, or **Use full form** to display all fields together.

When making a Found report from the place you found the item, choose **Use my current location** and allow location access in the browser. Review the coordinates before saving. If you found the item elsewhere or location access is unavailable, enter the place manually.

Lost and Found reports can include one photo. Choose a JPEG, PNG, or WebP image up to 8 MB, or click **Use camera**, allow camera access, and take a photo. Review the preview before saving. Photos are stored in the local SQLite database and displayed on the dashboard and in matching results.

## Optional AI-assisted intake

Set `OPENAI_API_KEY` in the environment that runs `python app.py`. The app uses the OpenAI Responses API with `gpt-4.1-mini` by default. Set `FINDIT_AI_MODEL` to select a compatible model that supports structured outputs.

The opening screen offers **AI-assisted intake** when a key is configured. It sends only the opening message and local date to OpenAI after the student checks the box. The app validates suggested fields, asks the remaining questions, and gives the student an editable review before saving. Guided questions support English, Hindi, and Kannada when the model identifies the language. The full form and controls are in English.

The local chat still works when AI is turned off, unconfigured, or unavailable. Keep the API key on the server and out of source files.

## One-desk pilot preparation

Ask ten students the same three questions. What did you lose last term? Where did you look first? What would have made it easier to get it back? Record the answers without names, contact details, or student IDs.

Walk one example item through the desk's existing process. Ask who logs it, what tag and shelf it gets, what students can see, how staff decide between competing claims, who signs off on a return, and what happens if nobody collects it. Ask the desk lead to confirm pickup hours and how they handle official documents, unsafe items, valuables, visitors, and off-campus finds.

Record the pilot building, desk lead, app owner, and complaint contact. Confirm the process with Student Affairs, IT, and the university's data-protection contact before accepting real reports. Use the desk register during the pilot to count items received, logged in FindIt AI, and returned. Record report and return dates so staff can measure time to recovery.

### Try the protected pilot on this computer

The pilot uses a separate database and accounts provisioned by the operator. It checks the configured email domain when creating an account. Verify each student's or staff member's identity with the university before creating an account. Campus single sign-on and email verification require a university integration.

```powershell
$env:FINDIT_CAMPUS_DOMAIN = 'campus.example'
python app.py --pilot add-user staff desk@campus.example
python app.py --pilot add-user student student@campus.example
python app.py --pilot --port 8002
```

Replace the example domain and email addresses with your campus details. Each provisioning command prompts for a password. Pilot mode uses `pilot.db` beside the application by default. Set `FINDIT_DB` to the same persistent file path for provisioning and serving to use another location.

Open http://127.0.0.1:8002 and sign in with the account you provisioned. The student can view their own reports and photos. Possible matches show only the item type and category. Reports flagged as sensitive are kept out of the match list. The student can submit a private ownership detail for a possible match. Staff review it alongside the finder’s report, record why they approved or declined it, and separately log the physical handover. Each decision records the staff account and time.

Open **Edit website** from the staff navigation, or visit http://127.0.0.1:8002/admin as staff. Edit the chatbot name, subtitle, welcome message, quick-reply locations, and the **Pickup & contact** guide. Save once to update the pilot site. Changes are stored in the pilot SQLite database and are visible when students open or refresh the chat.

For configuration before the first edit, the pickup guide can use `FINDIT_PICKUP_DESK`, `FINDIT_PICKUP_LOCATION`, `FINDIT_PICKUP_HOURS`, `FINDIT_PICKUP_EMAIL`, and `FINDIT_PICKUP_PHONE`. Saved editor values take precedence. If the desk's contact fields are blank, the chatbot directs students to campus security or the library front desk for help reaching the desk.

Keep the database and its backups private. The server binds to localhost. A shared campus deployment still needs university-managed sign-in, HTTPS, and campus approval.

For a campus-managed HTTPS reverse proxy, forward the campus hostname to the pilot listener on the same host, for example `127.0.0.1:8002`. Set `FINDIT_PILOT_ORIGIN` to the exact public HTTPS origin before starting the pilot so form submissions pass the origin check and session cookies are marked Secure.

### SQLite backup and restore

Use the real database path if the app runs with a custom `FINDIT_DB`. Each destination must be a new filename. The backup includes photos and can run while FindIt AI is serving requests.

```sh
python db_maintenance.py backup reports.db backups/pilot-2026-11-30.db
python db_maintenance.py verify backups/pilot-2026-11-30.db
python db_maintenance.py restore backups/pilot-2026-11-30.db backups/restore-drill-2026-11-30.db
```

Use a new date or suffix for each copy. Keep the backup and the restore drill private. For an app-level recovery check, point a separate test instance at the restored database via `FINDIT_DB`. Confirm that reports and photos load before an operator switches any live instance to a restored file.

## Tests
`python -m unittest -v` runs the matching and AI intake tests. The intake tests mock the API and run without a key.

## Publish to GitHub
Create a new public repository named FindIt-AI at https://github.com/new. Exclude private files, including `reports.db`, pilot databases, the `backups/` directory, and any restore copies, from uploads. Alternatively run `git init`, `git add .`, `git commit -m "Initial FindIt AI project"`, `git branch -M main`, `git remote add origin https://github.com/YOUR_USERNAME/FindIt-AI.git`, `git push -u origin main`. Replace YOUR_USERNAME. Verify the repository in a signed-out browser and add the real URL to your submission.

## Design and limitations
Bag-of-words cosine similarity (50 points), category (20), colour (10), location (15), date (5). Opposite report types, equal categories and found dates on/after lost dates are required. Scores >=75 are high priority, >=50 manual review, otherwise low priority. Text matching uses shared words and supports Hindi and Kannada script. It does not translate between languages. The demo is open locally. Pilot mode requires an account. Verify ownership privately before returning anything. Screenshots are browser captures of actual HTTP response HTML; direct browser navigation was restricted in the build environment.
