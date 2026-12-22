# WhatsApp Dementia Assistant — "Kopi"

**Scope:** Hackathon demo. Bilingual (English / Simplified Chinese) WhatsApp assistant for a
dementia patient, backed by Gmail + Google Calendar, hosted on Railway. The bot introduces
itself to caregivers as **Kopi**.

**Status:** Built and deployed. Milestones M0–M9 (`docs/13-roadmap.md`) plus caregiver
commands and a judge-facing `DEMO_MODE` are implemented — see `docs/17-caregiver-commands.md`
and `docs/12-deployment-and-structure.md` §12.3a. This directory started as the input to
Claude Code and still doubles as the design reference: `docs/` describes both what was
originally specified and, where the two diverge, what actually shipped.

---

## Working in this repo with Claude Code

1. `CLAUDE.md` (repo root) holds the non-negotiable invariants — read it before every task.
   If a change conflicts with it, `CLAUDE.md` wins.
2. `docs/13-roadmap.md` is the milestone history. New work should still land one milestone /
   feature at a time rather than as one large change.
3. Some docs under `docs/` were written *before* the corresponding code (pre-implementation
   specs) and have since been annotated or partially overtaken by what was actually built.
   Where a doc says "not yet built" or "specification," check its top for an implementation-
   status note before trusting it at face value — `docs/17-caregiver-commands.md` is the main
   example.

---

## The three constraints that shape everything

Read these before anything else. They are not preferences; they are hard limits of the
platforms chosen, and most of the architecture exists to work around them.

| # | Constraint | Consequence |
|---|---|---|
| 1 | Outside a **24-hour window** opened by the user's last inbound message, a template is the *only* thing you may send — Meta's platform rule, unaffected by moving off the Twilio sandbox onto a real number | Proactive medication reminders are not free-form. Everything routes through a window-aware outbound gateway. See `docs/03-whatsapp-twilio.md`. |
| 2 | **Single Railway replica**, in-process scheduler and worker | Cannot horizontal-scale without moving the scheduler out of process first. See `docs/16-persona-limitations-guardrails.md` §2.1. |
| 3 | WhatsApp gives you a **static location pin on request**, not a live GPS stream | Continuous geofencing is not buildable. Replaced with a pull-based location check. See `docs/07-features.md`. |

---

## Document map

Every numbered section from the original brief is covered. Mapping:

| Brief § | Topic | Document |
|---|---|---|
| 1, 2 | Executive summary, architecture, request lifecycle, data flow | `docs/01-summary-and-architecture.md` |
| 3 | Technology stack, alternatives, limitations | `docs/02-tech-stack.md` |
| 5 | WhatsApp / Twilio flow, all six input types | `docs/03-whatsapp-twilio.md` |
| 6, 7, 8 | Google OAuth, Gmail, Calendar | `docs/04-google-integration.md` |
| 9 | AI processing pipelines (text, voice, image, PDF, email, calendar) | `docs/05-ai-pipelines.md` |
| 10, 11, 12, 13, 15 | Speech-to-text, TTS, OCR, vision, multilingual | `docs/06-speech-vision-multilingual.md` |
| 4 | Feature-by-feature implementation, dementia features | `docs/07-features.md` |
| 17 | PostgreSQL schema, ER diagram, indexes, constraints | `docs/08-database.md` |
| 19, 20 | API endpoints, background jobs | `docs/09-api-and-jobs.md` |
| 21, 22, 23 | Security, logging, error handling | `docs/10-security-observability.md` |
| 24 | Testing strategy | `docs/11-testing.md` |
| 16, 18 | Railway deployment, folder structure | `docs/12-deployment-and-structure.md` |
| 25 | Development roadmap and milestones | `docs/13-roadmap.md` |
| 26, 27, 28, 29 | Cost analysis, scalability, risks, future work | `docs/14-cost-scale-risks.md` |
| — | Agent observability: tracing, metrics, setup | `docs/18-agent-observability.md` |
| 30 | All Mermaid diagrams | `docs/15-diagrams.md` |

---

## Scope discipline

You chose **hackathon demo only**. That decision has been applied throughout: sections that
would matter for a production system are marked `DEFERRED` with a one-line note on what
you'd do instead, rather than padded out. Building the deferred items will cost you the demo.

What is genuinely in scope for demo day is listed in `docs/13-roadmap.md` under
**Demo Day Cut Line**. Everything below that line is optional.

---

## Demo Mode (judge-facing demo path)

Set the `DEMO_MODE` environment variable to `true` (Railway → Variables, then redeploy) to let a
judge WhatsApp the bot cold and be treated as a fully set-up patient — no caregiver, no consent
chain. On startup the app seeds one reserved template profile (medications, appointments, blood
type, home address, an emergency contact); any unknown number's first message auto-provisions a
patient and clones that template into fresh rows just for them, so concurrent judges never share
or collide on data. Google stays a real, live OAuth step — the patient is sent the actual consent
link right after provisioning, nothing about that connection is faked. An SOS trigger in demo
mode never reaches a real phone number: it's rerouted to a single reserved demo-caregiver account
and logged exactly like a real alert.

Set `DEMO_MODE` back to `false` (or remove it) and redeploy to restore the normal caregiver
onboarding flow — every line of that flow is untouched, just unreachable while the flag is on.
Full detail: `docs/12-deployment-and-structure.md` §12.3a.

---

## Honest caveats

- **Free-tier figures move.** Gemini's free quotas were cut in December 2025 and again in
  April 2026; Railway has no permanent free tier. Numbers in `docs/14-cost-scale-risks.md`
  were checked in July 2026 — re-verify against the live pricing pages before you rely on them.
- **`edge-tts` is unofficial.** It reverse-engineers a Microsoft Edge endpoint. It is free and
  the Mandarin voices are the best you can get for $0, but it can break without notice.
  A fallback path is specified in `docs/06-speech-vision-multilingual.md`.
- **Use synthetic patient data only.** Gemini's free tier may use your prompts for training.
  Do not put a real person's medical information through this demo.
