# Demo voice-over script (about 75 seconds)

The video `docs/media/demo.mp4` is silent. It has a visible cursor, a spotlight on each thing being clicked or read, and a numbered caption bar at the bottom. Record this voice-over over it; each line follows the caption on screen at that time. The README GIF is the core 21 seconds (steps 2–4).

**Tip:** read it once along with the video. If you run long, drop the sentences in *italics*. To re-record after UI changes, run `scripts/record_demo.py`. It prints the caption timings in wall-clock time; the video drops idle frames, so the video runs about 10% shorter. Check the times against the video.

| Time | Caption on screen | Say |
|---|---|---|
| 0:00 | Title card | "This is an integration incident desk, for the moment a customer writes 'your webhook stopped working'. It finds the root cause with evidence, drafts the reply, and a human approves it." |
| 0:04 | Step 1: the desk logs every webhook and API call | "Every webhook and API call that reaches the desk is logged, including the failures." |
| 0:07 | Step 2: we break it on purpose | "To show it working, I break things on purpose. Each button sends a real request through the app with one known fault." |
| 0:10 | Step 3: Stripe webhook signed with an old secret | "Here a Stripe event is signed with an old, rotated secret…" |
| 0:13 | Step 3: rejected with 400, stored for support | "…so the receiver rejects it with a 400. *The delivery is stored, with secrets and emails masked.*" |
| 0:16 | Step 4: Diagnose, tools, max 5 | "I click Diagnose. The engine investigates with tools, at most five calls." |
| 0:18 | Step 4: root cause, signature mismatch | "It names one cause from a fixed list: a signing-secret mismatch." |
| 0:23 | Step 4: evidence names its tool | "Every piece of evidence names the tool call it came from: the stored delivery, a re-check of the signature, and the recent history of this endpoint." |
| 0:26 | Step 4: tool trail | "*Here are the exact calls, in order: three of the five allowed.*" |
| 0:29 | Step 5: reply for the customer | "The suggested fix: a plain-English reply telling the customer to copy the current signing secret…" |
| 0:33 | Step 5: escalation note | "…and an escalation note for engineering: what was checked and what is ruled out." |
| 0:36 | Step 6: only the reviewer can approve | "Only the logged-in reviewer can approve a reply." |
| 0:42 | Step 6: edits, then approves | "I add a line to the draft and approve it." |
| 0:46 | Step 6: marked sent, nothing leaves | "It is marked as sent. Nothing ever leaves the app." |
| 0:49 | Step 7: a pasted GitHub 403 | "Customers often paste an error instead. This is a 403 from GitHub…" |
| 0:55 | Step 7: really a rate limit | "…and a rule that only looks at the status code would call it a permissions problem. The desk reads the message: it's a secondary rate limit." |
| 1:00 | Step 8: audit log | "Every tool call, injected fault and approval is in the audit log." |
| 1:04 | Step 9: evals | "And there's an eval set: 130 labelled incidents in English and German, 16 of them prompt-injection attempts, frozen before any live run. The held-out results sit next to three engines that use no model." |
| 1:11 | Results card | "The engine you saw is fixed rules. On 69 held-out incidents they get 77% of root causes right. The Claude engine, Haiku for triage and Sonnet for the tool loop, gets about 92% on average over three runs, at about two cents per incident, and when it is unsure it hands the case to a human instead of guessing. It's built with Claude Code under my direction; the code, evals and limitations are in the repo." |

Facts to keep true if you change the wording:
- The engine in the video is the **offline** engine: fixed rules, no model.
- Do not say a real Stripe or GitHub webhook arrived. In the video, the traffic comes from the break-it panel.
- Do not say you wrote the receiver by hand unless you have done the exercise in `docs/LEARN-BY-BUILDING.md`.
- The Claude numbers are the mean of three live runs (2026-12-03) on the 130-case benchmark, and the results card reads them from `evals/results/latest.json`. If you re-run the live eval, re-record and update the last line.
