# The universal score S (DESIGN, 2026-12-21)

Curator's aim: ONE score, S, on a 0-100 scale, that a text recipe and a video
recipe can share as equals. Not a raw figure (views, PA) but a RELATIVE one:
S 85 means "better than 85% of its kind in this chapter", whichever lane it
came from.

Steps 1 and 2 are built (see Steps).

## Each lane is judged the same way, against its own kind

| Stage | Text (web) | Video |
|---|---|---|
| First cut: is it used enough? | traffic (search volume) | the views-a-day floor |
| DA: what the source predicts | Moz domain authority | the channel's typical views a day (`channel_typical_v1`, last 30 uploads); subscribers stand in when too few uploads are dated |
| PA: the item's own standing | Moz page authority (links, folded by the vendor) | the video's own views a day, with its other signals folded in (below) |
| Curve: expected PA for that DA | fitted per dish today (`ou_fit`) | fitted PER CHAPTER (curator 2026-12-21) |
| OU | PA above or below the curve, in spreads (z) | the same |
| Exceptional | OU above k spreads | the same rule, with the chapter's own spread |
| Power | PA | video PA |

## Video PA: several signals folded into one, as SEO vendors do

- views a day: the main term, on a log scale
- likes per view and comments per view: how strongly viewers reacted (read
  from the watch page since 2026-12-21, `intake/youtube_source.engagement`)
- length, to correct for short videos if the data shows they skew

The weights are FITTED, not guessed. Once enough reads are recorded, test which
signals predict what we already trust (the curator's verdicts, the method
check's passes, dishes the curator ranked by hand), and keep only those that
help. Each version carries a method id.

## From OU and power to S

1. Within each lane and chapter, put OU and power on the same footing (z).
2. Blend: `z = OU_z + w * power_z`, with w a System setting, as in the text
   OU/power blend.
3. S = the percentile of that blend among all recipes of the same lane in the
   same chapter, 0 to 100.

Because each lane is ranked against its own population, an S of 85 means the
same thing in both: as exceptional for its kind as one in seven. It does NOT
claim a video and a web page of equal S are equally good recipes in absolute
terms. That is a calibration question for the curator: look at a few chapters
side by side and adjust w or the lanes' weights if one lane reads too high.

Stored like every derived value: the number, the method id and its inputs (the
curve, the spread, the population size), so it can be recomputed and audited.

## Why per chapter, and its guard

On the 648 seated videos (2026-12-21) the channel predicts views per chapter
very differently: Pasta & Noodles r 0.70, slope 0.81; Meat 0.57, 0.34; Fish &
Shellfish 0.21, 0.15; Salads 0.00. One pooled curve would misjudge both kinds.
But many chapters are small (Frozen Desserts 4 videos), so a chapter's curve
leans on the pooled curve until it has about 25-30 points.

Fit on EVERY video read, not just the winners: the winners all cleared the
floor, which flattens the slope. The acquisition ledger (`acquisition_attempts`,
gate `video:*`) holds every read since 2026-11-21: 11,011 reads of 7,644
videos with channel, views and views a day; likes, comments, subscribers and
length from 2026-12-21. The chapter comes from the job's dish.

## Steps

1. DONE 2026-12-21: record likes, comments, comments per day, age in days,
   subscribers and length for every video read.
2. DONE 2026-12-21: video PA / DA / OU (`input/pipeline/video_ou.py`, method
   `video_ou_v1`). Scale: 20 points per tenfold views a day. Lines fitted per
   chapter on 3,078 ledger videos whose channel is measured (`ou_fits`, lane 'video', one table for every lane;
   all chapters: PA = 14.3 + 0.52 x DA, spread 14.9). Kept on every saved video
   (`_master.video.ou`, 577 of 694; the rest are Shorts or unmeasured) and
   stamped at each seat; shown as "Video OU" on the recipe form. Refit and
   restamp: `python -m input.pipeline.video_ou all`.
   Rules added the same day: no PA or OU for a video read under 14 days after
   upload (first days inflate views a day: the Ham video read at 2 days); no OU
   for a channel under DA 20 (typical under 10 views a day, the views floor
   setting). Six fits (floors none/5/10/15/20/25) moved the line very little.
   Refit: 2,489 videos, PA = 12.5 + 0.54 x DA, spread 14.7; 509 of 695 saved
   videos have an OU. Only 431 of 2,775 read
   channels are measured: measuring the rest widens the fit.
3. Fit the video PA weights (above).
4. Compute S for both lanes; the curator compares old and new order on about
   10 dishes.
5. Switch dish pages and search to S behind a System setting.
