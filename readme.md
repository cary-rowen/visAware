# Vis Aware

Vis Aware is an NVDA add-on for OCR, AI-powered image description, automatic
recognition, and AI-assisted computer control.

Most engines require an Internet connection and service credentials. Vis Aware
also includes RapidOCR for fully offline use. You can use Ollama to self-host
local models such as Google's open-source Gemma models.

## Quick start

1. Open `NVDA menu > Preferences > Vis Aware settings...`. In the **General**
   panel, enter your [NVDACN account](https://nvdacn.com/admin/login.php) to
   use the related free community services, which currently include Vivo image
   description, OCR, and general-purpose language model services.
    - If you have API access from another model provider, such as Kimi,
      DeepSeek, or Gemini, configure it in the corresponding **OCR**, **Image
      description**, or **AI Agent** panel.
    - Click **OK** to save the settings.
2. Press `NVDA+alt+1` to select a mode: **OCR**, **Image description**,
   **AI Agent**, or **VideoAccess**.
3. Press `NVDA+alt+2` to select an engine for the current mode. Choose an
   engine configured in step 1. If you signed in to NVDACN, you can choose a
   Vivo engine.
4. In OCR or image description mode, press `NVDA+alt+3` to select a recognition
   source: **Navigator object** or **Image or image file on the clipboard**.
5. Press `NVDA+alt+space` to start recognition using the selected mode:
    - In OCR and image description modes, a single press presents the result in
      an NVDA recognition result document. For OCR results, press `Enter` or `Space` on text to click its
      corresponding location. This is useful for custom-drawn windows that are
      not accessible to screen readers.
    - In these two modes, the behavior of pressing twice depends on whether **Show text results in
      a browsable message** is selected in **General**. When selected, the
      result is shown in an NVDA browse mode dialog, which is useful for
      mathematical formulas, tables, and other content that requires Markdown
      rendering. Otherwise, NVDA announces the result without opening a dialog.
    - In **AI Agent** mode, enter a task for the AI to perform. This is useful
      for custom-drawn windows that are not accessible to screen readers and
      for complex, multi-step tasks.
    - In **VideoAccess** mode, press once to start reading subtitles in the
      foreground video window. Press again to stop.
6. While a task is running, press `NVDA+alt+space` at any time to stop it or
   start a new recognition task.

## Modes and recognition sources

Vis Aware provides four modes:

* **OCR** extracts text from an image.
* **Image description** describes visual content. Engines that support
  follow-up questions can answer questions about the previous description.
* **AI Agent** analyzes the screen and performs computer actions for a task.
* **VideoAccess** uses AI to locate subtitles and local OCR to read them continuously.

OCR and image description support the following recognition sources:

* Navigator object
* Whole screen
* Foreground window
* Image or image file on the clipboard

AI Agent captures the full screen directly and does not use the selected
recognition source.
VideoAccess always captures the foreground window.

## Settings

All Vis Aware settings are available from `NVDA menu > Preferences > Vis Aware
settings...`.

The settings dialog contains these panels:

* **General**: result display, copying results to the clipboard, automatic
  reading, debug logging, recognition sources included when cycling, the Vis
  Aware mode, and the NVDACN account.
* **Automatic recognition**: recognition type, engine, prompt, model, model
  fetching, and the web-image screenshot preference.
* **OCR**, **Image description**, and **AI Agent**: the current engine, engine
  enablement, and settings provided by each engine.
* **VideoAccess**: subtitle locator, subtitle language, and optional AI area checking.
* **AI decisions**: credentials and a connection test for the shared Gemini
  Decision service. This is an internal capability for recognition features,
  not an additional recognition mode.

You can disable engines you do not use. Disabled engines are skipped during
normal use and engine cycling. At least one engine must remain enabled for
each mode.

### AI decisions

Enter a Gemini API key in **AI decisions** and click **OK** to save it. The key
is protected with Windows DPAPI for the current Windows account. If the key
cannot be read after moving your configuration to another computer or account,
enter it again. Decision settings are independent of the Gemini OCR, image
description, and Agent settings; the same API key can be entered in each.

**Test connection** sends a fixed text question to `gemini-decision-1` using
the key currently entered in the panel. This uses the service's quota and may
incur a charge; it does not capture or upload your screen. Opening or saving
settings does not send a request. Video Access has a separate, optional pilot
switch described below; configuring the service alone does not enable it.

## Commands and gestures

The following commands have default gestures:

| Command | Default gesture |
| --- | --- |
| Cycle through recognition modes | `NVDA+alt+1` |
| Cycle through engines for the current mode | `NVDA+alt+2` |
| Cycle through recognition sources | `NVDA+alt+3` |
| Perform recognition using the current settings | `NVDA+alt+space` |
| Ask a follow-up question about the previous image description | `NVDA+alt+q` |

The following commands have no default gesture. Assign them in NVDA's **Input
Gestures** dialog:

* Describe the content of the current navigator object
* Describe images on the clipboard
* Ask a question before image description
* Recognize the content of the current navigator object using OCR
* Recognize text in images on the clipboard using OCR
* Show the previous recognition result
* Cancel the current recognition
* Cycle through automatic recognition modes: off, image description, and OCR

## Recognition results

Recognition results can be shown in an NVDA recognition result document,
announced directly, or shown in browse mode, depending on the settings. Browse
mode renders supported Markdown and mathematical formulas. Results can also be
copied to the clipboard.

When OCR results include coordinates, press `Enter` or `Space` on text in the
recognition result document to simulate a mouse click at the corresponding
location on the screen.

Vis Aware retains only the most recent recognition result during the current
NVDA session. For image description engines that support follow-up questions,
the follow-up command opens a multi-turn dialog. In that dialog, press
`Control+Enter` to send a question and `Escape` to cancel the request or close
the dialog. Use **View formatted content** to view the conversation in browse
mode, which is useful for mathematical formulas and Markdown content.

## AI Agent

AI Agent first asks what task you want to complete, starts with the foreground
window, and can operate across windows. It can click, type, press keys, scroll,
drag and drop, navigate, and wait. It can also ask you for information when
needed. Actions are not confirmed one by one, so monitor the session and stop
it when necessary.

Each AI Agent step sends a full-screen screenshot to the selected service. The
screenshot may include content from other windows. Avoid running AI Agent while
sensitive information is visible on the screen.

## Automatic recognition

Automatic recognition starts in the background when the system focus, browse
mode cursor, or navigator object moves to a supported graphic control. The
result is announced automatically and saved as the previous recognition
result. Follow-up questions are available when supported by the engine.

Automatic recognition is off by default. In the **Automatic recognition**
panel, choose OCR or image description, then choose the current engine or a
specific enabled engine. The prompt and model override that engine's settings
only for automatic recognition. Leave the prompt blank to use Vis Aware's
concise default prompt, limited to 20 to 30 characters and without Markdown.
Select **Use the model selected in engine settings** to use the engine's
regular model. When supported, use **Fetch models** to load available model
names.

The automatic recognition engine list includes only engines that support this
feature. When **Current engine** is selected and the current engine does not
support automatic recognition, automatic recognition pauses and resumes when
you select a supported engine.

For web graphics, Vis Aware normally uses the image URL and falls back to an
object screenshot when no URL is available. When **Prefer screenshots for web
images** is enabled, Vis Aware first recognizes the content shown on screen and
falls back to the URL if a screenshot cannot be captured.

---

## VideoAccess

Press `NVDA+alt+1` to select **VideoAccess**, then `NVDA+alt+space` to start or
stop subtitle recognition. You can also assign a separate gesture to **Starts or
stops Video Access subtitle recognition** in NVDA's Input Gestures dialog; it works
regardless of the selected mode. Focus the video window and start on a frame with
visible subtitles. Both windowed and fullscreen players are supported.
In **VideoAccess** settings, choose an enabled image description
engine that accepts prompts, or follow the current image description engine.
The locator uses that engine's saved model and credentials.
In this mode, `NVDA+alt+2` cycles through these locator choices for the next start;
it does not change the ordinary OCR or image description engine.
`NVDA+alt+3` reports that the foreground window is used and preserves your
recognition source for the other modes.

RapidOCR first detects text locally in the foreground window. The selected AI engine
receives the same screenshot together with OCR text, numbered text boxes and their
normalized positions. It selects the lines belonging to dialogue or narration;
it does not have to transcribe the text again or estimate crop coordinates.
The application draws separate reading regions around the selected OCR boxes,
adding a small margin based on text height. Invalid or repeated line IDs are rejected.
AI can still select the wrong text, and text missed entirely by OCR cannot be selected.

Four rising short beeps and a spoken message announce the search. A waiting beep
sounds once per second during model requests and stops on completion or cancellation.
Normal playback uses local cropped OCR, targeting a 0.5-second interval. The OCR
crop includes horizontal and vertical context, but only text overlapping the confirmed
reading regions with comparable text height is eligible for speech. Small interface
labels inside a larger subtitle box are filtered out. Gaps between separate regions
are excluded. Candidates mixing subtitles with overlaid controls or titles are
excluded by the locator; covered text may remain unreadable until the overlay clears.
Later lines can become longer without widening the reading region to the whole screen.

When the OCR crop is pixel-for-pixel unchanged and its previous result contained
subtitles in the selected language, Video Access reuses that result. Screenshot
checks keep the same cadence, and changed pixels trigger OCR again. Empty or failed
results are not cached. This saves repeated OCR on static frames without detecting
the player's pause state or interrupting speech already in progress.

If location fails, Video Access announces that no subtitles were found, briefly
describes the screenshot, and stops. Restart on a clear subtitle frame. Switching
applications or moving/resizing the captured window stops reading to avoid using
stale screen coordinates. Capture is clipped to the visible desktop and supports
negative monitor coordinates. With optional AI checking disabled, four consecutive
results missing the selected language can trigger a fresh location, at least 30
seconds after the previous location attempt. With checking enabled, this fallback
also runs when Decision is uncertain, after at least 30 seconds without recognized
subtitles and four empty results. New regions must pass Decision checking before
they replace the saved regions; failed checks leave the saved regions intact.
This fallback does not resume a region already rejected by the background checker.
Each empty episode allows at most two fallback attempts; reading the selected language
again resets that allowance. These attempts
send another screenshot and OCR candidates to the selected locator. Partial layout
changes that still return some text may require a restart or optional AI checking.
Starting manual recognition or the AI Agent stops Video Access; automatic image
description and OCR pause while Video Access is running.
Screen Curtain capture uses NVDA's compatible capture backend when available.
If capture is unavailable with Screen Curtain enabled, Video Access stops and asks
you to disable Screen Curtain before restarting recognition.

A confirmation beep and message announce that the subtitle area is locked.
When a choice is needed, the NVDA dialog announces the number of detected languages;
choose a subtitle language or **All subtitles**. Without a saved preference, a single
language is read directly.
**Remember this language choice** saves the language, not its screen position.
The saved preference takes priority even if another language is the only one currently
visible. A language chosen for the session is retained after relocation; missing text
in that language does not switch reading to another language. An unchecked choice applies
only to this session. Choose **Ask at startup** in the **VideoAccess** settings to
clear the saved preference. Chinese, English, and All subtitles are always available
in settings, alongside any other saved language. Existing preferences are retained. Language selection does not change NVDA's voice or speech language.
AI assigns languages to the selected text boxes. Chinese and English codes are
normalized, and their lines are checked against the writing system of the actual
OCR text. During playback, Chinese/English selection follows the current text
instead of old vertical positions. Chinese lines retain embedded English names;
English selection excludes Chinese lines. Lines containing only numbers or
punctuation are omitted in this mode because their language is ambiguous. Other
language combinations use the language of the matching region. **All subtitles**
does not apply language filtering.
Recognition quality for each language still depends on the bundled OCR model.

Repeated subtitle lines are suppressed without rewriting the spoken OCR text.
Different quote shapes and spacing beside double quotes count as the same text;
words, numbers, quote presence, and spaces between English words remain distinct.
This does not correct OCR spelling errors or guarantee that every subtitle is captured.

**AI subtitle area checking (experimental, next start)** is off by default in
**VideoAccess** settings. Configure the key in **AI decisions**, enable this option,
then restart Video Access. Each check sends the captured window screenshot,
a crop of each saved reading region, its coordinates, and the requested subtitle
language to Gemini Decision.
These additional requests use the service's quota and may incur charges.

The checker asks whether dialogue subtitles are visible, whether the saved area
covers them, and whether it contains unrelated text. It runs after the first OCR
result and every 30 seconds, including when OCR keeps returning text. Four OCR results missing the selected language can trigger an earlier check, at least five seconds after the previous
start, once per empty episode. Checks run in the background, one at a time, with
a fifteen-second API budget and no automatic retry.

A confident region failure, or four results missing the selected language while
AI sees that language in the full frame, pauses subtitle speech and triggers a new location on
the current frame. The locator must select valid same-frame OCR line IDs,
and Decision must accept the measured reading regions before they replace
the saved regions. This background-check path allows two relocation attempts until
a later check confirms a good region. A low subtitle-presence score alone does not trigger this correction;
prolonged empty results can still trigger the bounded fallback described above.
If recovery fails, restart Video Access on a frame with subtitles. Existing language
selection is preserved even when that language is temporarily absent. Frames used for startup
and relocation are not spoken after the potentially slow model request or language dialog.

If the Decision service fails, checking stops for the session. Reading continues
unless the region was already rejected; in that case restart Video Access to locate
it again. A stopped checker also cannot approve later relocation candidates; restart
Video Access, or disable checking before restarting to use the normal locator alone.
Stopping cancels local waiting and discards late results, but cannot undo
an upload or service charge. Checks and corrections use the same screen-based path
for windowed and fullscreen web and desktop players; no website-specific rules are used.

With NVDA debug logging enabled, check scores, source cycle, trigger, model, input
token count and API time are logged. Errors are never converted into negative
answers. These thresholds are experimental: Decision can
miss clipped glyphs, so OCR geometry is also required for automatic relocation.

Repeated lines and minor spacing or punctuation variations are suppressed,
including spaces between Chinese characters. English word spacing, numbers,
and actual text changes remain distinct;
a unique line that remains visible is not read again when it moves to another
row. Overlapping duplicate OCR boxes are merged before matching across frames;
identical text in separate positions remains separate. Subtitles touching the crop's
top edge are retained even when they occupy most of its height.
New lines are read immediately, without waiting for a second frame.
Two successful OCR results without a line end its current occurrence, so it can
be read again later. A single missing or misread result does not make the original
line repeat when it returns. This also suppresses genuine repeats separated by
only one sample; the single misread version itself may still be spoken. OCR failures do not count
as missing subtitles. Video Access does not save per-frame screenshots or subtitle
transcripts to disk. Errors remain in NVDA's log; location and optional check summaries
use debug logging. Observation folders created by older test builds are not deleted
automatically. Standard NVDA speech logging and the add-on's verbose debug logging
are separate settings and may record recognized content when enabled.

---

## Supported engines

### Be My AI

Be My AI can describe an image and answer follow-up questions
about the same image. To use it, open the image description settings, choose
**Log in to Be My Eyes...**, and enter your Be My Eyes email address and
password. Vis Aware does not store your password.

This engine supports manual image descriptions and follow-up questions. It
does not support automatic recognition, custom prompts, or streaming. If you
cancel a follow-up after sending it, recognize the image again before asking
another question; otherwise, a delayed response may be associated with a later
question.

Images and questions are sent to Be My Eyes. Service availability, account
limits, and available features are controlled by Be My Eyes and may change.
Vis Aware is not responsible for account restrictions, service changes, data
loss, or other consequences of using the service. Follow Be My Eyes' applicable
terms and avoid sending sensitive information unless you accept the risks.

### Baimiao OCR / Formula Recognition

To use [Baimiao OCR](https://baimiaoapp.com) or Baimiao Formula Recognition,
open the OCR engine settings, choose **Log in to Baimiao...**, and enter your
Baimiao email address or mobile number and password. Both engines share the
same login session.

Vis Aware stores a fixed identifier for this device, along with the display
name or masked login identifier and membership level shown on the settings
button. These values are protected with Windows DPAPI; your password is never
stored. Formula Recognition returns both text and formulas. In browsable
results, formulas are presented in a screen-reader-friendly format.

Both engines use the [Baimiao web version](https://web.baimiaoapp.com/). Device
limits, quotas, and available features are determined by Baimiao and may vary
by account. Logging out in Vis Aware clears the login stored on this computer,
but does not guarantee that the device is signed out of the Baimiao account.
Sign out devices you no longer use in the Baimiao mobile app.

This integration uses a non-public Baimiao web interface. The interface may
change or become unavailable without notice. Use it at your own risk; Vis Aware
is not responsible for account restrictions, service changes, data loss, or
other consequences of using this interface. Follow Baimiao's applicable terms.

### Apple Vision Server

Apple Vision Server is a local-network OCR engine. Vis Aware sends the
selected image to the open-source iOS app [OCR Server](https://github.com/riddleling/iOS-OCR-Server),
which uses Apple Vision to recognize text and return text coordinates. No cloud
OCR account is required, but the computer and iPhone must be able to reach
each other over the same local network.

The current app requires iOS 18.4 or later. The oldest supported models are
iPhone XS, iPhone XS Max, iPhone XR, and iPhone SE (2nd generation).

To configure the engine:

1. Install [OCR Server from the App Store](https://apps.apple.com/us/app/ocr-server/id6749533041)
   on the iPhone.
2. Connect the iPhone and computer to the same local network, then open OCR
   Server. The server starts automatically and displays the address to use.
3. Open `NVDA menu > Preferences > Vis Aware settings... > OCR`, enable and
   select **Apple Vision Server**, and enter the address displayed by the
   app, such as `192.168.1.10:8000`.

Connections to OCR Server use unauthenticated, unencrypted HTTP. Use this
engine only on a trusted local network. On a public or untrusted network,
transmitted images and returned OCR results could be intercepted or modified.

Keep OCR Server open in the foreground and keep the iPhone screen awake while
using this engine. For continuous operation, follow the upstream project's
instructions for enabling iOS Guided Access. The upstream project also
documents app usage and the server API.

### Recommended offline setup: local models with Ollama

For an offline, self-hosted setup, we recommend using [Ollama](https://ollama.org/)
to run a vision-capable model locally. After the model is downloaded and the
API URL points to the local service, Vis Aware sends images to that service.

You can enter a full API URL or a host and port, such as `localhost:11434`.
The default API root is `http://localhost:11434/api`.

Use **Fetch models** to load model names and then choose a model. If no model
is selected, Vis Aware uses the first model returned by Ollama.

The API key is optional. Ollama engines require a vision-capable model, such
as Gemma 4. Ollama provides screen coordinates for OCR only when the model returns
valid structured OCR data.

### Other engines

* PaddleOCR supports an AI Studio hosted task API, an AI Studio deployed
  service, or a self-hosted PaddleOCR service. Choose PaddleOCR or PaddleOCR-VL
  as the service type in the engine settings.
* Kimi engines use an OpenAI-compatible protocol. For the Kimi Open Platform,
  enter a key created at the [Kimi Open Platform](https://platform.kimi.com/console/api-keys).
  For the international platform, enter a key created at the [international
  Kimi platform](https://platform.kimi.ai/console/api-keys). Do not mix an
  endpoint with a key from another service. The default model is Kimi K3;
  available models and reasoning options vary by endpoint and model family.
* DeepSeek engines use an OpenAI-compatible protocol. Set the Base URL to
  `https://api.deepseek.com`, create a key in the [DeepSeek API console](https://platform.deepseek.com/api_keys),
  and enter it in the engine settings. The default vision model is
  `deepseek-flash`, used by both the image description and AI Agent engines.

## Data and credentials

Recognition sends the selected image and, when applicable, the prompt to the
service configured for the selected engine. Each AI Agent step sends a
full-screen screenshot to the selected service, and the screenshot may include
other windows. Review the service's data policy and avoid sending sensitive
content.

On supported systems with NVDA 2026.3 or later, manual and automatic screen
recognition can capture the original screen even when Screen Curtain or NVDA's
built-in Magnifier is enabled.

Some sensitive login sessions are protected with Windows DPAPI. Other saved
API keys are stored in plain text in the NVDA configuration. Keep this in mind
before creating or sharing a portable copy of NVDA.

## License

This project is licensed under the GNU General Public License version 2. See
`COPYING.txt` for details.
