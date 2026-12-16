---
name: Overmind Console
description: A quiet workshop for agent improvement — warm neutral, flat, pixel-first.
colors:
  background: "#0e0c09"
  foreground: "#f6f3ef"
  card: "#151311"
  popover: "#1e1c1a"
  primary: "#f6f3ef"
  primary-foreground: "#181614"
  secondary: "#1a1816"
  control: "#262320"
  control-hover: "#2f2c29"
  muted: "#191715"
  muted-foreground: "#a9a39c"
  accent: "#201e1b"
  border: "#3a3633"
  input: "#6a645d"
  ring: "#f6f3ef"
  destructive: "#f65d57"
  success: "#3ac28a"
  warning: "#e6a647"
  info: "#6fa8dc"
  cat-1: "#6fa8dc"
  cat-2: "#4cc59a"
  cat-3: "#5fc3cf"
  cat-4: "#b29ae8"
  cat-5: "#e08abf"
  cat-6: "#a4988b"
  cat-7: "#b5c96b"
  cat-8: "#8290eb"
  cat-9: "#d66dd3"
  cat-10: "#7eac78"
  cat-11: "#b0d9e9"
  cat-12: "#d9a6ad"
  instrument-wall: "#0e0c09"
  instrument-panel: "#151311"
  instrument-panel-edge: "#3a3633"
  instrument-inset: "#0e0c09"
  instrument-bar-unlit: "#2f2c29"
  instrument-healthy: "#3ac28a"
  instrument-caution: "#e6a647"
  instrument-blocked: "#f65d57"
  instrument-analysing: "#6fa8dc"
  instrument-stale: "#a9a39c"
  brand-copper: "#ed670f"
typography:
  display:
    fontFamily: "PP Mondwest, system-ui, sans-serif"
    fontSize: "2.25rem"
    fontWeight: 700
    lineHeight: "2.5rem"
    letterSpacing: "-0.015em"
  headline:
    fontFamily: "PP Mondwest, system-ui, sans-serif"
    fontSize: "1.8225rem"
    fontWeight: 700
    lineHeight: "2.025rem"
    letterSpacing: "-0.015em"
  title:
    fontFamily: "PP Mondwest, system-ui, sans-serif"
    fontSize: "1.25rem"
    fontWeight: 700
    lineHeight: "1.75rem"
    letterSpacing: "-0.015em"
  title-card:
    fontFamily: "PP Mondwest, system-ui, sans-serif"
    fontSize: "1.125rem"
    fontWeight: 700
    lineHeight: "1.5rem"
    letterSpacing: "-0.015em"
  wordmark:
    fontFamily: "PP Mondwest, system-ui, sans-serif"
    fontSize: "1.5rem"
    fontWeight: 400
    lineHeight: "1"
    letterSpacing: "0.025em"
  body:
    fontFamily: "Geist Pixel, system-ui, -apple-system, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: "1.25rem"
    letterSpacing: "normal"
  label:
    fontFamily: "Geist Pixel, system-ui, -apple-system, sans-serif"
    fontSize: "0.75rem"
    fontWeight: 400
    lineHeight: "1"
    letterSpacing: "0.038em"
  sidebar:
    fontFamily: "NeueBit, system-ui, sans-serif"
    fontSize: "1.46em"
    fontWeight: 400
    lineHeight: "1"
    letterSpacing: "0.05em"
  prose:
    fontFamily: "Geist Pixel, system-ui, -apple-system, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: "1.5rem"
    letterSpacing: "normal"
rounded:
  DEFAULT: "5px"
  xs: "5px"
  sm: "5px"
  md: "5px"
spacing:
  base: "0.25rem"
  card-padding: "28px"
  section-header: "10px 16px"
  section-body: "16px"
  dialog: "16px 20px"
  compact: "10px 12px"
components:
  button-primary:
    backgroundColor: "{colors.primary}"
    textColor: "{colors.primary-foreground}"
    typography: "{typography.body}"
    rounded: "{rounded.sm}"
    padding: "0 12px"
    height: "32px"
  button-primary-hover:
    backgroundColor: "color-mix(in srgb, #f6f3ef 85%, transparent)"
    textColor: "{colors.primary-foreground}"
  button-secondary:
    backgroundColor: "{colors.control}"
    textColor: "{colors.foreground}"
    typography: "{typography.body}"
    rounded: "{rounded.sm}"
    padding: "0 12px"
    height: "32px"
  button-secondary-hover:
    backgroundColor: "{colors.control-hover}"
  button-outline:
    backgroundColor: "transparent"
    textColor: "{colors.foreground}"
    rounded: "{rounded.sm}"
    padding: "0 12px"
    height: "32px"
  button-ghost:
    backgroundColor: "transparent"
    textColor: "{colors.foreground}"
    rounded: "{rounded.sm}"
    size: "32px"
  button-destructive:
    backgroundColor: "{colors.destructive}"
    textColor: "#0c0a08"
    rounded: "{rounded.sm}"
    padding: "0 12px"
    height: "32px"
  input:
    backgroundColor: "transparent"
    textColor: "{colors.foreground}"
    typography: "{typography.body}"
    rounded: "{rounded.sm}"
    padding: "0 10px"
    height: "32px"
  input-focus:
    backgroundColor: "transparent"
    textColor: "{colors.foreground}"
  card:
    backgroundColor: "{colors.card}"
    textColor: "{colors.foreground}"
    rounded: "{rounded.md}"
    padding: "{spacing.card-padding}"
  badge-success:
    backgroundColor: "color-mix(in srgb, #3ac28a 10%, transparent)"
    textColor: "{colors.success}"
    typography: "{typography.label}"
    rounded: "{rounded.sm}"
    padding: "2px 8px"
  badge-neutral:
    backgroundColor: "#211f1c"
    textColor: "{colors.muted-foreground}"
    typography: "{typography.label}"
    rounded: "{rounded.sm}"
    padding: "2px 8px"
  sidebar-item-active:
    backgroundColor: "color-mix(in srgb, #f6f3ef 8%, transparent)"
    textColor: "{colors.foreground}"
    typography: "{typography.sidebar}"
    rounded: "{rounded.sm}"
---

# Overmind Console design system

## Overview

The console is a quiet, dark-only workshop. The canvas is warm near-black;
the ink is warm near-white. Nothing is lifted,
nothing glows, nothing bounces. An engineer comes here to read production
facts about their agent and leave with a decision, so the interface holds
still and the data is the most prominent thing on screen.

Two voices are set against each other on purpose: display typography on top
of a pixel terminal face. Titles are set in PP Mondwest. Every label, table
cell, chip, metric, paragraph and button is set in Geist Pixel. The result is
a CRT-era workshop typeset with care: warm where developer tools are usually
cold, and pixel-sharp where SaaS consoles are usually soft.

The constraints are the design. Standard shadow tokens resolve to `none`;
depth comes from tonal layering and hairline borders. Confirmation dialogs
alone use a subtle drop shadow. Rounded corners use 5px. Colour is rationed: the copper
brand mark is the only saturated element in the product, and orange anywhere
else means warning. `check:design`, `check:contrast` and `check:controls` fail
the build on a violation.

In short:

- Warm neutral throughout: near-black canvas, near-white ink, muted warm borders.
- Flat surfaces, with a subtle drop shadow reserved for confirmation dialogs.
- Workspace navigation: section pages and their detail views share a tab by default. Navigable table rows expose an explicit Open in new tab action; these independent tabs retain their own URL and filters. Home stays pinned.
- The Console shares the Home chat's 5px corner radius, including tab chips and active shoulders. The Home heading uses Redaction 50 Regular (400) at twice the page-title size, typing and deleting test, train, build and experiment after Ready to with a CLI cursor; the current text stays centred as its width changes.
- Mondwest for main page titles, Geist Pixel for other content, NeueBit for navigation.
- Sentence case everywhere; uppercase and wide tracking are banned.
- The copper eye carries the brand, so nothing else has to.
- Dark is the only theme, from first paint through every product surface.
- The guardrails are scripts, not conventions.

## Colours

A single warm-neutral dark palette, with saturation reserved almost entirely
for state. Stored theme choices and operating-system appearance do not change it.

### Primary

- **Workshop Ink** (`#f6f3ef`): Primary text, primary button fill and focus ring.
  The primary foreground is the warm near-black `#181614`.

### Secondary

- **Control Face** (`#262320`): The neutral control fill, distinct from both
  card and canvas. Hover steps to `#2f2c29`.

### Tertiary

- **Instrument Panel** (`#151311` on `#0e0c09`): The Workshop uses the same
  opaque layered surfaces and semantic state colours as the rest of the Console.

### Neutral

- **Warm Canvas** (`#0e0c09`): Near-black with a warm undertone.
- **Wall** (`#080604`): Sidebar, one step below the canvas.
- **Card** (`#151311`): Raised surface; popovers step to `#1e1c1a`.
- **Muted / Secondary** (`#191715` / `#1a1816`): Distinct neutral fills.
- **Hover Wash** (`#201e1b`): Neutral hover feedback, not a warning hue.
- **Quiet Ink** (`#a9a39c`): Secondary text and default icon colour.
- **Border** (`#3a3633`): Outlines and dividers at the three sanctioned levels.

### The elevation wash

Two steps and only two: `bg-wash-subtle` and `bg-wash-raised`.

| Token           | Colour    | ΔL\* from card |
| --------------- | --------- | -------------- |
| `--wash-subtle` | `#1b1917` | +2.9           |
| `--wash-raised` | `#211f1c` | +5.9           |

### Status

One status vocabulary, shared by every badge, alert, chip and instrument
readout, using semantic tokens without `dark:` variants:

- **Field Green** (`#3ac28a`): success
- **Burnt Amber** (`#e6a647`): warning
- **Steel Blue** (`#6fa8dc`): info
- **Brick Red** (`#f65d57`): destructive and error.
  Muted, never pure red. The value sits at the same L\* band as its three
  siblings (67 to 73), so error does not read hotter than the other states.

### Categorical

Twelve fixed qualitative hues (`cat-1` to `cat-12`: steel blue, teal-green, cyan,
violet, plum, warm grey, olive, indigo, magenta, sage, ice blue, dusty rose) for charts that distinguish categories. They are a
fixed set, never hash-derived per render, so a given slot is always the same
colour across every chart.

### Entity and provider accents

An entity's icon carries the accent of its type (`ENTITY_META` in
`components/entity-ref/shell.tsx`): trace `cat-1`, dataset `cat-2`, capability and
eval run `cat-3`, model `cat-4`, training run `cat-5`, project
`cat-6`. The label stays neutral. The accent is the type, never a status: a green
dataset icon does not mean success. `FileTypeIcon` gives a file the accent of what
it holds. Provider logos use the full-colour mark where `@lobehub/icons` has one.

### Named rules

**The Copper Eye rule.** The brand copper exists in exactly one place:
`overmind-eye-copper.svg`. It is not a token, not a class, not a chart hue, not a
gradient stop. Orange in the UI means warning, and warning only. `check:design`
greps for the copper hex family and fails the build if it appears anywhere
outside the logo asset.

**The One Registry rule.** No component names a colour. Components ask for a
meaning ("this score is poor", "this job failed", "this is series 3") and
`lib/colors.ts` returns classes. Hex literals, `hsl()`, `rgb()` and raw Tailwind
palette classes (`bg-red-500`, `text-zinc-400`) are all forbidden in app code.
There is one copy of every colour decision.

**The Tint Triplet rule.** Status colour is always the same three-part idiom:
`border-{tone}/40 bg-{tone}/10 text-{tone}`. A bare element styled this way and a
`<Badge>` are visually identical by construction. The `-foreground` pairs exist
only for the rare solid fill.

**The One Hue Axis rule.** Every neutral sits on h≈75° in
CIELCh, at a chroma held under a ceiling of 6 so it cannot run away as the value
darkens. Chroma may rise down the ramp, but the ceiling is the enforced part. A white card against a C=10
tan makes the tan read as a stain and the white read clinical, and a canvas on
a cool hue contradicts the warm undertone. `check:contrast` asserts the chroma
ceiling and the hue band.

**The Tier Is Measured In L\* rule.** Two adjacent surfaces are separated by
perceived lightness, floor ΔL\* 1.2, never by contrast ratio. Ratio compresses
at the dark end of the curve: `--card` against `--background` is 1.06:1, a number that says nothing about whether the eye reads one
surface or two. A contrast table can run green for a palette whose tiers are
byte-identical. The sidebar is the one tier allowed to separate either by tone
or by a visible `--sidebar-border`; the palette carries both. Neither is banned,
because then the shell has no left edge at any level.

**The Wash Ladder rule.** Elevation is `bg-wash-subtle` / `bg-wash-raised` and
nothing else. `bg-muted/N` is banned by `check:design`: alpha steps of 0.25 to
0.5 L\* fall under the ~1 L\* just-noticeable difference and render as
nothing. Two steps is the whole ladder.

**The Contrast Is Checked rule.** Colour decisions are easy one at a time and
impossible to hold in your head as a set. `bun run check:contrast` parses the dark-only
root tokens out of `styles.css` and asserts WCAG 2.1 AA on every pairing the UI
renders: 4.5:1 body text, 3.0:1 large text and non-text UI. Adding a token means
running it.

## Typography

Display font: PP Mondwest (fallback `system-ui, sans-serif`).
Body and prose font: Geist Pixel Square (fallback `system-ui, -apple-system, sans-serif`).
Navigation accent: NeueBit (fallback `system-ui, sans-serif`).

Three self-hosted faces with three non-overlapping jobs. Mondwest appears only
on the main page title and gives page headers a presence a SaaS console does not usually
have. Geist Pixel is the platform default: set on `body`, so a label, table
cell, chip, button, metric or paragraph needs no class at all. NeueBit is the
navigation accent, scoped to two surfaces, the sidebar nav rows and the
breadcrumb, so "you are here" is the one thing on screen in a different voice.

Prose is a role, not a second typeface. `--font-prose` resolves to the same
family as `--font-sans`; it stays a distinct token so reading surfaces remain
greppable and can diverge again without touching call sites.

**What this face costs.** Geist Pixel ships one 400 master, so every
`font-bold` and every markdown `<strong>` is browser-synthesized. Do not "fix"
this by declaring a `font-weight: 400 700` range on the `@font-face`: it
suppresses synthesis and renders bold identical to regular, deleting emphasis
product-wide. NeueBit's real Bold cut is the only true weight left, on the
active sidebar row. `--font-mono` points at Geist Pixel too and is therefore not
monospaced: advances are proportional and it ships no `tnum`, so `tabular-nums`
is inert and nothing set in it aligns into columns.

**The grid.** Every advance in the face is quantised to a 38/1000em cell. That
makes `--tracking-cell` (0.038em) the only legal tracking step; anything else
lands glyphs between cells and the stems stop lining up. Labels and chips use
it; prose resets to `normal`.

### Hierarchy

Headings pick one of four steps. Only the main page header uses Mondwest;
card, dialog, sheet, section and empty-state headings use Geist Pixel.

- **Display / `title-hero`** (Geist Pixel, 400, 36px, 40px line): Hero and empty-state
  headlines. At most one per screen.
- **Headline / `page-title`** (Mondwest, 700, ~29px, 32.4px line): The single page header.
  Use the `PageHeader` component; never hand-roll it. Section pages use
  `variant="workspace"`: their title and icon live in the workspace tab, while
  page actions, counts and metadata remain in the content toolbar. Home and
  editable detail headings retain their page presentation.
- **Title / `title-section`** (Geist Pixel, 400, 20px, 28px line): A section heading within a
  page.
- **Title-card / `title-card`** (Geist Pixel, 400, 18px, 24px line): Card, dialog, sheet and
  alert titles.
- **Body** (400, 14px): The dominant UI size. The tokenized ramp is Tailwind's
  unmodified default: xs 12, sm 14, base 16, lg 18, xl 20, 2xl 24, 4xl 36.
- **Label** (400, 12px, +0.038em): Eyebrows, table column headers, tab labels
  and stat captions, via `.pixel-label`. Regular weight on purpose: labels read
  as chrome, not emphasis.
- **Sidebar** (400, 1.46em of the parent, +0.05em): Navigation and breadcrumb
  labels, the NeueBit accent, and nowhere else. The active row steps to a
  genuine 700 cut. NeueBit sizes itself by hand because its caps are half its
  declared size.
- **Prose** (400, inherits size, normal tracking): Markdown, chat and assistant
  messages, score reasoning, long descriptions, empty-state subcopy.

### Named rules

**The Three Faces rule.** Mondwest only for main page titles, NeueBit for navigation,
Geist Pixel for all other content, including popup, card and section titles. "Everything else" is the default and needs no class. A
call site never names a font family; it imports a role from `lib/typography.ts`
(`TITLE.page`, `PROSE`, `LABEL.chip`) so the set of surfaces using each face
stays greppable. Inline `fontFamily` is banned outright, with no allowlist.

**The Accent Stays Scoped rule.** NeueBit means "navigation" and nothing else.
`check:design` fails any `font-sidebar` or `--font-sidebar` outside
`app-sidebar.tsx`, `routes/_auth.tsx` and the two registries. A face keeps its
meaning by being the only thing that has that job.

**The Size Is Hierarchy rule.** Each heading role owns its size and weight.
Use the role without per-call-site overrides. Mondwest stays exclusive to
`TITLE.page`; all other heading roles use the regular Geist Pixel master.

**The Sentence Case rule.** Every label, chip, badge, tab and column header is
sentence case with acronyms preserved, via `sentenceCase` / `humanizeKey` in
`lib/label-case.ts`. The `uppercase` utility is banned outright: it hides the
authored casing, so the string underneath drifts and the label reads as an alarm
on screen. Wide tracking is banned with it; it existed only to space all-caps
labels, and on sentence case it reads as a gap.

**The Is It A Sentence test.** Before reaching for prose: would you read this
as a sentence, or scan it as a value? A label, slug, code span, table cell,
chip or single word is not prose and stays on the default. Prose sets ~16%
wider than a grotesque, so a paragraph runs about one extra line per three.
Never size a prose container to a line count.

**The Floor Is `text-xs` rule.** 12px is the smallest step. Arbitrary
`text-[Npx]` is banned. A pixel face has a real floor: at 12px the x-height has
too few device pixels to resolve crisply, so dense read-heavy panels (span
details) want `sm`, not `xs`.

## Layout

The MCP connection consent page uses the website's 404 starfield, trees and
asteroid artwork. It stays dark within its own root, with a regular-weight
Mondwest display heading and a solid permissions panel inside a pixel frame.
Artwork is decorative and noninteractive; reduced-motion preferences stop the
asteroids. The page scrolls independently so consent controls remain reachable
on short screens.

The authenticated shell is the structural template: the entire application
interior is one card in an 8px warm gutter.

```
SidebarProvider
└─ AppSidebar (16rem expanded · 3rem icon-collapsed · 18rem mobile)
└─ SidebarInset (bg-background, p-2)
   └─ inner card (rounded-md border border-border bg-card)
      ├─ header h-14 · border-b · [Toggle] [Breadcrumb … ProjectSelector] [Settings]
      └─ scroll area p-4 md:p-6 → <Outlet />
```

Spacing runs on Tailwind's default `0.25rem` unit, with steps of 1.5 / 2 / 3 / 4
/ 6 / 7 dominating. Cards pad wider than shadcn defaults: `p-7` header,
`px-7 pb-7 pt-0` content.

Detail surfaces built from stacked, header-stripped cards use one padding scale.
Pick a row in this table before inventing a value. The failure mode is a page
where every card pads differently and the internal dividers do not line up.

Horizontal section dividers and table row rules span the full inside width of
their containing card, panel or dialog. Put horizontal padding on the content
inside each section, not outside the divider. Within an already padded body,
cancel that inset with matching negative margins and restore it on the section's
content. Nested bordered surfaces use their own edges; chart axes and separators
within prose remain local to that content.

Data-column headers sort on click and expose their direction with the shared
chevron and `aria-sort`. Header buttons support keyboard activation. Sort raw
numbers and timestamps, never their formatted labels; keep missing measurements
last. Paginated lists sort the full matching set before paging. Preserve section
headers, summary rows and conversation membership. Action-only columns do not sort.

| Slot                                     | Padding                                                |
| ---------------------------------------- | ------------------------------------------------------ |
| Header strip (single-line label)         | `px-4 py-2.5`, `border-b border-border/60`, muted fill |
| Card header (title and description)      | `px-4 py-3`, `border-b border-border/60`, no fill      |
| Card body                                | `p-4` (`px-4 py-3` when a single compact row)          |
| Dialog header / body                     | `px-5 py-4`                                            |
| Compact card (canvas node, chip cluster) | `px-3 py-2.5` / `p-3`                                  |
| Nested `pre` / code block                | `p-3`                                                  |

Rhythm: tab content stacks at `space-y-4`; blocks inside a card at `space-y-3`;
label and value pairs at `space-y-1.5`; definition grids
(`grid-cols-[max-content_minmax(0,1fr)]`) at `gap-x-4 gap-y-2`. The page wrapper
utility is `space-y-6 pb-8`. Card grids are
`grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4`.

Responsive behaviour is modest by design: content padding scales `p-4` to `p-6`
at `md`, card grids collapse to one column, and the sidebar becomes an 18rem
sheet. This is a desktop-first instrument.

Trace detail places a compact trace summary above a resizable desktop split:
35% span navigator and 65% inspector by default. The navigator and inspector
scroll independently. Mobile stacks the navigator above the inspector, reserving
30% of the body (at least 9rem) for navigation and the remainder for span detail.

### Named rules

**Chip surfaces.** Static chips and badges have no visible border; clickable chips use a thin 1px semantic border. All chips use regular (400) text. Preserve their existing colours, geometry, icons and focus rings. Transparent borders retain the existing box size for static chips. Shared chip primitives and custom chips marked `platform-chip` enforce this treatment.

**The Matched Line Box rule.** Mixed icon/badge/text rows align by giving the
icon a wrapper whose height equals the text's line box, then using `items-start`,
never by hand-tuned nudges. `mt-px`, `pt-0.5`, `align-[-1px]` and
`self-center` on an already-centred parent are all smells: if you need one, the
line boxes disagree, and that is the actual bug. Use `items-center` rather than
`items-baseline` whenever a boxed token sits beside plain text, or the box hangs
low while its glyphs align.

**The Three Border Levels rule.** `border-border` outlines a card or panel,
`border-border/70` draws an internal divider, `border-border/60` is a faint rule.
Three levels, and nothing between them.

The levels start at full strength because this token has no headroom below it.
`--border` against a card is 1.32:1, and `check:contrast` floors a border at
1.20, the point at which it is visible at all. A 70/60/40 ramp lands at 1.19 /
1.16 / 1.09, so its middle and bottom steps sit under the floor and any faint
rule written to it disappears. An outline is therefore the bare token, and the
two quieter steps spend the only 0.12 of contrast there is to spend. Do not add
a fourth.

## Elevation and depth

Standard shadow tokens resolve to `none`, so `shadow-lg`
is dead code, and `check:design` flags it as such. Confirmation dialogs are
the user-requested exception: `shadow-confirmation` uses the palette-matched
`--elevation-confirmation` token, with a faint contact shadow and a soft,
downward cast. No other surface uses it.

Confirmations follow the shared small-dialog frame: background surface, a 26rem
natural width within the 75vw/75vh ceiling, 20px horizontal insets, a 16px header
inset and a 12px footer inset. Header and footer rules span the frame. Titles
and descriptions use the shared typography and compact spacing. Actions use
standard button variants, including the filled destructive button and its
palette-matched foreground; they wrap only when needed. Cancel keeps initial focus.

Depth is carried three ways instead. Tonal layering steps from
background `#0e0c09` to card `#151311` to popover `#1e1c1a`. Hairline borders: a 1px sand rule does the
work an elevation shadow would. Inset edges: the workshop console draws its
panel border with `box-shadow: inset 0 0 0 1px` rather than `border`, so the
edge sits inside the layout box and never shifts child positions.

### Named rules

**The Flat Room rule.** Selection, elevation and emphasis read through border,
ring and background tone. If a surface needs to read as closer, change its tone
or its edge. Only confirmation dialogs use the named shadow token; never add
a scale transform or hover lift.

## Shapes

Rounded corners use the shared 4px `--radius` token. Existing `rounded-xs`,
`rounded-sm` and `rounded-md` classes all resolve to it. Joined surfaces use
square edges at the seam, and circular flow handles keep their shape.

Experiment canvas nodes and icon wells use the shared radius. Their titles are
14px, detail is 12px, and inline controls are 24px. Inputs are labelled rows, not asset-chip collections.
Training recipe overrides edit the draft in place; executed settings remain identified
as executed. Data Workshop cells read their pinned version and owning dataset.
Complex settings stay in canvas popups; result cards remain separate beneath
their nodes. Experiment notebook source editing, file diffs and preview execution
are not exposed in the Console. Retained Workshop scripts remain readable inline.
Data Workshop transformation groups open with their connected cells visible. Their
outer container is a border on the canvas, without a filled card surface. Cells keep
their individual surfaces and lineage connections. The shared `NotebookCellContent`
expands script, paged data and metrics directly on the canvas. Tables start collapsed;
expanding or collapsing the group preserves each cell's open sections. Existing
cell widths and type sizes match the dataset Workshop. Cell export keeps its dialog.

Chat bubbles, composers, reply tables and code blocks use the shared radius.
Assistant prose stays unboxed. Chat Markdown follows the AI SDK Agents Markdown component: 15px body text, 1.6 line height, 12px block gaps, 1.3em first-level headings and 1.15em second-level headings. It retains Console fonts, 4px radii and entity citations.

The pixel logic extends past radius. The sidebar's sub-item connector is drawn as
a stepped staircase in SVG mask data rather than a smooth elbow. Icons are
pixelarticons glyphs vendored as path data. The cursor is a custom pixel-art SVG in three states
(default, pointer, active), enforced globally. The workshop console adds a
diagonal pinstripe hatch for stale blocks and a low-alpha grain overlay.

### Named rules

Use the shared radius classes or the `--radius` token. The design check flags
bare `rounded`, larger utility names and arbitrary radius classes.

## Components

### Buttons

- **Shape:** 5px corners, 150ms colour-only transition.
- **Height ramp:** One shared control ramp: `xs` 24px, `sm` 28px, default 32px,
  `lg` 36px. `xs` is the notebook cell's scale: every bar in a cell is 32px.
  A row of controls stays aligned by giving them all the same `size`, never by
  patching `h-*` onto one.
- **Primary:** Ink fill, canvas text (`bg-primary text-primary-foreground`),
  hover to 85% ink.
- **Secondary:** The neutral control face: a soft `#efe4d7` fill and no
  border, hovering to `#e5d7c7`. An outline on every control reads cheap at this
  density, and the fill still makes the button obvious at rest.
- **Outline:** A true hairline, reserved for controls that must read against an
  already-filled surface.
- **Ghost:** Icon-only affordances only: a close ×, a disclosure chevron, a
  row action. A ghost button carrying a label reads as body text, so a labelled
  button takes a filled variant.
- **Focus:** 2px ring at 60% of `--ring`. No shadow, ever.
- **Icon spacing is the primitive's job.** Every size sets its own `gap`; a call
  site must not add `mr-*` to the icon, which stacks on the gap and makes the
  same button render at different widths.

### Inputs / fields

- **Style:** Transparent fill with a 1px `--input` border, 5px radius, matching
  the 28/32/36px control ramp.
- **Focus:** Border shifts to `--ring` plus a 2px ring at 40%.
- **Error:** `aria-invalid:border-destructive` only. No glow, no error pill by
  default.

### Cards / containers

- **Corner:** 5px. **Background:** `--card`. **Border:** `border-border/80`.
- **Shadow:** None. See Elevation and depth.
- **Padding:** `p-7` header, `px-7 pb-7 pt-0` content. Internal separation uses
  `divide-y divide-border/40` rather than padded blocks.
- **Title:** Always `TITLE.card` (18px Geist Pixel).

Trajectory nodes use a Workshop-style type tag across the top border: a small
categorical icon and neutral label, with branch controls in a divided segment.
Model identities use the shared compact provider chip. Node bodies use plain
text and thin dividers rather than icon tiles or nested filled panels.

### Inspector sheets

`SheetContent` offers an opt-in `size="inspector"` for dense detail work. Side
sheets fill the mobile width and use `min(960px, 90vw)` from `sm` upward.
`size="viewport"` fills the viewport for an actual full-screen inspection mode.
Top and bottom inspector sheets use 90vh; their viewport variant uses 100dvh.
The existing `sm`, `md`, `lg` and `full` sizes retain their dimensions and caps.

### Trace detail

The trace header keeps the root name and shortened ID beside compact chips for
duration, recorded tokens, call counts and cost. The waterfall's shared axis
highlights the selected interval.
The separator below the plot supports dragging and keyboard resizing. The waterfall opens above
the selected span's payloads and selects a failed call or the slowest call on
entry. The tree remains available for hierarchy and search. Tree branches cascade
on 20px indents with the shared sidebar
pixel-elbow mask and continuous ancestor rails. Rails stop at the last visible
sibling, including during search. Tree rows use two lines: a categorical span glyph and name first,
then quiet duration, recorded token/cost totals and any span score. Selection
uses a neutral wash; errors retain a separate status glyph. Search reveals
matching spans and their ancestry without changing the saved collapsed state;
clearing it restores that state.

Open dialogs, confirmations, popovers, dropdowns, selects and modal sheets use
a shared 2px background blur with a 200ms fade. Popup surfaces stay sharp above
the focus layer; nested popups do not accumulate blur. Tooltips do not activate
it. Reduced-motion preferences disable the fade. The trace inspector retains
its hover-only blur when no popup is open.

The inference list has a transparent 16px scroll-edge blur below its toolbar,
fading sharply to clear. It adds no background fill and does not intercept input.

The inspector is a flat continuation of the panel, separated by thin rules.
Its compact span heading precedes Input, Output, Attributes, Scores and Events tabs. Payloads retain their copy control and expandable JSON. The run receipt shows
trace totals and per-span token and cost details. The breakdown distinguishes
input and output from reported cache and reasoning fields. Runs use the existing
conversation grouping and open a summary drawer. Trace rows open the waterfall,
and Back to run restores the summary. Evaluation results stay in Scores.
Scores use the shared Table primitives and evaluation method badges, with Eval
name, Type and Score columns. Use the standard header, cell spacing and full-width
row rules, never inset floating dividers. Types reflect the recorded method
(Model judge or Code check); missing types stay explicit. Scores use the shared
right-aligned score chips, with status chips for abstention, error and unscored states. Rows are read-only: no
expandable explanations, chevrons or repeated section heading/count.
Absent payloads, duration, scores and events remain explicitly unavailable or
uncaptured, and missing usage is omitted rather than rendered as zero. Preserve
recorded zero values and distinguish an unset status from a successful span.

### Badges / chips

The tinted triplet is the app's one chip idiom:
`border-{tone}/40 bg-{tone}/10 text-{tone}` across success, warning, info, error
and neutral. Neutral tints from `--muted-foreground/50` rather than `--border`:
the border token is sized for long dividers and lands at 1.25:1 against the
chip's own fill, so the edge vanishes and the chip reads as bare text. Coloured
tones get away with a 1.65:1 border because their hue does the work.

### Navigation

- **Sidebar:** One flat list of first-level items. 16rem expanded, 3rem
  icon-collapsed, 18rem mobile. Labels in NeueBit at 1.46em with +0.05em
  tracking. Transparent border and accent; the separation comes from background
  tone alone.
- **Active row:** 8% foreground tint, a genuine 700 bitmap cut, foreground-tinted
  icon, 5px radius.
- **Sub-items:** Connected by the stepped pixel elbow described in Shapes.
- **Breadcrumbs:** Chevron-separated, NeueBit, active crumb bold, inactive
  `text-muted-foreground hover:text-foreground`.

### Icons

Every glyph is a `pixelarticons` path vendored into
`frontend/src/components/ui/icons/glyphs.ts` and rendered through the `Icon`
registry, so one concept maps to exactly one glyph and a clone needs no icon
package or licence key. The full ~4,400-glyph pack is available, so pick the
glyph that means the thing: a new one is `name: glyph("<svg-name>")` in the
registry plus one run of `bun run icons:vendor`, which needs
`PIXELARTICONS_LICENSE_KEY` (or `--source` pointing at an unlocked package).

Three sizes, by context:

- **`size-4` (16px)**: inside buttons and most inline affordances.
- **`size-[17px]`**: sidebar and top-level navigation.
- **`size-3` (12px)**: dense and metric contexts, and inside `xs` buttons.

The brand eye renders in `currentColor` so it takes the sidebar foreground.
Page-title icons are local two-tone wrappers (ink plus white) in
`ui/icons/page-title.tsx`. The pixel monitor marking the Agents section renders with
`[image-rendering:pixelated]`.

### Scrollbars

An overlay scrollbar: fully transparent at rest, painted only while the element
is scrolling (`data-scrolling`, stamped by `lib/autohide-scrollbars`) or while
the pointer is on the bar. The thumb derives from `--foreground` via `color-mix`
so it shares the surface palette, inset by a 3px transparent border so it reads as a
slim pill. The gutter is always reserved, so appearing and disappearing never
reflows content.

### Data Workshop notebook

Self-hosted login uses the email/password card. There are no ChatGPT connection,
funding or model-selection controls in login, Settings or Data Workshop.

The Workshop landing page is a searchable, filterable dataset table with a page
heading and project count. Dataset listings and their empty states have no New
dataset action. Columns show name, intent,
active version, row count, source, capability and last update. Intent uses a
monochrome outlined chip, not a status tint. Selecting a row
opens the existing cell-based notebook. The Datasets landing opens on the assistant
composer under a "Ready to train" title, over the night sky of the connection pages (`ConnectionBackground`); the dataset
list is a sheet below it that slides up to full height. A checkbox on a row attaches that dataset to the composer.

Dataset navigation and content share a continuous outer bezel (3px). The 248px
column starts collapsed, including on landing. The notebook folder button reveals
only the selected project's datasets, with search and paginated loading. There
is no separate navigation header; mobile keeps a close control beside search.
Desktop dataset rows are 28px with no vertical gaps; mobile
rows are 36px and keep actions visible. Selected rows use the accent surface.
Names truncate with full names and source/row facts in hover/focus details. The
column uses the existing grid animation with reduced-motion support. Closed
navigation is inert and stops polling. Mobile temporarily hides the mounted
notebook while navigation is open; closing it returns to the same cells.

Dataset creation uses the medium 40rem dialog frame and training setup's compact
field labels. Selected traces appear once beneath the title. The name leads,
capability and purpose share a row, and a two-line Intent field is explicitly
optional with an example placeholder. Split controls appear only for Train + eval;
their row counts stay inline. On narrow screens, fields stack and only the body scrolls.

The dataset page retains its existing cells at their original notebook width and
scale 1. The grid-snapped canvas progresses downward; sibling branches share a
horizontal layer beneath their parent. Square elbow connectors show recorded
lineage without fixed end stubs that can double back in narrow layer gaps.
Connector ports are centered on visible cell-frame border strokes, not the outer
padded box. That outer spacing stays transparent so it cannot cover edge paths.
Only connected inputs and outputs show a port.
Condition labels use card fill, a 1px neutral outline and 5px corners.
Cells open at full scale; zoom and Fit view are explicit camera controls, not
changes to cell dimensions. Reset and linked-cell focus return to scale 1, while resize
preserves the chosen zoom. The Agent trajectory's minimap treatment is available
through the right-hand controls, hidden initially and remembered in this browser.
The canvas shows the selected successful process and its recorded partition outputs. Corrections
replace that process; there is no repair-history or restore view.
Preparation and repair share coding-agent controls inside the applicable cell:
the active cell for preparation, the failed run's source cell for repair, or the
source landing card before publication. Controls sit inline in the cell's top strip;
a compact error chip reveals the recorded problem on hover, focus or click. There is
no separate preparation card. This applies to every source kind. The latest retained run supplies failure
context independently of the active published version. A failure leaves that version
visible and offers **Fix with coding agent** with exact run, source and fingerprint
context; successful publication clears the failure. Resumable source imports retain
their explicit **Resume import** action. A failed graph request is never an empty source.
Live cell arrivals receive a bounded opacity reveal after graph placement; changed
content or state briefly washes the existing frame with a neutral surface token.
Cells never move independently of their connectors. Initial load, unchanged
refreshes, usage metadata and exact-cell inspection remain quiet. Reduced motion uses
a shorter, gentler acknowledgement; background/offscreen updates do not replay.
The assistant chat is a bar at the bottom of the canvas. Hover or focus expands it to a
composer; the expand control opens the conversation as a resizable panel on the left,
over the canvas. The panel has no shadow; its transcript fades into the panel surface at both ends. Dataset metadata changes use
shared lifecycle endpoints. The rail on the right groups its controls in a compact,
opaque card-colored box with a 1px neutral border and small corners. It holds
a folder button that expands or collapses the existing workspace column and,
when cells exist, the minimap toggle. There is no cell-search button or cell
selector strip. The folder changes to its open state while expanded.
Zoom, Fit view and Reset sit at the bottom right, with the minimap beside them
when visible. Canvas and landing content reserve space along the right edge.
The sidebar closes on workspace selection or leaving the route; toggling it
preserves the notebook. It uses the existing grid animation,
with no separate pane, dialog or scrim.

Each cell is a rounded frame with a chip on its top border. The chip is
sticky: while a cell scrolls through the column its chip stays at the top and
the next cell's chip pushes it away. The chip holds the version, read-only title,
Export (CSV or JSONL), state and a lock when frozen. The active cell draws its
frame and its chip at 1.5px in the `success` tone with a small green square
before the version. Inside, every bar is 32px with `xs` controls: the two
collapsible strips with the same chevron header, read-only **Script** when present and **Data**
(`rows × columns` in its meta), the table's search and filter row, and its
pagination. The frame reserves 12px above its content for the overlapping title
chip, including cells with only Data and no Source or Script section. Data has
a top divider only when another section precedes it. Expanded scripts and retained
package source scroll within a 320px maximum height; the file controls stay above
the code viewport. Short scripts use their natural height.
Cells have no Execution details section; durable run facts remain
available through the version selector and MCP. The table shows new rows on `success/10` and changed values as a
word-level diff in place: removed on `destructive/15` struck through, added on
`success/20`. A click opens the row in place: the same cells stop truncating
and wrap to their full text (objects as indented JSON), and a second click
closes it. No extra row, no sheet, no per-type rendering.

The rows search field and Filter button form one connected control with matching
24px heights, outer corners and a single shared border. Their shared baseline does
not depend on inline-input line boxes; the existing filter glyph and behavior stay
unchanged. Active filter and sort chips remain outside this group.
The filter popover uses the same 24px controls, with muted labels, full-width
row dividers, outlined fields and a neutral Add filter button.

Source cells show a compact row of outlined source chips, not a collapsible text
section. File chips show the filename, row count and original-file download;
long filenames truncate with their full name available on hover. Other sources
show their recorded type, including derived datasets. The brief, checksums and
extraction commentary stay out of this cell summary; retained provenance remains
available through MCP.

The footer has a 32px minimum height and wraps at narrow widths. First an **Active** indicator (`success` chip
with a tick). Then a contract chip that names the first failure (**Not a
train table**, **Does not match Research Agent**, **Intent pending**, else
**Fits**). Its hover card gives each contract as Needs / Columns / Found / Fix
and allows direct intent/capability changes where the dataset is not frozen. There
is no automatic repair action; transformations are authored by the native coding agent. Then the
consumers in the primary tint on the right: a train table offers **Train a
model**; an eval table offers **Use in a training
job** (the eval dataset that scores the job); each opens the wizard on its
page with the current published dataset selected, without changing its active cell.
Other cells have no activation control or empty action footer. The Console cannot
change the active dataset version. A failed cell prints its traceback under an
**Error** label.

The quality chip shows **Quality passed** or a warning-tinted **Review recommended**.
Its hover card lists measured checks and remaining work. Quality and capability
findings never disable consumer buttons. Review recommendations remain in the
workshop, not training setup. Setup has no per-model preprocessing cards or
preprocessing gate; model-specific preparation runs within the launched job.
Overlap is advisory in setup.
Unreadable data, invalid technical formats and incompatible model settings still
block execution. There is no extra quality-approval step.

Training setup flags incompatible data with a compact suitability warning; recorded
findings expand inline without a card or coding-agent actions. Failed training jobs
show a readable error and the existing manual retry. Technical validation still
blocks invalid inputs; semantic quality remains advisory.

Training setup lists **Training mode** (Decision or Generative) separately from
**Task type**. The task uses its recorded classification and provenance; missing
classification reads **Not classified** without a fabricated source label.
Model cards show match scores, costs and duration estimates only when measured.
They omit ungraded badges, benchmark-ranking notes and forecast-status prose.
Setup omits development-monitoring controls and explanatory text; estimates and
launch use the same backend-appropriate default monitoring policy.

Decision training runs show **Prediction labels** alongside Dataset in the existing
run metadata, using neutral chips without a separate section, icon or label count.
Single-question labels retain their question as accessible/hover context; multiple
questions keep their own captions. Option order and declared score axes are preserved.
Labels come from the exact pinned training cell, including
options with zero target probability; shared cells appear once across model variants.
Long labels wrap, larger collections scroll, and bounded summaries show their label-set
coverage. Unavailable labels remain explicitly unavailable, never inferred from predictions.

Training validation appears as a **Validation loss** graph in the same metrics grid
and card as loss, learning rate and gradient norm. It plots recorded fixed-sample
checks by training step. Monitoring tables, timings, examples, checkpoints and
policy details are not shown in this card; retained records remain available
through REST and MCP. Missing measurements stay empty rather than becoming zero.

Training metric cards retain their outer frame. The title strip and summary footer
have full-width dividers; the plot spans the card's inner width without a second
frame or inset axis gutter. The plot has no margins; endpoint labels overlay it.
A faint dashed grid follows the numeric axis ticks rather than fixed fractions
of the frame. Non-negative metrics start
at zero, with the bottom zero label omitted; only the upper bound and first and
last steps are labelled. Negative measurements retain their lower bound label.
Constant and single-point series remain visible. The footer shows three statistics from unaggregated recorded
measurements: latest, lowest and change from first for loss; latest, highest and
percentage-point change for accuracy; latest, peak and initial for learning rate;
latest, peak and average for gradient norm. Terminal runs say **Last recorded**.
Comparisons show separate model summaries, never pooled statistics. A single
measurement has no measured change.

Evaluations use one **Runs** list for generated responses and probability comparisons.
Search, filters and pagination span both formats; **New evaluation** selects the
scoring format. Selection and single/bulk deletion cover both formats. Selection
retains each row's format across pages; partial deletion clears successful rows
and keeps failures selected. Decision deletion removes the list entry while
retaining request identities and evidence referenced by training or prediction
reuse. Active or unresolved work and unfinished experiment dependencies block
deletion with an actionable error. Both formats include a run-details card with full-width dividers.
Probability runs show participants, the baseline, exact dataset versions and row
counts, optional calibration data, timestamps and status. Completion time comes
from the recorded scoring observation; missing credit usage remains unmeasured.
Probability metrics appear above the shared-style
comparison table, with models as rows and measured metrics as columns. The baseline
appears once. Model comparison uses the same DataTable, compact model/baseline
badges and resizable columns as other Console lists, with benchmark group rows
preserved while sorting. Scores are plain tabular values, without link-like
underlines or permanent direction arrows. Coverage remains a column with a warning
indicator for missing, invalid or incompatible predictions; hover/focus exposes
the exact counts. Score hover/focus exposes denominators,
confidence intervals, paired differences and recorded adjusted scores. Confidence is a
separate metric card: observed correctness and claimed probability share a 0–100%
bar with a hatched gap and a confidence marker. Soft targets use “Reference support”,
never invented correctness. Original and adjusted measurements appear together when
available, without a Raw/Calibrated toggle. Use final-evaluation reliability evidence,
weight bands by decision count, and omit unmeasured confidence. The table retains
calibration error across confidence bands; equal overall averages do not imply calibration.
Accuracy, cross entropy and Brier lead; score/ranking errors appear when measured.
Mode agreement and top-choice reference mass are omitted when their denominators
match hard-label accuracy, and retained for soft or mixed targets. The Console
omits report downloads, receipt/diagnostic JSON sections and workload measurement
controls; the retained records and services remain available through REST and MCP.
Their cards use full-width plots, compact labelled bars, a faint numeric grid and
the shared hover tooltip with a vertical guide. Accuracy uses a percentage scale;
cross entropy, Brier and error metrics keep their native numeric units. Missing
measurements are omitted, never converted to zero or sample distributions.

Running probability benchmarks show per-model stage, scored/expected coverage
and updating provisional metrics. Each metric averages measured benchmark means,
not unlike score units; multiple benchmarks expand below the model row. Calibration
and held-out final results have separate tabs. Datapoint rows open the existing
full-size, two-pane inspector: frozen state/question once on the left, all models'
ordered option probabilities and references listed vertically on the right. Adjusted
probabilities appear alongside originals when measured. The inspector shares the
generative view's compact pane headers and read-only model badges, without tabs or
a model selector. The output list scrolls independently on desktop; narrow screens
stack it after the shared input. Probability values use compact shared
table rows with full-width rules, followed by aligned evaluation-score rows.
Mean-only ordinal targets
retain their explicit axis and reference mean. Missing outputs never borrow another
model's answer; each model retains its own pending and error states. This remains
an inspection page, without execution actions.

Probability datapoints use the shared DataTable: compact single-line input
previews, a reference column and prediction/probability pairs, read-only model badges, bounded
resizable columns, standard pagination and roving keyboard row navigation.
Predicted options use success/check or error/cross chips only when a retained
accuracy score establishes correctness against a single-answer target. Soft and
ordinal targets stay neutral. References show the actual answer, a soft-target
chip with the full distribution on hover, or an explicit mean. Probability stays
a neutral numeric value with a compact magnitude bar, never a success threshold;
a high-probability wrong answer remains visibly wrong. A compact key identifies
outcome colors and the probability bars. Icons and accessible labels retain the
meaning without color. Missing and unscored outputs have separate neutral/warning
chips, and tied maxima remain explicit in accessible labels and tooltips.
State previews distinguish examples without repeating the question in every row;
the full question and state remain in the preview title and inspector. Open rows
use the shared active-row tint. Wide model comparisons scroll within the table.
The datapoint toolbar uses shared search and model/outcome selectors. Search
matches frozen input text, source row keys and benchmark names across the entire
suite before pagination. Outcomes match raw recorded scores for the selected
model, or any model when all are shown; soft/ordinal targets never become hard
correctness labels. Model selection also narrows visible prediction columns.
Filter changes reset pagination, zero matches retain the clear-filters control,
and aggregate benchmark metrics remain unfiltered. Exact-row inspection remains
independent of the table filters.

Evaluation score cards use the same full-width header divider and plot frame.
Score, box and violin views use compact 48px rows with evaluator/model names above
their marks; score means stay visible at the right. The plot starts at the card's
inner edge, with no legend or axis gutter. Only score endpoints are labelled;
the dashed grid retains its measured 0–100% scale. Histogram and density views
keep their legend above the plot; histogram counts retain a labelled upper bound.
Hover uses the shared split-row tooltip: means for scores, per-series bucket counts
for histograms, relative density for distributions, and quartiles/range/mean for
box and violin views. The same values are accessible with arrow keys; Escape
dismisses the tooltip. Pointer clicks do not add a chart focus outline.
A vertical dashed guide follows the hovered score position and keyboard selection.

Graph tooltips use the shared `GraphTooltip`: the step, epoch, iteration or timestamp
is above the values. Each series is a full-width split row with its line colour and
name on the left and its formatted value on the right, without nested row boxes or
inset gutters. Training series use the model name;
other graphs retain their evaluator or metric identity. Tooltips use the dark
popover surface and full-width header divider.
Pointer clicks on graphs do not add a focus outline. Keyboard focus retains its
indicator and chart navigation.

### Error and recovery feedback

Platform errors use compact, contextual feedback with muted readable copy and a
small warning glyph where an icon is needed. Keep the surrounding content and
controls visible; place recovery actions beside the affected operation. Do not
use red panel backgrounds or red paragraphs for service, connection, validation
or job failures. Long diagnostics belong in bounded, scrollable details.
Shared Alert, QueryError, DismissibleAlert, FailureCard and toast components own
this treatment. Destructive actions and recorded domain statuses retain their
semantic colours. Failure wording and accessible announcements remain explicit.

### Loading and live updates

Agent-attributed work uses the recorded coding agent logo instead of a spinner;
uncredited work retains its normal status icon. A tool or integration call uses
that tool's logo in the thinking header, each thinking step, and the tool-call row.

Initial page loads use the shared `LoadingState` spinner inside the page shell;
keep the page header and navigation visible. Do not use a generic skeleton page.
Skeletons belong to known component or asset slots: keep the actual table headers,
column widths and row spacing, chart frames and plot heights, or control dimensions.
Hide decorative placeholders from assistive technology and announce loading once
per region. Spinners and skeletons respect reduced motion.

Background requests retain existing content, selections, expanded rows and canvas
position. Loading indicators only replace content that has not arrived yet.
Table refresh failures retain the last rows with a compact error and local retry.
The status is muted text with a small warning icon, with diagnostic detail on hover
or focus. Row grids place it beside their filters, without a red alert panel.
Initial failures never read as empty results. Retry preserves filters and paging,
and cannot restart while pending. Nested row controls own their clicks without
opening the row. Missing pages offer a return to the first page. Dataset row grids
retain page-size controls even when every row fits on one page. Placeholder data
never carries across project boundaries.
Workshop progress updates reuse the preparation query and mounted cells. Publication,
metadata and operation events do not invalidate rows pinned to immutable cells.
Operation notices float above the canvas without resizing it. Graph reflow anchors
an existing cell and moves affected cells and their connectors together over 200ms;
reduced motion places them immediately. It never refits the camera on a background
update. Preparation refresh failures keep the last available graph beside a retry
notice.

### Authentication and application recovery

Authentication loading uses the shared connection scene. A delayed load offers an
explicit reload; it never invents progress. Route transitions preserve the full
destination, including search and fragments, through client-side navigation.

The authenticated transport owns credential renewal for generated, JSON and
streaming requests. Concurrent failures share one renewal within a session. A
request never retries under a later session, and sign-out invalidates outstanding
responses and clears cached account data. Network and server failures retain
credentials. A persistent authentication rejection opens one recovery dialog over
the mounted page; the auth provider owns sign-out and identity, while the dialog
only presents recovery actions. Queries do not retry session cancellations.

Local recovery verifies the same account without discarding drafts. Cloud recovery
offers reconnect or an explicit sign-in restart that identifies the loss of
unsaved changes. Restoring a session never resubmits an action that has already
returned an error to the UI; transport renewal permits only one retry of a 401.
Application chunk failures reach the route boundary and offer an explicit refresh;
they never reload the document automatically. Reduced motion applies to holding
scenes and recovery dialogs.

### Onboarding

After login, accounts with unfinished onboarding enter `/onboarding`: Integrations,
then Coding agent MCP. Each stage supports Skip and Back; the last stage
saves completion before entering the platform. The sidebar Onboarding entry reopens
the flow. Integration rows contain a logo, name chip and connection control. Connected controls have a green fill and white text.
The flow uses the supplied onboarding reference through scoped primitives in
`components/onboarding/primitives.module.css`: the login ConnectionBackground, #222 cards,
shared 4px card and button corners, 14px body, white primary actions and a 6px black-and-white
progress bar. Onboarding uses Geist Pixel throughout: 20px regular page headings, 14px body,
and explicit 14px preview navigation. Previews render at native scale and size to their card at every breakpoint. Other platform typography is unchanged.
Integrations use one bordered card. The left half is a full-bleed orange, black and white grain background with an oversized chat window offset from its top-left corner and clipped at the right and bottom edges. It has no floating labels or replay controls. The right half contains the title and compact connection rows; connected rows expand smoothly inside a fixed-height, scrollable setup panel to show tool names or connection settings, with tool counts where the API supplies them. MCP tool switches save project-scoped permissions. Expanded rows have no internal divider lines. Navigation lives only in the footer. A 1px divider separates the preview from the integration controls. The animated chat uses the original Chat Thread inside the platform SidebarInset workspace layout, actual collapsed sidebar navigation and Session Tabs primitives. It inherits platform typography and tokens. Requests align left. Agent activity uses the shared ThinkingState with the unboxed Workshop chat styling and blinking Overmind favicon; nested tool disclosures use integration logos and show inputs and findings. Completed activity collapses before the response streams. Requests and responses share one aligned text column with no message bubble or input composer. Message groups follow the AI SDK Agents Message Actions spacing: 20px between messages, 6px above compact muted copy controls, and 14px text at 1.6 line height. Response actions appear after streaming completes. Integration previews return a simulated training job from Langfuse traces, evaluation comparison, sample dataset, grounding report or simulated replay job using shared platform primitives. Simulated results are labeled as examples; training and replay jobs use a compact tool-call row with the integration logo, summary and status, expanding to input and output. They animate locally from queued through running to done and never submit platform work. No extra chat title bar is rendered. Connection actions animate a contextual mention, tool action and result; Slack remains a connection option without an animated preview. Back, progress and Skip share one footer row. On the final MCP step Skip becomes Finish, the sole completion action. MCP keeps the same split card, divider and footer geometry. Its left preview is a cropped coding-agent terminal with expandable example MCP calls; the right side contains a short description and a coding-agent launch dropdown with a copy control, beside Install plugin. The prompt carries project and API context without displaying it in the card. The plugin action opens the Overmind install page in the Codex plugin marketplace. Both previews are simulated, display-only and never report actual connection success. Step contents fade over 200ms while the card stays fixed; reduced-motion disables the fade. An integration-specific result tab appears as its response begins; training jobs include a model chip. The black-and-white progress bar fills the setup footer up to the right-aligned Skip action. There is no branding header or footer.

Agent and Data remain project setup entry points. Other pages with no projects
show a shared empty state linking to these routes; they do not embed onboarding.

Project setup is embedded in the landing page, using a white retro frame,
striped title bar and Figma pixel eye without window controls. It introduces MCP
and keeps the Agent/Data toggle with the setup prompt and upload form. The empty
dataset inventory reuses the frame for data onboarding. A project without
capabilities shows setup progress once its agent reports; a project with
capabilities keeps its grid and shows a dismissible progress strip above it.

The Data entry point opens the Data path. Switching paths keeps drafts and uploads
mounted, and a reported agent connection never removes the Data path. The same
rule applies to New project. Copying a prompt acknowledges only the clipboard
write; it does not close New project or imply that a project exists. Coding-agent
selection is a browser-local preference shared by setup and continuation controls.

Progress fills continuously from the left using the completed-stage count. The
expanded bar uses 32 blocks. The checklist retains individual milestone evidence,
including out-of-order reports, and exposes incomplete stages as Not
reported; an empty response never means setup succeeded. A failed progress fetch
keeps setup actions available and offers retry. These milestones represent the
existing activity contract, not independent verification of every reported step.

### Motion (system-wide)

150ms for colour and background transitions, 200ms for dialog open/close, `ease`
and `ease-out` throughout. No spring physics, no bounce. Hover changes colour,
background and border only: never scale, never lift, never shadow.

## Language

Every word a user reads is British English. Labels, buttons, headings, empty
states, toasts, error messages, tooltips, placeholder text, chart axes, aria
labels, page titles, and product docs.

- `-ise` / `-isation`, not `-ize` / `-ization`: optimise, normalise, summarise,
  initialise, organisation.
- `analyse`, `analyser`, `analysing`, `analysed`. `analysis` and `analyses` are
  already correct.
- `-our`: colour, behaviour, favourite.
- `-re`: centre, metre. A gauge or measuring device stays a `meter`.
- `-ence` for the noun: licence, defence. The verb "to license" keeps its `s`.
- `catalogue`, `artefact`, `grey`, `cancelled`, `labelled`, `towards`,
  `programme` (a computer program stays a `program`).
- `dialog` stays `dialog`: the UI element, not a conversation.

Code is exempt and stays as it is. Identifiers, CSS properties and class names
(`items-center`, `transition-colors`, `--color-*`), DOM and library APIs
(`scrollIntoView({ behavior })`, Radix `Dialog`), API routes, query keys, OTel
attributes, status enum values on the wire, and third-party vocabulary
(schema.org `Organization`, GitHub's `organization`) are contracts, and
anglicising them breaks them. `lib/colors.ts` is the module name; `colour` is
the word inside it.

Comments and docstrings follow the prose rule, not the code rule, except when
they name a symbol or quote a wire value.

## Do

- Ask `lib/colors.ts` for a meaning and `lib/typography.ts` for a role. Add
  new colour meaning to the registry, not to the call site.
- Use the tint triplet `border-{tone}/40 bg-{tone}/10 text-{tone}` for every
  status chip, and let `--success` / `--warning` / `--info` / `--destructive`
  supply their semantic colours.
- Pick one of the four title steps (`TITLE.hero` / `.page` / `.section` /
  `.card`) and let size carry the hierarchy.
- Use the shared 4px corner radius through the named utilities or `--radius`.
- Give every control in a row the same `size` prop so the 28/32/36px ramp
  keeps them aligned.
- Align mixed icon/text rows with matched line boxes and `items-start`.
- Run `bun run check:design`, `check:contrast` and `check:controls` before
  calling UI work finished.
- Write labels in sentence case with acronyms preserved.
- Write every user-facing string in British English: `optimise`, `analyse`,
  `colour`, `centre`, `catalogue`.
- Keep the Console dark-only. Do not add theme selectors, stored-theme
  resolution or operating-system theme listeners.

## Don't

- Add floating or inset decorative dividers between content sections. Use spacing
  and aligned labels. Borders belong to container edges, table rows or data-tree
  guides, not freestanding rules inside padded content.
- Write a hex, `hsl()`, `rgb()` or a raw Tailwind palette class
  (`bg-blue-500`, `text-zinc-400`) anywhere in app code.
- Use the brand copper outside `overmind-eye-copper.svg`. Orange in the UI
  means warning.
- Add a shadow outside confirmation dialogs. Use tone, border or ring for
  every other surface; the only elevation token is `shadow-confirmation`.
- Use `rounded-lg`, `rounded-xl`, `rounded-full`, bare `rounded`, or an
  arbitrary `rounded-[Npx]`.
- Pair a title class with a `text-*` size or a weight utility. Mondwest has one
  master, so a weight utility renders synthesized bold.
- Apply `uppercase`, `text-transform`, or `tracking-wide/wider/widest`.
- Use `text-[Npx]`; the tokenized ramp bottoms out at `text-xs` (12px).
- Put a label inside a ghost button outside the supplied trigger actions described above.
- Import from `lucide-react` or the raw glyph modules under `ui/icons/`; render
  a semantic name from the `Icon` registry so one concept maps to one glyph.
- Hand-roll a spinner (`animate-spin`), a `window.confirm()`, or a second
  score-tier map. Use `Spinner`, `ConfirmDialog`, and `scoreTone`.
- Add `dark:` variants. Components use the single semantic palette directly.
- Correct alignment with `mt-px` or `pt-0.5`. Fix the line boxes.
- Animate on hover with scale, lift or shadow growth.
- Anglicise a contract to match the prose. CSS properties, DOM and library
  APIs, API routes, query keys, OTel attributes and wire enum values keep their
  American spelling; only the words a user reads change.

### Tabbed workspace shell

The black sidebar and bezel surround a card-colored workspace with a muted border
following its outer edge. All tabs are detached, equally sized chips. The selected
tab has a light foreground-colored background with dark text and icons; inactive
tabs use the neutral control surface. Home starts flush with the workspace's left edge.
There is no global header. Home is
pinned first and cannot close, rename or move. Other tabs follow routes, retain
their search URLs, and support close and drag or keyboard reordering. Tab titles follow their page or request and cannot be renamed.
The eye in the sidebar swaps to the sidebar toggle on hover or keyboard focus.
The sidebar aligns its eye and search with the workspace tabs. Experiments leads
the navigation, with a plus action for a fresh request. Selecting it replaces the
navigation with a searchable, date-grouped session list and morphs the control
into Back using a short blur transition. Session rows and search share the Console
radius. Reduced motion removes the transition. Notifications, project selection
and profile form the footer, with the project directly above the profile.
Account settings, usage, Docs, Discord and Feedback live in the profile menu.
In the collapsed rail, these controls retain their order and use icons with tooltips.
Home hosts the native research experiment agent and the same full-opacity comet background as Datasets. The compact composer pins attached dataset versions, waits for uploaded sources to land, and creates one request-keyed experiment. Each submitted request opens its experiment canvas and conversation in a separate workspace tab; Home remains the starting page.
A shallow fade is confined to the selected tab's footprint;
Agent lives at `/agent`. Closing tabs shrink and fade while neighbours slide into place.
Home uses the shared research experiment API for creation, follow-ups, queue controls and stopping. The corresponding research and training MCP operations remain available.

The chat attachment tray sits above the message field in one horizontally
scrollable row of compact chips. File marks use categorical colours: green for
tabular data, cyan for structured data/code, pink for documents, purple for images,
blue for text and stone for archives. Chips retain previews, measured upload
progress, error/retry and removal controls; unknown progress is indeterminate.
The starting composer is a single compact row and expands when its text wraps
or includes a newline. Its + menu offers file upload and a searchable existing
dataset picker; both sources appear in the same attachment tray.

Chat mentions use a project-scoped @ picker limited to evaluation runs, benchmarks
(saved eval sets), datasets and capabilities. Each kind has a distinct icon in
the picker and in selected mentions. Benchmark links open the saved set details. Selected
mentions retain their entity identity through edits and serialize as links in the
existing message text contract. Dataset mentions in the starting composer also
attach the dataset through the existing dataset-reference flow. Mention selection
is keyboard accessible, with atomic Backspace/Delete and explicit loading/error
states. The assistant remains the Data Workshop assistant; a mention does not
add permissions or platform operations to it.

The notification tray groups compact one-line activity rows by date. Each row has
an actor mark, status, title, detail, time and an unread dot. The white bell badge
counts unread feed items. Mark all read acknowledges all visible activity through
the loaded snapshot, including earlier pages. Running jobs retain their own section. Completion toasts group runs from the same update, distinguish
failed/cancelled/completed outcomes and retain each run's destination. No duration
or result metric is inferred.

Workspace overlays use the compact control scale: 12px text, 28px picker rows,
16px menu icons and 24px action buttons. Mention results cap at 320px wide;
the notification tray is 352px wide. Two-line attachment chips are 36px high
with 24px file marks, retaining the 12px text floor. Completion toast marks use
28px tiles with 16px glyphs. The starting prompt and its measurement layer share
12px text and 16px line height.

Canvas chat opens from a single-line prompt bar at the bottom of the canvas. The bar shows the current activity as its placeholder, with a spinner while running or a tick when idle, and an open-chat button on the right. Hovering does not expand the bar; typing replaces the activity line with an editable draft. Thinking and tool activity sit directly in the expanded thread as unboxed icon-and-text rows, with no filled status tiles. Tool details, Python source, and interrupted or cancelled replies remain available. Questions persist until answered or cancelled; answers wake the waiting lead. Inline ghost suggestions use recent user prompts and local action phrases, with Tab to accept, Alt/Control Right for one word and Escape to dismiss. All chat controls retain the shared compact type and button scale.

Explicit execution mandates bound proactive Research work. Durable trigger firings retain immutable source evidence and versioned admission receipts. Each campaign has one scientific decision owner; final qualification freezes adaptive selection across an experiment.

Experiment and dataset canvas chat lives in a black right sidebar matching the left navigation. It shares the canvas height and border colour, from below the tabs to the bottom bezel. The button in the canvas’s top-right corner toggles chat without discarding the conversation or draft. Home and the dataset list do not show this panel.

The tabs span both canvas and chat. The canvas chat sidebar has no title bar, a scrolling transcript, and a bottom composer enclosing the text field and its attachment and send actions in one bordered surface. Sidebar prose and composer text are 14px with 1.45 line height, 15px headings and 13px code. Its initial width is 384px; the divider appears on hover or focus, supports keyboard resizing and resets on double-click.
