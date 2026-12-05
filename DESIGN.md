# People design standards

These rules apply to every page. The tokens and components live in `app/static/style.css`, and the reusable markup lives in `app/templates/macros.html`. Use them as they are. If a new screen needs something they don't cover, add a component here first.

## Principles

1. **Serif means mail.** Text that will end up on an envelope is set in Source Serif 4: envelope names, addresses, household titles, the printed checklist and the labels. All other text is Public Sans. Because of this, you can tell from the typeface what will get printed.
2. **Stamps identify households.** Each household gets a perforated stamp with its initial and one of six stamp inks, chosen from its id. The stamp is the only decorative element, and nothing else gets ornament.
3. **One primary button per screen.** The blue filled button is the main action on a page. Everything else is a normal button, a quiet text button, or a disclosure.
4. **Rare actions are folded away.** Editing, archiving, moving and deleting sit inside disclosures at the bottom of a panel. Permanent deletion always asks for confirmation.
5. **Plain words.** Write in sentence case. A button says what it does ("Save address", "Archive Emily"). The confirmation message repeats the same verb ("Address saved", "Archived Emily"). Error messages say how to fix the problem.

## Tokens

| Token | Light | Dark | Use |
|---|---|---|---|
| `--paper` | #F4F6F9 | #10151F | Page background |
| `--surface` | #FFFFFF | #182031 | Panels, inputs |
| `--ink` | #1B2540 | #E5E9F2 | Text |
| `--ink-2` / `--ink-3` | #545E73 / #666F82 | #A9B2C4 / #7F889B | Secondary and tertiary text |
| `--line` / `--line-strong` | #DFE3EA / #C7CDD8 | #273149 / #344062 | Dividers / control borders |
| `--primary` | #2B4C9B | #8FAAF0 | Links, primary button, selected state |
| `--danger`, `--warn`, `--success` | #B3261E, #9A5A06, #2F7D4F | lighter tints | Status only |
| `--stamp-0…5` | vermilion, ochre, sage, plum, slate, rose | same | Household stamps only, never UI |

- **Type scale:** 1.25 ratio on a 16px base: 13, 14, 16, 20, 25, 31 (`--t-xs` to `--t-2xl`). Weights are 400, 600 and 700. Inputs are 16px so iOS doesn't zoom in when you tap one.
- **Spacing:** a 4px grid (`--s1` to `--s7`: 4, 8, 12, 16, 24, 32, 48).
- **Corner radius follows nesting:** panels 14px, controls 9px, chips fully rounded. Nothing else gets its own radius.
- **Touch targets:** 40px minimum, and 44px for inputs.

## Layout

- On a phone there's a top bar (wordmark, search, settings) and a bottom tab bar (Home, Households, Groups, Reminders).
- At 960px and wider the tab bar turns into a left sidebar with search and settings. Content stays left-aligned and at most 780px wide.
- Every page starts with an optional `.back` link, then `.page-head`: the h1 and short description on the left, the primary action on the right.

## Components

| Component | Class or macro | Rule |
|---|---|---|
| Panel | `.panel`, `.panel-head`, `.panel-body` | Groups related content. Its heading is an h2, with a `.count` badge when there's a list. |
| Row list | `.rows` > `.row` (`.row-main`, `.row-title`, `.row-sub`, `.row-end`) | Use for any list of items. A row that opens something is an `<a class="row">`. Lists are not built from separate cards. |
| Facts | `.facts` > `span` with an icon | Several details on one line. Use this instead of joining text with dots. |
| Stamp | `ui.stamp(h, 'lg'?, muted?)` | Household identity. Muted when the household is archived. |
| Date leaf | `.leaf` | Upcoming dates on Home. Today's date gets a vermilion header. |
| Buttons | `.btn`, `.btn-primary`, `.btn-quiet`, `.btn-danger`, `.btn-sm`, `.icon-btn` | Icon-only buttons always have an `aria-label`. |
| Forms | `.form` > `.field` (label, control, `.hint`); `.field-row` for 2–3 columns | Every input has a visible label. Mark optional fields with a hint instead of marking required ones. |
| Chips | `ui.group_chips()` / `.chip` | Choosing several options, like groups. Use this instead of a column of checkboxes. |
| Segmented control | `.segmented` | Switching between two kinds, like Person and Pet. |
| Disclosure | `details.disclose` > `summary` + `.disclose-body` | Secondary and destructive actions. |
| Empty state | `ui.empty(text, url?, label?)` | Says what belongs here and offers the action that adds it. |
| Messages | the `flash` session value with `error` | Success messages are ink-colored and errors are red, both shown at the top of `main`. |
| Icons | `ui.icon(name, 'i-sm'?)` | Lucide outline icons at 1.75 stroke, from `templates/icons.svg`. No emoji in the interface. |

## Accessibility floor

- Keyboard focus is always visible (`--focus` ring).
- `prefers-reduced-motion` turns off transitions.
- Light and dark themes follow the system setting.
- Text contrast meets WCAG AA (4.5:1) in both themes. The tokens were checked with a script. Stamp letters are decorative and hidden from screen readers.

## Assets

- **Fonts:** Public Sans and Source Serif 4, both under the SIL Open Font License. They're served from `/static/fonts`, so pages make no requests to third parties.
- **Icons:** Lucide, ISC license (`static/LICENSE-lucide.txt`).
