# How we score recipes, and why we think it works

*A white paper on the Best Cooks Club scoring system. December 2026.*

## The problem

There are millions of recipes on the web and most of them are fine. A book that claims to hold the best version of each dish has to answer two questions for every candidate page: do people actually want this recipe, and is it genuinely good, or just famous? Those are different questions, and the common mistake is to answer both with one number. Search rank and traffic tell you what is popular, and popular is dominated by the biggest sites. Link counts tell you what is respected, and respected is dominated by whatever has been online longest. Either signal alone produces a book of the usual suspects.

Our goal is a book that a reader trusts because it surfaces the best recipes, including the ones from small kitchens they would never have found, without pretending the big sites have nothing to offer. This paper sets out how the scoring is built to do that, and what evidence we have that it does.

## Three signals, three jobs

We use three measurements, each answering a different question.

**Popularity (traffic).** How many people actually visit the page from search each month. We read it from SEMrush. Traffic is appetite: something about this recipe caught thousands of people's attention and they wanted to make it. It is the best evidence we have that real cooks care about a page today, not ten years ago.

**Discovery (OU, "opportunity").** Whether a page earns more respect than its site's size would predict. Every site has a typical level of page authority for its size (Moz Domain Authority, "DA"). A page whose own authority (Moz Page Authority, "PA") sits well above that typical level has been linked to, cited and recommended by other people far more than its address alone would earn. OU is that gap: the page's PA minus what a site of its DA usually gets. A small blog with a recipe that other cooks keep pointing to scores high. A giant site's ordinary page scores near zero, because its authority is simply what that site always gets.

We checked that PA really measures people pointing at a page. On a single site, where size is held constant, page authority tracks the number of outside links to each page almost perfectly (a correlation of 0.9 across 114 Smitten Kitchen pages). So OU is a measure of advocacy: having found the recipe, someone thought it worth sending others to.

**Size validation (power).** How strong the page and its site are in absolute terms: DA plus PA, on a 0 to 200 scale. Power is the reality check. A tiny site can post a high OU on the strength of a handful of links; power tells us how much weight sits behind that recipe. It rewards the established sites, which do publish many excellent, well-tested recipes.

These three signals are deliberately different. Across every page we have weighed, OU and power are almost unrelated (a correlation of 0.06; 0.24 among the pages in the book, where we selected for both). OU is unrelated to the site's size by construction (correlation with DA near zero). Traffic and OU are also largely independent (0.17). Each signal adds information the others do not carry, which is the precondition for combining them at all.

## Stage one: choosing the candidates

Scoring never starts from the whole web. It starts from a pool of pages that already show real demand, and the pool is built two ways.

**By dish.** For each of the 1,083 dishes in the catalog we run a set of searches (by default the dish name and "dish name recipe", plus native-language searches for foreign dishes) and take the top results Google returns, about forty per search. Google's ranking is itself a popularity and relevance filter: these are the pages people searching for that dish actually land on.

**By publisher.** For each of about 310 curated publishers we take the site's own top pages from SEMrush, ordered by last month's organic traffic. This is the direct popularity filter: the recipes each site's readers actually come for. How many we keep from a publisher follows its strength, by the curator's rule of DA minus 30 rounded down to the nearest ten, capped around fifty: a stronger site contributes more recipes.

The pool is then filtered, and every page that falls out is recorded with its reason. Across the dish harvests the ledger holds about 147,000 candidate records. Roughly a fifth fall out at once as blocked sites or aggregator pages that only wrap someone else's recipe. Another fifth fail the recipe check: a list of recipes, a dead recipe card, an article about the dish rather than a recipe for it. A few thousand cannot be measured by Moz. Then comes the authority filter: a page whose PA sits below what its own site usually earns (OU below zero against the dish's own fitted line) is dropped. About 33,000 records go here. That is the largest single cut, and it is the right one: a page that its own site's readers and peers have not singled out has no claim to be the best version of anything. What remains is ranked, and the top of each dish is kept; the rest fall out at the rank cut.

So by the time a page is scored it has already passed a popularity test (search position or traffic), a content test (it is a real recipe for this dish), and a minimum authority test (it performs at or above its own site's norm). Scoring only has to answer the last question: among good candidates, which are the best?

This two-stage design matters for judging the scoring fairly. Traffic alone would reward whatever is hot this month; authority alone would reward whatever has collected links the longest. A pool chosen on current demand, ranked on earned respect, cancels both failure modes: the book never sees the stale long tail, and a hot but shallow page still has to show that people recommend it.

## Stage two: the score

Each page that reaches the book gets two scores and a final score, all on a 0 to 100 scale.

The **OU score** is the page's percentile for OU among the book's web pages in the same chapter. An OU score of 81 means the page's OU is higher than 81% of the Soups & Stews pages we carry. The **power score** is the same thing for power. The **final score** is 70% of the OU score plus 30% of the power score.

A worked example: a soup from a small site with OU 15 and DA and PA of 40 each has an OU score of 81 (it beats its weight better than most soups in the book) and a power score of 21 (its site is small). Its final score is 0.7 × 81 + 0.3 × 21 = 63. The same recipe filed under Fish & Shellfish would score higher, because an OU of 15 is rarer among fish recipes.

## Why 70/30

The weighting is the heart of the design, and we tested it rather than assumed it.

The purpose of the 30% power share is to temper OU, not to compete with it. OU alone has a known weakness: a small site can post a high OU from a single viral roundup, and those flukes rise to the top. A modest power share demotes them and lets the established sites back in. Too much power share, and the established sites take over again and the discovery purpose is lost.

So the question we asked is simple: at a given weighting, are the top slots won by big sites more often than their share of the candidates would justify? If the top three recipes for each dish have the same average site size as the candidates as a whole, the score is neutral on size. It rewards quality wherever it is, and neither favours nor penalises the big names.

We re-ranked the candidates for 960 dishes under several weightings, scoring each against its chapter in the book. The average DA of all candidates is 54, and 19% of them come from big sites (DA 80 or more).

| Weighting | Top-3 average DA | Big sites in the top 3 |
|---|---|---|
| OU only | 44 | 10% |
| 85% OU, 15% power | 50 | 15% |
| **70% OU, 30% power** | **57** | **25%** |

OU alone overcorrects: the top three come out smaller than the pool, because the OU formula slightly favours small sites. At 70/30 the top three sit close to the pool average, a little above it, which is what we want: a big site wins a top slot when it really is among the best, and roughly as often as its share of good candidates suggests. Within the top three, a page from a big site and one from a small site compete on nearly equal terms. That is our working definition of a fair score, and 70/30 meets it.

This is a judgment, calibrated against a test of fairness, not a measurement of quality itself. We do not yet have outcome data (which recipes readers save, cook and come back to) to tune the weight against. When we do, the weight is one setting (`power_blend_weight`) and can move.

## Why score against the chapter

How a percentile is computed turns out to matter as much as the weighting, and this is the change that made 70/30 behave like 70/30.

Until now each page was ranked within its own dish's pool of candidates, typically 50 to 100 pages, most of which had been weighed and dropped. That has a hidden effect. Every finalist already has a strong OU, so among the top ten they are separated by only a narrow band of OU percentile. Power, meanwhile, still spreads across its full range. In practice the 30% power share had almost as much say as the 70% OU share in deciding the top three (the OU part separated finalists by about 0.21 points, the power part by 0.19). The result: the top three for each dish averaged DA 74 against a pool average of 54, and 41% of top-three slots went to big sites. Big sites were not swamping the pool. They were winning the tiebreak at the very top.

Scoring against the chapter in the book fixes this. The book's Soups & Stews pages span a far wider range of OU than one dish's finalists, so the OU score now separates finalists properly (0.37 against power's 0.24), and the weighting works as intended. Top-three average DA falls from 74 to 57, and the big-site share from 41% to 25%.

The chapter is also the right comparison for a reader. "Better than 81% of the soups in the book" is a meaningful sentence; "better than 81% of the forty pages Google returned for avgolemono this month" is not. Chapters also differ: an OU of 17 is the 95th percentile in Fish & Shellfish but only about the 90th in Soups & Stews. A single book-wide scale would blur that. Chapters with fewer than 300 pages (Frozen Desserts, for instance) are too thin to rank against and use the whole book instead.

Finally, we read percentiles off the real distribution, not a bell curve. Both OU and power lean to one side: a long tail of weak pages and a tight cluster at the top. An estimate from the average and spread is two to three points off exactly where the ranking is decided, at the 95th to 99th percentile. Instead, each night we record each chapter's actual OU and power at every percentile from 1 to 99, and place a page between the two nearest points. It is exact, cheap, and follows the book as it grows.

## What the evidence shows, in short

- The three signals measure different things: OU is unrelated to site size, nearly unrelated to power across all candidates, and largely independent of traffic.
- OU measures real advocacy: within a site, page authority tracks outside links at a correlation of 0.9.
- Candidates are chosen on current demand and minimum authority before any ranking happens, which removes the stale long tail and the pages that underperform their own site.
- At 70/30, scored against the chapter, the top three recipes per dish come from sites of about the same size as the candidates overall: fair on size, with room for big sites to win on merit.
- Ranking within each dish's pool, as we did until now, let power decide the top three; scoring against the chapter corrects that.

## Limits and open questions

**Traffic coverage is partial.** Per-page traffic exists only for publisher-harvested pages. Dish-harvested pages rely on search position as their popularity evidence. One month of traffic is also noisy: on one site, 39% of pages moved by half again or more between consecutive months. A multi-month figure would be steadier.

**Authority lags.** Moz needs time to crawl and credit new pages, so a brilliant recipe published last week scores poorly on OU. The scoring rewards established advocacy and cannot see a recipe that is just starting to be shared. A separate "rising" lens, built on search growth rather than authority, is designed for that and not yet built.

**Paywalls depress authority.** Gated pages earn fewer links because fewer people can read them. We measure this penalty per publisher and adjust their DA where it is real (America's Test Kitchen, the Boston Globe), and leave it alone where it is not (NYT Cooking earns normal authority despite its wall).

**The reference is our own book.** Scoring against the book means a page is ranked among pages we already chose. That is what a reader compares it with, but it also means the scale shifts as the book grows. We record the date of every set of percentile points.

**Two OU figures exist.** The harvest filter uses each dish run's own fitted line; the book's score uses one fixed formula for all sites. They differ by about four points for the same page and should never be compared directly. The 70/30 test above used the book's formula, which is the one readers' scores are built on.

**No outcome data yet.** The fairness test shows the score is not biased toward size. It does not prove the top recipe is the best one to cook. The next validation is behavioural: which recipes members save, cook and rate, and whether high scorers win more often than low scorers. A blind editorial taste test of top-scored small-site recipes against top-scored big-site recipes would be a strong second check.

## What happens next

Since 24 December one set of numbers runs through the system. The harvest selector picks a dish's kept versions by the chapter-based final score, the dish and chapter top lists rank by it, publisher harvests and the cross-publisher leaderboard use it (against the whole book, since a publisher's recipe has no chapter until it is filed), the recipe form's header shows it with its OU and power scores, and the member-facing stars are banded from it. Each night the cut points are rebuilt and every stored score is re-read off them, so a page's number is the same wherever it appears. The older figures are retired: the harvest pool's own percentiles, the separate publisher curve and its percentile tables, and the quality-blend sort.

One thing still differs on purpose. The minimum-OU floor that drops weak candidates during a harvest still uses the harvest's own curve for that dish, because it asks a different question: is this page above the line for this search, before anything is scored against the book.
