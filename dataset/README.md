# Dataset files

`projects.csv` and `projects.json` hold the same 359 projects. The CSV is the flat version for spreadsheets and pandas. The JSON adds the per-goal reasoning and the monthly commit history.

Snapshot: 19 October 2026.

## projects.csv

| Column | Meaning |
| --- | --- |
| `repository` | `owner/name` on GitHub, lower case |
| `url` | Repository URL |
| `assessed_commit` | Commit the agent looked at. Empty for 9 projects. |
| `category` | Topic area the project was found under, e.g. education, health, biodiversity |
| `sdgs` | Sustainable Development Goal numbers, separated by `;`. Empty for 9 projects. |
| `sdg_targets` | UN target numbers, separated by `;` |
| `about` | One-line description of the project |
| `rationale` | The agent's written reason for the decision. Empty for 25 projects. |
| `yes_votes`, `valid_votes` | Votes for "this is OSS4SG" out of the votes cast. Every project here has 5 of 5. |
| `human_review` | `pending` or `confirmed`. All are `pending` in this snapshot. |
| `commits`, `contributors`, `core_contributors`, `age_years` | Size of the project at measurement time |
| `core_contributor_share` | Share of contributors in the core group |
| `repeat_contributor_share` | Share of contributors with more than one commit |
| `recently_active_share` | Share of contributors active recently |
| `monthly_core_transition_rate` | Rate at which contributors enter the core group per month |
| `joining_rate`, `leaving_rate` | Average quarterly share of contributors who joined or left (91.25-day windows) |
| `gini` | Inequality of commits across contributors (0 = equal) |
| `bus_factor` | Commit-based bus factor |
| `measured_at` | When the commit history was read |

## Categories

`category` is the search topic that led to a project. To study a Sustainable Development Goal, filter by the goal numbers in `sdgs`. For example, 8 projects were found under `climate` and 21 were assigned SDG 13. Only 6 are in both groups.

| Exact `category` value | Projects |
| --- | ---: |
| `Open-source project` | 1 |
| `accessibility` | 6 |
| `accessibility_assistive_technology` | 11 |
| `agriculture` | 5 |
| `biodiversity` | 17 |
| `civic participation and democracy` | 16 |
| `climate` | 8 |
| `education` | 198 |
| `energy` | 7 |
| `environment` | 1 |
| `health` | 38 |
| `human rights, privacy, and censorship…` | 5 |
| `humanitarian` | 2 |
| `humanitarian_disaster_response` | 9 |
| `poverty_food_housing_basic_services` | 4 |
| `public-interest journalism and information` | 9 |
| `transparency and accountability` | 14 |
| `transparency and anti-corruption` | 2 |
| `water` | 6 |

The ellipsis in `human rights, privacy, and censorship…` is part of the stored value. Keep similar labels separate when reproducing the counts. For a broader analysis, group labels in a separate column and document your choices.

- Accessibility could combine `accessibility` and `accessibility_assistive_technology` (6 + 11 = 17 projects).
- Humanitarian work could combine `humanitarian` and `humanitarian_disaster_response` (2 + 9 = 11).
- Transparency could combine `transparency and accountability` and `transparency and anti-corruption` (14 + 2 = 16).

Run this from the repository root to reproduce the 19 counts and the total of 359 projects.

```python
import csv
from collections import Counter

with open("dataset/projects.csv", encoding="utf-8", newline="") as file:
    counts = Counter(row["category"] for row in csv.DictReader(file))
for category, count in sorted(counts.items()):
    print(category, count)
print("Total", sum(counts.values()))
```

## Example: projects serving SDG 3 and SDG 4

From the repository root, use Python's standard-library `csv` module to print the repositories tagged with both goals and their total:

```python
import csv

with open("dataset/projects.csv", encoding="utf-8", newline="") as file:
    projects = csv.DictReader(file)
    matches = []
    for row in projects:
        sdgs = set(row["sdgs"].split(";"))
        if {"3", "4"}.issubset(sdgs):
            matches.append(row["repository"])

for repository in matches:
    print(repository)
print(f"Total: {len(matches)}")
```

Splitting `sdgs` on `;` compares whole goal numbers, so goal `3` does not match `13`. An empty `sdgs` field produces no matches.

Community measures are empty when a project is too small or too young to measure. A project needs at least 10 commits and three contributors, and joining and leaving rates need at least one full quarter. That leaves 166 projects with the structural measures, 198 with joining and leaving rates, and 124 with a core transition rate.

## Missing values

An empty CSV field and JSON `null` mean a value was not measured or is unavailable; they are not zero. For example, `2023anita/codex-dynamic-workflows-enhanced` has an empty `core_contributors` field (`metrics.core: null` in JSON), while its `leaving_rate` is `0.0` (`metrics.leave: 0.0` in JSON), a measured zero.

Some JSON entries have an empty `history` object, such as `openfoodfoundation/openfoodnetwork`. This means no monthly history was saved. Check for `monthly` before reading it:

```python
history = project.get("history", {})
if "monthly" in history:
    for entry in history["monthly"]:
        print(entry["month"], entry["commits"])
```

## projects.json

The top-level `projects` array holds one object per repository. Its sibling
`snapshot` is the timestamp recorded for the published dataset, and
`sdg_names` maps goal numbers (JSON object keys are strings) to their names.

### CSV-to-JSON field map

JSON paths below are relative to one object in `projects`. The CSV
`sdgs` and `sdg_targets` strings use semicolon separators; the JSON stores
them as arrays of goal numbers and target strings, respectively.

| CSV column | JSON field |
| --- | --- |
| `repository` | `repository` |
| `url` | `url` |
| `assessed_commit` | `commit` |
| `category` | `category` |
| `sdgs` | `sdgs` |
| `sdg_targets` | `targets` |
| `about` | `description` |
| `rationale` | `rationale` |
| `yes_votes` | `review.automated.yes_votes` |
| `valid_votes` | `review.automated.valid_votes` |
| `human_review` | `review.human` |
| `commits` | `commits` |
| `contributors` | `contributors` |
| `core_contributors` | `core_count` |
| `age_years` | `age` |
| `core_contributor_share` | `metrics.core` |
| `repeat_contributor_share` | `metrics.repeat` |
| `recently_active_share` | `metrics.recent` |
| `monthly_core_transition_rate` | `metrics.transition` |
| `joining_rate` | `metrics.join` |
| `leaving_rate` | `metrics.leave` |
| `gini` | `metrics.gini` |
| `bus_factor` | `metrics.bus` |
| `measured_at` | `cutoff` |

### Additional JSON fields

- `goal_rationales`: per-goal reasoning, keyed by goal number.
- `summary.about`, `summary.connection` and `summary.importance`: the
  website summary text describing the project, its connection to the goals,
  and why that connection matters.
- `review.automated.rule`: the voting rule recorded for the automated review.
- `review.automated.status`: automated review status (`completed` in this
  snapshot); it is not an indication that a person validated the result.
- `review.automated.source_sha256`: the SHA-256 value recorded with the
  automated review, separate from the assessed Git `commit`.
- `review.human_validation` and `review.requires_human_review`: whether
  human validation was performed and whether human review is required. In
  this snapshot the values are `not_performed` and `true`, respectively.
- `history.monthly`: monthly commit counts for the 241 projects with a
  saved history.
- `date_basis`: the recorded convention for commit dates. In this snapshot,
  dated records use committer timestamps and did not save author dates;
  the field is `null` when there is no recorded date basis.

Contributor names are left out on purpose.
