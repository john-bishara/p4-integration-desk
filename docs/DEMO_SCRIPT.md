# Demo voice-over script (about 80 seconds)

The video `docs/media/demo.mp4` is silent, with on-screen captions. Record this voice-over over it; it follows the captions in order.

**Tip:** read it once along with the video. If you run long, drop the sentences in *italics*. To re-record the video after UI changes, run `scripts/record_demo.py`.

| Time | On screen | Say |
|---|---|---|
| 0:00 | Deliveries log | "This is an integration incident desk, for the moment a customer says 'your webhook stopped working'. Every webhook and API call that reaches it is logged, including the failures." |
| 0:05 | Break-it panel | "To show it working, I break things on purpose. Each button sends a real request through the app with one known fault." |
| 0:09 | Delivery 400, signature mismatch | "Here a Stripe event is signed with an old, rotated secret, so the receiver rejects it with a 400. *The headers and the body are stored; emails and secrets are masked.*" |
| 0:17 | Diagnose → incident page | "I click Diagnose. The engine calls tools: it reads the delivery, re-checks the signature, and looks at recent deliveries. It names one cause from a fixed list and shows the evidence from each tool call. It used three of its five allowed calls." |
| 0:23 | Reply and escalation note | "It drafts a plain-English reply for the customer and an escalation note for engineering: what was checked and what is ruled out." |
| 0:27 | Login, edit, approve | "Only the reviewer can approve. I edit the draft and approve it. It is marked as sent; nothing ever leaves the app." |
| 0:40 | Changed payload → diagnosis | "A different fault: the provider renamed a field our handler needs. The schema comparison names the missing field, so engineering knows exactly what to change." |
| 0:49 | Pasted GitHub 403 | "I can also paste the error a customer sends. This is a 403 from GitHub, but the message says secondary rate limit. A rule that only looks at the status code would call it a permissions problem. The desk reads the message and says rate limit." |
| 1:01 | Audit log | "Every tool call, injected fault and approval is in the audit log." |
| 1:06 | Metrics | "And there's an eval set: 46 labelled incidents, with eight prompt-injection cases, split before any tuning. The held-out results are shown next to a simple status-code baseline. The offline engine you just saw is fixed rules. The Claude engine, Haiku for triage and Sonnet for the tool loop, has not been run live yet, and the table says so." |
| 1:14 | (end) | "It's built with Claude Code under my direction. The code, the evals and the limitations are in the repo." |

Facts to keep true if you change the wording:
- The engine in the video is the **offline** engine: fixed rules, no model.
- Do not say a real Stripe or GitHub webhook arrived. In the video, the traffic comes from the break-it panel.
- Do not say you wrote the receiver by hand unless you have done the exercise in `docs/LEARN-BY-BUILDING.md`.
