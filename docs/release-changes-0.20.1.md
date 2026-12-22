# Pandrator 0.20.1 changes

Changes since [0.20.0](release-notes-0.20.0.md). Opening a project makes the same requests and gets the same answers, with less read from the database.

## Updating

- **No database changes.** 0.20.0 can open the library again if you go back.
- **MCP (0.9.6) and the Manager (0.9.34) are unchanged.**

## Opening a project

Measured on a copy of a 7.7 GB library, each request three times with a cold cache, the old and new code back to back. Every project-open request for 198 projects gave the same response before and after, key by key, apart from the request ids in the error bodies of 24 projects. Wall times varied with the machine's load, so the figures below are from the quietest runs, with the disk reads, which load does not change.

- **Job event bounds.** The event snapshot that every page loads first asked SQLite for the lowest and highest job event id in one statement, which it answered by scanning the whole event index (0.43 seconds cold). They are now two scalar subqueries, each a single index lookup (0.027 seconds). The snapshot reads 17 MB instead of 40 and takes 0.3 seconds instead of 0.65. The open event stream ran the same statement once a second for every open tab, 13.5 ms each time with a warm cache on 111,164 events; it now takes 0.01 ms.
- **Correction ancestry.** The workflow view checks whether a correction descends from the current source by walking artifact links, up to five times per request. Without planner statistics SQLite began each step from every artifact of the project; the step now starts from the link index (0.45 to 0.03 seconds per walk), keeping the order in which parents were visited and the limit on links examined.
- **Generation progress.** The workflow view counted a plan revision's blocks through the mapped segment view, which joins every block row. The total now comes from the revision's block list alone, and the completed count reads each block's status from its index without loading the block (7.4 to 3.0 MB read on the largest plan). The workflow view as a whole reads 32 MB instead of 61 on a large audiobook.
- **Speech plan status.** To find the selected text it built a full second workflow view; it now resolves only the generation stage's input, with the same rules. The longest block was measured by loading every active block into Python; SQLite's `length` now does it, and it counts characters as Python did on all 62,727 active blocks of the library, 44,341 of them with non-ASCII text. The route reads 113 MB instead of 139 cold on a large audiobook.
- **Translation project summary.** Each language branch's selected translation and its document revision were loaded one by one; both are now read in one query each for all branches.

## Fixes

- **The generation input's description no longer depends on the translation stage.** A project's own transcription that was once its attached source was described as an attached source when the translation read a source from another project, and as a transcription otherwise. It is now always described as a transcription; only the attached primary source is described as attached.

## Not changed

- The speech plan status still reads every plan revision to total its history, since the totals and attempt counts need all of them.
- Ranking the workflow view's artifacts on ids before loading them gained 14 percent, too little for the extra query, and was left out.
