# Web UI plan

Status for `webui/` lives here. `webui/CLAUDE.md` is the durable brief
(architecture, constraints, decisions), and `webui/README.md` covers running,
options, settings and the security model. Item-level state lives in the fork's
issue tracker (`gh ... --repo ExactDoug/docling`); this file names issues by
number and does not repeat their state.

## Phase 1: local web UI (done, merged 2026-12-19)

Goal: upload a PDF in a browser and get Docling's HTML (and its JSON) back,
fast enough to use on a CPU-only PC.

| PR | Adds | Implements |
|---|---|---|
| #1 | The web UI (FastAPI and one static page): upload, queue, progress, reflowed and side-by-side HTML, JSON download, result CSP, Host and Origin guard | |
| #5 | Fast TableFormer mode by default | #2 |
| #6 | OCR detection: OCR off when every page has a text layer | #4 |
| #7 | Threads per model stage: CPU count ÷ 3 | #3 |

The four PRs were merged bottom up with merge commits; `main` at `ccfba2ab`
has exactly the stack's final tree. Each PR was reviewed with local Codex until
a pass came back clean (security and P1–P2 fixed in the loop, smaller findings
filed as issues).

Speed on the 10-core development PC, CPU only: about 20 s a page before #5 to
#7, about 7 s a page after (the README's 9-page paper with five tables takes
about 60 s). A born-digital single page with one table takes about 13 s.

Where review changed the first plan:

- OCR detection at first checked only the length of the text layer. Scans with
  a stamped Bates number or header passed as born-digital, so it also checks
  how much of the page images cover. Codex then found the coverage wrong on
  rotated pages, on a shifted CropBox and for images inside Form XObjects. All
  three are fixed, with tests in `webui/tests/test_ocr_detect.py`.
- Binding to `127.0.0.1` alone does not keep out other web sites open in the
  same browser, so #1 gained the Host allow-list (DNS rebinding) and the
  Origin / Sec-Fetch-Site check (cross-site uploads).

## Backlog: filed during review, not scheduled

#8 upload size cap and queue cap, #9 pruning race, #10 cleanup after a write
error, #11 upload copy blocks the event loop, #12 more tests, #13 OCR detection
refinements, #14 settings validation and the container CPU count.

## Phase 2: deploy as a shared service (not started, not decided)

Tracking issue: #15. On 2026-12-21 the owner said the web UI is "a tool I
could deploy"; nothing about it is decided yet.

Order:

1. Decide who reaches it (the LAN, or the internet as well) and how users
   authenticate. The app has no authentication of its own. (#15)
2. Fix the prerequisites: #8 and #14.
3. Container image, private registry, deploy, reverse-proxy route with the
   chosen authentication, DNS. (#15 lists what the image must get right.)
4. Check from another machine.

Exit criteria: the page is reachable at its chosen name only after
authentication; an unknown `Host` gets 400; a cross-site upload gets 403; #8
and #14 are closed.
