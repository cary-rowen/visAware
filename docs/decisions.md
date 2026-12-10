# Shared decision service

The service evaluates closed-ended questions. Consumers own image capture,
prompts, thresholds, scheduling, result presentation, and fallback behavior.
The first provider is `gemini-decision-1`, using Google's
[Decisions API](https://aistudio.google.com/docs/decisions-api).

## Boundaries

* `decision/types.py` contains the public input, question and result types and
  the `DecisionClient` protocol. It depends only on the standard library.
* `decision/gemini.py` implements the REST protocol and response validation.
  It uses the existing `network.sendRequest`; no Google SDK is required.
* `decision/engine.py` and `decision/engines/gemini.py` integrate configuration
  and client invalidation with the existing engine framework.
* `decision/client.py` exposes `createDecisionClient()` to consumers.
* `decision/settings.py` owns the settings panel and its connection test.

The public types and protocol client do not import settings windows, OCR,
Agent controllers, or Video Access. Gemini's `generateContent` model discovery
and generation options do not apply to this API.

## Calls and ownership

Call `createDecisionClient()` on the NVDA main thread after plugin initialization.
It takes a snapshot of the configured credentials. Run `evaluate` in the
consumer's existing worker:

```python
client.evaluate(request, timeout=timeout, cancelCheck=checkCancelled, retry=False)
```

`timeout` is a positive, finite time budget in seconds, including any retries.
`cancelCheck` is a callable that raises `CancellationError` when the consumer's
task is obsolete. It must be safe to call from a worker. Both are request-local:
cancelling one request does not cancel another consumer's request. Clients have
no mutable prompt, shared request cancellation flag, or conversation history.

Editing the engine key, reloading its settings, switching NVDA configuration
profiles, or terminating the plugin invalidates existing configured clients.
Create a new client for subsequent work. Settings-editor clients are also
invalidated when the plugin terminates.

Cancellation and the deadline stop local waiting and reject late responses.
They cannot guarantee that Google stops processing or reverses billing.
Consumers must still discard stale UI callbacks using their own task/frame IDs.
The service does not launch workers or call speech/UI APIs during evaluation.

## Input and questions

`DecisionRequest(input, questions)` accepts a text string or a sequence of text
strings and `DecisionImage` objects. Images contain already encoded, nonempty
PNG, JPEG or WebP **bytes**, a matching MIME type, and a resolution (`low`,
`medium`, `high`, or `ultra_high`; default `high`). No resizing or capture happens
inside the client. Multiple images can represent earlier/current frames, with
their meaning explained in accompanying text.

Requests copy their input sequence and question mapping; choice criteria and
score levels are also copied. Treat the request as immutable. Text extracted
by OCR, candidate coordinates, or other structured input can be serialized to
a text block by the consumer. Audio, video, PDFs, URLs and file uploads are not
part of this first implementation.

* `YesNoQuestion(instructions)` returns `YesNoAnswer(probabilityYes, confidence)`.
  Confidence alone does not mean yes: `probabilityYes=0.03, confidence=0.97`
  is a confident negative answer.
* `ChoiceQuestion(instructions, criteria)` accepts a mapping of option IDs to
  descriptions and returns `ChoiceAnswer(choice, probabilities, confidence)`.
  Include an explicit `other` option or a separate scope check when no option
  may fit. The API still selects an option in that situation.
* `ScoreQuestion(instructions, criteria)` accepts ordered level descriptions
  and returns `ScoreAnswer(score, probabilities, legend, confidence)`. The score
  is the expected **zero-based level index**, not a percentage. The probability
  and legend mappings use string indices, as returned by the API.

There must be 1–1,000 questions. Question IDs match `[A-Za-z0-9_-]{1,64}`.
Choice and score questions require 2–255 criteria. Each question must contain
its complete instructions: the model does not see question IDs, and questions
cannot refer to each other's answers. All questions share the same input.
Google enforces its context/token limits; this client does not estimate them.

## Example: text-based routing

These relative imports assume a consumer in the `visAware` package. Obtain the
client on the main thread; the evaluation shown below belongs in its worker.

```python
from .decision import ChoiceAnswer, ChoiceQuestion, DecisionRequest
from .decision.client import createDecisionClient

client = createDecisionClient()
request = DecisionRequest(
	"OCR text: Item | Quantity | Price\nApples | 2 | 5.00",
	{
		"route": ChoiceQuestion(
			"Which recognition output best preserves the structure of this OCR text?",
			{
				"text": "Ordinary prose or unrelated text lines.",
				"table": "Rows and columns with corresponding values.",
				"other": "The input is ambiguous or neither route fits.",
			},
		),
	},
)
result = client.evaluate(request, timeout=timeout, cancelCheck=checkCancelled)
answer = result.answers["route"]
if isinstance(answer, ChoiceAnswer):
	# The consumer decides whether confidence is sufficient to change its route.
	applyRoutingPolicy(answer.choice, answer.confidence)
```

## Example: image/candidate validation

```python
from .decision import DecisionImage, DecisionRequest, YesNoAnswer, YesNoQuestion

request = DecisionRequest(
	[
		"The image is the player window. Candidate A occupies x=50..850, y=400..480.",
		DecisionImage(playerPngBytes, "image/png", resolution="high"),
	],
	{
		"subtitle_a": YesNoQuestion(
			"Does candidate A contain video dialogue subtitles rather than player controls or a watermark?",
		),
	},
)
result = client.evaluate(request, timeout=timeout, cancelCheck=checkCancelled)
answer = result.answers["subtitle_a"]
if isinstance(answer, YesNoAnswer):
	applySubtitlePolicy(answer.probabilityYes)
```

These examples define no universal confidence threshold. Calibrate the consuming
feature against labeled inputs, including negatives and ambiguous cases.

## Consumers

Video Access uses the selected image-description engine and local OCR directly.
It does not issue Decision requests. The common `decision` package remains available
for other consumers and contains no subtitle-specific policy.

## Results and failures

`DecisionResult` contains the read-only answer mapping, model ID, elapsed seconds,
and `DecisionUsage` (input tokens in total and by modality). Decisions generate
zero output tokens. Additional provider response fields are ignored, but missing
answers, mismatched answer types, invalid probabilities, unknown choices, or a
score legend that changes the requested scale raise an error. Probabilities are
not silently clamped, and their sum is not required to equal one exactly because
the official examples include rounding.

Existing exception types are used:

* `ValueError`: invalid request/timeout; fix the caller.
* `AuthenticationError`: missing/unreadable credentials or an authentication failure.
* `NetworkError`: network failure or expiration of the total time budget.
* `ApiError`: malformed response, quota/HTTP errors, or provider safety rejection.
* `CancellationError`: consumer cancellation or invalidated client.

Failures never become negative answers or empty successful results. A valid
low-confidence answer remains a successful result for the consumer to handle.
Automatic retries default to off; callers can opt in with `retry=True`, using
the shared transport's retry behavior within the same time budget.

The client logs completion metadata only (model, question count, input tokens,
elapsed time). It does not log keys, input text, images, or full responses.
