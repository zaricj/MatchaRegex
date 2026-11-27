MatchaRegex vs. LogAnalyzer (Glint) – Core Review & Merge Plan
Nov 27, 2026 · @Jovan
Verdict: MatchaRegex has the better core, and it's not close. LogAnalyzer (Glint) has 3–4 good ideas worth porting, but its engine shouldn't survive the merge.
Repos: MatchaRegex · LogAnalyzer
Why Matcha's engine wins
core/search/engine.py has no Qt imports, so a CLI can use it as-is. It also handles things Glint doesn't:
• Encoding: checks for a BOM, then tries UTF-8, then falls back to latin-1, and skips binary files. Glint opens everything with plain encoding="utf-8", so one latin-1 log crashes the whole run with UnicodeDecodeError.
• Real parallelism: process pool, results returned in file order. In Glint only get_file_info is threaded; parsing runs one file after another, even though the README says it's parallel.
• Stopping: Matcha can kill a worker stuck on catastrophic backtracking. Glint (with DOTALL on every pattern) just hangs.
• Fixed column schema: column order set up front, groups that clash with File/Line/Column get renamed, line and column numbers are reported. Glint gives you none of that.
• Errors per file: a failed file is logged and the search continues. Glint swallows the exception in get_file_info (except Exception: return {}), so the file just vanishes from the results without a word.
Bugs in Glint you'd inherit by keeping its code
• stat.st_birthtime doesn't exist on Linux, so on CachyOS every file gets silently skipped by the bug above.
• report_stats.py imports _MONTH_MAP, which doesn't exist (the actual name is _MONTH_TO_NUM), and value in series.str doesn't work either. The module is dead.
• convert_csv_to_excel turns anything made of digits into a number, so IDs like 00123 lose their leading zeros.
• Each file is read twice, once by count_lines just to size the progress bar.
• The README is out of date: it mentions pipeline.py and config.py, which don't exist, and says MIT while the repo has an UNLICENSE.
What Glint does better (worth porting)
1.  One merged row per event block: extract_matches_from_event_block combines several patterns into one record, with no overwriting. For multiline Lobster/Jasper errors it's the most useful output either tool produces. Add it to Matcha as row_mode="block" in _search_block. About 30 lines.
2.  Custom separator regex: Matcha's boundaries are hardcoded (HH:MM:SS or an exception header). Glint's per-profile separator handles things like the Jasper [dd/Mon/yyyy:... format. Add a "Custom" mode that passes a regex to iter_boundary_blocks, which already takes any boundary pattern.
3.  Timestamp normalization: build_timestamp + extract_date_from_filename turn a bare time plus the date from the filename into a full YYYY-MM-DD HH:MM:SS. Matcha has nothing like it, and it matters for sorting across files.
4.  Keyword pre-filter on blocks. Cheap and saves a lot of time on big logs.
5.  Streaming CSV writes: Glint writes rows as it goes, so memory stays flat. Matcha keeps every row of a file in memory (FileResult.rows) and then the whole result set for the Qt model. Fine for the GUI, but a CLI should write straight to the file through on_rows.
6.  Curated patterns.json and the Typer CLI shell. Keep both. Matcha's profile import already reads almost the same shape.
Merge plan
[ ] Make Matcha the base repo; keep core/search as the single engine.
[ ] Add block-merge mode, the Custom separator and the keyword filter to engine.py and segmenters.py (small, targeted additions, not a rewrite).
[ ] Move timestamp.py over as an optional post-processor.
[ ] Keep an Widget where users can open the JSON Configuration and edit it, I think MatchaRegex has it, if it does check it out, if it can be improved and refined, do that.
[ ] Settle on one pattern JSON format: Glint's base.separator + patterns, plus a mode field; the GUI's preset import reads it.