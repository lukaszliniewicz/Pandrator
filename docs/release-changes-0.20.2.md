# Pandrator 0.20.2 changes

Changes since [0.20.1](release-notes-0.20.1.md). The speech plan status gives the same answers with less read from the database.

## Updating

- **Migration 0099** adds three indexes: one on plan revisions, one on jobs and one on generation runs. Building them took 9 seconds on a 7.7 GB library, and the check of every reference that follows a migration took 73. The first start copies the databases to `backups/pre-web-<date and time>` in the data folder before it migrates; on a large library the copy takes several minutes.
- **Pandrator 0.20.1 cannot open the upgraded database**, because it does not know migration 0099. To go back, restore the copy; anything made in 0.20.2 after the upgrade is not in it, so keep the upgraded data folder if you may want that work later. The copy also brings back any API token, link or access you have withdrawn since, so withdraw those again before others can reach the server.
- **MCP (0.9.6) and the Manager (0.9.34) are unchanged.**

## Speech plan status

Measured on a copy of a 7.7 GB library, three requests each with a cold cache, 0.20.1 and 0.20.2 back to back at the same machine load. Every project-open request for 198 projects gave the same response before and after, key by key, apart from the request ids in error bodies.

| Voiceover | Time, 0.20.1 | Time, 0.20.2 | Read from disk, 0.20.1 | Read from disk, 0.20.2 |
| --- | --- | --- | --- | --- |
| 137 plan revisions | 2.4 s | 0.9 s | 113 MB | 39 MB |
| 94 plan revisions | 2.2 s | 1.1 s | 121 MB | 63 MB |

- **Revision history.** The status totals a plan's history from six small fields of every revision. They are stored after each revision's settings, up to 65 KB, so SQLite read through the settings to reach them: 75 MB from disk for 137 revisions. A covering index now holds the six fields. The runtime that the Manager installs answers from it. In a pip installation that depends on the SQLite library Python uses: 3.45 and 3.46 still read every row, with the same answers at the old speed, while 3.47 and later use the index.
- **Settings.** The status needs one value, the longest speech block allowed, and resolved every settings section to get it, including the output section's search for the last finished run. It now resolves the speech section alone. In a workspace that may not use files or programs of the host, such a path stored in another section, for example a transcription executable, therefore no longer stops the status from loading. Preparing a plan still refuses it.
- **Busy checks.** Whether a project has an active job or generation run is answered from an index on the project and status, without opening the rows.
- **Cost.** Storing a new plan revision takes under a millisecond more of processor time.

## Not changed

- A plan last reviewed before 0.16 is still compared with its review in the older format, which reads every block of the plan. One such voiceover, with two revisions, reads 77 MB instead of 82.
- An index for the plan's signature was measured and left out: the status reads the same blocks for other checks, so it added reads instead of saving them.

## Documentation

- The 0.20.1 notes called the measured project an audiobook. It is a voiceover, and they now say so.
