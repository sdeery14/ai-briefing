# ADR 016 — A second consumer: Ultra Instinct's screened synthesis

**Status:** Accepted (owner, 2026-12-12). The owner approved the exception for proposal on 2026-12-11 and its opening here on 2026-12-12; it takes effect when the owner merges the pull request that adds this record.
**Date:** 2026-12-12
**Amends:** the consumer guide, [`docs/integration/home-assistant-consumer.md`](../integration/home-assistant-consumer.md), whose rule "Never put any briefing content into a model prompt" is written without naming a consumer. [ADR-006](006-briefing-consumer.md) consumer rule 4 and [RFC v0.3](../rfc/AI-Briefing-RFC-v0.3.md) §8.3 name the Home Assistant integration's model prompt and are unchanged.

## Context

ADR-006 and RFC §8.3 forbid one thing: briefing content in the Home Assistant integration's model prompt. The reason is given there. The content derives from untrusted web pages, and that prompt holds personal context. The consumer guide states the rule more broadly, as "any briefing content into a model prompt", because when it was written Home Assistant was the only consumer.

A second consumer now exists. [Ultra Instinct](https://github.com/sdeery14/ultra-instinct) is a separate application by the same owner that produces one integrated daily briefing from AI Briefing, a calendar and ProjectBudget. Its accepted RFC v0.2 makes cross-domain reasoning a requirement: a model reads items from the three sources together and writes short notes that connect them. That cannot be done without placing AI Briefing content in a model prompt.

The risk the rule guards against is real and is not removed by anything below. Text from the open web can carry instructions, and a model that reads it beside personal context can be steered. The owner has accepted that residual risk for Ultra Instinct (its RFC v0.2 §6.4) on the condition that the model call is structurally limited. Ultra Instinct's [ADR-002](https://github.com/sdeery14/ultra-instinct/blob/main/docs/adr/002-security-boundary.md) records those limits.

## Decision

### The existing rule is unchanged

The Home Assistant integration never places briefing content in its model prompt. ADR-006 consumer rule 4, RFC §8.3 and every other rule in the consumer guide stand as written.

### One named exception

Ultra Instinct's synthesis stage may place AI Briefing content in a model prompt when all of these hold:

1. **The file is one a consumer may use.** It validates against `daily_briefing.v1`, its `local_date` is today and its status is not `empty`: the same rule as any consumer.
2. **Only these story fields enter the prompt:** `headline`, `summary`, `why_it_matters`, `class`, `confidence` and `item_id`. No evidence, links, watchlist entry or concept note.
3. **Each item is screened first.** In the same run, each item is preprocessed and passes Ultra Instinct's prompt-injection screening before it can enter the prompt. An item that does not pass is left out of the prompt, and its text and links are not shown to the reader. If screening cannot run, nothing from AI Briefing is synthesised.
4. **The call has no tools.** Its output cannot cause a network request, a command, a file write, an external write or a choice of recipient.
5. **The output is validated and contains no links.** It is checked against a schema, every note cites items that were collected, and links shown to the reader come only from the exported `evidence`.
6. **What the reader sees of AI Briefing is what AI Briefing exported.** Stories are displayed as exported, with their `confidence`, not reworded, shortened or reordered. Model-written notes are separate and marked as written by a model.

The conditions are defined and enforced in the Ultra Instinct repository. This record states what AI Briefing permits; it adds no code here.

### No other consumer

The exception names one consumer and one use. Any other consumer, and any other use by Ultra Instinct, is bound by the rule as written. Widening it needs a new record.

### What this does not claim

Screening is probabilistic, and a call without tools can still be influenced in what it writes. The conditions bound what a successful injection can do: it can distort a model-written note, and it cannot act, add a link, or change what AI Briefing's own stories say. They do not prevent it.

## Alternatives considered

| Alternative | Why not |
|---|---|
| Keep the rule absolute | Ultra Instinct could then only place AI Briefing's section beside the others, which its accepted RFC rules out as the first release |
| Remove the rule | The Home Assistant email's model call has personal context and none of the conditions above |
| Have AI Briefing screen its own export | A useful later step, but it would make this repository depend on a classifier not yet evaluated; Ultra Instinct screens every source, so it must screen this one anyway |
| Export a separate, reduced file for synthesis | A second contract to maintain for fields the existing contract already carries with bounded lengths |

## Consequences

- The consumer guide's rule is reworded to name the Home Assistant consumer, and a short section names the exception and points here.
- `daily_briefing.v1` does not change. No code, schema, fixture or test in this repository changes.
- AI Briefing's morning email is unaffected. Ultra Instinct's RFC plans to consolidate delivery later; that is a separate decision for this repository when it comes.
- A change to the six fields, or to what `summary` and `why_it_matters` may contain, now affects a second reader. The contract's version rule already covers that.

## Acceptance checks

- The consumer guide still forbids the Home Assistant integration from placing briefing content in a model prompt.
- The guide names Ultra Instinct's synthesis as the only exception and lists the same six fields as this record.
- ADR-006, the RFC and the schema are unchanged by the pull request that adds this record.

## Revisit when

Ultra Instinct's screening evaluation finds no classifier that qualifies (its RFC v0.2 §7.4), in which case the exception is unused until the owner decides; a third consumer asks for the same; Ultra Instinct wants fields beyond the six; or an injection through briefing content is observed in use.
