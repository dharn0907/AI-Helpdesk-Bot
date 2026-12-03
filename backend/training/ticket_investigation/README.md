# Ticket investigation fine-tuning (Gemini)

This folder is the first version of the supervised fine-tuning dataset for the helpdesk's **conversation investigation** task. It is deliberately separate from the production prompt and does not change model weights by itself.

## Files
- `train_seed.jsonl`: six synthetic, cross-domain demonstrations.
- `validation_seed.jsonl`: two synthetic hold-out examples. Do not move these into training.
- Every JSONL row follows Google's Gemini tuning format: `systemInstruction` plus multi-turn `contents` with `user` and `model` roles.

## Important: not ready to launch a tuning job
These eight examples are a format-checked starter seed, **not** a sufficient training corpus. Google's current guidance recommends starting with at least 100 examples and strongly recommends a separate validation set. Build at least 100 reviewed training examples and a representative hold-out validation set before tuning. Include varied industries, terse answers, corrections, unavailable information, contradictions, completion, pause/cancel, and cases where no ticket should be created. Avoid copying customer PII; use synthetic or properly de-identified conversations.

## Labelling rules
1. Each example must contain the full relevant conversation context in the same order and shape used by production inference.
2. Label the *best next assistant decision*, not a generic ideal response.
3. Ask one question only, and make it specific to the actual missing fact.
4. Never repeat a question already answered or treat a refusal/unavailable value as an unclear answer.
5. Do not force every issue into a fixed checklist. Stop when the summary is actionable.
6. Preserve customer facts; never invent causes, order IDs, dates, or actions.
7. Keep workflow enforcement (required contact fields, email/phone validation, ticket creation, tenant isolation) in backend code, not in model-generated text.

## Validation before tuning
- Check JSONL syntax and required top-level keys.
- Check that training and validation examples are disjoint.
- Review examples for label consistency and PII.
- Evaluate on unseen, multi-turn conversations using question relevance, repetition, context retention, contradiction handling, completion accuracy, and JSON validity.
- Keep the base model in production until the tuned endpoint passes the same regression suite.

## Google Cloud prerequisites
Gemini 3.5 Flash-Lite supports supervised fine-tuning on Gemini Enterprise Agent Platform. The tuning workflow requires a Google Cloud project with billing and appropriate permissions, a Cloud Storage bucket containing the JSONL files, and Google Cloud authentication. Tuning for Gemini 3 models uses the `us` or `eu` multi-region endpoint. Do not put credentials in this repository.

Official references:
- [Prepare supervised fine-tuning data](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/tuning/supervised-tuning/prepare-data)
- [About supervised fine-tuning](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/tuning/supervised-tuning)
- [Create a tuning job](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/tuning/supervised-tuning/use)
