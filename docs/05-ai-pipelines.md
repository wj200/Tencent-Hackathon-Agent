# 05 — AI Processing Pipelines

Covers brief section 9. Six pipelines, one shape:
`Input → Preprocess → AI → Database → Output`.

All AI calls go through `app/ai/gemini_client.py`. Nothing else imports the SDK.

## 5.0 The Gemini client

Single choke point. Responsibilities:

- Model selection: `flash` throughout, `flash-lite` available for cheap classification. Never hardcode a model string outside this module.
- Timeouts: 15s text, 45s media. Hard cap.
- Retry: 3 attempts, exponential backoff with jitter, on 429 and 5xx only. Never retry a 400.
- Rate limiting: a local token bucket sized under the free-tier RPM so you fail slow rather
  than getting throttled mid-demo.
- Usage accounting: log tokens per call to `ai_usage` so you can see what's eating quota.
- Structured output: a `generate_json(schema)` helper that instructs the model to return raw
  JSON only, strips ``` fences defensively, and validates against a Pydantic model. Retry once
  on parse failure with the error fed back in; then fall back.
- **Degraded mode:** if Gemini is unavailable, every pipeline has a non-AI fallback (listed
  per pipeline below). The system never returns nothing.

## 5.1 Text pipeline

```
Text → language detect → what code must decide → model + tools → guards → DB → reply
```

**The rule: the model earns its place where wording is ambiguous and a wrong choice is cheap. It
stays out where a wrong answer is not acceptable.** There is no separate intent classifier: the
call that would write the reply is the call that picks the tool.

**Preprocess.** Detect language from the script: any CJK codepoints → `zh-Hans`; otherwise `en`.
Mixed → whichever script carries more characters. This beats a language-detection library on
short messages, which is all you get on WhatsApp.

**Four layers, in order.** The first to claim a message answers it.

| # | Layer | Handles | Who decides |
|---|---|---|---|
| 1 | Safety and state (`pipelines/text.py`) | SOS · caregiver activation and `set` commands · a yes/no that was asked for · a reminder "OK" | Code. All of these write or alert, so none is the model's to interpret. |
| 2 | Pinned phrases (`agent/tools.py`) | Medicines · blood type · blood tests · home address · "say that again" | Code. Unmistakable wording runs the tool; the model is never asked. |
| 3 | Model with tools (`agent/loop.py`) | Everything else, including oddly worded versions of layer 2 | Gemini picks the tool. Code runs it. |
| 4 | Keywords | Layer 3 when Gemini is down | Code. Same tools, chosen by phrase list. |

**The tools.** All read-only.

| Tool | Pinned | Who writes the answer |
|---|---|---|
| `show_medications`, `show_blood_type`, `show_bloodwork`, `show_home_address` | yes | Template, verbatim. Never shown to the model, then or later. |
| `repeat_last_reply` | yes | The previous message, verbatim |
| `show_next_appointment`, `show_important_emails`, `show_google_link` | | Template, verbatim |
| `get_schedule(start_date, days)` | | The model, from what the tool returns |

So for all but one tool, the model's only influence is *which* true answer is given. The worst it
can do is answer a different question correctly.

**The loop.** One request if the model just talks, or picks verbatim tools (their text goes
straight out). Two if it has to put `get_schedule` into words. Three is the limit, and tools are
withdrawn on the last step so it must answer. Several tools can be called at once: "my tablets and
my next appointment" gets both.

**What the model is told.** Name, language, timezone, today's date, and the last six turns, with
private answers replaced by `[sent them the answer from show_medications]`. No medications,
schedule or emails: a chat about the weather sends no health data to Gemini.

**Guards** on anything the model wrote itself: `simplifier` → `screen_for_unlisted_medication` →
`screen_for_dosage_advice`. See `CLAUDE.md`.

**What this costs.** "What's my next appointment?" used to match a phrase and answer instantly.
It now takes one Gemini request, and a turn that uses `get_schedule` takes two, all sharing the
8-per-minute limit. In return it understands wording no phrase list covers.

**Known limit.** A pinned phrase answers only itself. "What medicine do I take, and when's my next
appointment?" gets the medicines and not the appointment, because the model is never asked.

**Degraded mode:** layer 4, then "could you please send the message again?".

**Checking it.** `python -m scripts.eval_routing` asks the real model 29 questions in both
languages and reports how often it picks the right tool. The test suite fakes Gemini, so it proves
what happens *after* a choice, never that the choice is good.

## 5.2 Voice pipeline

```
Voice note → download → ffmpeg normalise → Gemini audio (transcribe + detect) → text pipeline → reply (+ TTS)
```

**Preprocess.** Twilio delivers OGG/Opus. Normalise before sending to the model:

```
ffmpeg -i in.ogg -ar 16000 -ac 1 -af "highpass=f=80,lowpass=f=8000,afftdn=nf=-25,loudnorm" out.wav
```

Mono, 16 kHz, band-passed to the speech range, light denoise, loudness-normalised. This matters
more than usual here — elderly speech is quieter, slower, and often recorded in a noisy room.

Reject >60s with a friendly "that was a bit long, could you say it again more briefly?" —
long audio burns quota and dementia users ramble.

**AI.** One call: audio part + a prompt asking for the transcript *and* the detected language
as JSON. Gemini transcribes and identifies language in the same pass — no separate detection
step, and it keeps English words embedded in Mandarin speech intact rather than forcing one
language. Store the transcript in `transcripts` linked to the media row.

**Then:** the transcript enters the text pipeline unchanged. Voice is an input format, not a
separate feature — one code path for both.

**Output.** Reply as text, and as a voice note if the user's `reply_mode` is `audio` or `both`.
Two separate Twilio sends, 3s apart (`CLAUDE.md` CHANNEL-2).

**Degraded mode:** "I couldn't hear that clearly — could you type it instead?"

## 5.3 Image pipeline

```
Image → download → validate → resize → Gemini vision → sub-route → DB → reply
```

**Preprocess.** Verify it is really an image (magic bytes, not the declared MIME). Strip EXIF —
it carries GPS. Auto-rotate from the orientation tag before stripping. Downscale so the long
edge is ≤1568px; larger costs tokens and adds nothing.

**AI.** One call classifies and extracts together:

```json
{"kind": "pill_bottle|prescription|document|scene|person|other",
 "text_found": "verbatim OCR, original script, no translation",
 "description_en": "...", "description_zh": "...",
 "confidence": 0.0-1.0}
```

**Sub-route by `kind`:**

| Kind | Behaviour |
|---|---|
| `pill_bottle`, `prescription` | Write to **`medication_candidates`**, status `pending`. Reply: "I can see this is [name]. I've saved it for your caregiver to check." **Never** write to `medications`, never confirm a dose. |
| `document` | Same path as the PDF pipeline's summarise step. |
| `scene` | Describe in simple language. Answers "where am I?" / "what is this?". |
| `person` | Describe generically. **Do not attempt identification.** |
| `other` | Generic description. |

**Degraded mode:** "I can see you sent a picture but I can't look at it right now."

## 5.4 PDF pipeline

```
PDF → download → size/page check → text probe → Gemini document → summarise → DB → reply
```

**Preprocess.** Reject >16 MB (Twilio's limit) or >30 pages. Probe with `pypdf`: if extractable
text is under ~100 characters, the PDF is scanned — which is fine, because Gemini reads the
pages as images either way. The probe exists so you can log which path was taken and set
expectations in the reply.

**AI.** Send the PDF bytes directly as a document part with a summarisation prompt tuned for
medical documents: what it is, who it's from, key dates, what the patient is being asked to do.
Explicitly instruct: **do not extract medication instructions as actionable advice**; surface
them as "this document mentions X — please check with your caregiver."

**Persist.** `documents` row with extracted text, both-language summaries, and doc kind.

**Output.** Three to five short sentences in the detected language. Offer a voice reading —
for a long medical letter, hearing it is much better than reading it.

**Degraded mode:** extract text with `pypdf` and return the first paragraph unsummarised, with
a note that a full summary isn't available.

## 5.5 Email pipeline

```
Gmail poll → dedupe → deterministic pre-filter → Gemini batch classify → email_cache → served on demand
```

Runs on a schedule, not on a message. Full detail in §04. The pipeline shape:

- **Preprocess:** rules-based promotion of known medical and family senders, before the model.
- **AI:** one batched call for up to 25 messages, structured JSON out.
- **DB:** `email_cache` with both-language summaries pre-computed.
- **Output:** none at sync time. Served instantly when asked. A priority-5 medical email may
  optionally trigger a proactive nudge, subject to the window rules in §03.

**Degraded mode:** rules-only classification. Sender-domain matching alone still surfaces
hospital email correctly, just without summaries.

## 5.6 Calendar pipeline

```
Calendar poll → expand recurrences → diff vs cache → conflict scan → reminder rows → served on demand
```

Almost entirely non-AI, deliberately. Times and dates must be exact, and an LLM is the wrong
tool for arithmetic on timestamps.

- **Preprocess:** `singleEvents=True` expansion, UTC normalisation, all-day handling.
- **Logic:** hash-diff against cache to detect changes; overlap scan for conflicts; generate
  `reminders` at T-24h and T-2h.
- **AI:** used only to phrase the final message in simple language, and to tidy a cryptic
  event title ("Dr T f/u appt" → "a follow-up visit with Dr Tan").
- **DB:** `calendar_events`, `reminders`.

**Degraded mode:** fully functional without AI, with slightly stiffer wording.

---

## 5.7 Cross-cutting rules

**One AI call per message.** If a pipeline is making two Gemini calls for one inbound message,
it is probably wrong. The exceptions are intent classification (cheap `flash-lite`) and a
single guard-triggered regeneration.

**Free-tier budget.** At roughly 10–15 RPM you cannot afford chatty pipelines. Pre-computing
email and calendar summaries at sync time — rather than at question time — is what keeps the
per-message cost at one call and the response instant.

**Idempotency.** Every pipeline is keyed on `MessageSid`. A Twilio retry must not produce a
second reply. Check for an existing outbound row before generating.

**Everything is logged, nothing sensitive is logged.** Pipeline name, duration, model, tokens,
outcome, error class. Not content.
