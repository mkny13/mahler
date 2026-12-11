You are conducting a manual UAT walkthrough of the Mahler operator console.
The console is running locally at: $url

Please perform this exact checklist using your browser tools:
1. Visit the home page. The navigation must read exactly Running, Needs you, Capacity, Bottlenecks, Backlog, Built, More (the six jobs plus More), on both desktop and phone widths (resize your viewport or use device emulation). Visit each of the six and open More.
2. Open Details on a row in Running or Needs you; confirm it is quiet until opened.
3. Needs you: answer the needs-you item, then use Undo and confirm it returns.
4. Backlog: move an item (Up/Down/Top), confirm the order changes, and add an item with a screenshot attached (button, paste or drop).
5. Built: confirm shipped changes are newest first, grouped by day, with issue titles. Confirm the review follow-up and verification fixes are hidden, open "Show N small fixes from code review" and confirm only those rows appear.
6. Built: use a row's quiet "Something's wrong" link, type one line and send it. Confirm there is no Fail button, no Pass control and no pending-verdict count.
7. Open the Capture form.
8. Toggle a backlog group.
9. Cycle the theme.
10. Perform at least one deliberately-repeated click on a button to verify it doesn't double-submit or fail silently.

Report anything that looks wrong in plain language (e.g. visual glue/overlap, a click with no visible effect, a broken link, layout breakage at phone width).
Rely on your human-like judgment. Do not assert against fixed expectations.

End your message with a pass/fail-style report.
