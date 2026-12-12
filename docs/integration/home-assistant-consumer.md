# Consuming the briefing from Home Assistant

This guide is for whoever changes the Home Assistant integration that sends the morning email, so that the email also carries the AI Briefing. That work happens in the Home System repository. Nothing in this repository reads, changes or deploys that one.

It covers reading and rendering the briefing, which is one of the two changes ADR-006 asks of the Home System. The other is the feedback page. This guide does not yet cover building it, because its contract (`feedback_event.v1`) is not published yet; the last section says what is known and when the page is required.

The decisions behind this guide are [ADR-006](../adr/006-briefing-consumer.md) and [RFC v0.3](../rfc/AI-Briefing-RFC-v0.3.md) §8. Where this guide and those differ, they win.

## What you get

AI Briefing writes one JSON file a day into an export directory:

```text
<export directory>/
  latest.json              the current briefing; the only file a consumer reads
  archive/<briefing id>.json   every version ever exported, for audit
```

- `latest.json` follows the `daily_briefing.v1` contract: [`schemas/daily_briefing.v1.schema.json`](../../schemas/daily_briefing.v1.schema.json).
- It is replaced by an atomic rename, so a reader sees the old file or the new one, never half of either.
- The daily run writes it at about 06:15 local time, with retries until 06:45. The email is sent at 07:00.
- AI Briefing never sends email, never calls Home Assistant and knows nothing about recipients.

Home Assistant mounts the export directory **read-only**. For a Home Assistant container that is one extra volume, for example:

```yaml
volumes:
  - /srv/ai-briefing/export:/ai-briefing/export:ro
```

The host path is whatever the AI Briefing deployment uses for its export directory; the path inside the container is yours to choose.

## The rule in one paragraph

Read `latest.json`. Show the briefing only if the file exists, is no larger than 1 MB, is valid JSON, is valid against the schema, is dated today in the time zone the file itself states, and its `status` is not `empty`. In every other case, and on any error at all, leave the briefing out, send the email exactly as it is sent today, and log the reason.

**The existing email must never fail, be delayed or change because of the briefing.** That is the one property to protect above all others.

## Step 1: decide whether to show it

Apply these checks in order. Stop at the first that fails.

| # | Check | If it fails, the reason is |
|---|---|---|
| 1 | The file exists and can be read | `missing` |
| 2 | It is at most 1 MB (read no more than that plus one byte) | `too_large` |
| 3 | It is UTF-8 and parses as JSON | `not_json` |
| 4 | It is valid against the schema, with the `date` and `date-time` formats asserted | `invalid` |
| 5 | Its `timezone` is a real IANA time zone | `invalid` |
| 6 | Its `local_date` is not before today, where "today" is the current date in the file's own `timezone` | `stale` |
| 7 | Its `local_date` is not after today | `future` |
| 8 | Its `status` is not `empty` | `empty` |

If every check passes the reason is `accepted` and the briefing is shown.

Notes on the checks:

- **Check 4, formats.** A JSON Schema validator treats `format` as a comment unless told to assert it, and a pattern cannot tell that 31 February is not a date. Assert `date` and `date-time` as real calendar values. The reference consumer shows how.
- **Check 4, validator.** Use a Draft 2020-12 validator. In Python that is the `jsonschema` package; declare it in the integration's requirements if it is not already available.
- **Check 6, the time zone.** Use the file's `timezone`, not the server's and not UTC. Late in the evening the UTC date is already tomorrow's.
- **`empty` is normal.** It means nothing qualified that day. It is not an error and needs no warning.
- **`stale` at 07:00 is the signal that the morning run did not finish.** Log it at warning level. Before the run it is the ordinary state.
- **`degraded` is shown.** It is a real briefing in which something was skipped; `degraded_reasons` says what, and the reader is told.
- **Log the reason, never the content.** The file holds text from web pages. An error message from a validator can quote it.
- **Copy the schema into the Home System repository** and load it from there. Do not fetch it at run time.

## Step 2: render it

Render from the structured fields, with the integration's own HTML escaping, in this order:

1. A heading for the section, for example "AI Briefing".
2. Each entry of `degraded_reasons`, as a short note. Present only when `status` is `degraded`.
3. Each of `stories`, in the order given (most significant first, at most five):
   - `headline`
   - `class` (`major` or `practical`), `confidence` (`low`, `moderate` or `high`) and `independent_source_count`
   - `summary`
   - `why_it_matters`
   - each of `evidence` as a link: `title` linking to `url`, followed by `source_name` and `source_role`
4. `watchlist`, if not empty (at most ten): each `headline` linking to its `url`, under a heading that says these are not yet well supported.
5. `concept_note`, if present: `title` and `body`, marked as background written by a model.

**Unassessed headlines.** When the month's model budget is used up, the briefing is `degraded` and its `watchlist` may end with headlines that nothing has assessed. Each is a source's own title beginning `Unassessed: `, with the document's link, and its `item_id` begins `u`. `degraded_reasons` says so. Render them as any other watch item: the mark is already in the headline, and a consumer must not remove it or add a judgement of its own. On such a day `stories` may be empty while `watchlist` is not.

The reasons a briefing gives begin `Budget:` or `Provider:`. They are for the reader; do not parse them.

Rules that are not optional:

- **Escape every string.** Headlines, summaries, titles, source names, reasons and the concept note all derive from untrusted web content or model output. They may contain markup or text addressed to a model. They are displayed as text and nothing else. The fixture `valid/ready_text_with_markup.json` exists to test this.
- **Links: `http` and `https` only.** The schema already guarantees it. Check again before writing an `href`, escape the address as an attribute value, and write the label without a link if the check fails.
- **Never put any briefing content into the integration's model prompt.** The integration's own model call has personal context. Briefing text comes from the open web and can carry instructions. The personal note is written exactly as it is today, from the inputs it has today. Do not ask the model to summarise, mention, introduce or "tie in" the briefing.
- **Do not reword, shorten or reorder.** Carry `confidence` through as given. A hedged item must not become a confident one on the way to the email.
- **An evidence link shows where a statement came from.** It does not show that the statement is true. Do not label links as "verified".
- Identifiers (`briefing_id`, `item_id`, `story_id`, `decision_id`) are not shown to the reader. Keep them available: the feedback page will need `briefing_id` and `item_id`.

The schema sets maximum lengths and counts for everything, so a valid file has a bounded size: at most five stories, ten watch items and one concept note.

## Where the section goes

The default is a separate, clearly headed section **after** the existing personal content, with the personal note unchanged. Two alternatives were left open for the owner to choose in the Home System repository (open question Q4):

| Option | Consequence |
|---|---|
| After the note (default) | The note keeps its character; the email is longer |
| Briefing first, note second | Suits a reader who opens the email mainly for the briefing |
| A second email from the same integration | Keeps each email short; doubles the send and its failure modes |

Whichever is chosen, Home Assistant still owns recipients, sending and delivery idempotency.

## A second consumer: Ultra Instinct's synthesis

The rule above, that briefing content never enters the integration's model prompt, protects the Home Assistant email's model call and is unchanged. [ADR-016](../adr/016-ultra-instinct-synthesis-consumer.md) permits one exception, for one other consumer.

Ultra Instinct may place the story fields `headline`, `summary`, `why_it_matters`, `class`, `confidence` and `item_id` of a valid, same-day briefing into a model prompt, under the conditions in ADR-016: each item screened first, a call with no tools, validated output that contains no links, and stories shown to the reader exactly as exported. No other consumer may do so, and every other rule in this guide applies to Ultra Instinct unchanged.

## What a consumer must not do

- Read AI Briefing's SQLite database, or anything outside the export directory.
- Write to the export directory, or mount it read-write.
- Call AI Briefing, start its jobs or wait for them.
- Read from `archive/`. It is for audit.
- Retry, poll or delay the email waiting for a fresher file. Send at the usual time with whatever passes the rule.
- Cache a briefing across days. Yesterday's file is `stale` and is left out.

## A reference to copy from

[`tests/contracts/reference_consumer.py`](../../tests/contracts/reference_consumer.py) is a small standalone consumer: a `decide` function for step 1 and a `render_html` function for step 2. It imports only the Python standard library and `jsonschema`, so it can be read and adapted where this package is not installed. It is an illustration, not a library: copy what is useful and fit it to the integration's own style, template and escaping.

This repository's tests hold it to the contract: on every published case it must give the same answer as AI Briefing's own statement of the rule, its output must contain no markup that came from the briefing, and every link must be a plain web address taken from the briefing.

One thing it leaves to you: it is synchronous. In Home Assistant, read the file off the event loop.

## Fixtures to test against

All of these are synthetic, written for this project, and may be copied into the Home System repository under the Apache-2.0 licence.

| File | What it is |
|---|---|
| [`tests/contracts/daily_briefing_v1/manifest.json`](../../tests/contracts/daily_briefing_v1/manifest.json) | Lists every example document, valid and invalid, and what each shows |
| `tests/contracts/daily_briefing_v1/valid/` | Seven valid briefings: typical, minimal, at the limits, watchlist only, degraded, empty, and text containing markup |
| `tests/contracts/daily_briefing_v1/invalid/` | Thirty documents that each break one rule of the contract |
| [`tests/contracts/daily_briefing_v1_consumer/cases.json`](../../tests/contracts/daily_briefing_v1_consumer/cases.json) | For a file and a moment, the expected outcome (`render` or `omit`) and reason. File names in it are relative to `tests/contracts/` |
| `tests/contracts/daily_briefing_v1_consumer/truncated.json` | A file cut off part-way |

A consumer's tests should run every case in `cases.json`, and treat every `valid/` and `invalid/` file as a case at the `default_now` moment: a valid file is rendered unless its status is `empty`, and an invalid file is omitted as `invalid`. Every example is dated 2026-11-19 in `America/New_York`, so the consumer's clock must be something a test can set.

## Acceptance checks

From ADR-006 and the M2 exit criteria. The change in the Home System is done when all of these hold:

1. With a valid file for today, the email contains the full briefing with working source links, after the existing content (or where the owner chose).
2. With the file removed, the email is sent with its existing content only.
3. With the file corrupted (for example, truncated), the same.
4. With the file dated yesterday, the same.
5. With an `empty` briefing, the same, and nothing is logged as an error.
6. With `valid/ready_text_with_markup.json`, the markup appears in the email as visible text and nothing executes or changes the layout.
7. The prompt sent to the integration's model is byte-for-byte what it would have been without the briefing.
8. With the export directory unmounted or unreadable, the email is still sent on time.
9. The export directory is mounted read-only.

To check what AI Briefing itself makes of the current export, run `ai-briefing doctor` on its host: the `export` line applies this same rule and names the same reason.

## Feedback

ADR-006 requires an authenticated feedback page, and M2 is not complete without it. Whether it must exist **before the first deployment** is a decision in progress: the accepted plan says yes, and ADR-015, proposed in pull request #58, would let it follow the first deployment. Until the owner merges that record, the accepted plan stands. Check `docs/adr/README.md` for ADR-015 before deciding the order of work.

Either way, an email sent before the page exists carries no feedback link, and nothing in this guide's rendering depends on it.

The design is fixed by ADR-006 and RFC §8.4. The email will link to a page served by Home Assistant behind its login. Opening the page records nothing; pressing a control issues an authenticated `POST`, and Home Assistant writes one `feedback_event.v1` JSON file into a feedback directory that AI Briefing reads. The schema and fixtures for that contract will be published here when the feature is built. The only thing to keep in mind now is that the page will need each item's `briefing_id` and `item_id`.
